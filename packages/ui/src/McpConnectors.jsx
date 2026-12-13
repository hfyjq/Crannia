import React, { useEffect, useRef, useState } from "react";
import { Plug, Plus } from "lucide-react";
import { jsonRequest } from "./api.js";
import { t } from "./i18n.js";
import { useModalClose } from "./use-modal-close.js";
import { buildConfig, formFromConfig, TRANSPORTS } from "./mcp-config-form.js";

// 技能页下半段：MCP 连接器的纵向列表（与技能卡同一套网格与卡片壳）。
//
// 判据：
//   · 与上面的技能共用 `.skill-grid` / `.skill` —— 一屏只有一种卡片。
//   · 每张卡都说出「现状 + 原因 + 下一步」：`status` 来自后端
//     `core/component_status`，与模型工具 `component_status` 同一份判定。
//   · 能修的动作当场给按钮：配置 / 登录 / 重连 / 停用；编辑直接写配置文件。
//   · 登录是浏览器授权：点开后轮询一次状态，完成即刷新这一屏。

const TONE = {
  ok: "ok",
  warning: "warn",
  needs_config: "warn",
  needs_auth: "warn",
  disabled: "off",
  blocked: "bad",
  missing_runtime: "bad",
  failing: "bad",
  unknown: "off",
};

const LABEL = {
  ok: "已连接",
  warning: "告警",
  needs_config: "需要配置",
  needs_auth: "需要登录",
  disabled: "已停用",
  blocked: "已屏蔽",
  missing_runtime: "运行环境缺失",
  failing: "未连接",
};

const CLASS = {
  ok: "skill-badge-muted",
  warning: "skill-badge-warn",
  needs_config: "skill-badge-warn",
  needs_auth: "skill-badge-warn",
  disabled: "skill-badge-muted",
  blocked: "skill-badge-blocked",
  missing_runtime: "skill-badge-blocked",
  failing: "skill-badge-blocked",
};

export function McpConnectors({ client, notify }) {
  const [rows, setRows] = useState(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState("");
  const [editor, setEditor] = useState(null);
  //: 配置面板的退场动画（用户：不要闪现开关）。
  //:   `editor` 是条件渲染的那一块，直接 `setEditor(null)` 会当场卸载，
  //:   `.closing` 那 160ms 根本来不及播。
  const { closing, requestClose } = useModalClose(() => setEditor(null),
                                                  { opened: !!editor });
  const [formErr, setFormErr] = useState("");
  const [saving, setSaving] = useState("");
  const poll = useRef(0);

  async function load() {
    try {
      const d = await client.call("/api/mcp/servers");
      setRows(d.servers || []);
      setErr(d.error || "");
    } catch (e) {
      setRows([]);
      setErr(e.message || String(e));
    }
  }

  useEffect(() => {
    load();
    return () => clearInterval(poll.current);
  }, [client]); // eslint-disable-line

  async function act(name, path, body) {
    setBusy(name);
    setErr("");
    try {
      const r = await client.call(path, jsonRequest("POST", body || { name }));
      if (r && r.ok === false && r.error) setErr(r.error);
      else if (r && r.message) notify(r.message);
      await load();
      return r;
    } catch (e) {
      setErr(e.message || String(e));
      return null;
    } finally {
      setBusy("");
    }
  }

  async function login(name) {
    setBusy(name);
    setErr("");
    try {
      const r = await client.call("/api/mcp/login",
                                  jsonRequest("POST", { name, open_browser: false }));
      if (!r || r.ok === false) throw new Error((r && r.error) || t("登录没有开始"));
      notify(t("请在浏览器里完成授权"));
      try { window.open(r.auth_url, "_blank", "noopener"); } catch { /* 提示里有链接 */ }
      clearInterval(poll.current);
      poll.current = setInterval(async () => {
        try {
          const st = await client.call(
            "/api/mcp/login/status?name=" + encodeURIComponent(name));
          if (st.status === "done") {
            clearInterval(poll.current);
            notify(t("登录完成"));
            // 登录成功就地重连一次；失败再试一次（断流常常是一次性的）。
            let r = await client.call("/api/mcp/reconnect",
                                      jsonRequest("POST", { name }));
            if (r && r.ok === false) {
              await new Promise((ok) => setTimeout(ok, 800));
              r = await client.call("/api/mcp/reconnect",
                                    jsonRequest("POST", { name }));
            }
            if (r && r.ok === false && r.error) setErr(r.error);
            await load();
          } else if (st.status === "error") {
            clearInterval(poll.current);
            setErr(st.error || t("登录没有完成"));
            await load();
          }
        } catch { /* 下一轮再试 */ }
      }, 2000);
    } catch (e) {
      setErr(e.message || String(e));
    } finally {
      setBusy("");
    }
  }

  async function openEdit(name) {
    setFormErr("");
    try {
      const r = await client.call("/api/mcp/config?name=" + encodeURIComponent(name || ""));
      const cfg = (r && r.config) || {};
      const row = (rows || []).find((r) => r.name === (name || ""));
      // 表单只接管它认识的几格；其余（env / client_secret / trusted_output …）
      //   留在 `raw` 里，保存时原样带回去。
      setEditor({
        name: name || "",
        isNew: !name,
        builtin: !!(row && row.builtin),
        hasToken: !!(row && row.oauth && row.has_token),
        ...formFromConfig(cfg),
      });
    } catch (e) {
      setErr(e.message || String(e));
    }
  }

  async function save(reconnect) {
    if (!editor) return;
    setFormErr("");
    const name = String(editor.name || "").trim();
    if (!name) { setFormErr(t("需要名称")); return; }
    const built = buildConfig(editor);
    if (built.error) {
      setFormErr(t("请求头必须是 JSON 字符串字典"));
      return;
    }
    const config = built.config;
    setSaving(name);
    try {
      const r = await client.call("/api/mcp/config",
                                  jsonRequest("POST", { name, config }));
      if (!r || r.ok === false) throw new Error((r && r.error) || t("保存失败"));
      notify(t("已保存"));
      requestClose();
      await load();
      if (reconnect) await act(name, "/api/mcp/reconnect");
    } catch (e) {
      setFormErr(e.message || String(e));
    } finally {
      setSaving("");
    }
  }

  return (
    <section className="mcp-connectors">
      <div className="mcp-section-head">
        <h2><Plug size={15} /> {t("连接器")}</h2>
        <button className="skill-btn" onClick={() => openEdit("")}>
          <Plus size={14} /> {t("添加连接器")}
        </button>
      </div>
      <p className="mcp-note">
        {t("若添加的 MCP 需要外部验证或连接，请先完成登录或重连。")}
      </p>
      {err && <p className="mcp-error">{err}</p>}
      {rows === null && <p className="muted">{t("读取中…")}</p>}
      {rows !== null && !rows.length && <p className="muted">{t("还没有连接器。")}</p>}
      {!!(rows || []).length && (
        <div className="skill-grid">
          {(rows || []).map((s) => {
            const st = s.status || {};
            const tone = TONE[st.state] || "off";
            return (
              <div className={"skill" + (tone === "bad" ? " blocked" : "")} key={s.name}>
                <Plug size={17} />
                <div className="skill-main">
                  <b>{s.name}</b>
                  <span className="skill-desc">
                    {t("· {n} 个工具", { n: s.tool_count || 0 })}
                    {s.builtin ? " · " + t("内置") : ""}
                    {s.url ? " · " + s.url : (s.command ? " · " + s.command : "")}
                  </span>
                  <span className="skill-meta">
                    {!!st.state && (
                      <i className={"skill-badge " + (CLASS[st.state] || "skill-badge-muted")}>
                        {t(LABEL[st.state] || st.state)}</i>
                    )}
                  </span>
                  {st.detail && st.state !== "ok" && (
                    <span className="mcp-detail">{st.detail}</span>
                  )}
                  {st.next && <span className="skill-why">{st.next}</span>}
                </div>
                <div className="skill-actions">
                  {st.state === "needs_auth" && (
                    <button className="skill-btn skill-btn-primary" disabled={busy === s.name}
                            onClick={() => login(s.name)}>{t("登录")}</button>
                  )}
                  <button className="skill-btn" onClick={() => openEdit(s.name)}>{t("配置")}</button>
                  <button className="skill-btn" disabled={busy === s.name}
                          onClick={() => act(s.name,
                                             s.disabled ? "/api/mcp/enable" : "/api/mcp/disable")}>
                    {s.disabled ? t("启用") : t("停用")}
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {editor && (
        <div className={"backdrop" + (closing ? " closing" : "")}
             onClick={(e) => { if (e.target === e.currentTarget) requestClose(); }}>
          <section className="skill-panel" role="dialog" aria-modal="true">
            <div className="skill-panel-head">
              <h2 className="skill-panel-title">
                {editor.isNew ? t("添加连接器") : t("连接器配置")}
              </h2>
              <button className="skill-panel-close" title={t("关闭")}
                      aria-label={t("关闭")} onClick={requestClose}>×</button>
            </div>
            <div className="skill-panel-body">
              <div className="mcp-form">
                <label>{t("名称")}
                  <input value={editor.name} disabled={!editor.isNew}
                         onChange={(e) => setEditor({ ...editor, name: e.target.value })} />
                </label>
                <label>{t("地址")}
                  <input value={editor.url} placeholder="https://example.com/mcp"
                         onChange={(e) => setEditor({ ...editor, url: e.target.value })} />
                </label>
                <label>{t("启动命令")}
                  <input value={editor.command} placeholder="npx"
                         onChange={(e) => setEditor({ ...editor, command: e.target.value })} />
                </label>
                <label>{t("传输方式")}
                  <select value={editor.transport}
                          onChange={(e) => setEditor({ ...editor, transport: e.target.value })}>
                    <option value="">{t("自动")}</option>
                    {TRANSPORTS.map((x) => <option key={x} value={x}>{x}</option>)}
                  </select>
                </label>
                <label>{t("参数（每行一个）")}
                  <textarea value={editor.argsText}
                            onChange={(e) => setEditor({ ...editor, argsText: e.target.value })} />
                </label>
                <label className="mcp-inline">
                  <input type="checkbox" checked={editor.oauth}
                         onChange={(e) => setEditor({ ...editor, oauth: e.target.checked })} />
                  {t("需要登录（OAuth）")}
                </label>
                {editor.oauth && (
                  <>
                    <label>{t("客户端 ID")}
                      <input value={editor.clientId}
                             placeholder={t("留空则自动注册")}
                             onChange={(e) => setEditor({ ...editor, clientId: e.target.value })} />
                    </label>
                    <label>{t("客户端密钥")}
                      <input type="password" value={editor.clientSecret}
                             onChange={(e) => setEditor({ ...editor, clientSecret: e.target.value })} />
                    </label>
                    <label>{t("授权范围")}
                      <input value={editor.scopes} placeholder="read write"
                             onChange={(e) => setEditor({ ...editor, scopes: e.target.value })} />
                    </label>
                  </>
                )}
                <label>{t("请求头（JSON）")}
                  <textarea value={editor.headersText}
                            placeholder={'{"Authorization": "Bearer ${TOKEN}"}'}
                            onChange={(e) => setEditor({ ...editor, headersText: e.target.value })} />
                </label>
                {formErr && <p className="mcp-error">{formErr}</p>}
              </div>
            </div>
            <div className="mcp-editor-actions">
              <button className="skill-btn" onClick={requestClose}>{t("取消")}</button>
              {editor.hasToken && (
                <button className="skill-btn" disabled={!!saving}
                        onClick={async () => {
                          await act(editor.name, "/api/mcp/logout");
                          requestClose();
                        }}>{t("退出登录")}</button>
              )}
              {!editor.isNew && !editor.builtin && (
                <button className="skill-btn" disabled={!!saving}
                        onClick={async () => {
                          await act(editor.name, "/api/mcp/reconnect");
                          requestClose();
                        }}>{t("重连")}</button>
              )}
              <button className="skill-btn" disabled={!!saving}
                      onClick={() => save(false)}>{t("保存")}</button>
              <button className="skill-btn skill-btn-primary" disabled={!!saving}
                      onClick={() => save(true)}>{t("保存并重连")}</button>
            </div>
          </section>
        </div>
      )}
    </section>
  );
}
