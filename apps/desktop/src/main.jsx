import React from "react";
import { createRoot } from "react-dom/client";
import { App, createClient } from "@crannia/ui";
import { BootSkeleton } from "./BootSkeleton.jsx";

// 壳只管一件事：base 从哪儿来。
//   dev：渲染进程挂在 vite（5173），走它的同源代理，base = ""。
//   打包：页面来自 `crannia-app://app`，`/api` 一族由壳同源转给后端
//        所以base 也是 ""。`?api=` 那个口留着只为兼容老写法，壳已经不再传它。
const baseUrl = new URLSearchParams(window.location.search).get("api") || "";

// 骨架屏盖在 App 之上，0.75 秒后自己淡出 —— 主窗拉起时那段"框架还没起来"
// 的空档由它顶着，露出的是同一套版面的占位块，不是一屏半成品。
createRoot(document.getElementById("root")).render(
  <>
    <App client={createClient(baseUrl)} />
    <BootSkeleton />
  </>
);
