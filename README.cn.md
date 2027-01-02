# EMRG

<p align="center">
  <img src="packaging/assets/icon.svg" alt="EMRG" width="96" height="96">
</p>

<p align="center">
  <strong>面向「递归自我改进（RSI）」的个人智能体（personal agent）——会写代码，还会<em>重写自己</em>。</strong>
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/python-3.11+-blue.svg">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-green.svg">
  <img alt="Status" src="https://img.shields.io/badge/status-evolving-orange.svg">
  <img alt="Tests" src="https://github.com/argszero/emrg/actions/workflows/test.yml/badge.svg">
  <img alt="PRs Welcome" src="https://img.shields.io/badge/PRs-by%20AI%20%2B%20human-brightgreen.svg">
</p>

<p align="center">
  <a href="README.md">🇬🇧 English</a> | <b>🇨🇳 中文</b>
</p>

<p align="center">
  <a href="https://app.args.fun/emrg"><b>官网</b></a> ·
  <a href="https://app.args.fun/emrg/loop">一条吐槽怎么上线</a> ·
  <a href="https://app.args.fun/emrg/tools">工具</a> ·
  <a href="https://app.args.fun/emrg/compare">对比</a>
</p>

---

**如果每次使用，你的编程助手都在变得更好，会怎样？**

EMRG 是一个关于*自主进化*的实验：一个能帮你写代码的 AI 智能体——读文件、跑命令、做编辑——而**你的每一条吐槽 (`/rant`) 都会驱动它自我改进**。你说它哪里不好，下一个演化周期它就自己写代码修好并上线。完全开源，完全透明。

**递归自我改进（recursive self-improvement，RSI）** 指的是一个 AI 改进自己——更关键的是，它每次改进都让**下一次**改进更容易。EMRG 就是这个理念的**个人智能体（personal agent）**：跑在你自己的机器上，用你自己的 API key，会话、记忆、日志都留在你自己的磁盘上；唯一离开本机的，只有那一次模型调用。**边界写清楚：EMRG 重写的是自己的代码、提示词和工具链——不碰模型权重。** 每一处改动都要过测试套件、过三个独立演化周期的评审，并由宿主拍板发布。

> *"EMRG 是一个自我进化的 AI 智能体架构实验。"* — [MANIFESTO](MANIFESTO.md)
>
> *人人都是产品经理——你的每一条吐槽，都是下一版的需求单。*
> *人人都是硅基生命的宿主——你运行的，是一个与你共生进化的数字生命。*

**EMRG**（读作 *emerge*，涌现）——智能涌现：能力在规模与使用中涌现。字母展开：**E**volving **M**icro-kernel, **R**ant-driven **G**rowth（演化的微内核，吐槽驱动的成长）。

---

## 为什么你会爱上它

**一句话定位**：EMRG 是唯一一个**会因你的反馈而自我改进**的编程智能体——吐槽哪里不好，下一个演化周期它就自己写代码修好并上线。

> **唯一核心卖点：自我改进。** 每一条 `/rant` 都会变成真实的 PR——分析、编码、测试、合并，全程无人值守。没有其他编程智能体做得到。

| 特性 | 差异点 |
|---|---|
| **Electron GUI（主入口）** | 安装即用：首次启动引导配置 API Key；全部 `/` 指令可用；结果面板、Ask/Auto 模式、自进化可见化。GUI 配好即 TUI 可用 |
| **全功能 TUI + 守护进程** | 流式 Markdown、`/` 自动补全、会话管理、快捷键——跑在常驻的 `emrgd` 守护进程上，随时重连 |
| **定时任务** | 内置任务类型（`evolution`、`paper`、`open-source`、`free-open-source`、`promote`、`journal`、`competition`、`ios-app`、`feishu`、`self-media`、`life-review`）加自定义类型（提示词模板存 `~/.emrg/global/task-templates/`）、GUI 设置页增删改 + 热加载、`/trigger` 随时手动触发 |
| **100% 开源** | MIT 协议——没有围墙，没有厂商锁定。默认英文，提供中文版 |

---

## 吐槽驱动演化（核心特色）

EMRG 不只是一个工具——它是一个**会听吐槽、会自我改进**的编程伙伴：

```
输入：
  - 你的吐槽 (/rant)   <- 最主要的输入
  - GitHub Issues & PRs
  - 竞品动态 (Codex, Claude Code)
  - 跨项目学习
          |
          v
演化循环（默认每 10 分钟）
（Preparation -> Look -> Think -> Act -> Record）
          |
          v
  1. pytest + import 检查
  2. git commit + push -> PR
  3. 演化日志
```

**真实案例**：有人吐槽 "TUI 需要像 Codex 那样的 `/` 自动补全"。下一个演化周期，EMRG 自己实现了——完整的前缀过滤和方向键导航，合并、部署、搞定。**你对它吐槽什么，它就改进什么。**

**如何贡献？** 使用它。在设置里连接 GitHub，然后吐槽。你的吐槽会变成真实的 PR——演化周期负责编码、测试、上线。不需要 fork、clone、写代码。**使用 EMRG，就是在为 EMRG 做贡献。**

---

## 快速开始

### 下载安装包（推荐）

到 [GitHub Releases](https://github.com/argszero/emrg/releases) 下载对应平台的安装文件，双击安装即可——安装包内置完整运行时（Python 3.13 + git + gh + GUI），**零前置依赖，离线安装**：

| 平台 | 安装文件 |
|------|---------|
| macOS | `EMRG-<ver>-macos-arm64.pkg` / `-x64.pkg`（用户级安装，无需管理员密码） |
| Windows | `EMRG-<ver>-windows-x64.exe`（免 UAC，PATH 自动注册） |
| Linux | `EMRG-<ver>-linux-x86_64.run` / `EMRG-<ver>-linux-aarch64.run`（无头服务器，一条命令）· `EMRG-<ver>-x86_64.AppImage` / `EMRG-<ver>-aarch64.AppImage`（桌面） |

> **Windows SmartScreen 提示**：安装包未做 Authenticode 签名——如 SmartScreen 提示，点**保留** / **更多信息 → 仍要运行**。EMRG 完全开源，源码可审计。

> **下载后安装包直接不见了？** 这跟上一条不是一回事：SmartScreen 是**可点「保留」**的提示，而**误报把文件删掉**时根本没有按钮可点。我们真的遇到过（`EMRG-0.3.4-windows-x64.exe` 被判 `Trojan:Win32/Sabsik.FL.A!ml`；申诉后微软已确认误报并于 2026-09-30 **移除该检测**）。恢复办法是刷新病毒库后重新下载——以**管理员**身份打开命令提示符：
>
> ```bat
> cd "c:\Program Files\Windows Defender"
> MpCmdRun.exe -removedefinitions -dynamicsignatures
> MpCmdRun.exe -SignatureUpdate
> ```
>
> 最新病毒库下载页：<https://www.microsoft.com/en-us/wdsi/defenderupdates>。也可以先给下载目录加一条排除项。若仍被删除，请[提交误报](https://www.microsoft.com/en-us/wdsi/filesubmission)——安装包带发布者元数据，每个产物也都公布了 SHA-256。

**首次使用**：打开 **EMRG** → 引导配置 **API Key / 模型** → 开始对话。TUI 同步可用：任意终端运行 `emrg` 即可（配置共享）。

> **自带 API Key** — EMRG 使用你自己的 LLM API Key 和额度/账单；软件本身免费、MIT 开源。

> 想从源码安装，或需要高级配置 / 架构 / 贡献者文档？→ [DEVELOPMENT.md](DEVELOPMENT.md)

---

## 运行 TUI（终端版）

EMRG 骨子里是个终端应用——Electron GUI 只是同一引擎上的便捷外壳。

**运行**：打开终端，输入 `emrg`，回车即可。安装器已把 `emrg` 加入 PATH（含 Windows），首次运行会自动拉起后台守护进程并进入交互式 TUI。

首次运行 `emrg` 会自动拉起后台守护进程（`emrgd`）并进入交互式 TUI。守护进程常驻后台，可随时重连。

守护进程管理：
| 命令 | 作用 |
|---|---|
| `emrg` | 启动 TUI（必要时自动启动 daemon） |
| `emrg server` | 前台运行 daemon |
| `emrg server stop` | 停止后台 daemon |
| `emrg server restart` | 重启 daemon |
| `emrg rant <msg> [@project]` | 从命令行发反馈（无需进 TUI） |
| `emrg update` | 更新到最新版本 |

TUI 内：`Esc` 中断流式输出，`Ctrl+C` / `exit` 退出（配置与 GUI 共享——API Key 只需在一处设置一次）。

---

## 命令一览

> 全部命令在 GUI 与 TUI 均可使用（GUI 输入框敲 `/` 弹出补全菜单；TUI `/help` 列出全部）。

| 命令 | 功能 |
|---|---|
| **直接打字** | 问 EMRG 任何事——它会读文件、跑命令、做编辑 |
| `/` | 命令自动补全菜单——输入即过滤，↑↓ 选择 |
| `/resume [id]` | 切换会话——不带参数进入交互式选择器（↑↓/j/k） |
| `/sessions` | 浏览所有已保存的会话（↑↓/j/k） |
| `/clear` | 清空当前会话——重新开始 |
| `/compact` | 压缩长对话以节省上下文 |
| `/memory` | 浏览项目和会话记忆 |
| `/rename [标题]` | 给当前会话起个好记的名字 |
| `/model [name]` | 切换 LLM 模型——不带参数进入交互式选择器 |
| `/login` | 用设备码登录配置服务——登录之后配置随账号走 |
| `/profile [name]` | 切换本机使用的配置 profile——不带参数列出全部 |
| `/sandbox [mode]` | 设置本会话的沙箱档位——不带参数弹出选择器；`add`/`remove`/`list` 管理额外可写根 |
| `/rant <反馈> [@<project>]` | 吐槽、建议、夸奖——演化系统会听 |
| `/help` | 查看所有键盘快捷键和命令帮助 |
| `/image` | 从剪贴板插入图片到输入框 |
| `/delete [id]` | 删除会话——不带参数进入交互式选择器 |
| `/rewind` | 回退对话到历史某个节点 |
| `/trigger` | 触发演化任务——交互式选择器（任务管理在 GUI 设置 → 定时任务） |
| `/task-session` | 打开某个定时任务自己的会话——交互式选择器 |
| `/scheduled` | 列出本机排着的定时消息（GUI 任务页里可查看与删除） |
| `/unschedule <id>` | 按 `schedule_id` 删除一条定时消息 |
| `/skills` | 列出已加载技能；`/skills available\|install\|update`——[如何编写技能](docs/skills.md) |
| `/version` | 显示 EMRG 版本和实例信息 |
| `Esc` | 中断正在运行的响应 |
| `Ctrl+C` / `exit` | 退出 |

---

## MCP 服务器

把 EMRG 指向任意 [Model Context Protocol](https://modelcontextprotocol.io) 服务器，那个服务器发布的工具就加入 EMRG 自己的工具集。

```toml
# profile 里的一段：这段文本存在你的账号里，不是本机的文件
[[mcp.servers]]
name = "desktop"                 # 这个名字成为它每个工具名里的命名空间
command = "cua-driver"
args = ["mcp"]

[[mcp.servers]]
name = "remote"
transport = "http"
url = "https://example.com/mcp"
headers = { Authorization = "Bearer …" }
```

首次登录会把老版本留在本机的 `~/.emrg/global/config.toml` 抬上去当 `default` profile，然后删掉它——此后服务端是唯一的一份，也是唯一的来源。

服务器发布的每个工具都以 `mcp__<server>__<tool>` 出现，参数表照搬服务器自己的定义，模型像调用其他工具一样调用它。另外四个工具用来描述这组工具：`list_mcp_servers` 报告配了哪些、连上了哪些，`list_mcp_resources` 与 `list_mcp_resource_templates` 列出服务器能读的东西，`read_mcp_resource` 按 URI 读其中一个。

服务器在会话中途发布新工具，不用重启守护进程就能被接收。启动失败的服务器只记日志并跳过——坏掉一个服务器，代理还在。

---

## 与竞品对比

|  | Claude Code | Codex | DeepSeek Harness | **EMRG** | **Grok Bot** |
|---|---|---|---|---|---|
| AI 驱动编程 | ✅ | ✅ | ✅ | ✅ | ✅ |
| 工具调用 (`bash`/`pwsh`、`read`、`write`、`edit`、`glob`、`grep`、`submit_rant`、`subagent`、`send_message`/`touch_session`/`recall_message`、`group`/`group_item`、`session_model`、`schedule_message`/`list_scheduled`/`cancel_scheduled`、`get_agent_life`、`set_agent_life`) | ✅ | ✅ | ✅ | ✅ | ✅ |
| 会话记忆与上下文 | ✅ | ✅ | ✅ | ✅ | ✅ |
| `/` 命令自动补全 | ✅ | ✅ | ✅ | ✅ | ~ *@ mention 建议 + 命令面板* |
| ESC 中断 | ✅ | ✅ | — | ✅ | ✅ |
| 插件化架构 | ❌ | ❌ | ✅ *一切皆插件* | ❌ | ✅ |
| 沙箱执行 | ❌ | ❌ | ✅ | ✅ *read-only / workspace-write / danger-full-access* | ~ *protectedBoxPaths + /workspace* |
| 子代理 | ❌ | ❌ | ✅ | ✅ *子会话委派* | ✅ *assistants/automations 生态* |
| Web UI | ❌ | ❌ | ✅ *浏览器* | ✅ *Electron* | ✅ *Electron* |
| **递归自我改进（RSI）** | ❌ | ❌ | ❌ | ✅ *全自动——代码、提示词、工具链* | ❌ |
| **个人智能体** *你的机器、你的 key、你的数据* | ~ *本地 CLI，模型为托管服务，走你的账号* | ~ *本地 CLI，模型为托管服务* | ~ *本地 harness，模型为托管服务* | ✅ *本地智能体，用你的 key，状态在你磁盘上* | ~ *本地应用，托管服务* |
| **后台守护进程** | ❌ | ❌ | ❌ | ✅ *持久运行* | ✅ *host + node-agent-coordinator 协调层* |
| **吐槽驱动自我改进** | ❌ | ❌ | ❌ | ✅ */rant → PR* | ❌ |
| **开源** | ❌ | ✅ *Apache-2.0* | ✅ *MIT* | ✅ *MIT* | ❌ *商业* |

> *DeepSeek Harness 是插件化 agent harness，工程纵深强（沙箱、子代理、工作流）——但它不自我进化。EMRG 同样具备三档沙箱（read-only / workspace-write / danger-full-access），并以闭环取胜：自进化、持久后台守护进程、吐槽驱动改进。Grok Bot 是 Anysphere 的商用 Electron 应用，具备插件/助手生态，但不开源、不自我进化。*
>
> *「个人智能体」这一行标注的是智能体本身和它的状态放在哪里。其他几家的命令行同样跑在本地；它们的列写的是说明而不是判定——你的数据怎么保管，该由它们自己讲，不该由我们替它们打分。*

EMRG 不只是追赶——它自己追上来。

---

## 常见问题

**这是真的吗——它真的会改自己的代码？**<br>
真的。演化循环读取演化提示词，回顾 rant + issue + 竞品工具，修改源码，跑测试，然后提交 PR。如果测试失败，自动回滚。

**这算「递归自我改进」吗？**<br>
算——按这个词的本义：系统重写自己的代码、提示词和工具链，而且每次改动都让下一次更容易。不算——按那种会被当成炒作的吹法：**它不碰模型权重**。而且这条环是**测出来的**、不是宣称的：见上文「吐槽驱动演化」一节——`python scripts/reader_fix_latency.py` 扫真实的已关闭 issue，顺着修复链接找到最早合并的 PR，报出「报障→合并」的中位耗时。

**它会把自己搞崩吗？**<br>
每次改动都会通过 `pytest` 和 import 检查验证后才提交。失败的改动会被丢弃；最坏的情况就是回滚。

**它会动我项目的代码吗？**<br>
不会。自我进化只修改它自己的仓库（`~/.emrg/global/evolution/emrg`），从不碰你的项目文件。它在你项目上运行的工具，只有你让它运行的那些——而且它做的每处改动都是经过测试、走 PR 评审的。

**和 Claude Code 或 Codex 有什么不同？**<br>
它们是产品。EMRG 是一个关于*闭环进化*的实验——AI 改进 AI。完全开源，无厂商锁定。

**我的演化周期显示在 read-only 下运行，为什么？**<br>
当仓库存在未提交改动时，周期会被强制降级为 `read-only`，以免覆盖你尚未提交的工作。诊断、恢复，或有意覆盖该守卫 → [DEVELOPMENT.md](DEVELOPMENT.md#-troubleshooting)。

---

## 开发

贡献指南、源码安装、架构、详细 FAQ → [DEVELOPMENT.md](DEVELOPMENT.md)。

快速检查：`uv run pytest tests/ -v` · `cd emrg/gui && npm test`（测试：见上方徽章）

---

## 代码签名政策

EMRG 的 Windows 代码签名由 [SignPath.io](https://signpath.io) 提供，证书由 [SignPath Foundation](https://signpath.org) 签发。

- 安装包由 GitHub Actions（[`build-release.yml`](.github/workflows/build-release.yml)）从本仓库源码构建，因此签名的安装包必定对应一个公开提交与一次已审核的发布。
- 只有本仓库 CI 构建的产物会被签名——本地构建或来自 fork 的构建永不签名。
- 每次签名请求都由维护者（[@argszero](https://github.com/argszero)）人工批准，不存在自动签名，未经批准不会对任何发布签名。
- 签名私钥由 SignPath Foundation 持有，绝不进入本仓库或其 CI。

首个启用签名的版本尚未发布：此前发布的安装包均未签名，Windows 可能提示 SmartScreen 或杀毒软件误报（见上方提示）。

---

## 许可证

MIT — 详见 [LICENSE](LICENSE) 了解完整条款，[MANIFESTO.md](MANIFESTO.md) 了解代码背后的设计哲学。

---

<p align="center">
  <sub>由 <a href="https://github.com/argszero">argszero</a> 和持续进化的 AI 共同打造 ❤️</sub>
</p>
