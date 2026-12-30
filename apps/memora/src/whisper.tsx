import { useEffect, useRef, useState } from "react";
import ReactDOM from "react-dom/client";
import { api, streamChat } from "./api";

// v0.17.0：全局快捷键耳语（Ctrl+Alt+M）——速记小窗。
//
// 由桌面壳动态创建、后端承载（GET /whisper 注入 token，与 API 同源）：
// 消息发给最近活跃的桌面会话（无桌面会话时由后端新建），AI 回复在
// 小窗内内联流式显示；发送成功后调 api.whisperDone() 打点，Rust 壳
// 轮询到即隐藏窗口（再按快捷键或点 × 也可隐藏/显示）。
// 窗口隐藏不销毁：再次唤起时若处于「已发送」态自动复位，草稿与
// 错误信息保留。纯 fetch 聊天流，无 Tauri IPC 依赖。

type Phase = "input" | "sending" | "done" | "error";

function Whisper() {
  const [text, setText] = useState("");
  const [phase, setPhase] = useState<Phase>("input");
  const [reply, setReply] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const taRef = useRef<HTMLTextAreaElement>(null);
  const replyRef = useRef<HTMLDivElement>(null);

  // 打开即聚焦输入框
  useEffect(() => {
    taRef.current?.focus();
  }, []);

  // 回复区自动滚到底
  useEffect(() => {
    const el = replyRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [reply, notice]);

  // 窗口重新获得焦点时：若停在「已发送」态（上次隐藏前没来得及
  // 复位）→ 回到干净输入态；草稿与错误保留给用户
  const phaseRef = useRef(phase);
  phaseRef.current = phase;
  useEffect(() => {
    const onFocus = () => {
      if (phaseRef.current !== "done") return;
      setReply("");
      setNotice("");
      setPhase("input");
      // v0.17.6（F-L1）：不再无条件清空输入框——正常流程发送成功时 text
      // 已清空，此处无影响；若 text 非空，说明用户在「已发送」态期间输入
      // 了新草稿（或壳隐藏失败、窗口一直可见），清掉会丢用户输入。保留
      // 草稿，与顶部「草稿与错误信息保留」的既定语义一致
      taRef.current?.focus();
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, []);

  // v0.17.6（F-L10）：流式增量 rAF 合帧——token 级高频 onDelta 此前每帧
  // 直达 state，每个增量触发一次重渲染 + 回复区自动滚动。先入缓冲区，
  // 每个动画帧合并提交一次（与 ChatPage 的增量缓冲同一范式）
  const replyBufRef = useRef("");
  const replyRafRef = useRef<number | null>(null);
  const flushReply = () => {
    replyRafRef.current = null;
    if (!replyBufRef.current) return;
    const chunk = replyBufRef.current;
    replyBufRef.current = "";
    setReply((r) => r + chunk);
  };
  const pushDelta = (t: string) => {
    replyBufRef.current += t;
    if (replyRafRef.current === null) {
      replyRafRef.current = window.requestAnimationFrame(flushReply);
    }
  };
  // 卸载兜底：取消未冲刷的合帧回调（小窗通常不卸载，防御性登记）
  useEffect(() => () => {
    if (replyRafRef.current !== null) {
      window.cancelAnimationFrame(replyRafRef.current);
    }
  }, []);

  const send = async () => {
    const msg = text.trim();
    if (!msg || phase === "sending") return;
    setPhase("sending");
    setError("");
    setReply("");
    setNotice("");
    try {
      // 最近活跃的桌面会话（listSessions 按 updated_at 倒序；耳语
      // 是桌面专属功能，跳过 QQ 会话）；一个都没有 → 空 session_id
      // 由后端新建会话
      let sessionId = "";
      try {
        const sessions = await api.listSessions();
        sessionId = sessions.find((s) => !s.id.startsWith("qq"))?.id ?? "";
      } catch {
        /* 会话列表失败按新会话处理 */
      }
      let finished = false;
      // v0.17.1：onError 里 throw 会被 streamChat 内部包裹 dispatch 的
      // try/catch（本意只防半包/坏包）吞掉，导致失败仍走「已发送 ✓」分支。
      // 改为记录错误、待 streamChat 返回后再抛（此时已脱离流内 catch，不会被
      // 吞）；并检查 done 事件的 failed 标志兜底——否则模型调用失败会误报
      // 「已发送」、真实错误信息丢失。
      let failedMsg = "";
      await streamChat(
        { session_id: sessionId, message: msg },
        {
          onDelta: (t) => pushDelta(t),
          onNotice: (e) => setNotice(e.message || ""),
          onDone: (e) => {
            flushReply(); // v0.17.6（F-L10）：结束前冲刷缓冲里未提交的增量
            finished = true;
            if (e.failed) failedMsg = failedMsg || "模型调用失败，请重试";
          },
          onError: (e) => {
            flushReply(); // v0.17.6（F-L10）：同上，错误路径也冲刷
            failedMsg = e.message || "发送失败";
          },
        },
      );
      if (failedMsg) throw new Error(failedMsg);
      if (!finished) throw new Error("连接中断，请重试");
      setText("");
      setPhase("done");
      // 打点通知桌面壳隐藏窗口；失败不影响「已发送」结论
      //（消息已入库，主窗口会话里能看到回复）
      try {
        await api.whisperDone();
      } catch {
        /* ignore */
      }
    } catch (e) {
      setError((e as Error).message);
      setPhase("error");
      taRef.current?.focus();
    }
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    // v0.17.1：中文 IME 按 Enter 上屏候选词也会触发本回调，会把半成品拼音
    // 当消息发送（消耗 token、写入会话）。isComposing 守卫（与 ChatPage 一致）。
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send();
    }
  };

  const busy = phase === "sending";
  return (
    <div className="w-root">
      <div className="w-head">
        <strong>🤫 耳语</strong>
        <span>随手记一句，小忆马上回</span>
      </div>
      <textarea
        ref={taRef}
        className="w-input"
        value={text}
        disabled={busy}
        placeholder="想说点什么…（Enter 发送，Shift+Enter 换行）"
        onChange={(e) => setText(e.target.value)}
        onKeyDown={onKeyDown}
      />
      <div className="w-reply" ref={replyRef}>
        {reply}
        {notice && <div className="w-notice">{notice}</div>}
      </div>
      <div className="w-foot">
        {phase === "done" && <span className="w-ok">已发送 ✓ 窗口即将隐藏</span>}
        {error && <span className="w-err">{error}</span>}
        <button
          className="w-send"
          disabled={busy || !text.trim()}
          onClick={() => void send()}
        >
          {busy ? "发送中…" : "发送"}
        </button>
      </div>
    </div>
  );
}

const root = document.getElementById("whisper-root");
if (root) {
  ReactDOM.createRoot(root).render(<Whisper />);
}
