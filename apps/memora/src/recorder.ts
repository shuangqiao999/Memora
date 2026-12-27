// ── 麦克风录音（v0.11.0）：AudioWorklet 采集 PCM → 16kHz 单声道 → WAV ──
// 完全本地：音频只发送到本机后端（sherpa-onnx）识别，不出任何外网。

// AudioWorklet 处理器源码（Blob URL 注入；采集原始 Float32 PCM 块）
const WORKLET_CODE = `
class PCMCollector extends AudioWorkletProcessor {
  process(inputs) {
    const input = inputs[0];
    if (input && input[0] && input[0].length > 0) {
      // 传副本（主线程与渲染线程缓冲不共享）
      this.port.postMessage(input[0].slice());
    }
    return true; // 保持存活
  }
}
registerProcessor("pcm-collector", PCMCollector);
`;

/** 滑动平均下采样（顺带低防混叠；48k→16k 语音场景足够）。 */
function downsample(input: Float32Array, from: number, to: number): Float32Array {
  if (from === to) return input;
  const ratio = from / to;
  const outLen = Math.floor(input.length / ratio);
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(Math.floor((i + 1) * ratio), input.length);
    let sum = 0;
    let n = 0;
    for (let j = start; j < end; j++) { sum += input[j]; n++; }
    out[i] = n ? sum / n : 0;
  }
  return out;
}

/** Float32 单声道 → 16bit PCM WAV Blob（后端 wave 模块直接可读）。 */
export function encodeWav16(samples: Float32Array, sampleRate: number): Blob {
  const buf = new ArrayBuffer(44 + samples.length * 2);
  const v = new DataView(buf);
  const ws = (off: number, s: string) => {
    for (let i = 0; i < s.length; i++) v.setUint8(off + i, s.charCodeAt(i));
  };
  ws(0, "RIFF");
  v.setUint32(4, 36 + samples.length * 2, true);
  ws(8, "WAVE");
  ws(12, "fmt ");
  v.setUint32(16, 16, true);          // PCM fmt 块大小
  v.setUint16(20, 1, true);           // 编码 = PCM
  v.setUint16(22, 1, true);           // 单声道
  v.setUint32(24, sampleRate, true);
  v.setUint32(28, sampleRate * 2, true); // 字节率
  v.setUint16(32, 2, true);           // 块对齐
  v.setUint16(34, 16, true);          // 位深
  ws(36, "data");
  v.setUint32(40, samples.length * 2, true);
  let o = 44;
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    v.setInt16(o, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    o += 2;
  }
  return new Blob([buf], { type: "audio/wav" });
}

/** 最长录音秒数（与后端 10MB 上限对应：16k/16bit ≈ 5.4 分钟）。 */
export const MAX_RECORD_SECONDS = 300;

export class MicRecorder {
  private ctx: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private node: AudioWorkletNode | null = null;
  private chunks: Float32Array[] = [];
  private timer: number | null = null;
  private nativeRate = 16000;

  get recording(): boolean {
    return this.stream !== null;
  }

  /** 开始录音；权限被拒 / 设备缺失时抛异常（调用方 toast 提示）。
   *  onAutoStop：超时自动停止后回调，携带已编码好的 WAV（避免再调 stop 丢音频）。 */
  async start(onAutoStop?: (wav: Blob | null) => void): Promise<void> {
    if (this.recording) return;
    this.chunks = [];
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
      },
    });
    this.ctx = new AudioContext();
    this.nativeRate = this.ctx.sampleRate;
    const url = URL.createObjectURL(
      new Blob([WORKLET_CODE], { type: "application/javascript" }));
    try {
      await this.ctx.audioWorklet.addModule(url);
    } finally {
      URL.revokeObjectURL(url);
    }
    const source = this.ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(this.ctx, "pcm-collector");
    this.node.port.onmessage = (e: MessageEvent) => {
      this.chunks.push(e.data as Float32Array);
    };
    source.connect(this.node);
    // 超时自动停止（防忘关麦克风）：把已编码 WAV 直接交给回调
    this.timer = window.setTimeout(() => {
      this.stop()
        .then((wav) => onAutoStop?.(wav))
        .catch(() => onAutoStop?.(null));
    }, MAX_RECORD_SECONDS * 1000);
  }

  /** 停止录音并返回 16kHz WAV；未录音时返回 null。 */
  async stop(): Promise<Blob | null> {
    if (!this.recording) return null;
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    // 摘线并关闭资源（等一小段让 worklet 把尾块送出）
    try { this.node?.port.close(); } catch { /* 已关闭 */ }
    try { this.node?.disconnect(); } catch { /* 已断开 */ }
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
    if (this.ctx) {
      try { await this.ctx.close(); } catch { /* 已关闭 */ }
      this.ctx = null;
    }
    const total = this.chunks.reduce((n, c) => n + c.length, 0);
    const merged = new Float32Array(total);
    let off = 0;
    for (const c of this.chunks) { merged.set(c, off); off += c.length; }
    this.chunks = [];
    this.node = null;
    if (total === 0) return null;
    return encodeWav16(downsample(merged, this.nativeRate, 16000), 16000);
  }

  /** 页面卸载/组件销毁时兜底释放。 */
  dispose(): void {
    if (this.recording) void this.stop();
  }
}
