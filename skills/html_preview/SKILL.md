---
name: html-preview
description: Render a local HTML file to a PNG screenshot inside the desktop shell's hidden Chromium window, together with the page's console warnings/errors and failed subresources. Use after changing HTML/CSS to check the real layout, overflow, colors or a narrow viewport. Local files only; no arbitrary URLs. Desktop only.
metadata:
  kind: skill
  loader: manifest.yaml
  tools: render_html
---

# HTML 渲染截图（html_preview）

把一份**本地 HTML** 在桌面壳自带的 Chromium 里真渲染一遍，截一张 PNG 回给模型，
顺带把页面的 `console` warning / error 与加载失败的资源一起带回。

## 它不做什么

- 不接受任意网址（`path` 与内联 `html` 之外没有 URL 入口；页面自己往远程跳也会被拦）；
- 不点、不填、不跑交互流程 —— 只加载、等待、截图；
- 不写任何东西。

## 只在桌面版可用

渲染在 Electron 主进程里做，地址与令牌由壳通过 `CRANNIA_RENDER_URL` /
`CRANNIA_RENDER_TOKEN` 注入后端进程。纯命令行 / TUI 下没有这条通道，工具会如实报"不可用"，
不会假装渲染了一张空图。
