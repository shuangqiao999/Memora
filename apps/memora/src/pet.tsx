import { useEffect, useRef, useState } from "react";
import ReactDOM from "react-dom/client";
import { getCurrentWindow } from "@tauri-apps/api/window";

// v0.17.0：桌面宠物——住在屏幕角落的小鸡（Tauri 壳动态创建的独立
// 透明窗口 pet.html；开关 = 设置 pet_enabled，Rust 轮询 /pet/state）。
//
// 纯前端：固定文案池 + CSS 动画，零模型消耗、不联网、不读取任何
// 聊天数据。交互：
// - 按住拖动 = 移动窗口（Tauri startDragging，与官方
//   data-tauri-drag-region 同一机制；按下即交给 OS 拖拽循环）；
// - 快速点按（≤260ms 且位移 ≤6px）= 「戳一下」→ 开心跳 + 暖心话；
// - 90 秒没被戳 → 打瞌睡（🐤 + 💤），戳一下叫醒。
// 浏览器直接打开 pet.html 预览时无 Tauri IPC → 拖动自动降级为不可用，
// 动画与戳按照常（catch 容错）。

type Mood = "idle" | "happy" | "sleepy";

const PHRASES = [
  "我在呢～",
  "记得喝口水呀",
  "眼睛累了，看看远处吧",
  "今天也辛苦啦",
  "伸个懒腰，松一松",
  "我一直都在哦",
  "休息一下也没关系",
  "你忙你的，我守着",
  "深呼吸，慢慢来",
  "今天有没有想我呀",
  "起来走走好不好",
  "陪你到你想说话为止",
  "天气好的话，晒晒太阳",
  "别熬夜，我会担心的",
  "你比昨天更棒了",
  "嘿嘿，点到我啦",
];

const SLEEP_AFTER_MS = 90_000; // 90 秒没互动 → 打瞌睡
const HAPPY_MS = 3_500;        // 开心状态持续时间
const CLICK_MS = 260;          // 按住不超过该时长算「戳」
const CLICK_SLOP = 6;          // 按住位移（px）不超过该值算「戳」

function pickPhrase(): string {
  return PHRASES[Math.floor(Math.random() * PHRASES.length)];
}

function Pet() {
  const [mood, setMood] = useState<Mood>("idle");
  const [phrase, setPhrase] = useState("");
  const [bubbleKey, setBubbleKey] = useState(0);
  const lastPoke = useRef(Date.now());
  const press = useRef<{ x: number; y: number; t: number } | null>(null);
  const happyTimer = useRef(0);

  // 超时打瞌睡：每 5 秒检查一次（开心状态不打断；戳一下即刷新计时）
  useEffect(() => {
    const t = window.setInterval(() => {
      setMood((m) => (m === "idle"
        && Date.now() - lastPoke.current > SLEEP_AFTER_MS
        ? "sleepy" : m));
    }, 5_000);
    return () => {
      window.clearInterval(t);
      window.clearTimeout(happyTimer.current);
    };
  }, []);

  const poke = () => {
    lastPoke.current = Date.now();
    setPhrase(pickPhrase());
    setBubbleKey((k) => k + 1); // 重触发气泡进入动画
    setMood("happy");
    window.clearTimeout(happyTimer.current);
    happyTimer.current = window.setTimeout(() => setMood("idle"), HAPPY_MS);
  };

  const onPointerDown = (e: React.PointerEvent) => {
    if (e.button !== 0) return; // 只响应左键
    press.current = { x: e.clientX, y: e.clientY, t: Date.now() };
    // 拖动：按下即把窗口交给 OS 拖拽循环（快速点按不位移，
    // pointerup 仍按「戳」处理）。非 Tauri 环境（浏览器预览）无
    // IPC → 容错跳过。
    try {
      void getCurrentWindow().startDragging();
    } catch {
      /* 浏览器预览：无 Tauri IPC，仅看动画 */
    }
  };

  const onPointerUp = (e: React.PointerEvent) => {
    const p = press.current;
    press.current = null;
    if (!p) return;
    const dt = Date.now() - p.t;
    const dist = Math.hypot(e.clientX - p.x, e.clientY - p.y);
    if (dt <= CLICK_MS && dist <= CLICK_SLOP) poke();
  };

  const sleepy = mood === "sleepy";
  return (
    <div
      className="pet-root"
      onPointerDown={onPointerDown}
      onPointerUp={onPointerUp}
      onPointerCancel={() => { press.current = null; }}
    >
      {mood === "happy" && (
        <div key={bubbleKey} className="bubble">{phrase}</div>
      )}
      <div className={`pet pet-${mood}`}>
        <span className="pet-body">{sleepy ? "🐤" : "🐣"}</span>
        {sleepy && <span className="zzz">💤</span>}
      </div>
      <div className="pet-shadow" />
    </div>
  );
}

const root = document.getElementById("pet-root");
if (root) {
  ReactDOM.createRoot(root).render(<Pet />);
}
