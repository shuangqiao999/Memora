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
  // v0.17.1：start() 挂起标志与取消标志。getUserMedia 可能耗时数秒
  // （权限弹窗），此窗口期 stream 尚为 null。若无挂起标志：① 第二次
  // 点击会穿过 recording 守卫再发一路 getUserMedia——第一路音轨永不
  // 停止（系统录音指示灯常亮）、两路 PCM 交错污染音频；② dispose() /
  // stop() 成空操作，组件已卸载或已退出语音模式后麦克风仍最长采集
  // 300 秒（隐私敏感）。
  private starting = false;
  private cancelPending = false;

  get recording(): boolean {
    return this.stream !== null || this.starting;
  }

  /** 开始录音；权限被拒 / 设备缺失时抛异常（调用方 toast 提示）。
   *  权限等待窗口内被 stop()/dispose() 取消时返回 false（刚获取的流
   *  立即释放，不视为错误）。
   *  onAutoStop：超时自动停止后回调，携带已编码好的 WAV（避免再调 stop 丢音频）。 */
  async start(onAutoStop?: (wav: Blob | null) => void): Promise<boolean> {
    if (this.recording) return false;
    this.starting = true;
    this.cancelPending = false;
    this.chunks = [];
    try {
      let stream: MediaStream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            channelCount: 1,
            echoCancellation: true,
            noiseSuppression: true,
          },
        });
      } catch (e) {
        if (this.cancelPending) return false; // 等待权限期间已取消：不报权限错误
        throw e;
      }
      if (this.cancelPending) {
        // 权限等待窗口内收到 stop()/dispose()：立即释放刚获取的流
        stream.getTracks().forEach((t) => t.stop());
        return false;
      }
      this.stream = stream;
      // v0.17.1：getUserMedia 之后的初始化（AudioContext / addModule /
      // AudioWorkletNode）若失败，必须释放已获取的麦克风流——否则音轨持续
      // 采集（系统录音指示灯常亮）、recording getter 仍为 true，下次点麦克风
      // 会走 stop() 分支得到「没有录到声音」的困惑提示。
      try {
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
      } catch (e) {
        await this.releaseAll();
        throw e;
      }
      if (this.cancelPending) {
        // 初始化期间被取消（addModule 等待窗口内收到 stop/dispose）
        await this.releaseAll();
        return false;
      }
      return true;
    } finally {
      this.starting = false;
    }
  }

  /** 释放全部录音资源（音轨 / AudioContext / worklet / 定时器）。 */
  private async releaseAll(): Promise<void> {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    // 摘线并关闭资源（等一小段让 worklet 把尾块送出）
    try { this.node?.port.close(); } catch { /* 已关闭 */ }
    try { this.node?.disconnect(); } catch { /* 已断开 */ }
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
    this.node = null;
    if (this.ctx) {
      try { await this.ctx.close(); } catch { /* 已关闭 */ }
      this.ctx = null;
    }
  }

  /** 停止录音并返回 16kHz WAV；未录音时返回 null。
   *  start() 挂起窗口内调用 = 标记取消（start 返回时自行释放资源）。 */
  async stop(): Promise<Blob | null> {
    if (this.starting) {
      this.cancelPending = true;
      return null;
    }
    if (!this.recording) return null;
    await this.releaseAll();
    const total = this.chunks.reduce((n, c) => n + c.length, 0);
    const merged = new Float32Array(total);
    let off = 0;
    for (const c of this.chunks) { merged.set(c, off); off += c.length; }
    this.chunks = [];
    if (total === 0) return null;
    return encodeWav16(downsample(merged, this.nativeRate, 16000), 16000);
  }

  /** 页面卸载/组件销毁时兜底释放（含 start() 挂起窗口：取消并释放）。 */
  dispose(): void {
    if (this.recording) void this.stop();
  }
}
