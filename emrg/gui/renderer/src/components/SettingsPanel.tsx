import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { useI18n, setLocale, type Locale } from "../lib/i18n";
import { dialogReducer, initialDialogState, type ConfirmRequest } from "../lib/dialog";
import { ConfirmDialog } from "./ConfirmDialog";
import type { UpdateCheckReading } from "../lib/daemonBridge";
// 配置列表的读数与未配置那道门读的是同一条通道，所以只有一份形状（`ConfigState`）。
import type { ConfigState } from "./LoginGate";
import { useDaemonBridgeOptional } from "./DaemonBridgeProvider";

/**
 * SettingsPanel — Batch 5 slice 6：设置面板接线（vanilla dialogs.js showSettings/
 * saveSettings/renderModelList 语义；类名与 vanilla CSS 一致：.panel-tabs/.panel-tab/
 * .panel-tab-body/.settings-group/.model-item/.model-form/.theme-options）。
 *
 * - 数据经 window.emrg 加载（getSettings/saveSettings 与配置通道）；window.emrg 缺失
 *   （jsdom / 未接 preload）时降级为表单直显、保存 no-op —— 与 DialogHost 同款降级策略。
 * - 五个 tab：模型服务 / 沙箱 / 外观 / 快捷键 / 关于；model tab 支持配置（profile）切换、
 *   默认模型 + [[llm.models]] 增删改设默认（vanilla renderModelList/saveModelForm 对等）。
 * - 主题三选（vanilla applyTheme 对等：data-theme attr）；语言选择（i18n setLocale）。
 */
export type SettingsTab = "model" | "mcp" | "sandbox" | "appearance" | "shortcuts" | "machines" | "about";

export interface SettingsPanelProps {
  /** 版本号（Shell appState.currentVersion 注入） */
  version?: string;
  /**
   * The daemon's last on-demand release reading, or null for "never asked" (issue #3212).
   *
   * `null` and "current" must render differently. A daemon nobody has asked knows nothing
   * about the world, and printing "up to date" on its behalf is the defect this prop exists
   * to fix — the running version, the version on disk and the newest published release are
   * three different numbers, and this is the only one that describes the world rather than
   * this machine.
   */
  latestRelease?: UpdateCheckReading | null;
  /** 进化计数（Shell appState.evolutionCount 注入） */
  evolutionCount?: number | null;
  /**
   * Host, 2026-12-16: open a session by id (Shell's selectSession). The install
   * button uses it to show the emrg-upgrade session, which is where an install
   * by the upgrade agent is watched.
   */
  onOpenSession?: (sid: string) => void;
  /**
   * Host, 2026-12-17: why the install did not start. The switch above closes the
   * settings page, so the reason has to travel to the shell's own banner; `null`
   * means "an install is starting, clear the old banner".
   */
  onInstallFailed?: (text: string | null) => void;
}

/** What the main process reports about a running download/install (进度条 + 日志). */
export interface InstallProgress {
  tag?: string;
  version?: string;
  phase?: string;
  /** 下载好的那一份在磁盘上的位置（phase 走到 "ready" 之后才有）。 */
  file?: string | null;
  /** 下载的是 release 里的哪个资产。 */
  asset?: string | null;
  percent?: number | null;
  log?: string[];
  done?: boolean;
  ok?: boolean | null;
  error?: string | null;
}

interface ModelRec {
  name: string;
  model: string;
  vision: boolean;
}

/** 自定义任务类型（daemon task_template_* 对等：name 为定位键，builtin 只读） */
interface TemplateRec {
  name: string;
  prompt?: string;
  template?: string;
  builtin?: boolean;
}

/**
 * 一个配置字段（issue #3221）：主进程照 `emrg/gui/config-fields.json` 发来，界面照它画控件。
 *
 * 界面不另存一份字段表——那份表就在主进程读的 JSON 里，一处改动三处生效。
 */
interface ConfigFieldEntry {
  ipc: string;
  section: string;
  field: string;
  kind: "int" | "float" | "bool" | "text" | "usage";
  tab: string;
  default?: unknown;
  min?: number;
  max?: number;
  /** 文件里的现值；文件没有该键时，主进程填的是声明的默认值。 */
  value?: string | number | boolean;
}

interface GetSettingsResult {
  apiKey?: string;
  baseUrl?: string;
  model?: string;
  modelDetails?: { name: string; model?: string; vision?: boolean }[];
  theme?: string;
  lang?: string;
  /** 自动控件的清单与现值。缺省当空表——旧主进程不发这一项。 */
  fields?: ConfigFieldEntry[];
}

/** one row of the daemon's `recent` list (`evolution_summary`) */
export interface RecentImprovement {
  timestamp?: string;
  task?: string;
  work?: string;
  operations?: string[];
}

/**
 * SettingsPanel 用到的 preload 桥方法（与 preload.js 通道对齐）。
 *
 * 这里曾经还有 GitHub 与 aitokenpool 两条「用 GitHub 账号登录」的通道。0.3.106 之后登录只有
 * 一处——服务自己那条设备码流程（未配置那道门与这里的配置区块），所以那两条连同它们的
 * 对话框、主进程通道一起删了：留着它们，界面就又在问同一件事第三遍。
 */
/** One configured MCP server, as this machine's `[mcp]` section and the daemon report it. */
interface McpServerRow {
  name: string;
  transport?: string;
  enabled?: boolean;
  state?: string;
  error?: string;
  tools?: string[];
}

/** This machine's MCP configuration: the master switch and every server's default. */
interface McpStatus {
  enabled: boolean;
  servers: McpServerRow[];
}

/** 本账号的一台机器（daemon `list_machines` 的一行）。 */
interface MachineRow {
  machine_id: string;
  name: string;
  online: boolean;
  sessions?: number;
  this_machine?: boolean;
}

interface EmrgBridge {
  getSettings(): Promise<GetSettingsResult>;
  saveSettings(cfg: unknown): Promise<unknown>;
  /** This machine's `[mcp]` section and every server's state. */
  getMcp?(): Promise<McpStatus | null>;
  /** Edit the default-enabled switches; answers with the daemon's new reading. */
  setMcp?(p: { enabled?: boolean; servers?: Record<string, boolean> }): Promise<McpStatus | null>;
  openExternal(p: { url: string }): Promise<unknown>;
  /**
   * 这台机器上的配置（profile）：列出、切换、新建。
   *
   * Preload 里这三条通道早就有（未配置那道门用它走完了第二步），但设置页一直没有入口，
   * 于是登录成功、填完 Key 之后想换一个配置只能改文件。通道缺失时界面照实说不提供，
   * 不画一个按不动的控件。
   */
  configState?(): Promise<ConfigState | null>;
  configSwitchProfile?(p: { name: string }): Promise<{ ok?: boolean; kind?: string; active?: string } | null>;
  configCreateProfile?(p: { name: string }): Promise<{ ok?: boolean; kind?: string; active?: string; created?: boolean } | null>;
  /** Host, 2026-12-16: delete one configuration of the account. */
  configDeleteProfile?(p: { name: string }): Promise<{ ok?: boolean; kind?: string; deleted?: string } | null>;
  /** Host, 2026-12-28: log this machine out — the token is revoked on the service and forgotten here. */
  configLogout?(): Promise<{ ok?: boolean; kind?: string; wasLoggedIn?: boolean } | null>;
  taskTemplateList(): Promise<TemplateRec[]>;
  taskTemplateCreate(p: { name: string; prompt: string }): Promise<unknown>;
  taskTemplateUpdate(p: { name: string; prompt: string }): Promise<unknown>;
  taskTemplateDelete(p: { name: string }): Promise<unknown>;
  evolutionSummary(p: { limit: number }): Promise<{ count?: number; recent?: RecentImprovement[] }>;
  /**
   * 重启守护进程（rant 2026-11-22T13:43:13）——与升级横幅的「重启生效」是同一条链：
   * 完整 stop（--skip-gui 防自杀）→ GUI 自己 relaunch。那颗按钮只随横幅出现，而横幅
   * 当时一次都没出现，宿主在界面上就没有任何重启入口了。
   */
  restartDaemon?(): Promise<unknown>;
  /** 本账号的全部机器（宿主 2026-12-16）：名字、是否在线、是不是本机。 */
  listMachines?(): Promise<{ machines: MachineRow[]; linked?: boolean; error?: string | null } | null>;
  renameMachine?(p: { machineId: string; name: string }): Promise<{ ok?: boolean; error?: string | null; kind?: string | null } | null>;
  deleteMachine?(p: { machineId: string }): Promise<{ ok?: boolean; error?: string | null; kind?: string | null } | null>;
  /**
   * Ask the daemon once whether a newer release exists (issue #3212).
   *
   * A failed check is an answer, not an exception: "could not reach the releases endpoint"
   * is something the page shows beside the running version, so it comes back as a reading
   * with `ok: false` and a reason. Only a broken channel throws.
   */
  checkUpdate?(): Promise<UpdateCheckReading | null>;
  /**
   * Host, 2026-12-23: download this release's asset and verify its SHA-256 — nothing is
   * replaced yet. `ok: false` means the download never completed, and `error` says why.
   */
  installUpdate?(p: { tag: string; version: string; source?: boolean }): Promise<{ ok?: boolean; error?: string; already?: boolean; file?: string } | null>;
  /** Host, 2026-12-23: hand the verified download to a detached process that ends EMRG,
   *  puts the files in place and starts the GUI again. */
  applyUpdate?(): Promise<{ ok?: boolean; error?: string } | null>;
  /** Host, 2026-12-17: the download's progress as the main process holds it (restores on return). */
  updateInstallState?(): Promise<InstallProgress | null>;
  onUpdateInstall?(cb: (state: InstallProgress) => void): (() => void) | void;
}

function bridge(): EmrgBridge | undefined {
  return (window as unknown as { emrg?: EmrgBridge }).emrg;
}

/**
 * A failed check as a reading (issue #3212).
 *
 * Same shape as a success, because the page renders both from one place: `ok: false` plus
 * the reason is the whole difference, and a separate error state would give the About tab
 * two ways to say the same thing.
 */
function failedReading(reason: string): UpdateCheckReading {
  return {
    ok: false,
    error: reason,
    tag: null,
    version: null,
    publishedAt: null,
    checkedAt: null,
    cached: false,
    isNewer: false,
    compareVersion: "",
  };
}

/**
 * The About tab's version reading: one line of state under the running version, and the
 * button that asks for it (issue #3212).
 *
 * Five states, and "never asked" is one of them — the defect this fixes was a page that
 * could not tell five releases behind from exactly current, so an unasked daemon must not
 * borrow the wording of an answered one.
 */
function VersionReading({
  reading,
  checking,
  onCheck,
  installing = false,
  installError = null,
  onInstall,
  onInstallSource,
  onApply,
  progress = null,
}: {
  reading: UpdateCheckReading | null;
  checking: boolean;
  onCheck: () => void;
  installing?: boolean;
  installError?: string | null;
  onInstall?: () => void;
  onInstallSource?: () => void;
  onApply?: () => void;
  progress?: InstallProgress | null;
}) {
  const { t } = useI18n();
  // 宿主 2026-12-23：两步 —— 下完核对过的那一份停在 "ready"，这才出现「升级到」按钮。
  const ready = progress?.phase === "ready";
  const applying = progress?.phase === "applying";
  const targetVersion = progress?.version || (reading?.version ?? "");
  // 宿主 2026-12-28：本地打包完成那一刻，日志最后一行要说清下一步点哪个按钮。
  const logLines = progress
    ? [...(progress.log || []), ...(ready ? [t("settings.updateReadyLog", { version: targetVersion })] : [])]
    : [];
  // 宿主 2026-12-25：源码编译的日志一多就把设置页撑长，刚打的「step 3/8」滚出视野。
  // 日志框固定高度，新的一行落地就滚到底。
  const logRef = useRef<HTMLDivElement>(null);
  const logCount = logLines.length;
  useEffect(() => {
    const el = logRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [logCount]);
  const state = checking
    ? "checking"
    : !reading
      ? "unasked"
      : reading.ok === false
        ? "failed"
        : reading.isNewer
          ? "newer"
          : "current";
  const text =
    state === "checking"
      ? t("settings.updateChecking")
      : state === "unasked"
        ? ""
        : state === "failed"
          ? t("settings.updateFailed", { reason: reading?.error ?? "" })
          : state === "newer"
            ? t("settings.updateNewer", {
                version: reading?.version ?? "",
                date: String(reading?.publishedAt ?? "").slice(0, 10),
              })
            : t("settings.updateCurrent", { version: reading?.version ?? "" });
  return (
    <>
      <div className="hint" data-testid="about-update" data-state={state}>
        {text}
      </div>
      {reading?.checkedAt ? (
        <div className="hint" data-testid="about-update-checked">
          {t("settings.updateCheckedAt", {
            time: new Date(reading.checkedAt * 1000).toISOString().slice(0, 16).replace("T", " "),
          })}
        </div>
      ) : null}
      {/* Host, 2026-12-16: the button had no `btn` class, so it read as another hint
          line and the host could not tell it was clickable. Every control here now
          carries the same class the rest of the settings page uses. */}
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 8 }}>
        <button
          type="button"
          className="btn"
          data-testid="settings-check-update"
          onClick={onCheck}
          disabled={checking || installing || applying}
        >
          {checking ? t("settings.updateChecking") : t("settings.updateCheckBtn")}
        </button>
        {/* 宿主 2026-12-23：先「下载」，再「升级到」——中间那一步是宿主自己的时间。 */}
        {state === "newer" && onInstall && !ready ? (
          <button
            type="button"
            className="btn btn-primary"
            data-testid="settings-install-update"
            onClick={onInstall}
            disabled={installing || checking || applying}
          >
            {t("settings.updateInstallBtn", { version: reading?.version ?? "" })}
          </button>
        ) : null}
        {/* 宿主 2026-12-24：同一个 release，也可以不下载二进制 —— 先 git 源码、更新依赖、
            本地编译成安装包。后半段（结束 EMRG、换文件、重启）与下载那条完全相同。 */}
        {state === "newer" && onInstallSource && !ready ? (
          <button
            type="button"
            className="btn"
            data-testid="settings-install-update-source"
            onClick={onInstallSource}
            disabled={installing || checking || applying}
          >
            {t("settings.updateInstallSourceBtn", { version: reading?.version ?? "" })}
          </button>
        ) : null}
        {ready && onApply ? (
          <button
            type="button"
            className="btn btn-primary"
            data-testid="settings-apply-update"
            onClick={onApply}
            disabled={applying}
          >
            {t("settings.updateApplyBtn", { version: targetVersion })}
          </button>
        ) : null}
      </div>
      {progress && logLines.length > 0 ? (
        <div className="hint" style={{ marginTop: 6 }}>
          <progress
            data-testid="about-update-progress"
            max={100}
            value={typeof progress.percent === "number" ? progress.percent : 0}
          />
          {typeof progress.percent === "number" ? (
            <span data-testid="about-update-percent"> {progress.percent}%</span>
          ) : null}
          <div className="update-log" data-testid="about-update-log" ref={logRef}>
            {logLines.map((line, i) => (
              <div key={i} data-testid="about-update-log-line">
                {line}
              </div>
            ))}
          </div>
        </div>
      ) : null}
      {installError ? (
        <div className="hint" data-testid="about-update-install-error" style={{ marginTop: 6 }}>
          {t("settings.updateInstallFailed", { reason: installError })}
        </div>
      ) : null}
    </>
  );
}

/** `2026-10-13T08:00:00.123456` → `2026-10-13 08:00`（vanilla 同款：前 16 字符，T→空格） */
export function recentTime(ts: string | undefined): string {
  return String(ts ?? "").slice(0, 16).replace("T", " ");
}

/**
 * 一行的正文。
 *
 * `work` 是持久化 task-run 记录里的那个字段（`emrg/server/scheduler.py`
 * `read_task_run_records`），也就是 cycle 自己写下的那句话。`operations` 属于
 * `~/.emrg/logs/evolution-*.json` —— 那个目录**没有写者**（issue #2187：删掉
 * `_write_evolution_log` 的同一提交 diff 自己写着 "never consumed"），所以在
 * #2188 之前帧里带的还是它；两版之间按这个顺序取，是为了这份界面在两棵树上都说得出话。
 */
export function recentText(it: RecentImprovement): string {
  if (it.work) return it.work;
  const ops = Array.isArray(it.operations) ? it.operations : [];
  return ops.join(" · ");
}

/**
 * The five sections, in the prototype's order (issue #2986).
 *
 * The page used to offer six tabs, two of them — GitHub and language — that the
 * prototype does not have. The language selector moved under *appearance*, where it
 * belongs; the GitHub connection UI lived under *about* until 0.3.106 removed it, because
 * signing in with a GitHub account is now the service's own one device-code flow and a
 * third entry point for the same act only asked the host again.
 */
const TABS: { id: SettingsTab; labelKey: string }[] = [
  { id: "model", labelKey: "settings.tabModel" },
  { id: "mcp", labelKey: "settings.tabMcp" },
  { id: "sandbox", labelKey: "settings.tabSandbox" },
  { id: "appearance", labelKey: "settings.tabAppearance" },
  { id: "shortcuts", labelKey: "settings.tabShortcuts" },
  { id: "machines", labelKey: "settings.tabMachines" },
  { id: "about", labelKey: "settings.tabAbout" },
];

/** 勾选语义：`usage` 是一个对象里的一项，不是对象本身。 */
function isChecked(entry: ConfigFieldEntry): boolean {
  if (entry.kind === "usage") {
    return Boolean((entry.value as { include_usage?: boolean } | undefined)?.include_usage);
  }
  return Boolean(entry.value);
}

/**
 * 提示里那个"默认值"取自清单，不在这里手抄——手抄的那份会和 `emrg/config.py` 漂开，而
 * `tests/test_config_field_coverage.py` 恰恰把清单钉在 dataclass 上。
 */
function defaultText(entry: ConfigFieldEntry): string {
  if (entry.kind === "usage") {
    return String(Boolean((entry.default as { include_usage?: boolean } | undefined)?.include_usage));
  }
  if (entry.kind === "bool") return String(Boolean(entry.default));
  return String(entry.default ?? "");
}

/**
 * 一个自动控件（issue #3221）：清单里的一条画成一个输入框或一个勾选，含义与默认值写在下面。
 *
 * `invalid` 非空时把拒绝原话贴在控件底下——不合法就地报错，而不是存完再看文件没动。
 */
function ConfigFieldControl({
  entry,
  invalid,
  t,
  onChange,
}: {
  entry: ConfigFieldEntry;
  invalid: string;
  t: (key: string, vars?: Record<string, string | number>) => string;
  onChange: (ipc: string, value: string | boolean) => void;
}) {
  const label = t(`settings.f.${entry.field}`);
  const hint = t(`settings.fh.${entry.field}`, { default: defaultText(entry) });
  const testId = `set-field-${entry.ipc}`;
  const refusal = invalid ? (
    <div className="settings-msg err" data-testid={`${testId}-error`}>
      {invalid}
    </div>
  ) : null;
  if (entry.kind === "bool" || entry.kind === "usage") {
    return (
      <label>
        <span style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input
            type="checkbox"
            data-testid={testId}
            checked={isChecked(entry)}
            onChange={(e) => onChange(entry.ipc, e.target.checked)}
          />
          {label}
        </span>
        <div className="hint">{hint}</div>
        {refusal}
      </label>
    );
  }
  return (
    <label>
      <span>{label}</span>
      <input
        type="text"
        data-testid={testId}
        value={String(entry.value ?? "")}
        onChange={(e) => onChange(entry.ipc, e.target.value)}
      />
      <div className="hint">{hint}</div>
      {refusal}
    </label>
  );
}

export function SettingsPanel({
  version = "",
  latestRelease = null,
  evolutionCount = null,
  onOpenSession,
  onInstallFailed,
}: SettingsPanelProps) {
  const { t } = useI18n();
  // 退出登录之后要让那道登录门重新盖上来，而 `configured` 只由启动状态写：
  // 这句 reinit 在桥的上下文里，面板自己的测试不挂 Provider，所以取不到就是 null。
  const daemon = useDaemonBridgeOptional();
  const [tab, setTab] = useState<SettingsTab>("model");
  // model tab 表单态
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [defaultName, setDefaultName] = useState("");
  const [extraModels, setExtraModels] = useState<ModelRec[]>([]);
  // 自动控件（issue #3221）：清单与现值放在一起，改一个值只替换那一条。控件是照清单画出来的，
  // 所以"加一个配置字段"等于在 JSON 里加一条，而不是在这里再加一段表单。
  const [fields, setFields] = useState<ConfigFieldEntry[]>([]);
  // MCP（宿主 2026-12-15）：这份配置在本机的 `~/.emrg/global/config.toml`，不在配置服务，
  // 所以它不走 `getSettings`/`saveSettings` 那两条通道，而是自己那两条；每次打开这一页重读，
  // 因为配置可以热改。
  const [mcpStatus, setMcpStatus] = useState<McpStatus | null>(null);
  const [mcpError, setMcpError] = useState<string>("");
  // 主进程拒绝了哪个值：拒绝原话显示在那个控件下面（验收 3：就地报错、文件不变）。
  const [badField, setBadField] = useState<{ field: string; message: string } | null>(null);
  // 主题 / GitHub 状态
  const [theme, setTheme] = useState<string>("system");
  // 语言三选里存的是哪个（""=跟随系统）。**只**给按钮的选中态用：真正的显示语言归 i18n，
  // 而「跟随系统」时生效语言可能是 zh 也可能是 en，拿生效语言画选中态会把两个都点亮（issue #3255）。
  const [lang, setLang] = useState<string>("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  // 重启守护进程（rant 2026-11-22T13:43:13）：升级提示缺席时宿主没有别的重启入口，
  // 所以这个动作住在「关于」——那正是“这台机器现在跑的是什么”的那一页。
  const [restarting, setRestarting] = useState(false);
  // 机器（宿主 2026-12-16）：本账号的全部机器，可改名、可删除（删除让那台机器的 token 失效，
  // 它重新登录就会回来）。
  const [machines, setMachines] = useState<MachineRow[] | null>(null);
  const [machinesError, setMachinesError] = useState<string | null>(null);
  const [machinesBusy, setMachinesBusy] = useState(false);
  const [editingMachine, setEditingMachine] = useState<string | null>(null);
  const [machineName, setMachineName] = useState("");
  const [machinesMsg, setMachinesMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  const [restartError, setRestartError] = useState<string | null>(null);
  // 版本读数（issue #3212）。pressReading 为 null 时用 daemon 上次的读数（prop）：
  // 刚打开的窗口不必等宿主点一下才知道有没有新版，点过的则以这次按下的答案为准。
  const [pressReading, setPressReading] = useState<UpdateCheckReading | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  // 安装（宿主 2026-12-16）：查到新版本后的「安装」按钮，以及装完后的重启提示。
  const [installingUpdate, setInstallingUpdate] = useState(false);
  const [installingSource, setInstallingSource] = useState(false);
  const [installError, setInstallError] = useState<string | null>(null);
  // Host, 2026-12-17: the download's progress, held by the main process — so switching
  // away from this page and coming back still shows the bar and the log it left behind.
  const [installProgress, setInstallProgress] = useState<InstallProgress | null>(null);
  useEffect(() => {
    const b = bridge();
    let live = true;
    void Promise.resolve(b?.updateInstallState?.())
      .then((st) => {
        if (live && st) setInstallProgress(st as InstallProgress);
      })
      .catch(() => {});
    const off = b?.onUpdateInstall?.((st) => setInstallProgress(st as InstallProgress));
    return () => {
      live = false;
      if (typeof off === "function") off();
    };
  }, []);
  // model 行内表单态（vanilla openModelForm/saveModelForm）
  const [formOpen, setFormOpen] = useState(false);
  const [editingName, setEditingName] = useState<string | null>(null);
  const [formName, setFormName] = useState("");
  const [formId, setFormId] = useState("");
  const [formVision, setFormVision] = useState(false);
  const nameRef = useRef<HTMLInputElement>(null);
  // templates tab 状态（vanilla renderTemplateList/openTemplateForm/saveTemplateForm）
  const [templates, setTemplates] = useState<TemplateRec[] | null>(null);
  const [tplFormOpen, setTplFormOpen] = useState(false);
  const [editingTpl, setEditingTpl] = useState<string | null>(null);
  const [tplBuiltinView, setTplBuiltinView] = useState(false);
  const [tplName, setTplName] = useState("");
  const [tplPrompt, setTplPrompt] = useState("");
  // about tab 状态：`recent === null` 尚未取到；`recentFailed` 是「读不到」，与
  // 「没有记录」（`recent` 为 []）是两件事，空态文案说的是后者。
  const [recent, setRecent] = useState<RecentImprovement[] | null>(null);
  const [recentFailed, setRecentFailed] = useState(false);
  // 这台机器上的配置（profile）：`null` 是「还没读到」，读失败是另一种答案——用一个空列表
  // 冒充「一个都没有」，正是把两种不同的话说成一句。
  const [profileState, setProfileState] = useState<ConfigState | null>(null);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [newProfile, setNewProfile] = useState("");
  const [profileMsg, setProfileMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  // 删除确认（lib/dialog reducer + ConfirmDialog，vanilla showConfirm 对等）
  const [dialogState, dispatch] = useReducer(dialogReducer, initialDialogState);
  // 覆盖确认的答案（askReplaceKey 的 resolve）。ConfirmDialog 的取消/ESC 只走 onDismiss，
  // 所以取消也要能从那里回到这里——否则按钮放下去了、promise 永远不落地。
  const pendingConfirm = useRef<((ok: boolean) => void) | null>(null);

  /**
   * 读这一页的值：Key、接口地址、模型、主题、语言、自动控件。
   *
   * 从挂载时的 effect 里提出来，是因为它现在有两个调用者：打开面板，以及**切换配置之后**。
   * 切换换掉的正是这一页显示的那些值，不重读就把上一个配置的 Key 当成这个配置的。
   */
  const loadSettings = useCallback(async () => {
    const b = bridge();
    if (!b?.getSettings) return;
    try {
      const s = await b.getSettings();
      setApiKey(s.apiKey || "");
      setBaseUrl(s.baseUrl || "");
      setDefaultName(s.model || "");
      setTheme(s.theme || "system");
      setLang(s.lang || "");
      setExtraModels(
        (s.modelDetails || []).map((m) => ({
          name: m.name || "",
          model: m.model && m.model !== m.name ? m.model : "",
          vision: Boolean(m.vision),
        })),
      );
      setFields(Array.isArray(s.fields) ? s.fields : []);
      applyTheme(s.theme || "system");
      // 语言持久化（rant 22:22:50）：config.toml 有 lang → 应用；""（跟随系统/旧配置）→ 不动
      if (s.lang) setLocale(s.lang as "" | Locale);
    } catch (e) {
      setMsg({ kind: "err", text: t("settings.readFailed", { msg: (e as Error).message }) });
    }
  }, [t]);

  /** 读本机的 MCP 配置：有哪些服务器、哪些默认启用、现在连没连上。 */
  const loadMcp = useCallback(async () => {
    const b = bridge();
    if (!b?.getMcp) {
      setMcpError("no_channel");
      return;
    }
    try {
      const st = await b.getMcp();
      if (!st) {
        setMcpError("no_answer");
        return;
      }
      setMcpStatus(st);
      setMcpError("");
    } catch (e) {
      setMcpError(String((e as Error)?.message || e));
    }
  }, []);

  /** 改默认启用开关。daemon 落盘并热应用，回帧是屏幕唯一的来源。 */
  const saveMcp = useCallback(
    async (patch: { enabled?: boolean; servers?: Record<string, boolean> }) => {
      const b = bridge();
      if (!b?.setMcp) {
        setMcpError("no_channel");
        return;
      }
      try {
        const st = await b.setMcp(patch);
        if (st) {
          setMcpStatus(st);
          setMcpError("");
        }
      } catch (e) {
        setMcpError(String((e as Error)?.message || e));
      }
    },
    [],
  );

  /** 读这台机器上有哪些配置、当前用哪一个。读不到是另一种答案，不画成「一个都没有」。 */
  const loadProfiles = useCallback(async () => {
    const b = bridge();
    if (!b?.configState) {
      setProfileError("no_channel");
      return;
    }
    try {
      const st = await b.configState();
      if (!st) {
        setProfileError("no_answer");
        return;
      }
      setProfileState(st);
      setProfileError(st.ok ? null : st.kind || "unknown");
    } catch (e) {
      setProfileError(String((e as Error)?.message || e));
    }
  }, []);

  // 打开 settings 面板 → 加载设置（vanilla showSettings）
  useEffect(() => {
    void loadSettings();
    void loadProfiles();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // MCP 那一页打开时才问：这一份是本机文件，改完立刻生效，读一次放缓存就会过期。
  useEffect(() => {
    if (tab === "mcp") void loadMcp();
  }, [tab, loadMcp]);

  /** 换一个配置。daemon 就地应用，界面随后把这一页的值与配置列表都重读一遍。 */
  const switchProfile = useCallback(
    async (name: string) => {
      const b = bridge();
      if (!b?.configSwitchProfile) {
        setProfileMsg({ kind: "err", text: t("settings.profileNoChannel") });
        return;
      }
      setBusy(true);
      setProfileMsg(null);
      try {
        const res = await b.configSwitchProfile({ name });
        if (!res || res.ok === false) {
          setProfileMsg({
            kind: "err",
            text: t("settings.profileSwitchFailed", { kind: (res && res.kind) || "unknown" }),
          });
          return;
        }
        setProfileMsg({ kind: "ok", text: t("settings.profileSwitched", { name: res.active || name }) });
        await loadProfiles();
        await loadSettings();
      } catch (e) {
        setProfileMsg({
          kind: "err",
          text: t("settings.profileSwitchFailed", { kind: String((e as Error)?.message || e) }),
        });
      } finally {
        setBusy(false);
      }
    },
    [loadProfiles, loadSettings, t],
  );

  /** 新建一个配置并切过去。名字留空时主进程用 `default`（服务自己的默认名）。 */
  const createProfile = useCallback(async () => {
    const b = bridge();
    if (!b?.configCreateProfile) {
      setProfileMsg({ kind: "err", text: t("settings.profileNoChannel") });
      return;
    }
    setBusy(true);
    setProfileMsg(null);
    try {
      const res = await b.configCreateProfile({ name: newProfile.trim() });
      if (!res || res.ok === false) {
        setProfileMsg({
          kind: "err",
          text: t("settings.profileCreateFailed", { kind: (res && res.kind) || "unknown" }),
        });
        return;
      }
      const made = res.active || newProfile.trim();
      setNewProfile("");
      // 「新建」敲的是账号里已有的名字时，主进程只切过去、不写任何东西（空文档会抹掉那份
      // 配置）。屏幕照实说，宿主才不会以为原来的值还在。
      setProfileMsg({
        kind: "ok",
        text:
          res.created === false
            ? t("settings.profileExisted", { name: made })
            : t("settings.profileCreated", { name: made }),
      });
      await loadProfiles();
      await loadSettings();
    } catch (e) {
      setProfileMsg({
        kind: "err",
        text: t("settings.profileCreateFailed", { kind: String((e as Error)?.message || e) }),
      });
    } finally {
      setBusy(false);
    }
  }, [loadProfiles, loadSettings, newProfile, t]);

  /** 删除一个配置（宿主 2026-12-16）：先确认，再交给主进程；服务端拒绝「正在被某台机器用着」的那一个。 */
  const deleteProfile = useCallback(
    async (name: string) => {
      const b = bridge();
      if (!b?.configDeleteProfile) {
        setProfileMsg({ kind: "err", text: t("settings.profileNoChannel") });
        return;
      }
      setBusy(true);
      setProfileMsg(null);
      try {
        const res = await b.configDeleteProfile({ name });
        if (!res || res.ok === false) {
          setProfileMsg({
            kind: "err",
            text: t("settings.profileDeleteFailed", { kind: (res && res.kind) || "unknown" }),
          });
          return;
        }
        setProfileMsg({ kind: "ok", text: t("settings.profileDeleted", { name }) });
        await loadProfiles();
      } catch (e) {
        setProfileMsg({
          kind: "err",
          text: t("settings.profileDeleteFailed", { kind: String((e as Error)?.message || e) }),
        });
      } finally {
        setBusy(false);
      }
    },
    [loadProfiles, t],
  );

  /**
   * 退出登录（宿主 2026-12-28）：服务端作废 token，这台机器忘掉登录。
   *
   * daemon 的回帧是唯一的答案：它说 ok，界面才把这一页画成未登录，并重读一次启动
   * 状态——`configured` 变成 false，登录门才会重新盖住屏幕。
   */
  const logout = useCallback(async () => {
    const b = bridge();
    if (!b?.configLogout) {
      setProfileMsg({ kind: "err", text: t("settings.profileNoChannel") });
      return;
    }
    setBusy(true);
    setProfileMsg(null);
    try {
      const res = await b.configLogout();
      if (!res || res.ok === false) {
        setProfileMsg({
          kind: "err",
          text: t("settings.logoutFailed", { kind: (res && res.kind) || "unknown" }),
        });
        return;
      }
      setProfileState({
        ok: true,
        kind: "",
        loggedIn: false,
        login: "",
        active: "",
        profiles: [],
        keyConfigured: false,
      });
      setProfileMsg({ kind: "ok", text: t("settings.logoutDone") });
      daemon?.reinit();
    } catch (e) {
      setProfileMsg({
        kind: "err",
        text: t("settings.logoutFailed", { kind: String((e as Error)?.message || e) }),
      });
    } finally {
      setBusy(false);
    }
  }, [t, daemon]);

  function requestLogout() {
    dispatch({
      type: "open-confirm",
      payload: {
        title: t("settings.logout"),
        message: t("settings.logoutConfirm"),
        okText: t("settings.logout"),
        danger: true,
        onOk: logout,
      },
    });
  }

  function requestDeleteProfile(name: string) {
    dispatch({
      type: "open-confirm",
      payload: {
        title: t("settings.profileDelete"),
        message: t("settings.profileDeleteConfirm", { name }),
        okText: t("settings.profileDelete"),
        danger: true,
        onOk: () => deleteProfile(name),
      },
    });
  }

  // templates tab 激活 → 加载类型列表（vanilla initTaskManagement 每次打开刷新）
  useEffect(() => {
    if (tab === "model") void loadTemplates();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  // about tab 激活 → 拉取「最近改进」（vanilla loadEvolutionSummary 对等）。懒加载，
  // 与 templates tab 同款：打开这一页才向 daemon 要 `evolution_summary` 帧。
  useEffect(() => {
    if (tab === "about") void loadEvolutionSummary();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  async function loadEvolutionSummary() {
    const b = bridge();
    if (!b?.evolutionSummary) return;
    try {
      const res = await b.evolutionSummary({ limit: 5 });
      setRecent(Array.isArray(res?.recent) ? res.recent : []);
      setRecentFailed(false);
    } catch {
      // 读不到 ≠ 没有。空态那句说的是「还没有改进记录」，而这里什么都没读到，
      // 两者不能共用一句文案（会让人以为演化从未发生）。
      setRecent(null);
      setRecentFailed(true);
    }
  }

  function applyTheme(mode: string) {
    const root = document.documentElement;
    if (mode === "system" || !mode) root.removeAttribute("data-theme");
    else root.setAttribute("data-theme", mode);
  }

  /** 外观偏好即点即持久化（rant 22:22:50）：theme/lang 点击 → saveSettings 落盘
   *  config.toml（重开面板/重启 GUI 不回退）。成功静默；失败显示错误消息。 */
  async function persistAppearance(patch: { theme?: string; lang?: string }) {
    const b = bridge();
    if (!b?.saveSettings) return;
    try {
      await b.saveSettings(patch);
    } catch (e: unknown) {
      setMsg({ kind: "err", text: t("settings.saveFailed", { msg: (e as Error).message }) });
    }
  }

  // ── model tab ─────────────────────────────
  function openModelForm(name: string | null, isDefault: boolean) {
    setEditingName(isDefault ? name : name);
    setFormName(name || "");
    const found = extraModels.find((m) => m.name === name);
    setFormId(found?.model && found.model !== found.name ? found.model : "");
    setFormVision(Boolean(found?.vision));
    setFormOpen(true);
    setTimeout(() => nameRef.current?.focus(), 0);
  }

  function closeModelForm() {
    setFormOpen(false);
    setEditingName(null);
    setFormName("");
    setFormId("");
    setFormVision(false);
  }

  function saveModelForm() {
    const name = formName.trim();
    if (!name) {
      setMsg({ kind: "err", text: t("dlg.nameRequiredBody") });
      return;
    }
    const modelId = formId.trim() || name;
    const vision = formVision;
    if (editingName === null) {
      // 添加新模型
      if (name === defaultName || extraModels.some((m) => m.name === name)) {
        setMsg({ kind: "err", text: t("dlg.duplicateBody") });
        return;
      }
      setExtraModels((prev) => [...prev, { name, model: modelId, vision }]);
    } else if (editingName === defaultName) {
      // 编辑默认模型：更新默认名 + 配置项
      setExtraModels((prev) => [
        ...prev.filter((m) => m.name !== editingName),
        { name, model: modelId, vision },
      ]);
      setDefaultName(name);
    } else {
      if (name === defaultName) {
        setMsg({ kind: "err", text: t("dlg.duplicateDefaultBody") });
        return;
      }
      if (name !== editingName && extraModels.some((m) => m.name === name)) {
        setMsg({ kind: "err", text: t("dlg.duplicateBody") });
        return;
      }
      setExtraModels((prev) =>
        prev.map((m) => (m.name === editingName ? { name, model: modelId, vision } : m)),
      );
    }
    closeModelForm();
  }

  function deleteModel(name: string) {
    setExtraModels((prev) => prev.filter((m) => m.name !== name));
  }

  function setDefault(name: string) {
    setDefaultName(name);
  }

  /** 改一个自动控件的值：只换那一条，并撤掉贴在它下面的旧拒绝（那句话说的是上一个值）。 */
  function setFieldValue(ipc: string, value: string | boolean) {
    setFields((prev) => prev.map((f) => (f.ipc === ipc ? { ...f, value } : f)));
    setBadField((prev) => (prev && prev.field === ipc ? null : prev));
  }

  /** 某一页的自动控件，按清单顺序；没有就什么都不画。 */
  function renderFields(tabId: string) {
    return fields
      .filter((f) => f.tab === tabId)
      .map((f) => (
        <ConfigFieldControl
          key={f.ipc}
          entry={f}
          invalid={badField && badField.field === f.ipc ? badField.message : ""}
          t={t}
          onChange={setFieldValue}
        />
      ));
  }

  async function saveSettings() {
    if (!apiKey.trim()) {
      setMsg({ kind: "err", text: t("app.authKeyRequired") });
      return;
    }
    const b = bridge();
    if (!b?.saveSettings) {
      setMsg({ kind: "ok", text: t("dlg.saved") });
      return;
    }
    setBusy(true);
    try {
      // 自动控件（issue #3221）：清单里每个值都随这次保存一起送，主进程照声明类型校验；任何
      // 一个不合法就整份不落盘，拒绝原话回到这里，显示在出错的那个控件下面。
      const auto: Record<string, unknown> = {};
      for (const f of fields) auto[f.ipc] = f.value;
      const res = (await b.saveSettings({
        apiKey: apiKey.trim(),
        baseUrl: baseUrl.trim(),
        model: defaultName,
        theme,
        models: [
          ...(defaultName && !extraModels.some((m) => m.name === defaultName)
            ? [{ name: defaultName, model: defaultName, vision: false }]
            : []),
          ...extraModels,
        ],
        ...auto,
      })) as { ok?: boolean; field?: string; message?: string } | undefined;
      if (res && res.ok === false) {
        const why = res.message || "";
        setBadField({ field: res.field || "", message: why });
        setMsg({ kind: "err", text: t("settings.fieldRefused", { msg: why }) });
        return;
      }
      setBadField(null);
      // 保存之后重读这一页：屏幕上的值就是服务端此刻持有的那份配置。少了这一步，一次写到
      // 别处、或者一次根本没发出去的保存，在界面上和成功长得一模一样——宿主 2026-12-14 报
      // 「设置了没保存住」时，他能看到的只有自己刚打的字。
      const savedTo = (res as { profile?: string } | undefined)?.profile || profileState?.active || "";
      setMsg({ kind: "ok", text: savedTo ? t("settings.savedTo", { name: savedTo }) : t("dlg.saved") });
      await loadProfiles();
      await loadSettings();
    } catch (e: unknown) {
      setMsg({ kind: "err", text: t("settings.saveFailed", { msg: (e as Error).message }) });
    } finally {
      setBusy(false);
    }
  }

  /** 重启守护进程（rant 2026-11-22T13:43:13）。成功时 GUI 会自己 relaunch，本组件随即
   *  卸载——所以 `restarting` 不在这里复位：按钮停在“正在重启”，直到窗口换掉为止。 */
  /** 读本账号的机器（设置 → 机器管理页打开时问一次）。 */
  useEffect(() => {
    if (tab !== "machines") return;
    const b = bridge();
    if (!b?.listMachines) {
      setMachinesError("no_channel");
      return;
    }
    let live = true;
    void (async () => {
      try {
        const res = await b.listMachines!();
        if (!live) return;
        if (!res) {
          setMachinesError("no_answer");
          return;
        }
        setMachines(res.machines || []);
        setMachinesError(res.error || null);
      } catch (e) {
        if (!live) return;
        setMachinesError(String((e as Error)?.message || e));
      }
    })();
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab]);

  const saveMachineName = useCallback(
    async (machineId: string) => {
      const b = bridge();
      if (!b?.renameMachine) {
        setMachinesMsg({ kind: "err", text: t("settings.machinesNoChannel") });
        return;
      }
      setMachinesBusy(true);
      setMachinesMsg(null);
      try {
        const res = await b.renameMachine({ machineId, name: machineName });
        if (!res || res.ok === false) {
          setMachinesMsg({
            kind: "err",
            text: t("settings.machinesRenameFailed", { kind: (res && (res.kind || res.error)) || "unknown" }),
          });
          return;
        }
        setMachines((rows) => (rows || []).map((r) => (r.machine_id === machineId ? { ...r, name: machineName.trim() } : r)));
        setEditingMachine(null);
      } catch (e) {
        setMachinesMsg({ kind: "err", text: t("settings.machinesRenameFailed", { kind: String((e as Error)?.message || e) }) });
      } finally {
        setMachinesBusy(false);
      }
    },
    [machineName, t],
  );

  const deleteMachine = useCallback(
    async (machineId: string) => {
      const b = bridge();
      if (!b?.deleteMachine) {
        setMachinesMsg({ kind: "err", text: t("settings.machinesNoChannel") });
        return;
      }
      setMachinesBusy(true);
      setMachinesMsg(null);
      try {
        const res = await b.deleteMachine({ machineId });
        if (!res || res.ok === false) {
          setMachinesMsg({
            kind: "err",
            text: t("settings.machinesDeleteFailed", { kind: (res && (res.kind || res.error)) || "unknown" }),
          });
          return;
        }
        setMachines((rows) => (rows || []).filter((r) => r.machine_id !== machineId));
      } catch (e) {
        setMachinesMsg({ kind: "err", text: t("settings.machinesDeleteFailed", { kind: String((e as Error)?.message || e) }) });
      } finally {
        setMachinesBusy(false);
      }
    },
    [t],
  );

  async function handleRestartDaemon() {
    const b = bridge();
    setRestartError(null);
    if (!b?.restartDaemon) {
      setRestartError(t("settings.daemonRestartUnavailable"));
      return;
    }
    setRestarting(true);
    try {
      await b.restartDaemon();
    } catch (e) {
      setRestarting(false);
      setRestartError(`${t("settings.daemonRestartFailed")}${e instanceof Error ? e.message : String(e)}`);
    }
  }

  /** 查一次远端（issue #3212）。与 `[update] enabled` 无关：那个开关管的是要不要自动装，
   *  从来不管宿主能不能知道。失败也是一种答案，所以按数据收下、照常渲染。 */
  async function handleCheckUpdate() {
    const b = bridge();
    setInstallError(null);
    if (!b?.checkUpdate) {
      setPressReading(failedReading(t("settings.updateFailedNoChannel")));
      return;
    }
    setCheckingUpdate(true);
    try {
      const answer = await b.checkUpdate();
      setPressReading(answer ?? failedReading(t("settings.updateFailedNoChannel")));
    } catch (e) {
      setPressReading(failedReading(e instanceof Error ? e.message : String(e)));
    } finally {
      setCheckingUpdate(false);
    }
  }

  /** 装新版本（宿主 2026-12-16）：主进程下载、核对 SHA-256 并安装，装完只差一次重启。
   *  `source` 为真时走同一条流程的源码分支：克隆 tag、更新依赖、本地编译出安装包。 */
  async function handleInstallUpdate(source = false) {
    const reading = pressReading ?? latestRelease;
    const b = bridge();
    setInstallError(null);
    if (!reading?.tag || !reading?.version) return;
    if (!b?.installUpdate) {
      setInstallError(t("settings.updateFailedNoChannel"));
      return;
    }
    setInstallingUpdate(true);
    setInstallingSource(source);
    // Host, 2026-12-17: this button is the download path — the session button beside it is
    // the one that opens emrg-upgrade. A download that stayed on this page shows its own
    // progress (main remembers it, so leaving and coming back still finds it).
    setInstallProgress(null);
    onInstallFailed?.(null);
    try {
      const res = await b.installUpdate(
        source
          ? { tag: reading.tag, version: reading.version, source: true }
          : { tag: reading.tag, version: reading.version },
      );
      if (!res || res.ok === false) {
        const reason = (res && res.error) || "unknown";
        setInstallError(reason);
        // The settings page is unmounted by the switch above, so the reason reaches
        // the host through the shell's banner rather than this panel's hint.
        onInstallFailed?.(t("settings.updateInstallFailed", { reason }));
        return;
      }
      // 走到这里只说明「下载好了、核对过了」——替换文件的按钮由 progress 的 ready 相位
      // 带出来，不在这里决定。
    } catch (e) {
      const reason = e instanceof Error ? e.message : String(e);
      setInstallError(reason);
      onInstallFailed?.(t("settings.updateInstallFailed", { reason }));
    } finally {
      setInstallingUpdate(false);
    }
  }

  /** 把下载好的那一份交出去（宿主 2026-12-23）：由独立进程结束 EMRG、换文件、重新启动。
   *  这个进程随后自己退出，所以成功时这里不会再收到什么，页面留在「正在交接」。 */
  async function handleApplyUpdate() {
    const b = bridge();
    setInstallError(null);
    if (!b?.applyUpdate) {
      setInstallError(t("settings.updateFailedNoChannel"));
      return;
    }
    try {
      const res = await b.applyUpdate();
      if (res && res.ok === false) {
        const reason = res.error || "unknown";
        setInstallError(reason);
        onInstallFailed?.(t("settings.updateInstallFailed", { reason }));
      }
    } catch (e) {
      const reason = e instanceof Error ? e.message : String(e);
      setInstallError(reason);
      onInstallFailed?.(t("settings.updateInstallFailed", { reason }));
    }
  }

  /** ConfirmDialog 的取消/ESC 都从这里出去，所以它也是那条 promise 的落地点。 */
  function closeConfirm() {
    const answer = pendingConfirm.current;
    pendingConfirm.current = null;
    dispatch({ type: "close-confirm" });
    answer?.(false);
  }

  // ── templates tab（自定义任务类型管理，vanilla dialogs.js 语义） ──
  async function loadTemplates() {
    const b = bridge();
    if (!b?.taskTemplateList) return;
    try {
      setTemplates(await b.taskTemplateList());
    } catch {
      setTemplates([]); // 列表加载失败 → 空态（vanilla 同款 templateEmpty 兜底）
    }
  }

  function openTplForm(tpl: TemplateRec | null) {
    setEditingTpl(tpl ? tpl.name : null);
    setTplBuiltinView(Boolean(tpl && tpl.builtin)); // 内置只读查看（隐藏保存）
    setTplName(tpl ? tpl.name : "");
    setTplPrompt(tpl ? tpl.prompt || tpl.template || "" : "");
    setTplFormOpen(true);
  }

  function closeTplForm() {
    setTplFormOpen(false);
    setEditingTpl(null);
    setTplBuiltinView(false);
    setTplName("");
    setTplPrompt("");
  }

  async function saveTplForm() {
    const name = tplName.trim();
    const prompt = tplPrompt.trim();
    if (!name || !prompt) {
      setMsg({ kind: "err", text: t("settings.templateInvalid") });
      return;
    }
    const b = bridge();
    if (!b?.taskTemplateCreate || !b?.taskTemplateUpdate) return;
    try {
      if (editingTpl === null) await b.taskTemplateCreate({ name, prompt });
      else await b.taskTemplateUpdate({ name, prompt });
      setMsg({ kind: "ok", text: t("settings.templateSaved") });
      closeTplForm();
      await loadTemplates();
    } catch (e: unknown) {
      setMsg({ kind: "err", text: t("settings.templateSaveFailed", { msg: (e as Error).message }) });
    }
  }

  function requestDeleteTpl(tpl: TemplateRec) {
    dispatch({
      type: "open-confirm",
      payload: {
        title: t("settings.templateDelete"),
        message: t("settings.templateDeleteConfirm", { name: tpl.name }),
        okText: t("settings.templateDelete"),
        danger: true,
        onOk: () => doDeleteTpl(tpl.name),
      },
    });
  }

  async function doDeleteTpl(name: string) {
    const b = bridge();
    if (!b?.taskTemplateDelete) return;
    try {
      await b.taskTemplateDelete({ name });
      setMsg({ kind: "ok", text: t("settings.templateDeleted") });
      await loadTemplates();
    } catch (e: unknown) {
      // 决策点②：被任务引用的类型 daemon 拒绝删除（错误信息含任务数）
      setMsg({ kind: "err", text: t("settings.templateDeleteFailed", { msg: (e as Error).message }) });
    }
  }

  // ── 渲染 ─────────────────────────────────
  const seen = new Set<string>([defaultName]);

  return (
    <section className="workspace-view" data-view="settings" data-testid="panel-settings">
      <div className="workspace-view-body">
        <h2 className="workspace-view-title">{t("settings.title")}</h2>
        <div className="settings-shell">
          <nav className="settings-nav" role="tablist" data-testid="settings-tabs">
            {TABS.map(({ id, labelKey }) => (
              <button
                key={id}
                type="button"
                className={`settings-nav-item${tab === id ? " active" : ""}`}
                data-settings-tab={id}
                data-testid={`settings-tab-${id}`}
                onClick={() => setTab(id)}
              >
                {t(labelKey)}
              </button>
            ))}
          </nav>
          <div className="settings-content">

        {msg && (
          <div className={`settings-msg ${msg.kind}`} data-testid="settings-msg">
            {msg.text}
          </div>
        )}

        {/* ── MCP ── */}
        {tab === "mcp" && (
          <div className="panel-tab-body" data-settings-body="mcp" data-testid="settings-body-mcp">
            <div className="settings-group" data-testid="settings-mcp">
              <div className="settings-group-title">{t("settings.mcpTitle")}</div>
              <div className="hint">{t("settings.mcpHint")}</div>
              {mcpError ? (
                <div className="hint" data-testid="settings-mcp-failed">
                  {mcpError === "no_channel"
                    ? t("settings.mcpNoChannel")
                    : t("settings.mcpLoadFailed", { msg: mcpError })}
                </div>
              ) : mcpStatus === null ? (
                <div className="hint" data-testid="settings-mcp-loading">
                  {t("settings.mcpLoading")}
                </div>
              ) : (
                <>
                  <label className="hint" style={{ display: "flex", gap: 6, marginTop: 8 }}>
                    <input
                      type="checkbox"
                      data-testid="settings-mcp-master"
                      checked={mcpStatus.enabled}
                      onChange={(e) => void saveMcp({ enabled: e.target.checked })}
                    />
                    {t("settings.mcpMaster")}
                  </label>
                  {mcpStatus.servers.length === 0 ? (
                    <div className="hint" data-testid="settings-mcp-empty">
                      {t("settings.mcpEmpty")}
                    </div>
                  ) : (
                    mcpStatus.servers.map((s) => (
                      <label
                        key={s.name}
                        className="hint"
                        style={{ display: "flex", gap: 6, marginTop: 6, alignItems: "center" }}
                        data-testid={`settings-mcp-row-${s.name}`}
                      >
                        <input
                          type="checkbox"
                          data-testid={`settings-mcp-toggle-${s.name}`}
                          checked={Boolean(s.enabled)}
                          disabled={!mcpStatus.enabled}
                          onChange={(e) =>
                            void saveMcp({ servers: { [s.name]: e.target.checked } })
                          }
                        />
                        <span>{s.name}</span>
                        <span className="hint" data-testid={`settings-mcp-state-${s.name}`}>
                          {t("settings.mcpState", {
                            state: s.state || "unknown",
                            n: String((s.tools || []).length),
                          })}
                        </span>
                      </label>
                    ))
                  )}
                </>
              )}
            </div>
          </div>
        )}

        {/* ── 模型服务 ── */}
        {tab === "model" && (
          <div className="panel-tab-body" data-settings-body="model" data-testid="settings-body-model">
            {/* 这台机器一次用一个配置（profile）。登录卡走完第二步之后，这里是唯一的入口：
                0.3.105 之前设置里一处也没有，换配置只能改文件。 */}
            <div className="settings-group" data-testid="settings-profiles">
              <div className="settings-group-title">{t("settings.profileTitle")}</div>
              {profileError ? (
                <div className="hint" data-testid="settings-profiles-failed">
                  {profileError === "no_channel"
                    ? t("settings.profileNoChannel")
                    : t("settings.profileFailed", { kind: profileError })}
                </div>
              ) : profileState === null ? (
                <div className="hint" data-testid="settings-profiles-loading">
                  {t("settings.profileLoading")}
                </div>
              ) : !profileState.loggedIn ? (
                <div className="hint" data-testid="settings-profiles-loggedout">
                  {t("settings.profileNotLoggedIn")}
                </div>
              ) : (
                <>
                  <div className="hint" data-testid="settings-profile-active">
                    {t("settings.profileActive", {
                      name: profileState.active || t("dlg.notConfigured"),
                    })}
                  </div>
                  <div className="hint" style={{ marginTop: 4 }}>
                    {t("settings.profileHint")}
                  </div>
                  <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 8 }}>
                    {profileState.profiles.length === 0 ? (
                      <div className="hint" data-testid="settings-profiles-empty">
                        {t("settings.profileNone")}
                      </div>
                    ) : (
                      profileState.profiles.map((p) => (
                        <span key={p.name} style={{ display: "inline-flex", gap: 4 }}>
                          <button
                            type="button"
                            className={`btn${p.name === profileState.active ? " btn-primary" : ""}`}
                            data-testid={`settings-profile-${p.name}`}
                            disabled={busy || p.name === profileState.active}
                            onClick={() => void switchProfile(p.name)}
                          >
                            {p.name}
                          </button>
                          {p.name !== profileState.active ? (
                            <button
                              type="button"
                              className="btn btn-ghost"
                              data-testid={`settings-profile-delete-${p.name}`}
                              title={t("settings.profileDelete")}
                              disabled={busy}
                              onClick={() => requestDeleteProfile(p.name)}
                            >
                              ✕
                            </button>
                          ) : null}
                        </span>
                      ))
                    )}
                  </div>
                  <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
                    <input
                      type="text"
                      data-testid="settings-profile-new"
                      aria-label={t("settings.profileNewName")}
                      placeholder={t("settings.profileCreatePlaceholder")}
                      value={newProfile}
                      onChange={(e) => setNewProfile(e.target.value)}
                    />
                    <button
                      type="button"
                      className="btn"
                      data-testid="settings-profile-create"
                      disabled={busy}
                      onClick={() => void createProfile()}
                    >
                      {t("settings.profileCreate")}
                    </button>
                  </div>
                  <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
                    {/* 宿主 2026-12-28：「ermg gui 需要支持退出登录」。 */}
                    <button
                      type="button"
                      className="btn btn-ghost"
                      data-testid="settings-logout"
                      disabled={busy}
                      onClick={() => requestLogout()}
                    >
                      {t("settings.logout")}
                    </button>
                  </div>
                </>
              )}
              {profileMsg ? (
                <div
                  className={`settings-msg ${profileMsg.kind}`}
                  data-testid="settings-profile-msg"
                  style={{ marginTop: 6 }}
                >
                  {profileMsg.text}
                </div>
              ) : null}
            </div>
            <div className="settings-group">
              {/* 「用 GitHub 登录」那块（aitokenpool）在 0.3.106 删了：登录只有服务自己那一条
                  设备码流程，配置里的 Key 与服务地址由它带下来，这一页只负责改值。 */}
              <div className="settings-group-title">{t("settings.groupModel")}</div>
              <label>
                <span>{t("settings.apiKey")}</span>
                <input
                  type="password"
                  data-testid="set-api-key"
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                />
              </label>
              <label>
                <span>{t("settings.baseUrl")}</span>
                <input
                  type="text"
                  data-testid="set-base-url"
                  placeholder="https://api.deepseek.com"
                  value={baseUrl}
                  onChange={(e) => setBaseUrl(e.target.value)}
                />
              </label>
              {/* 模型页的高级参数（issue #3221）：九项 [llm] 字段本来只能改文件 */}
              {fields.some((f) => f.tab === "model") && (
                <>
                  <div
                    className="settings-group-title"
                    style={{ marginTop: 14 }}
                    data-testid="settings-group-llm-advanced"
                  >
                    {t("settings.groupAdvanced")}
                  </div>
                  {renderFields("model")}
                </>
              )}
              <div className="settings-group-title" style={{ marginTop: 14 }}>
                {t("settings.availableModels")}
              </div>
              <div className="model-list" data-testid="model-list">
                {/* 默认行 */}
                <ModelItem
                  name={defaultName || t("dlg.notConfigured")}
                  isDefault
                  vision={extraModels.find((m) => m.name === defaultName)?.vision ?? false}
                  modelId={extraModels.find((m) => m.name === defaultName)?.model ?? ""}
                  t={t}
                  onEdit={() => openModelForm(defaultName, true)}
                />
                {/* 额外模型行（去重） */}
                {extraModels.map((m) => {
                  if (seen.has(m.name)) return null;
                  seen.add(m.name);
                  return (
                    <ModelItem
                      key={m.name}
                      name={m.name}
                      isDefault={false}
                      vision={m.vision}
                      modelId={m.model}
                      t={t}
                      onSetDefault={() => setDefault(m.name)}
                      onEdit={() => openModelForm(m.name, false)}
                      onDelete={() => deleteModel(m.name)}
                    />
                  );
                })}
                {extraModels.filter((m) => m.name !== defaultName).length === 0 && (
                  <div className="model-list-empty">{t("dlg.noOtherModels")}</div>
                )}
              </div>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ width: "100%", marginTop: 6 }}
                data-testid="add-model-btn"
                onClick={() => openModelForm(null, false)}
              >
                {t("settings.addModel")}
              </button>
              {formOpen && (
                <div className="model-form" data-testid="model-form">
                  <div className="model-form-row">
                    <label className="model-form-label">
                      {t("settings.name")}
                      <input
                        ref={nameRef}
                        type="text"
                        data-testid="model-form-name"
                        placeholder={t("settings.modelNamePlaceholder")}
                        maxLength={40}
                        value={formName}
                        onChange={(e) => setFormName(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") { e.preventDefault(); saveModelForm(); }
                          else if (e.key === "Escape") { e.preventDefault(); closeModelForm(); }
                        }}
                      />
                    </label>
                    <label className="model-form-label">
                      {t("settings.modelId")}
                      <input
                        type="text"
                        data-testid="model-form-id"
                        placeholder={t("settings.modelIdPlaceholder")}
                        maxLength={60}
                        value={formId}
                        onChange={(e) => setFormId(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") { e.preventDefault(); saveModelForm(); }
                          else if (e.key === "Escape") { e.preventDefault(); closeModelForm(); }
                        }}
                      />
                    </label>
                  </div>
                  <div className="model-form-footer">
                    <label className="model-form-vision">
                      <input
                        type="checkbox"
                        data-testid="model-form-vision"
                        checked={formVision}
                        onChange={(e) => setFormVision(e.target.checked)}
                      />{" "}
                      <span>{t("settings.vision")}</span>
                    </label>
                    <div style={{ display: "flex", gap: 8, marginLeft: "auto" }}>
                      <button type="button" className="btn btn-ghost" style={{ padding: "6px 12px", minHeight: 30 }} onClick={closeModelForm}>
                        {t("settings.cancel")}
                      </button>
                      <button type="button" className="btn btn-primary" style={{ padding: "6px 12px", minHeight: 30 }} data-testid="model-form-save" onClick={saveModelForm}>
                        {t("settings.saveModel")}
                      </button>
                    </div>
                  </div>
                </div>
              )}
              <div className="hint" style={{ marginTop: 8 }}>{t("settings.defaultHint")}</div>
            </div>
          </div>
        )}

        {/* ── 外观 ── */}
        {tab === "appearance" && (
          <div className="panel-tab-body" data-settings-body="appearance" data-testid="settings-body-appearance">
            <div className="settings-group">
              <label>
                <span>{t("settings.theme")}</span>
                <div className="theme-options" data-testid="theme-options">
                  {(["light", "dark", "system"] as const).map((m) => (
                    <button
                      key={m}
                      type="button"
                      className={`theme-option${theme === m ? " active" : ""}`}
                      data-theme={m}
                      data-testid={`theme-${m}`}
                      onClick={() => {
                        setTheme(m);
                        applyTheme(m);
                        void persistAppearance({ theme: m });
                      }}
                    >
                      {t(`settings.theme${m[0].toUpperCase()}${m.slice(1)}`)}
                    </button>
                  ))}
                </div>
              </label>
            </div>
          </div>
        )}

        {/* ── 语言 ── */}
        {tab === "appearance" && (
          <div className="panel-tab-body" data-settings-body="language" data-testid="settings-body-language">
            <div className="settings-group">
              <label>
                <span>{t("settings.groupLanguage")}</span>
                <div className="theme-options" data-testid="lang-options">
                  {(["", "zh", "en"] as const).map((loc) => (
                    <button
                      key={loc || "system"}
                      type="button"
                      className={`theme-option${lang === loc ? " active" : ""}`}
                      data-lang={loc}
                      data-testid={`lang-${loc || "system"}`}
                      onClick={() => {
                        setLang(loc);
                        setLocale(loc);
                        void persistAppearance({ lang: loc });
                      }}
                    >
                      {t(
                        loc === "" ? "settings.langFollowSystem" : loc === "zh" ? "settings.langZh" : "settings.langEn",
                      )}
                    </button>
                  ))}
                </div>
              </label>
            </div>
          </div>
        )}

        {/* ── 机器管理（宿主 2026-12-28：单独一页，不放在关于里） ── */}
        {tab === "machines" && (
          <div className="panel-tab-body" data-settings-body="machines" data-testid="settings-body-machines">
            <div className="settings-group" data-testid="settings-machines">
              <div className="settings-group-title">{t("settings.machinesTitle")}</div>
              <div className="hint">{t("settings.machinesHint")}</div>
              {machinesError === "no_channel" ? (
                <div className="machines-empty hint" data-testid="settings-machines-nochannel">
                  {t("settings.machinesNoChannel")}
                </div>
              ) : machinesError === "not_logged_in" ? (
                <div className="machines-empty hint" data-testid="settings-machines-loggedout">
                  {t("settings.machinesNotLoggedIn")}
                </div>
              ) : machinesError ? (
                <div className="machines-empty hint" data-testid="settings-machines-failed">
                  {t("settings.machinesFailed", { kind: machinesError })}
                </div>
              ) : machines === null ? (
                <div className="machines-empty hint" data-testid="settings-machines-loading">
                  {t("settings.machinesLoading")}
                </div>
              ) : machines.length === 0 ? (
                <div className="machines-empty hint" data-testid="settings-machines-empty">
                  {t("settings.machinesEmpty")}
                </div>
              ) : (
                <div className="machines-list">
                  {machines.map((m) => (
                    <div
                      key={m.machine_id}
                      className="machine-card"
                      data-testid={`settings-machine-${m.machine_id}`}
                    >
                      <div className="machine-main">
                        <div className="machine-head">
                          <span
                            className="machine-name"
                            data-testid={`settings-machine-label-${m.machine_id}`}
                          >
                            {m.name || m.machine_id.slice(0, 8)}
                          </span>
                          <span
                            className={`machine-status ${m.online ? "online" : "offline"}`}
                            data-testid={`settings-machine-status-${m.machine_id}`}
                          >
                            <span className="machine-dot" aria-hidden="true" />
                            {m.online ? t("settings.machinesOnline") : t("settings.machinesOffline")}
                          </span>
                          {m.this_machine ? (
                            <span className="machine-badge">{t("settings.machinesThisMachine")}</span>
                          ) : null}
                        </div>
                        {/* Host, 2026-12-16: the name alone does not say which machine it
                            is — the id is what the session list and the relay name it by. */}
                        <span className="machine-id" data-testid={`settings-machine-id-${m.machine_id}`}>
                          {m.machine_id}
                        </span>
                      </div>
                      {editingMachine === m.machine_id ? (
                        <div className="machine-actions machine-editing">
                          <input
                            type="text"
                            data-testid={`settings-machine-name-${m.machine_id}`}
                            aria-label={t("settings.machinesName")}
                            placeholder={t("settings.machinesNamePlaceholder")}
                            value={machineName}
                            onChange={(e) => setMachineName(e.target.value)}
                          />
                          <button
                            type="button"
                            className="btn btn-primary"
                            data-testid={`settings-machine-save-${m.machine_id}`}
                            disabled={machinesBusy}
                            onClick={() => void saveMachineName(m.machine_id)}
                          >
                            {t("settings.machinesSave")}
                          </button>
                          <button
                            type="button"
                            className="btn btn-ghost"
                            data-testid={`settings-machine-cancel-${m.machine_id}`}
                            disabled={machinesBusy}
                            onClick={() => setEditingMachine(null)}
                          >
                            {t("settings.machinesCancel")}
                          </button>
                        </div>
                      ) : (
                        <div className="machine-actions">
                          <button
                            type="button"
                            className="btn"
                            data-testid={`settings-machine-rename-${m.machine_id}`}
                            disabled={machinesBusy}
                            onClick={() => {
                              setEditingMachine(m.machine_id);
                              setMachineName(m.name || "");
                            }}
                          >
                            {t("settings.machinesRename")}
                          </button>
                          <button
                            type="button"
                            className="btn machine-delete"
                            data-testid={`settings-machine-delete-${m.machine_id}`}
                            disabled={machinesBusy}
                            onClick={() => void deleteMachine(m.machine_id)}
                          >
                            {t("settings.machinesDelete")}
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
              {machinesMsg ? (
                <div
                  className={`settings-msg ${machinesMsg.kind}`}
                  data-testid="settings-machines-msg"
                  style={{ marginTop: 6 }}
                >
                  {machinesMsg.text}
                </div>
              ) : null}
            </div>
          </div>
        )}

        {/* ── 关于 ── */}
        {tab === "about" && (
          <div className="panel-tab-body" data-settings-body="about" data-testid="settings-body-about">
            <div className="settings-group">
              <div className="about-box">
                {/* 两句读数各有一个来源，也都可能没有来源：`version` 是 daemon 的 pong
                    报的进程版本，`evolutionCount` 是同一个 pong 报的次数。没登录、断线或
                    pong 还没到时它们是 "" 和 null——那时这里就不写，而不是拿 "0.2.8" 和
                    0 顶上（那样界面会显示一个从没人量过的版本号和次数）。 */}
                <div className="about-line" data-testid="about-line">
                  EMRG
                  {version ? <span> v{version}</span> : null}
                  {evolutionCount === null ? null : (
                    <span>
                      {" · "}🌱 {t("copy.growthCountPrefix")} {evolutionCount} {t("copy.times")}
                    </span>
                  )}
                </div>
                <div className="hint" style={{ marginTop: 6 }}>{t("settings.aboutDesc")}</div>
              </div>
            </div>
            <div className="settings-group">
              <div className="settings-group-title">{t("settings.updateTitle")}</div>
              <VersionReading
                reading={pressReading ?? latestRelease}
                checking={checkingUpdate}
                onCheck={() => void handleCheckUpdate()}
                installing={installingUpdate}
                installError={installError}
                onInstall={() => void handleInstallUpdate()}
                onInstallSource={() => void handleInstallUpdate(true)}
                onApply={() => void handleApplyUpdate()}
                progress={installProgress ?? (installingUpdate ? { log: [installingSource ? t("settings.updateBuildingSource", { version: (pressReading ?? latestRelease)?.version ?? "" }) : t("settings.updateInstalling", { version: (pressReading ?? latestRelease)?.version ?? "" })] } : null)}
              />
            </div>
            <div className="settings-group">
              <div className="settings-group-title">{t("settings.daemonTitle")}</div>
              <div className="hint">{t("settings.daemonRestartDesc")}</div>
              <button
                type="button"
                className="btn"
                data-testid="settings-restart-daemon"
                onClick={() => void handleRestartDaemon()}
                disabled={restarting}
              >
                {restarting ? t("settings.daemonRestarting") : t("settings.daemonRestartBtn")}
              </button>
              {restartError ? (
                <div className="hint" data-testid="settings-restart-error">
                  {restartError}
                </div>
              ) : null}
            </div>
            <div className="settings-group">
              <div className="settings-group-title">{t("settings.recentTitle")}</div>
              <div className="about-recent" data-testid="about-recent">
                {recentFailed ? (
                  <div className="about-recent-item" data-testid="about-recent-failed">
                    {t("settings.recentFailed")}
                  </div>
                ) : (
                  recent?.map((it, i) => (
                    <div
                      className="about-recent-item"
                      data-testid="about-recent-item"
                      key={`${it.timestamp ?? ""}-${i}`}
                    >
                      <span className="about-recent-time">{recentTime(it.timestamp)}</span>
                      <span>{recentText(it)}</span>
                    </div>
                  ))
                )}
                {!recentFailed && recent?.length === 0 && (
                  <div className="about-recent-item" data-testid="about-recent-empty">
                    {t("app.noImprovements")}
                  </div>
                )}
              </div>
            </div>
          </div>
        )}

        {/* ── 自定义类型（task templates，vanilla renderTemplateList 对等） ── */}
        {tab === "model" && (
          <div className="panel-tab-body" data-settings-body="templates" data-testid="settings-body-templates">
            <div className="settings-group">
              <div className="settings-group-title">{t("settings.taskTemplates")}</div>
              <div className="task-list" data-testid="template-list">
                {!templates || templates.length === 0 ? (
                  <div className="task-empty" data-testid="template-empty">{t("settings.templateEmpty")}</div>
                ) : (
                  templates.map((tpl) => {
                    const body = tpl.prompt || tpl.template || "";
                    return (
                      <div className="task-row" key={tpl.name} data-testid="template-row">
                        <span className="task-name">{tpl.name}</span>
                        <span className="task-badge">{tpl.builtin ? t("settings.taskBuiltin") : t("settings.taskCustom")}</span>
                        <span className="task-hint">{body.length > 60 ? `${body.slice(0, 60)}…` : body}</span>
                        <span className="task-actions">
                          <button type="button" className="model-action-btn" data-testid={`template-view-${tpl.name}`} onClick={() => openTplForm(tpl)}>
                            {t("settings.templateView")}
                          </button>
                          {!tpl.builtin && (
                            <>
                              <button type="button" className="model-action-btn" data-testid={`template-edit-${tpl.name}`} onClick={() => openTplForm(tpl)}>
                                {t("settings.templateEdit")}
                              </button>
                              <button type="button" className="model-action-btn danger" data-testid={`template-delete-${tpl.name}`} onClick={() => requestDeleteTpl(tpl)}>
                                {t("settings.templateDelete")}
                              </button>
                            </>
                          )}
                        </span>
                      </div>
                    );
                  })
                )}
              </div>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ width: "100%", marginTop: 6 }}
                data-testid="add-template-btn"
                onClick={() => openTplForm(null)}
              >
                {t("settings.templateAdd")}
              </button>
              {tplFormOpen && (
                <div className="model-form" data-testid="template-form">
                  <div className="model-form-row">
                    <label className="model-form-label">
                      {t("settings.templateName")}
                      <input
                        type="text"
                        data-testid="template-form-name"
                        maxLength={40}
                        disabled={editingTpl !== null} // daemon 以 name 定位 → 不可改名
                        value={tplName}
                        onChange={(e) => setTplName(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") { e.preventDefault(); saveTplForm(); }
                          else if (e.key === "Escape") { e.preventDefault(); closeTplForm(); }
                        }}
                      />
                    </label>
                  </div>
                  <label className="model-form-label">
                    {t("settings.templatePrompt")}
                    {/* vanilla 无 monaco 时回退轻量 shim（读写 .value）——textarea 即等价物 */}
                    <textarea
                      rows={6}
                      data-testid="template-form-prompt"
                      value={tplPrompt}
                      onChange={(e) => setTplPrompt(e.target.value)}
                    />
                  </label>
                  <div className="model-form-footer">
                    <div style={{ display: "flex", gap: 8, marginLeft: "auto" }}>
                      <button type="button" className="btn btn-ghost" style={{ padding: "6px 12px", minHeight: 30 }} onClick={closeTplForm}>
                        {t("settings.cancel")}
                      </button>
                      {!tplBuiltinView && (
                        <button type="button" className="btn btn-primary" style={{ padding: "6px 12px", minHeight: 30 }} data-testid="template-form-save" onClick={saveTplForm}>
                          {t("settings.templateSave")}
                        </button>
                      )}
                    </div>
                  </div>
                </div>
              )}
            </div>
          </div>
        )}

            {/* ── 沙箱与权限 ── */}
            {tab === "sandbox" && (
              <div className="panel-tab-body" data-settings-body="sandbox" data-testid="settings-body-sandbox">
                <div className="settings-group">
                  <div className="settings-group-title">{t("settings.sandboxTitle")}</div>
                  <div className="hint" data-testid="settings-sandbox-hint">
                    {t("settings.sandboxBody")}
                  </div>
                  {/* 这一页原本一个控件都没有（issue #3221）：[sandbox] pwsh_path 落在这里 */}
                  {renderFields("sandbox")}
                </div>
              </div>
            )}

            {/* ── 快捷键 ── */}
            {tab === "shortcuts" && (
              <div className="panel-tab-body" data-settings-body="shortcuts" data-testid="settings-body-shortcuts">
                <div className="settings-group">
                  <div className="settings-group-title">{t("settings.shortcutsTitle")}</div>
                  <div className="task-list" data-testid="shortcut-list">
                    <div className="task-row">
                      <span className="task-name">↑</span>
                      <span className="task-hint">{t("settings.shortcutRecall")}</span>
                    </div>
                    <div className="task-row">
                      <span className="task-name">Esc</span>
                      <span className="task-hint">{t("settings.shortcutInterrupt")}</span>
                    </div>
                    <div className="task-row" data-testid="shortcut-newline">
                      <span className="task-name">Shift+Enter / Option+Enter</span>
                      <span className="task-hint">{t("settings.shortcutNewline")}</span>
                    </div>
                  </div>
                </div>
              </div>
            )}
          </div>
        </div>

        <div className="panel-actions" style={{ display: "flex", gap: 8, justifyContent: "flex-end", marginTop: 12 }}>
          <button type="button" className="btn btn-primary" data-testid="settings-save" disabled={busy} onClick={saveSettings}>
            {t("settings.save")}
          </button>
        </div>
      </div>
      <ConfirmDialog request={dialogState.confirm} onDismiss={closeConfirm} />
    </section>
  );
}

/** 模型行（vanilla renderModelItem 对等） */
function ModelItem({
  name,
  isDefault,
  vision,
  modelId,
  t,
  onSetDefault,
  onEdit,
  onDelete,
}: {
  name: string;
  isDefault: boolean;
  vision: boolean;
  modelId: string;
  t: (k: string, v?: Record<string, unknown>) => string;
  onSetDefault?: () => void;
  onEdit: () => void;
  onDelete?: () => void;
}) {
  return (
    <div className={`model-item${isDefault ? " default" : ""}`} data-testid="model-item">
      <button
        type="button"
        className={`model-radio${isDefault ? " checked" : ""}`}
        title={isDefault ? t("dlg.currentDefault") : t("dlg.setDefault")}
        data-testid={isDefault ? "model-radio-default" : "model-radio"}
        onClick={() => !isDefault && onSetDefault?.()}
      >
        {isDefault ? "●" : "○"}
      </button>
      <span className="model-name">
        {name}
        {isDefault && <span className="model-badge">{t("dlg.defaultBadge")}</span>}
      </span>
      {modelId && modelId !== name && <span className="model-id">{modelId}</span>}
      {vision && <span className="model-vision">{t("dlg.supportsImages")}</span>}
      <span className="model-actions">
        <button type="button" className="model-action-btn" title={t("dlg.edit")} onClick={onEdit}>
          {t("dlg.edit")}
        </button>
        {!isDefault && onDelete && (
          <button type="button" className="model-action-btn danger" title={t("dlg.delete")} onClick={onDelete}>
            {t("dlg.delete")}
          </button>
        )}
      </span>
    </div>
  );
}
