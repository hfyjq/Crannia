import React, { useEffect, useState } from "react";
import "./boot-skeleton.css";

// 主窗拉起后的骨架屏。
//
// 收尾判据（2026-12-10 用户定）：那句「Agent 还没启动」消失后 0.25 秒。
//  那句话（`Welcome` 的提示 / 状态栏的「服务已连接」）的开关只有一个布尔
//  —— `status.framework_running`。App 每次状态刷新都把它经
//  `crannia:framework` 事件播出来（数据仍只有 `/api/status` 一个来源），
//  本组件收到 `running: true` 后才开始收尾。
//
// 为什么不能按时长拍脑袋：
//  · 计时起点必须等窗口真正被 show（主进程在 `show()` 之后发
//    `shell:reveal`）。挂载早好几秒；而 `visibilitychange` 在 Electron 里
//    不可用 —— 实测 `show:false` 的窗口页面照样报 `visible`。
//  · 收尾也不该是"进场后 0.75 秒到点"：框架什么时候真的起来由那句话回答，
//    不是由时钟回答。信号先到就先收，后到就多盖一会儿。
//
// 兜底（缺一条就会把人锁在骨架后面）：
//  · 用户开始点/敲 —— 只可能发生在窗口可见之后，直接收；
//  · 进门后 3 秒还没收到 `running`（状态拉不到 / 事件丢了）—— 照收。
//
// 只收一次：`started` 在组件实例里，最小化/恢复不会再来一遍。
// 颜色全走主题令牌（`--th-app-bg` / `--th-side-bg` / `--c-composer-bg`），
// 深浅两套自动跟着走，不在这里写死色值。

const READY_DELAY_MS = 250;   // 那句话消失后再跟 0.25 秒
const SAFETY_MS = 3000;       // 兜底：信号没来也不许一直盖着
const FADE_MS = 280;          // 淡出时长（CSS transition 同步）

export function BootSkeleton() {
  const [phase, setPhase] = useState("hold");   // hold → fade → gone

  useEffect(() => {
    let started = false;
    let fadeTimer = 0;
    let safetyTimer = 0;
    const revealed = { current: false };
    const running = { current: false };

    const fadeSoon = () => {
      if (started) return;
      started = true;
      clearTimeout(safetyTimer);
      fadeTimer = setTimeout(() => setPhase("fade"), READY_DELAY_MS);
    };
    const beginIfReady = () => {
      if (revealed.current && running.current) fadeSoon();
    };

    // 框架就绪的信号（App 每次 `/api/status` 后播一次）。
    const onFramework = (event) => {
      running.current = !!(event && event.detail && event.detail.running);
      beginIfReady();
    };
    window.addEventListener("crannia:framework", onFramework);

    // 兜底一：用户开始点或敲 —— 只可能发生在窗口可见之后。
    const onInput = () => fadeSoon();
    window.addEventListener("pointerdown", onInput, true);
    window.addEventListener("keydown", onInput, true);

    // 计时起点：窗口真正 show 的那一刻。
    const onReveal = () => {
      if (revealed.current) return;
      revealed.current = true;
      safetyTimer = setTimeout(fadeSoon, SAFETY_MS);   // 兜底二：信号没来
      beginIfReady();
    };
    const shell = window.crannia;
    let offReveal = () => {};
    if (shell && typeof shell.onShellReveal === "function") {
      offReveal = shell.onShellReveal(onReveal);
      //: 整页重载（换语言 / 刷新）时 `shell:reveal` 不会再来 —— 主动问一次。
      //: 不问的话 `revealed` 永远 false，骨架一直盖着（真机现场）。
      if (typeof shell.isShellRevealed === "function") {
        Promise.resolve(shell.isShellRevealed())
          .then((shown) => { if (shown) onReveal(); })
          .catch(() => { /* 问不到就按"还没显示"跑，输入兜底照旧 */ });
      }
    } else {
      onReveal();                 // 浏览器里没有壳：页面本来就是可见的
    }

    return () => {
      offReveal();
      window.removeEventListener("crannia:framework", onFramework);
      window.removeEventListener("pointerdown", onInput, true);
      window.removeEventListener("keydown", onInput, true);
      clearTimeout(fadeTimer);
      clearTimeout(safetyTimer);
    };
  }, []);

  useEffect(() => {
    if (phase !== "fade") return;
    const t = setTimeout(() => setPhase("gone"), FADE_MS);
    return () => clearTimeout(t);
  }, [phase]);

  if (phase === "gone") return null;

  return (
    <div className={"boot-skeleton" + (phase === "fade" ? " is-fade" : "")} aria-hidden="true">
      <aside className="bs-side">
        {/* 只摆"栏"与"标题"：五栏功能（新建任务高亮 + 四个导航）、
            群聊 / 任务两个标题、底部的版本槽 + 设置。
            列表里的具体条目不摆 —— 那是数据，不是版式。 */}
        <div className="bs-nav">
          <div className="bs-row on"><i /><b className="w2" /></div>
          <div className="bs-row"><i /><b className="w3" /></div>
          <div className="bs-row"><i /><b className="w1" /></div>
          <div className="bs-row"><i /><b className="w3" /></div>
          <div className="bs-row"><i /><b className="w2" /></div>
        </div>
        <div className="bs-section"><b className="bs-head" /></div>
        <div className="bs-section"><b className="bs-head" /></div>
        {/* 底行：版本号 + 设置按钮。 */}
        <div className="bs-foot"><b className="bs-version" /><div className="bs-settings" /></div>
      </aside>
      <main className="bs-main" />
    </div>
  );
}
