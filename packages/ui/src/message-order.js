// 回复的落点与跨通道去重 —— 纯函数，node 逐条断言。
//
// 背景：一条回复会经两条通道到前端（`/api/chat` 的 POST 响应与 `task.end` 事件），
// 谁先到不定，必须去重；而用户连发两条时，第二条 user 消息会先上屏，
// 第一条的回复后到，直接 append 会把顺序弄成 user1, user2, assistant1。

/** 这条回复该插在哪个下标。
 *
 *  判据是"段"：一条 `user` 到下一条 user 之间有没有 `assistant`。
 *  服务器按会话串行，回复的到达顺序与段顺序一致，第一条没回过的段
 *  就是这条回复的家（插在下一段 user 之前；走到末尾就 append）。
 *
 *  `activity`（步骤流）不算"回过"；`pending` 的占位也不算。
 *
 *  `queued` 的 user 消息不算"一段"：
 *  跑着的时候补的那条还没发出去（连 POST 都没发），它不是一轮。
 *  把它当段起点会出事：上一条还没回，它就成了"第一条没回过的段"，
 *  于是上一轮的回复被插到它前面，界面上看到的是
 *  「[排队中那条] [回复] [刚发的那条]」—— 回复夹在两条用户消息中间，
 *  而它答的那条用户消息反而被挤到自己答案的下面。
 *，锚点只看真的发出去了的用户消息；排队的那些透明。
 */
export function replyAnchorIndex(msgs) {
  const list = Array.isArray(msgs) ? msgs : [];
  //:从最后一条"真的发出去了"的用户消息起算，不是从第一条。
  //
  //   为什么不是"第一条还没回过的段"（旧判据）：有一条排队中的消息横在
  //   中间时，旧判据会把更早那条当成"没回过"的段，于是这次回复被插到
  //   排队消息与它自己那条提问之间 —— 界面上看到的是
  //   「[排队中] [回复] [刚发的那条]」，而回复答的那条反而被挤到自己答案下面。
  //   所以回复只可能属于最近一次真的发出去的那一轮（服务端按会话串行，
  //     所以同一时刻最多一条"已发出、还没回"）。
  let last = -1;
  for (let i = list.length - 1; i >= 0; i--) {
    const m = list[i];
    if (m && m.role === "user" && !m.queued) { last = i; break; }
  }
  if (last < 0) return list.length;        // 没有用户消息（IM 起的轮 / 审批回答）
  //:走到下一条用户消息为止（排队的那条也算边界 —— 回复插在它前面）。
  let j = last + 1;
  for (; j < list.length; j++) {
    if (list[j] && list[j].role === "user") break;
  }
  return j;
}

/** 新的步骤流块该插在哪个下标。
 *
 *  判据是「这一轮从哪儿开始」，不是「最后一条 `user` 消息在哪儿」。
 *
 *  有些轮次根本没有新的用户消息 —— 审批 / 提问面板的回答（
 *  同意 = 框架重放、`user_message=None`）、后台任务回报自动起的那一轮……
 *  那时「最后一条 `user`」属于上一轮，按它插，块落在上一轮的
 *  步骤流与回复之间（审批板之后，步骤流出现在
 *  「前一个步骤流那里」）。
 *
 *，只看末尾那串 `assistant` 里哪些还没落库：
 *   · `!rowId`（`attachRows` 还没贴过行号），它是这一轮刚到的回复
 *     （SSE 与 POST 两条通道，回复可能先到），块插在它前面；
 *   · `rowId` 有值，它属于已经结束的上一轮，绝不越过它。
 *
 *  兜底：无论怎么退，都不许越过最后一条 `user` 消息（块永远排在
 *     "用户的问"之后）—— 保留这一条，是因为上面的判据依赖 `rowId` 有没有贴上。
 */
export function activityAnchorIndex(msgs) {
  const list = Array.isArray(msgs) ? msgs : [];
  let at = list.length;
  while (at > 0) {
    const m = list[at - 1];
    if (!m || m.role !== "assistant" || m.rowId) break;
    //:`mid_speech`（模型中途说的话）是已经摆好位置的一条 —— 它不是
    //:  "这一轮还没落库的回复"，新步骤流要接在它后面，不是插到它前面。
    //:  这个记号只活在实时这一侧；重载后的历史消息都有 `rowId`。
    if (m.kind === "mid_speech") break;
    at -= 1;
  }
  for (let k = list.length - 1; k >= 0; k -= 1) {
    if (list[k] && list[k].role === "user") {
      if (at <= k) at = k + 1;
      break;
    }
  }
  return at;
}

const _isAct = (m) => !!m && m.role === "activity";
const _isSpeech = (m) => !!m && m.role === "assistant" && m.kind === "mid_speech";

/** 一轮结束：把这一轮的分段步骤收成一条（展开仍是分段视图）。
 *
 *  形状：`activity` 段与「自言自语」（`kind:"mid_speech"`）交替。
 *  末尾/后面可能已经有一条最终回复（POST 与 SSE 两条通道，回复可能先到）
 *  —— 只找"最后一段连续的活动/自言自语"，收掉它，别的位置一个字不动。
 *  只有一段且没有自言自语时不折（单块本来就够读）。
 *  失败 / 打断的那一轮不折（红色条与「已打断」要留在原地）。
 */
export function foldTurnActivity(msgs) {
  const list = Array.isArray(msgs) ? msgs : [];
  let end = list.length;
  while (end > 0 && !_isAct(list[end - 1]) && !_isSpeech(list[end - 1])) end -= 1;
  if (end === 0) return list;
  let start = end;
  while (start > 0 && (_isAct(list[start - 1]) || _isSpeech(list[start - 1]))) start -= 1;
  const run = list.slice(start, end);
  if (run.length < 2) return list;
  const acts = run.filter(_isAct);
  if (acts.some((a) => a.live || a.failed || a.cancelled)) return list;
  const segments = run.map((m) => (_isAct(m)
    ? { kind: "activity", id: m.id, lines: m.lines || [],
        startedAt: m.startedAt, endedAt: m.endedAt }
    : { kind: "speech", id: m.id, text: m.content || "", ts: m.ts }));
  const first = run[0];
  const last = run[run.length - 1];
  const group = {
    id: "grp" + Math.random(),
    role: "activity_group",
    segments,
    startedAt: first.startedAt || (first.ts ? first.ts * 1000 : Date.now()),
    endedAt: last.endedAt || (last.ts ? last.ts * 1000 : Date.now()),
    done: true,
  };
  return list.slice(0, start).concat([group], list.slice(end));
}

/** 库里的步骤流记录 → 聊天区那一条（`activity` 或 `activity_group`）。
 *
 *  记录由后端在轮末写下（`core/turn_activity.py`），挂在那一轮的用户
 *  消息行上。形状与实时那边 `foldTurnActivity` 产出的一样，所以
 *  `ActivityBlock` / `ActivityGroup` 两个渲染器都不用改。
 *
 *  返回 `null` = 这一轮没有记录（老对话 / 审批重放那一轮 / 纯问答）——
 *  界面保持原样，一个字节都不动。
 */
export function activityFromSaved(record, anchorId) {
  if (!record || typeof record !== "object") return null;
  const segs = Array.isArray(record.segments) ? record.segments : [];
  const acts = segs.filter((s) => s && s.kind === "activity"
                                 && (s.lines || []).length);
  if (!acts.length) return null;
  const startedAt = Number(record.startedAt) || Number(acts[0].startedAt) || 0;
  const endedAt = Number(record.endedAt) || startedAt;
  const usable = segs.filter((s) => s && (s.kind === "speech"
    || (s.kind === "activity" && (s.lines || []).length)));
  //: 记录里的 speech 有上限（`TurnActivity._SPEECH_CAP`）。被截断的那些
  //:   段不足以还原原话 —— 把 `incomplete` 交出去，`historyView` 据此
  //:   保留原始消息，宁可重复也不丢。
  const incomplete = usable.some((s) => s.kind === "speech" && s.truncated);
  if (record.cancelled) {
    //:被打断那一轮实时是个红色的块 —— 重开也照这个形状画，
    //:  不把分段拼成一个绿色的「已完成」；分段（含中途说明）照原样保留，
    //:  单块会把 speech 压没（历史里那几句就再也看不到了）。
    return {
      id: "sg" + anchorId, role: "activity_group", done: true,
      cancelled: true, incomplete,
      startedAt, endedAt, segments: usable,
    };
  }
  if (acts.length === 1 && usable.length === 1) {
    const s = acts[0];
    return {
      id: "sa" + anchorId, role: "activity", done: true, incomplete,
      lines: s.lines || [],
      startedAt: Number(s.startedAt) || startedAt,
      endedAt: Number(s.endedAt) || endedAt,
    };
  }
  return {
    id: "sg" + anchorId, role: "activity_group", done: true, incomplete,
    startedAt, endedAt, segments: usable,
  };
}

/** 库里那一页消息 → 聊天区的显示列表（带步骤流）。
 *
 *  两件事一起做：
 *  ① 用户消息行上带着步骤流记录时，在它后面插回那条折叠块；
 *  ② 这一轮已经有记录覆盖时，模型中途说的话不再单独成一条「回复」
 *    （它已经在折叠块里，展开可见）。没有记录的老对话照旧 ——
 *    那些话就是它们唯一的存在形式，不许藏。
 *
 *  `mapRow` 由调用方给（`App.jsx` 的 `histRow`）—— 这个模块不碰渲染。
 */
export function historyView(rows, mapRow) {
  const out = [];
  let covered = false;
  for (const m of (Array.isArray(rows) ? rows : [])) {
    if (!m) continue;
    if (m.role === "user") {
      out.push(mapRow(m));
      const act = activityFromSaved(m.activity, m.id);
      //: 摘要不完整（有 speech 被截断）时不藏原消息 —— 那份才是全文。
      covered = !!act && !act.incomplete;
      if (act) out.push(act);
      continue;
    }
    if (covered && m.role === "assistant"
        && Array.isArray(m.tool_calls) && m.tool_calls.length) continue;
    out.push(mapRow(m));
  }
  return out;
}

/** 同一个窗口内算"同一句话"（秒）。只按文本会吞掉"连着两轮都回了同一句话"。 */
export const DUP_WINDOW_SEC = 10;

/** 这条回复是不是已经有了。
 *
 *  返回 `{index, kind}`：
 *   · `same`    —— 已经有完全相同的一条，丢掉这次
 *   · `upgrade` —— 已有一条截断版，这次是全文，就地换成全文
 *   · `drop`    —— 已有全文，这次是截断版，丢掉这次
 *   · `none`    —— 没有，按落点插入
 *
 *  *truncMark* 是截断标记（空串 = 不做截断对判定）。
 *  时间窗只对两边都有 ts 的情况生效；缺 ts 时退回纯文本比较。
 */
export function classifyReply(msgs, text, ts, truncMark = "") {
  const list = Array.isArray(msgs) ? msgs : [];
  const txt = String(text || "").trim();
  if (!txt) return { index: -1, kind: "none" };
  const mine = Number(ts) || 0;
  let sawUser = false;
  for (let i = list.length - 1; i >= 0; i--) {
    const m = list[i];
    if (!m) continue;
    //:排队的（还没发出去的）user 消息不是一段边界 —— 与
    //:   `replyAnchorIndex` 同一条判据（同上那段情形）。
    if (m.role === "user" && !m.queued) {
      sawUser = true;
      // 没有时间戳（测试夹具 / 老数据），退回同一段判据：
      //   中间隔着一条 user 就是两条不同的回复（的本意）。
      if (!mine) break;
      continue;
    }
    if (m.role !== "assistant" || m.pending) continue;
    const c = String(m.content || "").trim();
    const t = Number(m.ts) || 0;
    if (t && mine) {
      if (Math.abs(t - mine) >= DUP_WINDOW_SEC) continue;
    } else if (sawUser) {
      continue;
    }
    if (c === txt) return { index: i, kind: "same" };
    if (truncMark && c.endsWith(truncMark) && txt.length > c.length
        && txt.startsWith(c.slice(0, -truncMark.length))) {
      return { index: i, kind: "upgrade" };
    }
    if (truncMark && txt.endsWith(truncMark) && c.length > txt.length
        && c.startsWith(txt.slice(0, -truncMark.length))) {
      return { index: i, kind: "drop" };
    }
  }
  return { index: -1, kind: "none" };
}

// ── 渲染列表的内存守卫 ─────────────────────────────────────────
//
//: 屏幕上最多留多少条消息。
//:
//: 判据：会话开着一轮一轮追加，React 状态与 DOM 只增不减（重载才释放）。
//:   400 条约等于 200 轮，正常会话碰不到；碰到时只丢最早的，更早的仍在库里，
//:   重新打开这条会话后 `∧ 更早` 翻得回来 —— 它只省内存，不是产品上限。
export const MAX_RENDERED_MESSAGES = 400;

//: 收起最老的消息，并在头上放一条「收起了多少条」的边界标记。
//:
//: 没有超限时原样返回同一个数组 —— 这个函数在每次 `task.end` 都会被调，
//: 返回新数组会让每一轮都重渲染一遍整段对话。
//: 标记是一条 `role: "trimmed"` 的项（不是独立状态）：它随列表一起换会话、
//: 一起被清空，所以不需要另有一个"重置"的落点。
//: `count` 是累计收起的条数 —— 连着收两次时，用户看到的必须是总数。
export function trimHistory(msgs, limit = MAX_RENDERED_MESSAGES) {
  const list = Array.isArray(msgs) ? msgs : [];
  const cap = Math.max(1, Number(limit) || MAX_RENDERED_MESSAGES);
  if (list.length <= cap) return list;
  const cut = list.length - cap;
  const head = list.slice(0, cut);
  const marker = head.find((m) => m && m.role === "trimmed");
  const dropped = (marker ? Number(marker.count) || 0 : 0)
    + head.filter((m) => !(m && m.role === "trimmed")).length;
  return [{ id: "trimmed", role: "trimmed", count: dropped },
          ...list.slice(cut)];
}
