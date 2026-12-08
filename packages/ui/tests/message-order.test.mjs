// `packages/ui/src/message-order.js` 的读者 —— 零依赖、node 直接跑。
//
//   node packages/ui/tests/message-order.test.mjs
//
// 钉住两件事：
//   ① 回复的落点：连发两条时，第一条的回复必须落在 user1 之后、user2 之前
//      （否则屏上是 user1, user2, assistant1）；
//   ② 跨通道去重：POST 与 SSE 到的是同一句话；但"连着两轮都回了同一句话"
//      不许被吞（按文本 + 10 秒窗口判）。

import assert from "node:assert/strict";
import { activityAnchorIndex, activityFromSaved, classifyReply, foldTurnActivity,
  historyView, replyAnchorIndex, trimHistory }
  from "../src/message-order.js";

let pass = 0;
const failed = [];
function check(label, ok, note = "") {
  if (ok) { pass++; return; }
  failed.push(`${label}${note ? " -- " + note : ""}`);
}

const U = (id, text = "") => ({ id, role: "user", content: text });
const A = (id, text = "", ts = 0) => ({ id, role: "assistant", content: text, ts });
const ACT = (id) => ({ id, role: "activity" });

// ── ① 落点 ───────────────────────────────────────────────────
{
  //:这两个夹具的 `u2` 必须标 `queued`：现在"跑着时再发一条"走的是
  //:本地排队（那条还没发出去），它不是一轮。标了之后语义就是真的那种形状。
  check("两条都没回 -> 第一条的家 = 排队那条之前",
        replyAnchorIndex([U("u1"), { ...U("u2"), queued: true }]) === 1);
  check("第一条回过了 -> 家挪到末尾（排队那条之前）",
        replyAnchorIndex([U("u1"), A("a1"), { ...U("u2"), queued: true }]) === 2);
  check("★ 步骤流不算回过",
        replyAnchorIndex([U("u1"), ACT("x"), { ...U("u2"), queued: true }]) === 2);
  check("只有一条 user、还没回 -> 插在该段末尾",
        replyAnchorIndex([U("u1"), ACT("x")]) === 2);
  check("没有 user（IM 起的轮）-> 末尾",
        replyAnchorIndex([A("a1")]) === 1);
  check("空列表 -> 0", replyAnchorIndex([]) === 0);
  check("null 不炸", replyAnchorIndex(null) === 0);
  check("占位（pending）不算回过",
        replyAnchorIndex([U("u1"), { id: "p", role: "assistant", pending: true }]) === 2);
  //:现场：跑着的时候补的那条还没发出去（`queued`）
  //:，它不是一段。把它当段起点，上一轮的回复会被插到它前面
  //:   （看到的是「[排队中] [回复] [刚发的那条]」）。
  //:队列在末尾（跑着时补的那条）：回复是上一条提问的，插在它前面。
  check("★★ 排队的 user 不是段起点（回复插在它前面，不是插到它后面）",
        replyAnchorIndex([U("u1", "s1"), { ...U("q", "s2"), queued: true }]) === 1);
  check("★ 已有回复的那段照旧跳过（排队的不干扰）",
        replyAnchorIndex([U("u1", "s1"), A("a1", "x"), { ...U("q", "s2"), queued: true },
                          U("u2", "s3")]) === 4);
  check("★★ 两条都发、第一条已回 -> 第二条的家在末尾",
        replyAnchorIndex([U("u1"), A("a1"), U("u2"), ACT("y")]) === 4);
}

// ── ② 去重 ───────────────────────────────────────────────────
{
  const now = 1000;
  const msgs = [A("a1", "好的", now)];
  check("同文本 + 同时间窗 -> same",
        classifyReply(msgs, "好的", now + 1).kind === "same");
  check("★ 同文本但隔了 60 秒 -> 不算重复（真会连回同一句）",
        classifyReply(msgs, "好的", now + 60).kind === "none");
  check("两条都没有 ts -> 退回纯文本比较",
        classifyReply([A("a1", "好的")], "好的", 0).kind === "same");
  check("空文本 -> none（调用方会自己早退）",
        classifyReply(msgs, "  ", now).kind === "none");
  check("不碰 user 消息", classifyReply([U("u1", "好的")], "好的", now).kind === "none");

  const M = "…(truncated)";
  // 现实中"截断版"是被砍短的那一条：前缀相同、长度更短。
  const shortTxt = "x".repeat(20) + M;
  const fullTxt = "x".repeat(40);   // 必须比"截断版"更长（那才是现实里的形状）
  check("★ 已有截断版、来的是全文 -> upgrade",
        classifyReply([A("a1", shortTxt, now)], fullTxt, now, M).kind === "upgrade");
  check("已有全文、来的是截断版 -> drop",
        classifyReply([A("a1", fullTxt, now)], shortTxt, now, M).kind === "drop");
  check("不带 truncMark 时不做截断对判定",
        classifyReply([A("a1", shortTxt, now)], fullTxt, now, "").kind === "none");
  check("★ 时间窗外的截断对也不升格",
        classifyReply([A("a1", shortTxt, now)], fullTxt, now + 60, M).kind === "none");
}

// ── ③ 步骤流（活动块）的落点 ─────────────────────────────────
//
// 现场反馈：审批 / 提问面板回答之后，新的一轮没有用户消息
// （同意 = 框架重放），旧判据按"最后一条 user"插，块就落在上一轮
// 的步骤流与回复之间。判据换成"末尾那串 assistant 里谁还没落库"。
{
  const ACTV = (id, live = true) => ({ id, role: "activity", live });
  const persisted = (m, rowId) => ({ ...m, rowId });

  check("普通一轮（用户消息在末尾）-> 块落在它之后",
        activityAnchorIndex([U("u1"), ACTV("x")]) === 2);
  check("回复先到、还没落库 -> 块插在它前面",
        activityAnchorIndex([U("u1"), A("a1")]) === 1);
  check("★★ 审批/提问回答那一轮：上一轮**已落库**的回复不许越过",
        activityAnchorIndex([U("u1"), ACTV("x", false), persisted(A("a1"), 7)]) === 3);
  check("★★ 两轮都落过库 -> 块仍在末尾（别把上一轮整段卷进来）",
        activityAnchorIndex([persisted(U("u1"), 1), ACTV("x", false),
                             persisted(A("a1"), 2)]) === 3);
  check("先到的那条在落库那条**之后** -> 插在它前面",
        activityAnchorIndex([U("u1"), ACTV("x", false), persisted(A("a1"), 7),
                             A("a2")]) === 3);
  check("空列表 -> 0", activityAnchorIndex([]) === 0);
  check("null 不炸", activityAnchorIndex(null) === 0);
  check("★ 自言自语（mid_speech）是已摆好位置的一条 -> 新块接在它后面",
        activityAnchorIndex([U("u1"), { id: "s1", role: "assistant",
                                        kind: "mid_speech", content: "x" }]) === 2);
}

// ── ④ 一轮结束：分段步骤收成一条（展开仍是分段）────────────────
{
  const ACTV = (id, extra = {}) => ({ id, role: "activity", live: false,
                                      done: true, startedAt: 1000, endedAt: 2000,
                                      lines: [{ kind: "step", category: "command" }],
                                      ...extra });
  const SP = (id, text) => ({ id, role: "assistant", kind: "mid_speech",
                              content: text, ts: 2 });

  const one = foldTurnActivity([U("u1"), ACTV("a1"), SP("s1", "hi"), ACTV("a2")]);
  check("two phases + one speech -> one group",
        one.length === 2 && one[1].role === "activity_group");
  check("segments keep the live order",
        JSON.stringify((one[1].segments || []).map((s) => s.kind))
        === JSON.stringify(["activity", "speech", "activity"]));
  check("final reply stays outside the group",
        foldTurnActivity([U("u1"), ACTV("a1"), SP("s1", "hi"), A("r1", "answer")])
          .map((m) => m.role).join(",") === "user,activity_group,assistant");
  check("single phase without speech is not folded",
        foldTurnActivity([U("u1"), ACTV("a1")]).length === 2);
  check("failed phase is not folded",
        foldTurnActivity([U("u1"), ACTV("a1", { failed: true }), SP("s1", "hi"), ACTV("a2")])
          .some((m) => m.role === "activity_group") === false);
  check("still-live phase is not folded",
        foldTurnActivity([U("u1"), ACTV("a1"), SP("s1", "hi"), ACTV("a2", { live: true })])
          .some((m) => m.role === "activity_group") === false);
  check("fold is idempotent",
        foldTurnActivity(foldTurnActivity([U("u1"), ACTV("a1"), SP("s1", "hi"), ACTV("a2")]))
          .filter((m) => m.role === "activity_group").length === 1);
}

// ── ③ 渲染列表的内存守卫（`trimHistory`）────────────────────────
{
  const U = (id) => ({ id, role: "user" });
  const A = (id) => ({ id, role: "assistant" });

  //:没超限时必须是**同一个数组**：它挂在每个 `task.end` 上，
  //:  返回新数组会让每一轮重渲染整段对话。
  const small = [U("u1"), A("a1")];
  check("没超限 -> 原样返回同一个数组（不制造新数组）",
        trimHistory(small, 10) === small);

  const big = Array.from({ length: 12 }, (_, i) => (i % 2 ? A("a" + i) : U("u" + i)));
  const kept = trimHistory(big, 10);
  check("超限 -> 只留最后 limit 条",
        kept.length === 11 && kept[0].role === "trimmed"
        && kept.slice(1).every((m, i) => m === big[2 + i]));
  check("标记报的是真收起的条数（不含标记自己）", kept[0].count === 2);

  //:连着收两次：用户看到的必须是总数，不是这一次的数。
  const kept2 = trimHistory(kept.concat([U("u12"), A("a12")]), 10);
  check("连着收 -> count 累加", kept2[0].count === 4, String(kept2[0].count));
  check("始终只有一个标记", kept2.filter((m) => m.role === "trimmed").length === 1);

  //:limit 非法时落回默认值，不炸。
  check("limit 非法 -> 落回默认", Array.isArray(trimHistory(big, 0)));
  check("null 不炸", trimHistory(null, 10).length === 0);
}

// ── ⑤ 库里的步骤流记录 -> 聊天区 ─────────────────────────────
{
  const LINE = { id: "c1", kind: "step", text: "运行命令", name: "run_command",
                 category: "command", ok: true, ms: 1000 };
  const rec = {
    v: 1, startedAt: 1000, endedAt: 5000,
    segments: [
      { kind: "activity", id: "a1", startedAt: 1000, endedAt: 2000, lines: [LINE] },
      { kind: "speech", id: "s1", text: "我说一句", ts: 2 },
      { kind: "activity", id: "a2", startedAt: 3000, endedAt: 5000,
        lines: [{ ...LINE, id: "c2", name: "write_file", category: "file" }] },
    ],
  };

  const g = activityFromSaved(rec, 7);
  check("多段 -> 一条折叠块", g && g.role === "activity_group", JSON.stringify(g));
  check("段数照原样", g && g.segments.length === 3, JSON.stringify(g && g.segments));
  check("起止时间来自记录", g && g.startedAt === 1000 && g.endedAt === 5000);

  const one = activityFromSaved({
    v: 1, startedAt: 1000, endedAt: 2000,
    segments: [rec.segments[0]],
  }, 7);
  check("只有一段步骤 -> 单块（与实时同一形状）",
        one && one.role === "activity" && one.lines.length === 1, JSON.stringify(one));

  const bad = activityFromSaved({
    v: 1, segments: [rec.segments[1]],
  }, 7);
  check("只有说话、没有步骤 -> null（不长空框）", bad === null, JSON.stringify(bad));

  check("没有记录 -> null", activityFromSaved(null, 7) === null);
  check("坏记录 -> null", activityFromSaved({ segments: "x" }, 7) === null);

  const cancelled = activityFromSaved({
    v: 1, startedAt: 1000, endedAt: 2000, cancelled: true,
    segments: rec.segments,
  }, 7);
  check("被打断 -> 红色折叠块（不拼成绿色的已完成）",
        cancelled && cancelled.role === "activity_group" && cancelled.cancelled === true,
        JSON.stringify(cancelled));
  check("被打断也保留分段与中途说明（不再把 speech 压没）",
        cancelled && cancelled.segments.length === 3
        && cancelled.segments.some((s) => s.kind === "speech"),
        JSON.stringify(cancelled && cancelled.segments));

  // speech 被截断 -> incomplete，historyView 不藏原始消息
  const trunc = activityFromSaved({
    v: 1, startedAt: 1000, endedAt: 2000,
    segments: [
      rec.segments[0],
      { kind: "speech", id: "s9", text: "很长的一段", truncated: true },
      rec.segments[2],
    ],
  }, 7);
  check("有截断的 speech -> incomplete", trunc && trunc.incomplete === true,
        JSON.stringify(trunc));
  const truncRows = [
    { id: 1, role: "user", content: "问", activity: {
      v: 1, startedAt: 1000, endedAt: 2000,
      segments: [
        rec.segments[0],
        { kind: "speech", id: "s9", text: "很长的一段", truncated: true },
        rec.segments[2],
      ],
    } },
    { id: 2, role: "assistant", content: "全文在这儿", tool_calls: [{ id: "c1" }] },
    { id: 3, role: "assistant", content: "答完了" },
  ];
  const tv = historyView(truncRows, (m) => m);
  check("摘要不完整 -> 原始 tool-call 消息不被藏掉（宁重复不丢）",
        tv.length === 4 && tv[2].content === "全文在这儿", JSON.stringify(tv));

  // historyView：有记录的那一轮，中途说的话不再单独成气泡。
  const rows = [
    { id: 1, role: "user", content: "问", activity: rec },
    { id: 2, role: "assistant", content: "我先看看。", tool_calls: [{ id: "c1" }] },
    { id: 3, role: "assistant", content: "答完了" },
  ];
  const view = historyView(rows, (m) => ({ ...m, mapped: true }));
  check("有记录 -> [问, 折叠块, 答]",
        view.length === 3 && view[0].role === "user"
        && view[1].role === "activity_group"
        && view[2].content === "答完了",
        JSON.stringify(view.map((m) => m.role)));
  check("映射函数真的用在每一条库行上（插进去的块除外）",
        view.filter((m) => m.role !== "activity_group").every((m) => m.mapped === true),
        JSON.stringify(view.map((m) => m.mapped)));

  // 老对话没有记录：中途气泡照旧，一个都不许藏。
  const oldRows = rows.map((m) => ({ ...m, activity: undefined }));
  const oldView = historyView(oldRows, (m) => m);
  check("没有记录 -> 中途气泡保持现状",
        oldView.length === 3 && oldView[1].content === "我先看看。",
        JSON.stringify(oldView.map((m) => m.role)));

  // 有字段但记录坏掉：与没有一样，气泡不许丢。
  const broken = [{ id: 1, role: "user", content: "问", activity: { segments: [] } },
                  { id: 2, role: "assistant", content: "我先看看。", tool_calls: [] },
                  { id: 3, role: "assistant", content: "答", tool_calls: [{ id: "x" }] }];
  const bv = historyView(broken, (m) => m);
  check("记录不可用 -> 不藏任何一条", bv.length === 3, JSON.stringify(bv.length));
}

console.log(`${pass} passed` + (failed.length ? `, ${failed.length} failed` : ""));
if (failed.length) {
  for (const f of failed) console.log("  FAIL " + f);
  process.exit(1);
}
