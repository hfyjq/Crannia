import { useCallback, useEffect, useRef, useState } from "react";

// 「先播退场、再卸载」的关闭钩子 —— 卡片弹窗共用一份。
//
// 判据：弹窗是父组件条件渲染的（`open && <Modal/>`），一旦调 `onClose`，
// 整块当场卸载，退场动画根本来不及播（所以看到的是"闪现开关"）。
// 这个钩子把"关闭"拆成两步：先挂 `closing` 播 ~160ms 的淡出 + 缩小，
// 再调真正的 `onClose` 让父组件卸载。
//
// 用法：
//   const { closing, requestClose } = useModalClose(close, { opened: !!card });
//   <div className={"backdrop" + (closing ? " closing" : "")}
//        onMouseDown={... && requestClose()}> …
//   —— 所有"关闭这条路"（X / Esc / 完成 / 点遮罩）都要调 `requestClose`，
//      漏一处就是那一处还会闪现（其余地方照常播动画，更难看出来）。
//   —— `opened` 是"弹窗现在开着没有"（组件常驻、弹窗按状态开合时要传；
//      组件随弹窗一起挂载的可以不传）。
//
// 双击保护（"点两下就冻住"的那一类）：
//   双击一张卡片时，第二次按下会落在刚出现的背罩上；
//   没有这一段的话，"打开"会在同一个双击里立刻变成"关闭"（看起来像闪一下 /
//   卡住）。刚打开的 `grace` 毫秒内不响应关闭 —— 双击卡片 = 稳定地打开。
//
// `prefers-reduced-motion: reduce` 那档：不等待，直接关（动画在 CSS 里也关掉）。
export function useModalClose(onClose, { delay = 160, grace = 300, opened = true } = {}) {
  const [closing, setClosing] = useState(false);
  const closingRef = useRef(false);
  const timer = useRef(0);
  //: 刚打开的时刻。组件常驻（Endpoint / Skills）时由 `opened` 的假→真重置；
  //: 组件随弹窗挂载时，初值就是这一刻。
  const openedAt = useRef(Date.now());
  //: 每次开合状态一变都回到干净状态 —— 这一条是承重的：
  //:   上一轮关完之后 `closing` / `closingRef` 必须清掉，否则下一次打开
  //:   会带着上一轮的 `closing` 渲染：背罩在、面板透明、`pointer-events:none`
  //:   —— 看起来像"冻在模糊页"的那一类（稳定复现过）。
  //:   常驻页面（Endpoint / Skills）里这个钩子活得比弹窗久，不清就会一直错下去。
  useEffect(() => {
    if (timer.current) { window.clearTimeout(timer.current); timer.current = 0; }
    closingRef.current = false;
    setClosing(false);
    if (opened) openedAt.current = Date.now();
  }, [opened]);

  const requestClose = useCallback(() => {
    if (closingRef.current) return;
    if (Date.now() - openedAt.current < grace) return;   // 双击保护
    closingRef.current = true;
    setClosing(true);
    const reduced = typeof window !== "undefined" && window.matchMedia
      && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    timer.current = window.setTimeout(() => {
      try { onClose(); } catch { /* 父组件已经卸了 */ }
    }, reduced ? 0 : delay);
  }, [onClose, delay, grace]);

  useEffect(() => () => {
    if (timer.current) window.clearTimeout(timer.current);
  }, []);

  return { closing, requestClose };
}
