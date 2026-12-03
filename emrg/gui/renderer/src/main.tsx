import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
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
// 代码块语法高亮（issue #3013）：只有一份规则表，颜色全部来自 tokens.css 的 --hl-*，
// 于是浅色皮肤与深色皮肤各自得到自己那一套，而红色/绿色 diff 行也跟着换底色。
// 位置在最后：它描述的 .hljs 元素不应被任何一层通用代码样式改写。
import "../css/highlight.css";
// The annotation layer (issue #3296): the button on a finished reply, the marks inside it, and the
// cards beside it. Imported here, with the other sheets — a component-level import would leave it
// outside the entry's set, which `test_gui_page_rebuild.py` reads as a sheet nothing ships.
import "./annotation.css";

const rootEl = document.getElementById("root");
if (!rootEl) {
  throw new Error("React mount point #root missing (renderer/src/index.html)");
}
createRoot(rootEl).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
