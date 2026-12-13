/**
 * LoginGate.tsx — 未配置的机器上那道必须能走完的门（design §04/§06）。
 *
 * 0.3.98 的服务端已经不接受未登录的机器：没有 key 文件时它把任务一律拒掉
 * （`daemon.py` 的 `unconfigured:`），而界面里没有任何地方能登录——全新安装于是成了
 * 一台打不开的机器。这一屏补的就是那半：登录（设备码）→ 选 profile（或建一个）→
 * 填 API Key，三步走完 init 重新读一次，`connected` 才真的成立。
 *
 * 四件事必须分开说，因为它们是四句不同的话：**服务端没起来**、**没登录**、
 * **登录了但没选 profile**、**选了但里面没有 Key**。合成一句"未配置"正是原来的缺陷。
 *
 * 组件只读 `window.emrg` 的通道（renderer 无网络、无 socket），并接受 `connected`
 * 与 `onReady` 两个入参，所以测试不必起 Provider 也不必起 Electron。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useDaemonBridge } from "./DaemonBridgeProvider";
import { useI18n } from "../lib/i18n";
import { useSnapshotStore } from "../hooks/useSnapshotStore";

export interface ConfigState {
  ok: boolean;
  kind: string;
  loggedIn: boolean;
  login: string;
  active: string;
  profiles: { name: string; rev: number }[];
  keyConfigured: boolean;
}

interface LoginStartAnswer {
  ok: boolean;
  kind?: string;
  deviceCode?: string;
  userCode?: string;
  verificationUri?: string;
  interval?: number;
  expiresIn?: number;
}

interface SimpleAnswer {
  ok: boolean;
  kind?: string;
}

/** 这一屏要用的通道，只声明它读的那几条（preload 里的全名单不在这里重复）。 */
interface GateChannels {
  configState?: () => Promise<ConfigState | null>;
  configLoginStart?: () => Promise<LoginStartAnswer | null>;
  configLoginPoll?: (p: { deviceCode: string }) => Promise<SimpleAnswer | null>;
  configSwitchProfile?: (p: { name: string }) => Promise<SimpleAnswer | null>;
  configCreateProfile?: (p: { name: string }) => Promise<SimpleAnswer | null>;
  configSaveKey?: (p: { apiKey: string }) => Promise<SimpleAnswer | null>;
  openExternal?: (p: { url: string }) => Promise<unknown>;
  copyText?: (p: { text: string }) => Promise<SimpleAnswer | null>;
}

function channels(): GateChannels | undefined {
  return (window as unknown as { emrg?: GateChannels }).emrg;
}

type Translate = (key: string, vars?: Record<string, unknown>) => string;

/** 一条失败原因：两种「这个服务给不了登录」各自有话说，其余照旧带 kind。 */
function gateFailure(t: Translate, kind: string): string {
  if (kind === "not_enabled") return t("gate.notEnabled");
  if (kind === "not_offered") return t("gate.notOffered");
  if (kind === "expired") return t("gate.expired");
  return t("gate.loginFailed", { kind: kind || "unknown" });
}

/** 轮询到这里就该停下并丢掉设备码：码自己死了，或这个服务根本不认这次登录。 */
const STOPPING_KINDS = new Set([
  "expired",
  "denied",
  "not_enabled",
  "not_offered",
  "unauthorized",
  "bad_token_file",
]);

const OVERLAY: React.CSSProperties = {
  position: "fixed",
  inset: 0,
  zIndex: 900,
  display: "flex",
  alignItems: "center",
  justifyContent: "center",
  background: "rgba(12, 14, 18, 0.88)",
  color: "var(--fg, #e8eaed)",
  font: "14px/1.6 system-ui, -apple-system, sans-serif",
};

const CARD: React.CSSProperties = {
  width: "min(520px, 90vw)",
  padding: "28px 30px",
  borderRadius: 12,
  background: "var(--panel, #1b1e24)",
  boxShadow: "0 18px 48px rgba(0, 0, 0, 0.45)",
  display: "flex",
  flexDirection: "column",
  gap: 14,
};

const BUTTON: React.CSSProperties = {
  padding: "8px 14px",
  borderRadius: 8,
  border: "1px solid var(--border, #3a3f4a)",
  background: "var(--button, #262b34)",
  color: "inherit",
  cursor: "pointer",
};

const PRIMARY: React.CSSProperties = {
  ...BUTTON,
  background: "var(--accent, #3b74f2)",
  borderColor: "transparent",
  color: "#fff",
};

const INPUT: React.CSSProperties = {
  ...BUTTON,
  cursor: "text",
  width: "100%",
  boxSizing: "border-box",
};

interface GateProps {
  /** 这台机器配好了（配置 + Key）——门就不出现。不是"连着 daemon"，那由 `connected` 说。 */
  configured: boolean;
  /** 三步走完之后重新读一次启动状态，这才是 `configured` 变成 true 的地方。 */
  onReady: () => void;
}

export function LoginGate({ configured, onReady }: GateProps) {
  const { t } = useI18n();
  const [state, setState] = useState<ConfigState | null>(null);
  const [error, setError] = useState("");
  const [code, setCode] = useState<{ deviceCode: string; userCode: string; uri: string } | null>(null);
  const [name, setName] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [busy, setBusy] = useState(false);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  /** 这次设备码的到期时刻：码一死，轮询必须停，不能让界面永远问下去。 */
  const deadline = useRef(0);

  const stopPolling = useCallback(() => {
    if (timer.current !== null) {
      clearInterval(timer.current);
      timer.current = null;
    }
  }, []);

  const refresh = useCallback(async () => {
    const c = channels();
    if (!c?.configState) {
      setState({ ok: false, kind: "no_channel", loggedIn: false, login: "", active: "", profiles: [], keyConfigured: false });
      return;
    }
    try {
      const answer = await c.configState();
      if (!answer) {
        setState({ ok: false, kind: "no_answer", loggedIn: false, login: "", active: "", profiles: [], keyConfigured: false });
        return;
      }
      setState(answer);
    } catch (e) {
      setState({
        ok: false,
        kind: "unreachable",
        loggedIn: false,
        login: "",
        active: "",
        profiles: [],
        keyConfigured: false,
      });
      setError(String((e as Error)?.message || e));
    }
  }, []);

  // 只有"这台机器还配不上"的时候才去问一次；配好了就把这一屏收起来（并停掉轮询）。
  useEffect(() => {
    if (configured) {
      stopPolling();
      return;
    }
    void refresh();
  }, [configured, refresh, stopPolling]);

  useEffect(() => stopPolling, [stopPolling]);

  const finish = useCallback(() => {
    stopPolling();
    setCode(null);
    onReady();
    // 走完一步要重读这一屏自己的状态。等 `configured` 触发是不行的：登录和选 profile
    // 之后这台机器仍然缺 Key，`configured` 一直是 false，界面就永远停在这一步。
    void refresh();
  }, [onReady, refresh, stopPolling]);

  const startLogin = useCallback(async () => {
    const c = channels();
    if (!c?.configLoginStart) return;
    setBusy(true);
    setError("");
    try {
      const answer = await c.configLoginStart();
      if (!answer || !answer.ok || !answer.deviceCode) {
        setError(gateFailure(t, (answer && answer.kind) || "unknown"));
        return;
      }
      setCode({
        deviceCode: answer.deviceCode,
        userCode: answer.userCode || "",
        uri: answer.verificationUri || "",
      });
      // 先复制再开浏览器：浏览器一弹出来就盖住这一屏，宿主回到 EMRG 时按 Ctrl+V 就行。
      if (answer.userCode && c.copyText) {
        void c.copyText({ text: answer.userCode });
      }
      if (answer.verificationUri && c.openExternal) {
        void c.openExternal({ url: answer.verificationUri });
      }
      // 一次一问，计时器在这一侧——daemon 只答一次轮询，取消也就是停掉这个 timer。
      const interval = Math.max(1, Number(answer.interval) || 5) * 1000;
      // 服务给的寿命就是这次登录的上限：超时错误会被保留（码仍有效），所以停表的唯一依据
      // 是时间，而不是某一次回包。
      deadline.current = Date.now() + Math.max(60, Number(answer.expiresIn) || 900) * 1000;
      stopPolling();
      timer.current = setInterval(() => {
        void (async () => {
          const now = channels();
          if (!now?.configLoginPoll) return;
          if (Date.now() > deadline.current) {
            stopPolling();
            setCode(null);
            setError(t("gate.expired"));
            return;
          }
          const poll = await now.configLoginPoll({ deviceCode: answer.deviceCode as string });
          if (poll?.ok) {
            // 登录成功只说明"有账号了"，profile 与 Key 还差着。这一步的收尾要重读一次
            // 配置，界面才能从"没登录"走到"列出 profile"。
            finish();
            return;
          }
          const kind = poll?.kind || "";
          if (kind === "pending" || kind === "slow_down") {
            setError("");
            return;
          }
          if (STOPPING_KINDS.has(kind)) {
            stopPolling();
            setCode(null);
            setError(gateFailure(t, kind));
            return;
          }
          // 这一跳没答上来（超时、连不上、回包不认识）：设备码还有效，留着它并写明原因。
          setError(gateFailure(t, kind));
        })();
      }, interval);
    } finally {
      setBusy(false);
    }
  }, [finish, stopPolling]);

  const pickProfile = useCallback(
    async (target: string) => {
      const c = channels();
      if (!c?.configSwitchProfile) return;
      setBusy(true);
      setError("");
      try {
        const answer = await c.configSwitchProfile({ name: target });
        if (!answer?.ok) {
          setError(t("gate.switchFailed", { kind: (answer && answer.kind) || "unknown" }));
          return;
        }
        finish();
      } finally {
        setBusy(false);
      }
    },
    [finish],
  );

  const createProfile = useCallback(async () => {
    const c = channels();
    if (!c?.configCreateProfile) return;
    setBusy(true);
    setError("");
    try {
      const answer = await c.configCreateProfile({ name: name.trim() || "default" });
      if (!answer?.ok) {
        setError(t("gate.createFailed", { kind: (answer && answer.kind) || "unknown" }));
        return;
      }
      finish();
    } finally {
      setBusy(false);
    }
  }, [finish, name]);

  const saveKey = useCallback(async () => {
    const c = channels();
    if (!c?.configSaveKey || !apiKey.trim()) return;
    setBusy(true);
    setError("");
    try {
      const answer = await c.configSaveKey({ apiKey: apiKey.trim() });
      if (!answer?.ok) {
        setError(t("gate.saveFailed", { kind: (answer && answer.kind) || "unknown" }));
        return;
      }
      finish();
    } finally {
      setBusy(false);
    }
  }, [apiKey, finish]);

  if (configured) return null;
  // 还没问出结果就先不画：闪一下"正在检查"只是噪音。
  if (state === null) return null;

  const why = state.ok ? "" : state.kind || "unknown";
  return (
    <div style={OVERLAY} data-testid="login-gate">
      <div style={CARD}>
        <strong style={{ fontSize: 16 }}>{t("gate.title")}</strong>
        {why === "daemon_unreachable" || why === "unreachable" ? (
          <>
            <div>{t("gate.daemonDown")}</div>
            <div style={{ opacity: 0.7 }}>{t("gate.reason", { kind: why })}</div>
            <div style={{ display: "flex", gap: 8 }}>
              <button style={PRIMARY} onClick={() => void refresh()} disabled={busy}>
                {t("gate.retry")}
              </button>
            </div>
          </>
        ) : !state.loggedIn ? (
          <>
            <div>{t("gate.notLoggedIn")}</div>
            {code ? (
              <>
                <div>{t("gate.openLink", { uri: code.uri })}</div>
                <div style={{ fontSize: 22, letterSpacing: 3, fontFamily: "ui-monospace, monospace" }}>
                  {code.userCode}
                </div>
                <div style={{ opacity: 0.7 }}>{t("gate.waiting")}</div>
              </>
            ) : null}
            <div style={{ display: "flex", gap: 8 }}>
              <button style={PRIMARY} onClick={() => void startLogin()} disabled={busy}>
                {code ? t("gate.newCode") : t("gate.login")}
              </button>
            </div>
          </>
        ) : !state.active ? (
          <>
            <div>{t("gate.pick")}</div>
            {state.profiles.length === 0 ? (
              <div style={{ opacity: 0.75 }}>{t("gate.none", { name: "default" })}</div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                {state.profiles.map((p) => (
                  <button key={p.name} style={BUTTON} onClick={() => void pickProfile(p.name)} disabled={busy}>
                    {p.name}
                  </button>
                ))}
              </div>
            )}
            {state.profiles.length === 0 ? (
              <div style={{ display: "flex", gap: 8 }}>
                <input
                  style={INPUT}
                  placeholder="default"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
                <button style={PRIMARY} onClick={() => void createProfile()} disabled={busy}>
                  {t("gate.createAndPick")}
                </button>
              </div>
            ) : null}
          </>
        ) : (
          <>
            <div>{t("gate.noKey", { name: state.active })}</div>
            <div style={{ display: "flex", gap: 8 }}>
              <input
                style={INPUT}
                placeholder="sk-..."
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                data-testid="login-gate-key"
              />
              <button style={PRIMARY} onClick={() => void saveKey()} disabled={busy || !apiKey.trim()}>
                {t("gate.save")}
              </button>
            </div>
          </>
        )}
        {error ? <div style={{ color: "var(--danger, #ff6b6b)" }}>{error}</div> : null}
      </div>
    </div>
  );
}

/**
 * 把门挂到实际状态上：`connected` 来自 store（init 的答复，登录/选 profile 之后会被
 * `onReady` 重新读一次），所以这一屏和主界面永远只有一个成立。
 */
export function LoginGateMount() {
  const { bridge, reinit } = useDaemonBridge();
  const app = useSnapshotStore(bridge.store);
  return <LoginGate configured={app.configured} onReady={reinit} />;
}
