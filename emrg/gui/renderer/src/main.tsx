import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { installGlobalErrorLog } from "./lib/log";
// 样式：迁移期 shell.css 只含骨架；Batch 5 切换后恢复 vanilla css/（设计承诺
// "复用 vanilla CSS，无需改样式表"，#1024 删除后未接入 build —— 组件 className
// 与 classes 完全对齐，tokens.css 提供组件内联 var(--*) 变量）。
// 顺序：tokens(变量) → base(基础) → components → layout → animations → shell(React 覆盖)
import "../css/tokens.css";
import "../css/base.css";
import "../css/components.css";
import "../css/layout.css";
import "../css/animations.css";
import "./shell.css";
// The cockpit's own layer (issue #2959): the status band, the icon rail, the drag
// surfaces and the density step. After shell.css, because it describes the same
// elements and must win where the two disagree.
import "./cockpit.css";
import "./groups.css";
// 代码块语法高亮（issue #3013）：只有一份规则表，颜色全部来自 tokens.css 的 --hl-*，
// 于是浅色皮肤与深色皮肤各自得到自己那一套，而红色/绿色 diff 行也跟着换底色。
// 位置在最后：它描述的 .hljs 元素不应被任何一层通用代码样式改写。
import "../css/highlight.css";
// The annotation layer (issue #3296): the button on a finished reply, the marks inside it, and the
// cards beside it. Imported here, with the other sheets — a component-level import would leave it
// outside the entry's set, which `test_gui_page_rebuild.py` reads as a sheet nothing ships.
import "./annotation.css";
// The session terminal (docs/20261225-终端.html §02): the panel's own sheet, and the
// one xterm ships with. Both are imported here rather than inside the component, because
// the entry's imports are what `tests/test_gui_page_rebuild.py` reads as the shipped set.
import "./terminal.css";
import "@xterm/xterm/css/xterm.css";

const rootEl = document.getElementById("root");
if (!rootEl) {
  throw new Error("React mount point #root missing (renderer/src/index.html)");
}
// 宿主 2026-12-13：「日志要记全面」。这两个钩子在这里挂、不在 App 里挂：它们要接住的正是
// 挂载之前和渲染之外的抛出，而 `ErrorBoundary` 只看得见组件树内部的错误。挂在 createRoot
// 之前，第一次渲染崩了也有记录。
installGlobalErrorLog();
createRoot(rootEl).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
