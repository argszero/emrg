# 配置存到服务端

`~/.emrg/config.toml` 的内容搬到 `https://app.args.fun/emrg`，用 GitHub 账号认人；登录后守护进程每次启动从服务端取配置，本机不再有这份文件。这一步只搬 `config.toml`，其他配置以后再说。

## 现在是怎么读写的

| 谁 | 做什么 | 出处 |
|---|---|---|
| 守护进程启动 | 读一次文件 | `emrg/server/__main__.py:231` → `load_config()` |
| 守护进程构造 | 另读 `[update]` 与 `[sandbox]` 两段 | `emrg/server/daemon.py:1135`、`:1141` |
| 守护进程运行中 | 每 2 秒看文件变没变，变了就地应用 | `emrg/server/config_reload.py:70` |
| GUI 设置页 | 直接读文件 | `emrg/gui/main.js:1545`（`emrg:getSettings`） |
| GUI 设置页 | 直接写文件 | `emrg/gui/main.js:1583`（`emrg:saveSettings`） |
| 首次安装 | 写模板，权限 0600 | `emrg/config.py::ensure_config` |
| TUI | 不读文件，模型清单走协议命令 `list_models` | `emrg/client/app.py:3873` |

四个读者、三个写者，都认同一个本机文件。搬家要动的就是这张表。

## 目标形态

设置页点「用 GitHub 登录」→ 守护进程向服务端要设备码 → 浏览器授权 → 服务端发会话令牌 → 令牌存本机 → 守护进程拿令牌取配置 → 设置页的读写都经守护进程。

**取配置的是守护进程，不是客户端。** 两个理由。`MANIFESTO` 的架构条款把服务端定为本体、客户端只是界面，配置属于本体；一次取到，TUI 和 GUI 看到的是同一份，不会再出现「界面写了一份、守护进程读的是另一份」这类老问题。

## 服务端：放进官网那个 app，不另起一个

官网已经在 `apps/emrg`（`https://app.args.fun/emrg`，四个页面）。后端放进同一个 crate：页面留在原来的路径，接口挂在 `/emrg/api/…`。这个仓里既有官网又有服务的 app 都是这么做的。

| app | 页面 | 接口 | 状态 |
|---|---|---|---|
| ownertag | `/ownertag/t/{code}`、`/ownertag/privacy`、`/ownertag/support` | `/ownertag/api/…` 11 条 | 一个 `AppState` |
| yimian | `/yimian/privacy`、`/yimian/support` | `/yimian/api/…` 19 条 | 一个 |
| lamppost | `/lamppost/privacy`、`/lamppost/support` | `/lamppost/api/…` 10 条 | 一个 |
| loudhailer | 审核页 | `/loudhailer/api/…` 12 条 | 一个 |

出处：ownertag 的路由一处在 `apps/ownertag/src/lib.rs:95`–`:116`，页面渲染在 `apps/ownertag/src/page.rs`；yimian 与 lamppost 的 `/privacy`、`/support` 各在 `apps/yimian/src/lib.rs:162`、`apps/lamppost/src/lib.rs:131`。`/yimian/privacy` 那句线上逐句核对过（会话 `ios-app-task` 的记忆 `yimian-location-release-gate.md:25`）。

平台规矩照旧，只是这次不改 app 数量：

| 规矩 | 这次怎么落 | 出处 |
|---|---|---|
| 一个容器一个进程 | 不加 app，`crates/server/src/registry.rs` 一行不动 | `crates/server/src/registry.rs:1` |
| 代码独立 | 仍不依赖别的 app；要 `AppResult` 和请求体上限时才引 `app-kit` | 宿主 2026-11-10 令 |
| 数据各自独立 | `$APPS_DATA_DIR/emrg/`，小文件 + JSONL，不用数据库 | `apps/wish/src/lib.rs` 头注释 |
| 只在 GitHub 出镜像 | tag `v*` → Actions → `docker compose pull && up -d`，服务器不 build | `apps/README.md` |
| 路径:接口写在 `/api/…` 下 | 前缀由 `nest("/emrg")` 给，页面与接口同一个前缀，不再从 `OriginalUri` 反推 | 2026-11-11 实测记录 |
| 一个进程共享地址空间 | 请求体上限 200 KB，一条连接一个请求 | 平台原则，写进代码而不是 README |

### `apps/emrg` 里要改的

| 现在是 | 改成 |
|---|---|
| `apps/emrg/src/lib.rs:13` 写「None of them is a service: no data directory, no environment variable, no token, no state」 | 改写成「四个页面加一个配置服务」，并写明数据目录与两个环境变量 |
| `Cargo.toml` 只有 `axum`、`serde_json` | 加 `serde`、`tokio`、`app-kit` |
| `pub fn mount() -> Router` | `pub fn mount() -> AppResult<Router>`：缺 client id 不拦启动，报在自己的 health 上 |
| `/api/health` 回 `pages` 与 `page_bytes` | 再加 `ready` 与 `missing`，原有字段不动 |
| 没有数据目录 | `$APPS_DATA_DIR/emrg/users/`、`sessions.jsonl` |

那个 app 的页面不受影响：四个页面仍是 `include_str!` 嵌进去的静态文件，`<base href="/emrg/">` 也不动，所以后端加在这一个 app 里不会动另一个页面上的一个字节。

## 接口

所有路径都带 `/emrg` 前缀，下面是完整地址。

| 方法 路径 | 请求 | 成功 | 失败 |
|---|---|---|---|
| `POST /emrg/api/auth/github/device/code` | 空 | `{device_code, user_code, verification_uri, expires_in, interval}` | 503 服务端没配 client id |
| `POST /emrg/api/auth/github/device/token` | `{device_code}` | `{token, login, user_id}` | 202 还没授权 · 429 放慢（带 `interval`）· 410 码过期 · 403 被拒 |
| `GET /emrg/api/config` | `Authorization: Bearer <token>` | `{rev, toml, updated_at}` | 401 令牌无效或已作废 |
| `PUT /emrg/api/config` | `{toml, if_rev}` | `{rev}` | 409 带服务端当前 `rev` · 422 TOML 解析不了 · 413 超过 200 KB · 401 |
| `POST /emrg/api/auth/logout` | Bearer | `{ok:true}` | 401 |
| `GET /emrg/api/health` | 空 | `{ready:true}` | 200 但 `{ready:false, missing:[…]}`：缺 client id 也照常启动 |

设备码三件的形状照 aitokenpool 已上线的同一组接口（`atp_login.js` 已经在用），客户端那套轮询代码基本可以照搬。

**传输用 TOML 文本，不拆成 JSON。** 守护进程的 `load_config()` 和 GUI 的 `config-fields`/`smol-toml` 合并逻辑都不用改，搬家要面对的差异面最小。

## 服务端存什么

| 文件 | 内容 | 权限 |
|---|---|---|
| `users/<user_id>.json` | `{rev, toml, updated_at}` | 0600 |
| `sessions.jsonl` | 一行一个会话：令牌的 sha256、login、user_id、创建与最后使用时间 | 0600 |

存令牌的哈希，不存令牌本身。`api_key` 是明文存在这台服务器上的——它是宿主自己的机器，权限 0600；要更强就得再解决「加密的密钥存哪里」，这一步不做，写在这里而不是让人以后猜。

## 本机留什么

只留一个令牌文件 `~/.emrg/global/auth.json`，权限 0600：`{base_url, token, login, user_id}`。它不是配置，是钥匙——不留就得每次启动重新在浏览器点一次授权。`config.toml` 和后续所有写盘路径全部消失。

## 三件现在就要定的事

**1. 本机专属的键不能跟着账号走。** `[sandbox] pwsh_path` 是这台机器的 PowerShell 路径，同步过去就把 Windows 的路径灌进 Mac。建议这类键放本机 `~/.emrg/global/machine.toml`，取到服务端配置后覆盖上去。代价是多一个文件，好处是配置能跨机器用。

**2. 断网就起不来。** 本机不留副本，服务器不通时守护进程拿不到配置。建议：起不来，并且在客户端屏幕上写清楚试的是哪个地址、拿到什么状态，而不是一句「启动超时」。备选是本机留一份只读快照，那「本地不再保留」就不成立了——这条需要宿主点头。

**3. 两台机器同时改。** 用 `rev` 加 `if_rev`：后写的被 409 挡住，拿回服务端当前的 `rev` 与文本，界面提示「另一台设备刚改过，已重新读入」，不静默覆盖。

## 客户端要改的地方

| 文件 | 改什么 | 完成判据 |
|---|---|---|
| `emrg/config.py` | 加一个「配置来源」，文件来源留着（自测、自托管用） | 两种来源各有一条测试 |
| `emrg/server/remote_config.py`（新） | 令牌读写、条件 GET、PUT、30 秒轮询 | 单测覆盖 401/409/422/超时 |
| `emrg/server/__main__.py:231` | 启动时取配置；失败按上面第 2 条报错退出 | 拿假服务端跑一遍启动 |
| `emrg/server/config_reload.py` | 应用器不动，输入端从文件指纹改成 `rev` | 远端改动只应用一次 |
| `emrg/server/daemon.py` | 新增协议命令 `get_config` / `set_config` / `login_start` / `login_poll` / `logout`，形状照现有的 `github_status` / `github_connect` | 每条命令一个测试 |
| `emrg/gui/main.js:1545,1583` | 读写改为经守护进程；保存路径上不再有 `writeFileSync(configPath())` | 远端模式下数到的写次数为 0 |
| 渲染进程设置页 | 复用 `AtpLoginDialog.tsx` 的设备流界面，换服务地址与文案 | 与现状同一个交互 |
| `emrg/client/app.py:2345` | 只改一句文案：那里写死了 `~/.emrg/config.toml` 的路径。模型清单本来就是经 `list_models` 拿的，不用改 | 未登录时提示去登录，而不是去改文件 |
| `emrg/client/daemon_manager.py` | 配置文件 mtime 触发重启这条规则作废：远端改了由轮询应用，不需要重启守护进程 | 远端改动后守护进程 pid 不变 |

## 迁移

第一次登录：读本机 `config.toml` → `PUT` → `GET` 回读 → 与原文逐字节比较 → 一致才删本机文件。任何一步不是 2xx 或回读不一致：什么都不删，屏幕上说明哪一步失败。

回滚：`GET` 取回文本写成本机 `config.toml`、删令牌，文件来源重新生效。这条路径要能在没有服务端的情况下手工做完，所以接口里 `GET` 的响应是纯文本 TOML 之外再包一层 `rev`，不加密、不压缩。

## 分步与判据

1. **服务端 app**：三条 curl 走通登录、读、写；`/emrg/api/health` 返回 200。
2. **守护进程取配置**：登录后守护进程能用服务端配置跑通一轮工具循环，本机没有 `config.toml`。
3. **客户端改读写**：GUI 与 TUI 的设置页读写都经守护进程，本机始终不出现 `config.toml`。
4. **迁移**：按上面步骤走完并把旧文件删掉。
5. **守卫与文档**：下面的测试进 CI，`Agent.md` 的配置一节改写成服务端说法。

## 守卫

`apps/emrg` 里每条接口一个 Rust 测试：`rev` 递增、409 带当前 `rev`、422 拒收解析不了的 TOML、413 拒收超大请求、401 拒收坏令牌、缺 client id 时 `ready:false`、`nest("/emrg")` 下前缀正确（不 nest 的测试会让前缀永远是空串，正好把这个错误放过去）。

EMRG 这边 `tests/test_remote_config.py`：令牌文件权限 0600；远端模式下本机不写 `config.toml`（数写入次数，不是看一眼文件内容）；409 以拒绝呈现而不是覆盖；轮询一次只应用一次。现有 `tests/test_config.py` 的文件来源测试保持绿——文件来源不能因为搬家就没人测了。

## 风险

服务器只有一个进程：它挂了，所有实例都拿不到配置。这是单容器方案的代价，写在这里而不是假装没有。服务器上还存着每人的 `api_key`，上面已说清边界。

## 待宿主决定

上面「三件现在就要定的事」——本机专属键怎么放、断网时是否真的一份副本都不留、两台机器同时改时的提示文案——这三条不点头，第 2 步就能开工，第 4 步不能。
