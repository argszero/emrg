"use strict";
/**
 * theme-guard.test.js — renderer 主题完整性静态守卫。
 *
 * 背景（rant 2026-08-27T20:33:31 → #1047）：React shell 把 Catppuccin 深色硬编码
 * （#1e1e2e/#cdd6f4）而非接 tokens.css 的 var(--*) 主题变量 → 浅色主题失效，发布
 * v0.2.84 前被宿主发现。同类事故链：v0.2.81（init 丢线）、v0.2.82/83（GUI 构建截断）
 * ——均为发布后宿主才发现，本守卫把主题完整性变成 PR CI 即红的静态检查。
 *
 * 双维度：
 *   1. 所有渲染器 CSS（shell.css + css/*.css，tokens.css 除外）里用到的 `var(--x)`
 *      必须能在 tokens.css 找到定义，**带颜色回退也算缺失**。两种失败形态：
 *        - 无回退：未定义变量使声明在计算期失效（background→transparent、
 *          border-radius→0、font-size→inherit），是静默 bug。实测发现并修复过 4 个
 *          此类缺失（--fs-small/--bg-1/--bg-hover/--radius-sm）。
 *        - 带颜色回退：声明照样生效，于是**回退色值成了唯一的值**，主题永远换不过去。
 *          #3296 的原始缺陷正是这个形状 —— `var(--panel-bg, rgba(20,20,24,0.96))`，
 *          `--panel-bg` 全仓没有定义，浅色主题下浮着一个深色块（host 2026-12-03T16:11:38）。
 *          本守卫原先按「有回退即放行」跳过，恰好漏掉这整类，故补上。
 *          同批实测发现 --danger / --ok / --fg-dim / --line 四个名字从未定义。
 *      回退值是另一个 `var()` 的照旧放行：它跟着主题走，只是退化而已。
 *   2. Catppuccin 深色调色板 hex 不得出现在 tokens.css 之外（注释剔除后）——
 *      #1047 回归的精确形态：主题色硬编码绕过变量层。
 *
 * 均为静态正则（boot-contract/build-config 同款模式）：廉价、无运行时依赖。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const RENDERER = path.join(__dirname, "..", "renderer");

function read(rel) {
  return fs.readFileSync(path.join(RENDERER, rel), "utf8");
}

/** 剔除 /* ... *\/ 与 // 注释，返回可扫描的 CSS 文本 */
function stripComments(css) {
  return css
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/\/\/[^\n]*/g, "");
}

function rendererCssFiles() {
  const cssDir = path.join(RENDERER, "css");
  const srcDir = path.join(RENDERER, "src");
  const files = [];
  for (const f of fs.readdirSync(cssDir)) if (f.endsWith(".css")) files.push(`css/${f}`);
  // 递归扫描 src/（Node 20+ readdirSync recursive，CI Node 22 支持）：组件级 scoped CSS
  // （src/components/*.css 等）同样必须过守卫，否则静默漏检（cyc20260827-232221 实测）
  for (const f of fs.readdirSync(srcDir, { recursive: true })) {
    if (typeof f === "string" && f.endsWith(".css")) files.push(`src/${f}`);
  }
  return files.filter((f) => !f.endsWith("tokens.css"));
}

/** 回退值本身是不是写死的颜色（而不是另一个变量、长度或阴影）。 */
const COLOUR_LITERAL = /^(#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\()/;

test("theme: every var(--x) in renderer CSS must be defined in tokens.css, colour fallbacks included", () => {
  // 两种失败形态都必须报：无回退的让整条声明在 computed-value 期失效（背景透明 /
  // 圆角归零 / 字号继承）；带颜色回退的让回退色值成为唯一的值 —— 那是 #3296 的形状，
  // 浅色主题拿到深色浮块。后者原先被「有回退即放行」整个跳过。
  const tokens = read("css/tokens.css");
  const defined = new Set([...tokens.matchAll(/--([a-z0-9-]+):/g)].map((m) => m[1]));

  const missing = [];
  for (const rel of rendererCssFiles()) {
    const text = stripComments(read(rel));
    for (const m of text.matchAll(/var\(--([a-z0-9-]+)([^)]*)\)/g)) {
      const [, name, rest] = m;
      if (defined.has(name)) continue;
      const fallback = rest.includes(",") ? rest.slice(rest.indexOf(",") + 1).trim() : "";
      const line = text.slice(0, m.index).split("\n").length;
      if (!fallback) {
        missing.push(`${rel}:${line} var(--${name}) — 未定义且无回退，整条声明失效`);
      } else if (COLOUR_LITERAL.test(fallback)) {
        missing.push(`${rel}:${line} var(--${name}, ${fallback}) — 未定义，回退色值成了唯一的值`);
      }
    }
  }
  assert.deepStrictEqual(
    missing,
    [],
    `var(--x) not defined in tokens.css (silent invalid declaration, or a hardcoded colour standing in for a theme token):\n${missing.join("\n")}`
  );
});

test("theme: no Catppuccin dark-palette hexes outside tokens.css (comment-stripped)", () => {
  // #1047 回归（rant 2026-08-27T20:33:31）：shell.css 硬编码 Catppuccin 深色
  // （#1e1e2e base / #cdd6f4 text / #89b4fa blue / #fab387 peach / #a6adc8 subtext
  // / #11111b crust / #313244 #45475a #585b70 surfaces）→ 浅色主题失效。
  // 这些主题色只能存在于 tokens.css 的变量定义中；tokens.css 之外（含注释）出现
  // 即视为绕过主题层的回归。
  const CATPPUCCIN_DARK = [
    "1e1e2e", "cdd6f4", "89b4fa", "fab387", "a6adc8",
    "11111b", "313244", "45475a", "585b70",
  ];
  const hits = [];
  for (const rel of rendererCssFiles()) {
    const text = stripComments(read(rel)).toLowerCase();
    for (const hex of CATPPUCCIN_DARK) {
      if (text.includes(hex)) {
        const line = read(rel).toLowerCase().split("\n").findIndex((l) => l.includes(hex)) + 1;
        hits.push(`${rel}:${line} #${hex}`);
      }
    }
  }
  assert.deepStrictEqual(
    hits,
    [],
    `Catppuccin dark-palette hex hardcoded outside tokens.css (light-theme regression, #1047):\n${hits.join("\n")}`
  );
});
