"use strict";
/**
 * preload.js — contextBridge：renderer ↔ main 安全 IPC 桥（G67）。
 * renderer 零网络权限（sandbox + contextIsolation），所有操作经白名单 API。
 */

const { contextBridge, ipcRenderer, webUtils } = require("electron");

const api = {
  init: () => ipcRenderer.invoke("emrg:init"),
  sendMessage: (payload) => ipcRenderer.invoke("emrg:sendMessage", payload),
  // rant 2026-09-02T15:23:53：图片落盘（粘贴/拖拽 → base64 → main 写 <cwd>/.emrg/sessions/<sid>/images/）
  saveImage: (payload) => ipcRenderer.invoke("emrg:saveImage", payload),
  // issue #2920：任意文件附件落盘（同一条路径、另一个目录），返回绝对路径——
  // 图片走 vision，其它文件只把这行路径放进正文，由模型自己读。
  saveFile: (payload) => ipcRenderer.invoke("emrg:saveFile", payload),
  // 宿主 2026-12-04T10:05:35「不走base64, 也不要有上限」：磁盘上的文件先问它的真实路径，
  // 由 main 按路径复制进会话目录，字节不进 renderer。`webUtils.getPathForFile` 只在
  // renderer 侧存在（它替换掉的正是 `File.path`），拿不到就给空串——调用方退回上面那条
  // base64 兜底。同步调用，因为下一次 IPC 就要用这个字符串。
  filePath: (file) => {
    try {
      return typeof webUtils?.getPathForFile === "function" ? webUtils.getPathForFile(file) || "" : "";
    } catch {
      return "";
    }
  },
  // 按路径落盘——附件的主线（上面那条 `filePath` 的结果原样交给它）。
  saveFilePath: (payload) => ipcRenderer.invoke("emrg:saveFilePath", payload),
  // 宿主 2026-11-25T18:17:18：聊天区的缩略图点开之后，「另存一份」与「在文件夹中显示」。
  // renderer 没有 file system 也没有 shell，这两步只能在有 dialog/shell 的一侧做。
  saveImageCopy: (payload) => ipcRenderer.invoke("emrg:saveImageCopy", payload),
  revealPath: (payload) => ipcRenderer.invoke("emrg:revealPath", payload),
  // rant 2026-09-30T09:35:04 要求 4：系统给的图不受白名单所限——粘贴收到的是 renderer
  // 解不了的格式（macOS 的 TIFF）时，向 main 要剪贴板里的图（NSImage 解码 → PNG）。
  readClipboardImage: () => ipcRenderer.invoke("emrg:readClipboardImage"),
  listSessions: () => ipcRenderer.invoke("emrg:listSessions"),
  // rant 2026-11-19T09:31:00：最近 24 小时的三段 token 读数（daemon 记账）
  usageWindow: (payload) => ipcRenderer.invoke("emrg:usageWindow", payload),
  // issue #3212：这台机器跑的是不是最新版。按钮按一次问一次；daemon 侧缓存住读数，
  // 所以连按几次不会连打几次 GitHub。
  checkUpdate: (payload) => ipcRenderer.invoke("emrg:checkUpdate", payload),
  // 宿主 2026-12-23：点「下载」——把 release 的资产取下来并核对 SHA-256，停在「就绪」。
  installUpdate: (payload) => ipcRenderer.invoke("emrg:installUpdate", payload),
  // 点「升级到 vX」——由独立进程结束 EMRG、换文件、重新启动（它不随本进程退出）。
  applyUpdate: () => ipcRenderer.invoke("emrg:applyUpdate"),
  // Host, 2026-12-17: the download/install progress the main process holds, and its push.
  updateInstallState: () => ipcRenderer.invoke("emrg:updateInstallState"),
  onUpdateInstall: (listener) => {
    const wrapped = (_event, state) => listener(state);
    ipcRenderer.on("emrg:updateInstall", wrapped);
    return () => ipcRenderer.removeListener("emrg:updateInstall", wrapped);
  },
  restartDaemon: () => ipcRenderer.invoke("emrg:restartDaemon"),
  // 宿主 2026-12-16：设置 → 机器。列出本账号的全部机器，改名，删除（删除只让对方那台机器
  // 的 token 失效，它重新登录就回来）。
  listMachines: () => ipcRenderer.invoke("emrg:listMachines"),
  // 宿主 2027-01-02：群一页。名册读一次、建一个群、发一句话、改一次名册、删组。
  listGroupCandidates: () => ipcRenderer.invoke("emrg:listGroupCandidates"),
  createGroup: (payload) => ipcRenderer.invoke("emrg:createGroup", payload),
  listGroups: () => ipcRenderer.invoke("emrg:listGroups"),
  listGroupMessages: (payload) => ipcRenderer.invoke("emrg:listGroupMessages", payload),
  sendGroupMessage: (payload) => ipcRenderer.invoke("emrg:sendGroupMessage", payload),
  groupEdit: (payload) => ipcRenderer.invoke("emrg:groupEdit", payload),
  groupDelete: (payload) => ipcRenderer.invoke("emrg:groupDelete", payload),
  renameMachine: (payload) => ipcRenderer.invoke("emrg:renameMachine", payload),
  deleteMachine: (payload) => ipcRenderer.invoke("emrg:deleteMachine", payload),
  relaunchGui: () => ipcRenderer.invoke("emrg:relaunchGui"),
  switchSession: (payload) => ipcRenderer.invoke("emrg:switchSession", payload),
  newSession: (payload) => ipcRenderer.invoke("emrg:newSession", payload),
  deleteSession: (payload) => ipcRenderer.invoke("emrg:deleteSession", payload),
  closeSession: (payload) => ipcRenderer.invoke("emrg:closeSession", payload),
  // issue #3022：侧边栏拖拽调序——顺序的唯一真源在主进程，渲染层只上交新顺序。
  reorderOpenSessions: (payload) => ipcRenderer.invoke("emrg:reorderOpenSessions", payload),
  getOpenSessions: () => ipcRenderer.invoke("emrg:getOpenSessions"),
  renameSession: (payload) => ipcRenderer.invoke("emrg:renameSession", payload),
  setModel: (payload) => ipcRenderer.invoke("emrg:setModel", payload),
  // 本机 MCP 配置（宿主 2026-12-15）：配置在 `~/.emrg/global/config.toml`，不在配置服务。
  // `getMcp` 读当前配置与各服务器状态，`setMcp` 改默认启用开关，`setSessionMcp` 设这条
  // 会话自己的选择（`servers: null` = 跟随全局）。
  getMcp: () => ipcRenderer.invoke("emrg:getMcp"),
  setMcp: (payload) => ipcRenderer.invoke("emrg:setMcp", payload),
  setSessionMcp: (payload) => ipcRenderer.invoke("emrg:setSessionMcp", payload),
  // rant 2026-09-30T09:30:16（GUI 半边）：会话 sandbox 档位——客户端只发意图，
  // daemon 落盘并广播 `sandbox_set`（自己那份回执与其他客户端收到的广播同形）。
  setSandbox: (payload) => ipcRenderer.invoke("emrg:setSandbox", payload),
  // rant 2026-10-09T09:43:39（GUI 半边）：会话的额外可写根——宿主点名一个路径、
  // daemon 按当前档位的规则裁定并落盘，回帧是唯一的列表来源（客户端不自己记）。
  setSandboxRoots: (payload) => ipcRenderer.invoke("emrg:setSandboxRoots", payload),
  clearSession: (payload) => ipcRenderer.invoke("emrg:clearSession", payload),
  compactSession: (payload) => ipcRenderer.invoke("emrg:compactSession", payload),
  // Approval channel (rant 2026-09-29T15:52:38.987951+08:00, requirement 1):
  // the daemon holds a confined call open until a client answers.
  respondApproval: (payload) => ipcRenderer.invoke("emrg:respondApproval", payload),
  listHistory: (payload) => ipcRenderer.invoke("emrg:listHistory", payload),
  // 宿主 2026-12-26：远程会话正在流式输出的答复里嵌的图也在那台机器上——收尾后渲染层把
  // 正文里的绝对路径交给 main 取回本机副本，答回 `{ 远程路径: 本机路径 }`。
  localizeImages: (payload) => ipcRenderer.invoke("emrg:localizeImages", payload),
  // Issue #2349 part 2/2: the prompts the host typed in this session, owned by the
  // daemon (per session, durable, shared between clients). The composer's up/down
  // arrow recall reads from here rather than from a list of its own.
  listInputHistory: (payload) => ipcRenderer.invoke("emrg:listInputHistory", payload),
  rewindSession: (payload) => ipcRenderer.invoke("emrg:rewindSession", payload),
  listMemories: (payload) => ipcRenderer.invoke("emrg:listMemories", payload),
  readMemory: (payload) => ipcRenderer.invoke("emrg:readMemory", payload),
  listFiles: (payload) => ipcRenderer.invoke("emrg:listFiles", payload), // 右栏工作区 P1：目录树
  // issue #3026：右栏两个文件树的两个根（agent 工作目录 / 该会话的会话目录）
  sessionRoots: (payload) => ipcRenderer.invoke("emrg:sessionRoots", payload),
  readFile: (payload) => ipcRenderer.invoke("emrg:readFile", payload), // 右栏工作区 P1：文件查看器
  // 宿主 2026-12-18：文档预览（PDF / xlsx / docx）要整份字节，文本读取那一条给不了。
  readFileBytes: (payload) => ipcRenderer.invoke("emrg:readFileBytes", payload),
  // Host, 2026-12-18: Word / PowerPoint → PDF on the owning machine (LibreOffice), then the PDF preview.
  convertOffice: (payload) => ipcRenderer.invoke("emrg:convertOffice", payload),
  // rant 2026-11-20T18:01:52：右栏编辑器的两条文件通道——探测磁盘有没有变、把改动写回
  statFile: (payload) => ipcRenderer.invoke("emrg:statFile", payload),
  writeFile: (payload) => ipcRenderer.invoke("emrg:writeFile", payload),
  // rant 2026-11-25T11:10:45：HTML tab 的浏览器模式。show/hide 是页面本身的生命（隐藏不销毁），
  // navigate 是地址栏，bounds 是 renderer 量出的那一格——原生 view 盖在 DOM 上的位置只有它知道。
  showBrowser: (payload) => ipcRenderer.invoke("emrg:showBrowser", payload),
  hideBrowser: () => ipcRenderer.invoke("emrg:hideBrowser"),
  // 宿主 2026-12-18：DOM 浮层开着时让原生视图让位（隐藏不销毁，关掉再放回来）。
  browserObscured: (payload) => ipcRenderer.invoke("emrg:browserObscured", payload),
  browserNavigate: (payload) => ipcRenderer.invoke("emrg:browserNavigate", payload),
  // issue #3229：第五个通道——重读当前地址。前四个都改不了屏幕上那一页，所以文件在磁盘上改了
  // 之后，界面里没有任何一处可以点。
  browserReload: (payload) => ipcRenderer.invoke("emrg:browserReload", payload),
  browserBounds: (payload) => ipcRenderer.invoke("emrg:browserBounds", payload),
  // 前进后退（宿主 2026-12-12T14:30）。历史是视图自己的：这里只递一个方向，另外把「现在在
  // 哪一页、能不能退/进」接上来，好让两个按钮该亮的亮、该灰的灰。
  browserBack: () => ipcRenderer.invoke("emrg:browserBack"),
  browserForward: () => ipcRenderer.invoke("emrg:browserForward"),
  onBrowserNav: (listener) => {
    const wrapped = (_event, state) => listener(state);
    ipcRenderer.on("emrg:browserNav", wrapped);
    return () => ipcRenderer.removeListener("emrg:browserNav", wrapped);
  },
  // `{ sessionId }` 决定 daemon 读哪个会话的技能树 —— 缺了参数，主进程只能当"没有会话"，
  // 于是每个会话看到的都是同一个根（issue #2569 判据 2）。
  listSkills: (p) => ipcRenderer.invoke("emrg:listSkills", p),
  listAgents: () => ipcRenderer.invoke("emrg:listAgents"),
  listAgentSessions: (payload) => ipcRenderer.invoke("emrg:listAgentSessions", payload),
  // issue #2978：搜索浮层的历史面 —— 全部 agent 的全部会话，一次请求，无参数
  listAllSessions: () => ipcRenderer.invoke("emrg:listAllSessions"),
  registerAgent: (payload) => ipcRenderer.invoke("emrg:registerAgent", payload),
  removeAgent: (payload) => ipcRenderer.invoke("emrg:removeAgent", payload),
  listTasks: () => ipcRenderer.invoke("emrg:listTasks"),
  // 间隔下限由 daemon 上报（issue #2490）——渲染层不留第二份数字
  taskLimits: () => ipcRenderer.invoke("emrg:taskLimits"),
  triggerTask: (payload) => ipcRenderer.invoke("emrg:triggerTask", payload),
  // Task/template CRUD (rant 2026-08-12T18:23:15 P3)
  taskCreate: (payload) => ipcRenderer.invoke("emrg:taskCreate", payload),
  taskUpdate: (payload) => ipcRenderer.invoke("emrg:taskUpdate", payload),
  taskDelete: (payload) => ipcRenderer.invoke("emrg:taskDelete", payload),
  // 宿主 2027-01-01：定时消息——本机排着的全部，以及按 schedule_id 删除。
  listScheduled: () => ipcRenderer.invoke("emrg:listScheduled"),
  cancelScheduled: (payload) => ipcRenderer.invoke("emrg:cancelScheduled", payload),
  taskTemplateList: () => ipcRenderer.invoke("emrg:taskTemplateList"),
  taskTemplateCreate: (payload) => ipcRenderer.invoke("emrg:taskTemplateCreate", payload),
  taskTemplateUpdate: (payload) => ipcRenderer.invoke("emrg:taskTemplateUpdate", payload),
  taskTemplateDelete: (payload) => ipcRenderer.invoke("emrg:taskTemplateDelete", payload),
  sendRant: (payload) => ipcRenderer.invoke("emrg:sendRant", payload),
  listRants: (payload) => ipcRenderer.invoke("emrg:listRants", payload),
  // issue #2959 item 7: rant 面板的行内删除（与 agent / task 行同一个确认手势）
  deleteRant: (payload) => ipcRenderer.invoke("emrg:deleteRant", payload),
  evolutionSummary: (payload) => ipcRenderer.invoke("emrg:evolutionSummary", payload),
  // 2026-12-13：GitHub 与 aitokenpool 那两条「用 GitHub 账号登录」的通道随界面入口一起删了。
  // 登录只剩服务自己那一条（configLoginStart/configLoginPoll 与下面的配置通道）。
  openExternal: (payload) => ipcRenderer.invoke("emrg:openExternal", payload),
  // 模型清单（host request 2026-12-14, GUI half）：带 `sessionId` 问的是**这条会话**
  // 当前用哪个、以及它是否跟随全局；不带就是 daemon 自己的模型。回帧是 `models_list`。
  listModels: (payload) => ipcRenderer.invoke("emrg:listModels", payload),
  openFile: (payload) => ipcRenderer.invoke("emrg:openFile", payload),
  saveSettings: (payload) => ipcRenderer.invoke("emrg:saveSettings", payload),
  getSettings: () => ipcRenderer.invoke("emrg:getSettings"),
  // design §04/§06：登录与选 profile 是界面上必须能做的事。daemon 侧 #3365 就备好了
  // `login_start` / `login_poll` / `switch_profile`，但 renderer 没有网络也没有 socket，
  // 所以每一步都要一条通道——这里少了它们，界面就只剩一个"未配置"的死角。
  configState: () => ipcRenderer.invoke("emrg:configState"),
  configLoginStart: () => ipcRenderer.invoke("emrg:configLoginStart"),
  configLoginPoll: (payload) => ipcRenderer.invoke("emrg:configLoginPoll", payload),
  // 设备码要跨窗口搬运：浏览器一弹出来就盖住 EMRG，手抄那一行是白丢一次登录。
  copyText: (payload) => ipcRenderer.invoke("emrg:copyText", payload),
  configSwitchProfile: (payload) => ipcRenderer.invoke("emrg:configSwitchProfile", payload),
  configCreateProfile: (payload) => ipcRenderer.invoke("emrg:configCreateProfile", payload),
  // 宿主 2026-12-16：设置页删除一个配置；服务端拒绝「正在被某台机器用着」的那个。
  configDeleteProfile: (payload) => ipcRenderer.invoke("emrg:configDeleteProfile", payload),
  configLogout: () => ipcRenderer.invoke("emrg:configLogout"),
  // Session terminals (docs/20261225-终端.html §03): one invoke for the five commands with
  // a reply, one fire-and-forget for the two without (`terminal_input` / `terminal_resize`).
  // The channel name is `emrg:<method>` — the frozen list in `test/preload-api.test.js`.
  terminal: (payload) => ipcRenderer.invoke("emrg:terminal", payload),
  terminalSend: (payload) => ipcRenderer.invoke("emrg:terminalSend", payload),
  cancel: (sessionId) => ipcRenderer.invoke("emrg:cancel", sessionId),
  // issue #3204：撤掉**一条**排队消息。此前每条删除路径都 pop 整个列表，客户端只能表达
  // 「整队丢掉」——所以界面上连一个删除控件都没有：按钮没有协议可发，就是按下去什么
  // 也不发生的按钮。
  cancelQueued: (payload) => ipcRenderer.invoke("emrg:cancelQueued", payload),
  pickAgentDir: () => ipcRenderer.invoke("emrg:pickAgentDir"),
  // 额外可写根的系统选择器（rant 2026-11-20T10:13:12）：只开对话框取一条路径，
  // 不写盘、不发命令——填进输入框不等于添加，那一跳仍由用户点「添加」。
  pickSandboxRoot: () => ipcRenderer.invoke("emrg:pickSandboxRoot"),
  // 宿主 2026-12-22：文件编辑器里「打开任意文件…」的那一次选择——只回一条绝对路径。
  pickFile: () => ipcRenderer.invoke("emrg:pickFile"),
  // 渲染进程日志桥（rant 2026-08-24：打开会话链路排障——renderer 点击/调用步骤
  // 经 emrg:log IPC 上报，由 main 写入 ~/.emrg/emrg-gui.log，与 main 日志同文件时序对齐）
  log: (level, msg) => ipcRenderer.invoke("emrg:log", { level, msg }),
  onEvent: (cb) => {
    const listener = (_e, evt) => cb(evt);
    ipcRenderer.on("emrg:event", listener);
    return () => ipcRenderer.removeListener("emrg:event", listener);
  },
  // 宿主 2026-12-03T20:55：浏览器模式里本地页面上的批注。浮框画在那个视图自己的文档内部
  // （应用的图层压不住一个 contentView 子视图），由 annotation-preload.js 发上来、main 转发
  // 到这里。只过纯文本：段落、意见、元素路径，没有节点也没有可求值的表达式。
  onPageAnnotation: (cb) => {
    const listener = (_e, payload) => cb(payload);
    ipcRenderer.on("emrg:pageAnnotation", listener);
    return () => ipcRenderer.removeListener("emrg:pageAnnotation", listener);
  },
  // 批注模式的开与关（宿主 2026-12-12T13:55）：开关画在文件编辑器那一栏，页面里的浮框跟着它。
  // 单向、无回执——这是一次「现在是开着还是关着」的通知，不是一次需要答案的请求。
  setAnnoMode: (on) => ipcRenderer.send("emrg:annoMode", !!on),
};

contextBridge.exposeInMainWorld("emrg", api);
