import { useEffect, useReducer, useRef, useState } from "react";
import { useI18n, setLocale, type Locale } from "../lib/i18n";
import { dialogReducer, initialDialogState, type ConfirmRequest } from "../lib/dialog";
import { ConfirmDialog } from "./ConfirmDialog";
import { GithubDeviceDialog } from "./GithubDeviceDialog";
import { AtpLoginDialog } from "./AtpLoginDialog";
import type { UpdateCheckReading } from "../lib/daemonBridge";

/**
 * SettingsPanel — Batch 5 slice 6：设置面板接线（vanilla dialogs.js showSettings/
 * saveSettings/renderModelList 语义；类名与 vanilla CSS 一致：.panel-tabs/.panel-tab/
 * .panel-tab-body/.settings-group/.model-item/.model-form/.theme-options）。
 *
 * - 数据经 window.emrg 加载（getSettings/saveSettings/githubStatus/githubConnect/
 *   githubDisconnect）；window.emrg 缺失（jsdom / 未接 preload）时降级为表单直显、
 *   保存 no-op —— 与 DialogHost 同款降级策略。
 * - 五个 tab：模型服务 / GitHub / 外观 / 语言 / 关于；model tab 支持
 *   默认模型 + [[llm.models]] 增删改设默认（vanilla renderModelList/saveModelForm 对等）。
 * - 主题三选（vanilla applyTheme 对等：data-theme attr）；语言选择（i18n setLocale）。
 */
export type SettingsTab = "model" | "sandbox" | "appearance" | "shortcuts" | "about";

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

interface DeviceFlow {
  open: boolean;
  code: string | null;
  url: string | null;
  waiting: boolean;
  error: string | null;
}

/** aitokenpool 登录对话框的状态（issue #2774）：轮询间隔由服务端给，所以它在这里。 */
interface AtpFlow {
  open: boolean;
  code: string | null;
  url: string | null;
  waiting: boolean;
  error: string | null;
  deviceCode: string;
  interval: number;
}

/** one row of the daemon's `recent` list (`evolution_summary`) */
export interface RecentImprovement {
  timestamp?: string;
  task?: string;
  work?: string;
  operations?: string[];
}

/** device flow 轮询间隔（daemon 侧 gh 进程 300s 超时会自行退出） */
export const DEVICE_POLL_MS = 2000;

/** SettingsPanel 用到的 preload 桥方法（与 preload.js 通道对齐） */
interface EmrgBridge {
  getSettings(): Promise<GetSettingsResult>;
  saveSettings(cfg: unknown): Promise<unknown>;
  githubStatus(): Promise<{ authenticated?: boolean; user?: string | null }>;
  githubConnect(p: { token: string }): Promise<{ ok?: boolean; user?: string; error?: string }>;
  githubConnectWeb(): Promise<{ ok?: boolean; code?: string | null; url?: string | null; user?: string | null; error?: string | null }>;
  githubDisconnect(): Promise<unknown>;
  /** issue #2774：服务地址有几处由 main 说，界面不另存一份常量。 */
  atpBases?(): Promise<{ default?: string; alternatives?: string[] }>;
  atpDeviceStart?(p: { base: string }): Promise<{
    ok?: boolean;
    deviceCode?: string;
    userCode?: string;
    verificationUri?: string;
    expiresIn?: number;
    interval?: number;
    error?: string;
    status?: number;
  }>;
  atpDevicePoll?(p: { base: string; deviceCode: string; currentInterval: number }): Promise<{
    status?: string;
    apiKey?: string;
    login?: string;
    interval?: number;
    httpStatus?: number;
  }>;
  atpApply?(p: { base: string; apiKey: string }): Promise<{
    ok?: boolean;
    model?: string;
    contextWindow?: number | null;
    baseUrl?: string;
    error?: string;
    status?: number;
    unreachable?: boolean;
  }>;
  openExternal(p: { url: string }): Promise<unknown>;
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
  /**
   * Ask the daemon once whether a newer release exists (issue #3212).
   *
   * A failed check is an answer, not an exception: "could not reach the releases endpoint"
   * is something the page shows beside the running version, so it comes back as a reading
   * with `ok: false` and a reason. Only a broken channel throws.
   */
  checkUpdate?(): Promise<UpdateCheckReading | null>;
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
}: {
  reading: UpdateCheckReading | null;
  checking: boolean;
  onCheck: () => void;
}) {
  const { t } = useI18n();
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
        ? t("settings.updateNotChecked")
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
      <button
        type="button"
        data-testid="settings-check-update"
        onClick={onCheck}
        disabled={checking}
      >
        {checking ? t("settings.updateChecking") : t("settings.updateCheckBtn")}
      </button>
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
 * prototype does not have. Dropping them outright would have removed a reachable
 * feature, so the connection UI moved under *about* and the language selector under
 * *appearance*, where both belong; what the prototype fixes is the tab names the host
 * navigates by, and those are now exactly these five.
 */
const TABS: { id: SettingsTab; labelKey: string }[] = [
  { id: "model", labelKey: "settings.tabModel" },
  { id: "sandbox", labelKey: "settings.tabSandbox" },
  { id: "appearance", labelKey: "settings.tabAppearance" },
  { id: "shortcuts", labelKey: "settings.tabShortcuts" },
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
}: SettingsPanelProps) {
  const { t } = useI18n();
  const [tab, setTab] = useState<SettingsTab>("model");
  // model tab 表单态
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [defaultName, setDefaultName] = useState("");
  const [extraModels, setExtraModels] = useState<ModelRec[]>([]);
  // 自动控件（issue #3221）：清单与现值放在一起，改一个值只替换那一条。控件是照清单画出来的，
  // 所以"加一个配置字段"等于在 JSON 里加一条，而不是在这里再加一段表单。
  const [fields, setFields] = useState<ConfigFieldEntry[]>([]);
  // 主进程拒绝了哪个值：拒绝原话显示在那个控件下面（验收 3：就地报错、文件不变）。
  const [badField, setBadField] = useState<{ field: string; message: string } | null>(null);
  // 主题 / GitHub 状态
  const [theme, setTheme] = useState<string>("system");
  // 语言三选里存的是哪个（""=跟随系统）。**只**给按钮的选中态用：真正的显示语言归 i18n，
  // 而「跟随系统」时生效语言可能是 zh 也可能是 en，拿生效语言画选中态会把两个都点亮（issue #3255）。
  const [lang, setLang] = useState<string>("");
  const [github, setGithub] = useState<{ authenticated: boolean; user: string | null } | null>(null);
  const [githubToken, setGithubToken] = useState("");
  const [device, setDevice] = useState<DeviceFlow | null>(null);
  // aitokenpool 账号（issue #2774）：atpBase 从 main 的地址表来，atp 是对话框状态
  const [atpBase, setAtpBase] = useState("");
  const [atpBases, setAtpBases] = useState<string[]>([]);
  const [atp, setAtp] = useState<AtpFlow | null>(null);
  // 覆盖确认的答案（askReplaceKey 的 resolve）。ConfirmDialog 的取消/ESC 只走 onDismiss，
  // 所以取消也要能从那里回到这里——否则按钮放下去了、promise 永远不落地。
  const pendingConfirm = useRef<((ok: boolean) => void) | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "ok" | "err"; text: string } | null>(null);
  // 重启守护进程（rant 2026-11-22T13:43:13）：升级提示缺席时宿主没有别的重启入口，
  // 所以这个动作住在「关于」——那正是“这台机器现在跑的是什么”的那一页。
  const [restarting, setRestarting] = useState(false);
  const [restartError, setRestartError] = useState<string | null>(null);
  // 版本读数（issue #3212）。pressReading 为 null 时用 daemon 上次的读数（prop）：
  // 刚打开的窗口不必等宿主点一下才知道有没有新版，点过的则以这次按下的答案为准。
  const [pressReading, setPressReading] = useState<UpdateCheckReading | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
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
  // 删除确认（lib/dialog reducer + ConfirmDialog，vanilla showConfirm 对等）
  const [dialogState, dispatch] = useReducer(dialogReducer, initialDialogState);

  // 打开 settings 面板 → 加载设置（vanilla showSettings）
  useEffect(() => {
    const b = bridge();
    if (!b?.getSettings) return;
    b.getSettings()
      .then((s) => {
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
      })
      .catch((e: Error) => setMsg({ kind: "err", text: t("settings.readFailed", { msg: e.message }) }));
    void refreshGithubStatus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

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

  async function refreshGithubStatus() {
    const b = bridge();
    if (!b?.githubStatus) return;
    try {
      const s = await b.githubStatus();
      setGithub({ authenticated: Boolean(s.authenticated), user: s.user || null });
    } catch {
      setGithub({ authenticated: false, user: null });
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
      setMsg({ kind: "ok", text: t("dlg.saved") });
    } catch (e: unknown) {
      setMsg({ kind: "err", text: t("settings.saveFailed", { msg: (e as Error).message }) });
    } finally {
      setBusy(false);
    }
  }

  // ── github tab ────────────────────────────
  async function connectGithub() {
    const b = bridge();
    if (!b?.githubConnect) return;
    setBusy(true);
    try {
      const res = await b.githubConnect({ token: githubToken });
      if (res.ok) {
        setMsg({ kind: "ok", text: t("settings.githubConnected", { user: res.user || "" }) });
        setGithub({ authenticated: true, user: res.user || null });
        setGithubToken("");
      } else {
        setMsg({ kind: "err", text: t("settings.githubConnectFailed", { msg: res.error || t("app.unknownError") }) });
      }
    } catch (e: unknown) {
      setMsg({ kind: "err", text: t("settings.githubConnectFailed", { msg: (e as Error).message }) });
    } finally {
      setBusy(false);
    }
  }

  async function disconnectGithub() {
    const b = bridge();
    if (!b?.githubDisconnect) return;
    setBusy(true);
    try {
      await b.githubDisconnect();
      setMsg({ kind: "ok", text: t("settings.githubDisconnected") });
      setGithub({ authenticated: false, user: null });
    } catch (e: unknown) {
      setMsg({ kind: "err", text: t("settings.githubDisconnectFailed", { msg: (e as Error).message }) });
    } finally {
      setBusy(false);
    }
  }

  /** PAT-free login: the daemon starts `gh auth login --web` and hands back the one-time code
   *  and URL; the dialog below shows them. Issue #2113 — the whole chain existed, including
   *  this dialog component, and no module rendered it, so the only way in was a pasted token. */
  async function startDeviceLogin() {
    const b = bridge();
    if (!b?.githubConnectWeb) return;
    setBusy(true);
    try {
      const res = await b.githubConnectWeb();
      if (res.ok && res.code && res.url) {
        setDevice({ open: true, code: res.code, url: res.url, waiting: true, error: null });
      } else if (res.ok && res.user) {
        // daemon short-circuits when already authenticated
        setGithub({ authenticated: true, user: res.user });
        setMsg({ kind: "ok", text: t("settings.githubConnected", { user: res.user }) });
      } else {
        setMsg({ kind: "err", text: t("settings.githubConnectFailed", { msg: res.error || t("app.unknownError") }) });
      }
    } catch (e: unknown) {
      setMsg({ kind: "err", text: t("settings.githubConnectFailed", { msg: (e as Error).message }) });
    } finally {
      setBusy(false);
    }
  }

  // While the dialog waits, poll github_status — the daemon never pushes a device-flow result.
  useEffect(() => {
    if (!device?.open || !device.waiting) return;
    const b = bridge();
    if (!b?.githubStatus) return;
    const timer = setInterval(() => {
      void b
        .githubStatus()
        .then((s) => {
          if (!s.authenticated) return;
          setDevice(null);
          setGithub({ authenticated: true, user: s.user || null });
          setMsg({ kind: "ok", text: t("settings.githubConnected", { user: s.user || "" }) });
        })
        .catch(() => {
          /* a failed poll is not a failure of the flow; the next tick asks again */
        });
    }, DEVICE_POLL_MS);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [device?.open, device?.waiting]);

  /** 重启守护进程（rant 2026-11-22T13:43:13）。成功时 GUI 会自己 relaunch，本组件随即
   *  卸载——所以 `restarting` 不在这里复位：按钮停在“正在重启”，直到窗口换掉为止。 */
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

  function openDeviceUrl() {
    const b = bridge();
    if (!b?.openExternal || !device?.url) return;
    void b.openExternal({ url: device.url });
  }

  /** Dismissing only hides the dialog: the daemon's gh process is reclaimed by its own 300 s
   *  timeout, and no IPC channel exposes `github_connect_web`'s cancel. */
  function dismissDevice() {
    setDevice(null);
  }

  // ── aitokenpool 账号（issue #2774）──────────────────────
  /** 服务地址表由 main 给（atp_login.js 是唯一声明点）；读不到也不用挡路——
   *  没有它照样能填 API Key，登录按钮点了会自己报「连不上」。 */
  useEffect(() => {
    const b = bridge();
    if (!b?.atpBases) return;
    b.atpBases()
      .then((r) => {
        const def = r?.default || "";
        const alts = Array.isArray(r?.alternatives) ? r.alternatives : [];
        setAtpBases([...(def ? [def] : []), ...alts]);
        setAtpBase((cur) => cur || def);
      })
      .catch(() => {
        /* a failed read is not a failure: the flow reports its own errors */
      });
  }, []);

  /** 四种失败各自说下一步（要求 11）——只显示「失败」不算回答。 */
  function atpStartError(error: string | undefined, status: number | undefined): string {
    if (error === "not_enabled") return t("settings.atpNotEnabled");
    if (error === "unreachable") return t("settings.atpUnreachable", { base: atpBase });
    return t("settings.atpFailUnknown", { msg: error || String(status ?? "") });
  }

  function atpPollError(status: string): string {
    if (status === "expired") return t("settings.atpExpired");
    if (status === "denied") return t("settings.atpDenied");
    if (status === "unreachable") return t("settings.atpUnreachable", { base: atpBase });
    return t("settings.atpFailUnknown", { msg: status });
  }

  async function startAtpLogin() {
    const b = bridge();
    if (!b?.atpDeviceStart) return;
    setBusy(true);
    try {
      const res = await b.atpDeviceStart({ base: atpBase });
      if (!res?.ok) {
        setMsg({ kind: "err", text: atpStartError(res?.error, res?.status) });
        return;
      }
      setAtp({
        open: true,
        code: res.userCode || null,
        url: res.verificationUri || null,
        waiting: true,
        error: null,
        deviceCode: String(res.deviceCode || ""),
        interval: Number(res.interval) > 0 ? Number(res.interval) : 5,
      });
    } catch {
      setMsg({ kind: "err", text: t("settings.atpUnreachable", { base: atpBase }) });
    } finally {
      setBusy(false);
    }
  }

  /** 一步一问：间隔归服务端（要求 3），429 换间隔后用户看不到任何东西。 */
  useEffect(() => {
    if (!atp?.open || !atp.waiting || !atp.deviceCode) return;
    const b = bridge();
    const poll = b?.atpDevicePoll;
    if (!poll) return;
    let stopped = false;
    const timer = setInterval(
      () => {
        void poll({ base: atpBase, deviceCode: atp.deviceCode, currentInterval: atp.interval })
          .then((res) => {
            if (stopped) return;
            const status = res?.status || "bad_response";
            if (status === "pending") return;
            if (status === "slow_down") {
              const next = Number(res?.interval) > 0 ? Number(res.interval) : atp.interval;
              setAtp((cur) => (cur ? { ...cur, interval: next } : cur));
              return;
            }
            if (status === "ok") {
              void finishAtpLogin(res?.apiKey || "", res?.login || "");
              return;
            }
            setAtp((cur) => (cur ? { ...cur, waiting: false, error: atpPollError(status) } : cur));
          })
          .catch(() => {
            /* one failed poll is not a failed flow: the next tick asks again */
          });
      },
      Math.max(1, atp.interval) * 1000,
    );
    return () => {
      stopped = true;
      clearInterval(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [atp?.open, atp?.waiting, atp?.deviceCode, atp?.interval, atpBase]);

  /** 覆盖确认：resolve(false) 的路径**一次写入调用都不发**（验收 2 数的是调用次数）。 */
  function askReplaceKey(): Promise<boolean> {
    return new Promise((resolve) => {
      pendingConfirm.current = resolve;
      const request: ConfirmRequest = {
        title: t("settings.atpConfirmTitle"),
        message: t("settings.atpConfirmBody"),
        okText: "settings.atpConfirmOk",
        danger: false,
        onOk: () => {
          pendingConfirm.current = null;
          resolve(true);
        },
      };
      dispatch({ type: "open-confirm", payload: request });
    });
  }

  /** ConfirmDialog 的取消/ESC 都从这里出去，所以它也是那条 promise 的落地点。 */
  function closeConfirm() {
    const answer = pendingConfirm.current;
    pendingConfirm.current = null;
    dispatch({ type: "close-confirm" });
    answer?.(false);
  }

  async function finishAtpLogin(newKey: string, login: string) {
    // 要求 8：正在用的 key 非空 → 先说清这会替换它；取消则零写入
    if (newKey.trim() && apiKey.trim()) {
      const go = await askReplaceKey();
      if (!go) {
        setAtp(null);
        return;
      }
    }
    const b = bridge();
    if (!b?.atpApply) return;
    setBusy(true);
    try {
      const res = await b.atpApply({ base: atpBase, apiKey: newKey });
      if (!res?.ok) {
        const text =
          res?.error === "probe_failed"
            ? res.unreachable
              ? t("settings.atpUnreachable", { base: atpBase })
              // 状态码没有来源时不写数字：`?? 0` 会把"没量到"印成 HTTP 0，那是编的读数。
              : t("settings.atpProbeFailed", { status: res?.status == null ? "—" : String(res.status) })
            : t("settings.atpFailUnknown", { msg: res?.error || "" });
        setAtp((cur) => (cur ? { ...cur, waiting: false, error: text } : cur));
        setMsg({ kind: "err", text });
        return;
      }
      const model = res.model || "";
      // 要求 9：三个字段回填进现有表单。配置文件**已经写好了**，不再经 saveSettings
      // 写第二遍——第二次写只会多一个出错的机会，不会多一个字节的事实。
      setApiKey(newKey);
      setBaseUrl(res.baseUrl || "");
      if (model) {
        setDefaultName(model);
        setExtraModels((prev) =>
          prev.some((m) => m.name === model)
            ? prev.map((m) => (m.name === model ? { ...m, model: m.model || model } : m))
            : [...prev, { name: model, model, vision: false }],
        );
      }
      setAtp(null);
      setMsg({ kind: "ok", text: t("settings.atpReady", { user: login || "", model }) });
    } catch (e: unknown) {
      const text = t("settings.atpFailUnknown", { msg: (e as Error).message });
      setAtp((cur) => (cur ? { ...cur, waiting: false, error: text } : cur));
      setMsg({ kind: "err", text });
    } finally {
      setBusy(false);
    }
  }

  function openAtpUrl() {
    const b = bridge();
    if (!b?.openExternal || !atp?.url) return;
    void b.openExternal({ url: atp.url });
  }

  function dismissAtp() {
    setAtp(null);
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

        {/* ── 模型服务 ── */}
        {tab === "model" && (
          <div className="panel-tab-body" data-settings-body="model" data-testid="settings-body-model">
            <div className="settings-group">
              <div className="settings-group-title" data-testid="atp-account">
                {t("settings.atpTitle")}
              </div>
              <div className="hint" data-testid="atp-hint">
                {t("settings.atpHint")}
              </div>
              <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 8, flexWrap: "wrap" }}>
                {/* 换地址只是换下一次登录打哪儿，不触发登录（要求 10） */}
                <select
                  data-testid="atp-base"
                  aria-label={t("settings.atpBase")}
                  value={atpBase}
                  onChange={(e) => setAtpBase(e.target.value)}
                >
                  {atpBases.map((b) => (
                    <option key={b} value={b}>
                      {b.replace(/^https:\/\//, "")}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className="btn btn-primary"
                  data-testid="atp-signin"
                  disabled={busy}
                  onClick={startAtpLogin}
                >
                  {t("settings.atpSignIn")}
                </button>
              </div>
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

        {/* ── 自动更新（issue #3221）：决定会不会自己装、装之前等多久 ── */}
        {tab === "about" && (
          <div className="panel-tab-body" data-settings-body="update" data-testid="settings-body-update">
            <div className="settings-group">
              <div className="settings-group-title">{t("settings.groupUpdate")}</div>
              {renderFields("about")}
              <div className="hint" data-testid="settings-update-interval-note">
                {t("settings.updateIntervalNote")}
              </div>
            </div>
          </div>
        )}

        {/* ── GitHub ── */}
        {tab === "about" && (
          <div className="panel-tab-body" data-settings-body="github" data-testid="settings-body-github">
            <div className="settings-group">
              <div className="hint" style={{ marginBottom: 6 }} data-testid="github-status">
                {github === null
                  ? "—"
                  : github.authenticated
                    ? t("settings.githubConnectedStatus", { user: github.user || "" })
                    : t("settings.githubNotConnected")}
              </div>
              <div style={{ display: "flex", gap: 8, marginBottom: 8 }}>
                <button
                  type="button"
                  className="btn btn-primary"
                  data-testid="github-device-btn"
                  disabled={busy}
                  onClick={startDeviceLogin}
                >
                  {t("settings.githubSignIn")}
                </button>
              </div>
              <div style={{ display: "flex", gap: 8 }}>
                <input
                  type="password"
                  placeholder="GitHub Personal Access Token"
                  style={{ flex: 1, minWidth: 0 }}
                  data-testid="set-github-token"
                  value={githubToken}
                  onChange={(e) => setGithubToken(e.target.value)}
                />
                <button
                  type="button"
                  className="btn btn-primary"
                  data-testid="github-connect-btn"
                  disabled={busy || !githubToken.trim()}
                  onClick={connectGithub}
                >
                  {t("settings.githubConnect")}
                </button>
                <button
                  type="button"
                  className="btn btn-ghost"
                  data-testid="github-disconnect-btn"
                  disabled={busy}
                  onClick={disconnectGithub}
                >
                  {t("settings.githubDisconnect")}
                </button>
              </div>
              <div className="hint" style={{ marginTop: 6 }}>{t("settings.githubHint")}</div>
              <div className="hint" style={{ marginTop: 6 }}>{t("settings.githubSignInHint")}</div>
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
              <div className="hint">{t("settings.updateDesc")}</div>
              <VersionReading
                reading={pressReading ?? latestRelease}
                checking={checkingUpdate}
                onCheck={() => void handleCheckUpdate()}
              />
            </div>
            <div className="settings-group">
              <div className="settings-group-title">{t("settings.daemonTitle")}</div>
              <div className="hint">{t("settings.daemonRestartDesc")}</div>
              <button
                type="button"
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
      <AtpLoginDialog
        open={Boolean(atp?.open)}
        code={atp?.code ?? null}
        url={atp?.url ?? null}
        waiting={Boolean(atp?.waiting)}
        error={atp?.error ?? null}
        onOpenBrowser={openAtpUrl}
        onDismiss={dismissAtp}
      />
      <GithubDeviceDialog
        open={Boolean(device?.open)}
        code={device?.code ?? null}
        url={device?.url ?? null}
        waiting={Boolean(device?.waiting)}
        error={device?.error ?? null}
        onOpenBrowser={openDeviceUrl}
        onDismiss={dismissDevice}
      />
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
