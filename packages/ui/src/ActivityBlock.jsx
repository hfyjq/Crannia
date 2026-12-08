import React, { useEffect, useState } from "react";
import { Check, ChevronDown, Loader2, TriangleAlert, X } from "lucide-react";

// 活动块 —— 详细事件流。
//
// 它是 `messages` 里的一个条目（`role:"activity"`），不是「浮在对话流底部的一个元素」。
//   判据：执行完成后，步骤流的框要缩回一个小尺寸显示已完成，
//   回复另开一个标准尺寸的框 —— 一个浮在底部的元素排不到「问」与「答」之间
//   （它会跑到回复下面去），所以必须进消息流。
//
// 两种形态：
//   · `data.live` —— 正在跑：完整尺寸，带转轮 / 当前这一步 / 用时 / 打断
//   · `data.done` —— 缩回小条：`✓ 已完成 · N 步 · 12.3s`，点一下展开看步骤

import { t } from "./i18n.js";
//:阶段性摘要（一段步骤流 → 一句人话）。纯函数，node 有读者。
import { summarizeSteps } from "./step-summary.js";
//:草稿与「中途说的话」都按 Markdown 渲染 —— 与最终回复同一个渲染器。
//:判据：同一段文字，草稿与正文必须长得一样（草稿只是更早出现）。
//:   直出的后果：模型回一张表格时，草稿是原始 Markdown
//:   （竖线 + percent 编码的长路径），像一屏代码、比正文高得多，
//:   正文一出现就像"突然消失"。
import { Markdown } from "./Markdown.jsx";
//:一步的用时：< 1s 给毫秒，≥ 1s 换成秒（用户）。
//:判据住在 `format.js`（纯函数，node 有断言），这里只管调。
import { fmtStepMs } from "./format.js";
function fmt(ms) {
  if (ms < 0 || !isFinite(ms)) return "";
  return ms < 60000
    ? (ms / 1000).toFixed(1) + "s"
    : Math.floor(ms / 60000) + "m" + Math.floor((ms % 60000) / 1000) + "s";
}

/** 一组步骤行 —— 活动块与折叠后的分段共用同一份渲染（一份，不许两处各写）。 */
function Steps({ lines }) {
  return (
    <div className="activity-body">
      {lines.map((line, i) => (
        <div className="activity-step" key={line.id || i}>
          <i className={line.ok === false ? "bad" : line.ok === true ? "good" : "run"} />
          <div className="activity-step-main">
            <span className="activity-step-name">{line.text}</span>
            {/* 参数那一行：单行、省略号，悬停看全文（`title`）。
                命令原文以前不显示（`arg_hint` 只取 basename，会把危险的那半藏掉）；
                现在走 `sub_hint` = 整条命令（用户）。 */}
            {line.sub ? (
              <code className="activity-step-sub" title={line.subFull || line.sub}>
                {line.sub}
              </code>
            ) : null}
          </div>
          <span className="activity-step-ms">{fmtStepMs(line.ms)}</span>
        </div>
      ))}
    </div>
  );
}

export function ActivityBlock({ data, open = false, onToggle }) {
  const live = !!data.live;
  //:被打断收尾的一轮不许画成绿色「已完成」——`task.end.cancelled` 是判据。
  const cancelled = !!data.cancelled;
  const [, tick] = useState(0);

  //:只有活着的时候才走表 —— 完结之后用时是冻结的（`endedAt - startedAt`），
  //: 让它继续跳就是在撒一个"它还在跑"的谎。
  useEffect(() => {
    if (!live) return undefined;
    const timer = setInterval(() => tick((n) => n + 1), 100);
    return () => clearInterval(timer);
  }, [live]);

  //:展开/收起是受控的（`open` + `onToggle` 由 App 给）：追问时 App
  //:`setOpenAct("")` 一次性把所有旧框收起来（用户）。
  //:以前这一格是组件自己的 state + 一个"请收起"信号 —— 信号某次没送到，
  //:它就静静地不折，而且从外面看不出来。

  //:整块用时 —— 只在「已完成」那条小条上（`12.3s`），与 `N 步` 并排。
  const ms = (live ? Date.now() : (data.endedAt || Date.now())) - data.startedAt;
  //:头部显示的是当前步骤 + 当前步骤用时。
  //:头部那个数是这一步的（思考中 / 正在执行命令各自从头算）——
  //:   整块的用时显示在发送框上那条横幅（`StatusBar`），这里不重复它。
  //:`stepStartedAt` 缺失时退回整块起点（不是 0 —— `Date.now() - 0`
  //:   会显示成一个 5 位数的秒数，看起来像个真读数）。
  const stepMs = Date.now() - (data.stepStartedAt || data.startedAt);
  const lines = data.lines || [];
  //: 这一小段的标题：按出现过的类别拼（服务端在 `tool.start.category` 给）。
  //:  空串 = 这一段全是读 / 其它工具 —— 头部落回「已完成」，不编一句话。
  const summary = summarizeSteps(lines);
  const body = <Steps lines={lines} />;
  // ── 重试没救回来，红色小条常驻（不许装成"已完成"）──
  //   这一支必须在"已完成"之前，
  //   否则重试耗尽之后它会被画成一个绿色的 ✓（`task.end.ok` 那边已经是 false）。
  //:失败的一轮不许显示成绿色「已完成」。
  //:重试的红横幅在发送框上方那条（`StatusBar`），不在这里 ——
  //:   对话流里另起一块是错的。
  //:这一块只在这一轮真的失败之后变成红色小条，说明"没完成"。
  if (!live && data.failed) {
    return (
      <section className={"activity done retry" + (open ? " open" : "")}>
        <header className="activity-head as-row" onClick={() => onToggle && onToggle()}>
          <span className="activity-bad"><TriangleAlert size={13} /></span>
          <b>{t("未完成")}</b>
          <span className="activity-sum">{t("本轮没有完成")}</span>
          <button className="activity-toggle" type="button" aria-expanded={open}
                  aria-label={open ? t("收起步骤") : t("展开步骤")}
                  title={open ? t("收起步骤") : t("展开步骤")}
                  onClick={(e) => { e.stopPropagation(); onToggle && onToggle(); }}>
            <ChevronDown size={14} />
          </button>
        </header>
        {open ? body : null}
        {data.draft ? <div className="activity-draft"><Markdown text={data.draft} /></div> : null}
      </section>
    );
  }

  // ── 已完成 / 已打断：缩回小条 ──
  if (!live) {
    return (
      <section className={"activity done" + (cancelled ? " cancelled" : "")
                          + (open ? " open" : "")}>
        <header className="activity-head as-row" onClick={() => onToggle && onToggle()}>
          <span className="activity-ok">{cancelled ? <X size={13} /> : <Check size={13} />}</span>
          <b>{cancelled ? t("已打断") : (summary || t("已完成"))}</b>
          <span className="activity-sum">{fmt(ms)}</span>
          <button className="activity-toggle" type="button" aria-expanded={open}
                  aria-label={open ? t("收起步骤") : t("展开步骤")}
                  title={open ? t("收起步骤") : t("展开步骤")}
                  onClick={(e) => { e.stopPropagation(); onToggle && onToggle(); }}>
            <ChevronDown size={14} />
          </button>
        </header>
        {open ? body : null}
        {data.draft ? <div className="activity-draft"><Markdown text={data.draft} /></div> : null}
      </section>
    );
  }

  // ── 进行中：完整尺寸 ──
  //: 顶部横幅那一句（「思考中」/「正在执行命令」）。
  //:   `key` 绑在内容上：换一步 => React 重挂载 => `ui-pop` 动画重播。
  //:   不绑 key 的话同一个 DOM 节点只改文字，动画一次都不会重跑。
  const label = data.stepLabel || t("正在执行");
  const elapsedText = fmt(stepMs);
  return (
    <section className={"activity live" + (open ? " open" : "")}>
      <header className="activity-head as-row" onClick={() => onToggle && onToggle()}>
        <span className="activity-spin"><Loader2 size={15} /></span>
        {/* 这里是当前这一步（「思考中」/「正在执行命令」），
            由 `App.jsx` 在每个 `tool.start` / `tool.end` 上翻 —— 不是一个写死的词。
            具体是哪个工具在下面那一行（`lines` 里的 `step`），这里只说阶段。 */}
        <b key={label}>{label}</b>
        <span className="activity-elapsed">{elapsedText ? "· " + elapsedText : ""}</span>
        <button className="activity-toggle" type="button" aria-expanded={open}
                aria-label={open ? t("收起步骤") : t("展开步骤")}
                title={open ? t("收起步骤") : t("展开步骤")}
                onClick={(e) => { e.stopPropagation(); onToggle && onToggle(); }}>
          <ChevronDown size={14} />
        </button>
      </header>
      {/* Ctrl+B 提示与步骤明细都在展开之后 —— 收起时只剩状态 + 展开按钮。
          提示只在真有可转的前台任务时出现（`data.backgroundable`，由
          `tool.start.backgroundable` 维护；前端不按工具名猜）。 */}
      {open ? (
        <>
          {data.backgroundable > 0 ? (
            <p className="activity-tip">{t("tips：ctrl+B 将当前任务转至后台")}</p>
          ) : null}
          {body}
        </>
      ) : null}
      {/* 草稿是模型此刻正在说的话（预览），不属于步骤明细，
          所以不随展开开关收起。 */}
      {data.draft ? <div className="activity-draft"><Markdown text={data.draft} /></div> : null}
    </section>
  );
}

/** 折叠后的整轮步骤流 —— 最终回复到达后，分段的活动块收成一条。
 *
 *  收起：一句总摘要 + N 段 + 总用时；
 *  展开：还是分段式的展示（每段自己的摘要与步骤、段间的自言自语）。
 *  中途要看得见分段，答完只留一条。
 */
export function ActivityGroup({ data, open = false, onToggle }) {
  const segments = data.segments || [];
  const acts = segments.filter((s) => s.kind === "activity");
  const total = summarizeSteps(acts.flatMap((s) => s.lines || []));
  const totalMs = (data.endedAt || Date.now()) - (data.startedAt || Date.now());
  //:被打断的一轮不许画成绿色「已完成」—— 与 `ActivityBlock` 同一条判据。
  //:  重开旧对话时它由库里的记录带回来（`cancelled`）。
  const cancelled = !!data.cancelled;
  return (
    <section className={"activity done group" + (cancelled ? " cancelled" : "")
                        + (open ? " open" : "")}>
      <header className="activity-head as-row" onClick={() => onToggle && onToggle()}>
        <span className="activity-ok">{cancelled ? <X size={13} /> : <Check size={13} />}</span>
        <b>{cancelled ? t("已打断") : (total || t("已完成"))}</b>
        <span className="activity-sum">
          {fmt(totalMs)}
        </span>
        <button className="activity-toggle" type="button" aria-expanded={open}
                aria-label={open ? t("收起步骤") : t("展开步骤")}
                title={open ? t("收起步骤") : t("展开步骤")}
                onClick={(e) => { e.stopPropagation(); onToggle && onToggle(); }}>
          <ChevronDown size={14} />
        </button>
      </header>
      {open ? (
        <div className="activity-segments">
          {segments.map((s, i) => s.kind === "speech" ? (
            <div className="activity-speech" key={s.id || i}>
              <Markdown text={s.text} />
            </div>
          ) : (
            <div className="activity-seg" key={s.id || i}>
              <div className="activity-seg-head">
                <span className="activity-ok"><Check size={12} /></span>
                <b>{summarizeSteps(s.lines) || t("已完成")}</b>
                <span className="activity-sum">
                  {fmt((s.endedAt || 0) - (s.startedAt || 0))}
                </span>
              </div>
              <Steps lines={s.lines} />
            </div>
          ))}
        </div>
      ) : null}
    </section>
  );
}
