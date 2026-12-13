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

/**
 * 一次登录轮询的回包。
 *
 * `retryAfter` 是 `main.js` 把帧里的 `retry_after` 改成的拼写：服务嫌问得太快时会连秒数一起
 * 给，界面据它决定下一跳等多久。没给就是 `null`。
 */
export interface PollAnswer extends SimpleAnswer {
  retryAfter?: number | null;
}

/** 这一屏要用的通道，只声明它读的那几条（preload 里的全名单不在这里重复）。 */
interface GateChannels {
  configState?: () => Promise<ConfigState | null>;
  configLoginStart?: () => Promise<LoginStartAnswer | null>;
  configLoginPoll?: (p: { deviceCode: string }) => Promise<PollAnswer | null>;
  configSwitchProfile?: (p: { name: string }) => Promise<SimpleAnswer | null>;
  configCreateProfile?: (p: { name: string }) => Promise<SimpleAnswer | null>;
  configSaveKey?: (p: { apiKey: string }) => Promise<SimpleAnswer | null>;
  openExternal?: (p: { url: string }) => Promise<unknown>;
  copyText?: (p: { text: string }) => Promise<SimpleAnswer | null>;
  /** 渲染进程的日志桥，写进 main 那份日志文件。可选：测试的替身不一定给。 */
  log?: (level: string, msg: string) => Promise<unknown>;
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
  // 服务自己连不上 GitHub（502/504），客户端已经按它的话又问过一两次。这不是宿主的操作
  // 出错，所以不能只说一句「登录没能完成（upstream）」——那会让人去检查自己的网络。
  if (kind === "upstream") return t("gate.upstream");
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

/**
 * 一次询问没问到答案的几种：界面这一侧超时、daemon 那一刻没连上。
 *
 * 它们不是「登录失败」，只是这一跳没有回包——授权可能已经在浏览器里过了，下一跳就会知道。
 * 实测 2026-12-13：登录成功（服务端 `device login granted login=pm25coder`）之后，卡片上仍
 * 挂着「登录没能完成（unreachable）」，宿主于是分不清到底成没成。这一句换掉，红字留给真
 * 正停下来的原因。
 */
const UNANSWERED_POLL_KINDS = new Set(["unreachable", "daemon_unreachable", "timeout"]);

/**
 * 取码失败里自己能好的那几种：请求没通上、服务那一刻连不上 GitHub。
 *
 * 宿主 2026-12-13 定下的规矩：每次最多 25 秒报一次失败，然后开始下一次，总次数不限。所以
 * 这几种失败之后不等人按，两秒后自动重开一轮。反过来 `not_enabled`/`not_offered` 是服务
 * 明说给不了，再问一万次也是同一句话，只白烧请求。
 */
const RETRYABLE_START_KINDS = new Set(["timeout", "unreachable", "upstream"]);

/** 自动重开下一轮之前等多久：接得上一轮 25 秒的失败，又不至于连成一片。 */
const START_RETRY_DELAY_MS = 2000;

/** GitHub 嫌问得太快时，此后每一跳再多等这几秒（RFC 8628 §3.5）。 */
const SLOW_DOWN_STEP_MS = 5000;

/**
 * 下一跳等多久。
 *
 * 间隔不是常数。`slow_down` 要在当前间隔上加一步，`retry_after` 是服务给的绝对秒数，其余
 * 情况照旧。宿主 2026-12-13 的服务端日志里连着五条 `slow_down`，而界面按最早的 5 秒一直
 * 撞：固定 `setInterval` 没有地方放这个变化，于是每一跳都在同一个太快的位置上重来。
 */
export function nextPollDelayMs(frame: PollAnswer | null | undefined, current: number): number {
  const retryAfter = Number(frame?.retryAfter);
  const asked = Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter * 1000 : 0;
  // 问得太快：在**当前**间隔上加一步，而不是回到起点——不然每一跳都加在同一个数上。
  if (frame?.kind === "slow_down") return Math.max(current + SLOW_DOWN_STEP_MS, asked);
  if (asked > 0) return asked;
  return current;
}

/** 一个带秒的时刻。宿主报「没反应」时，这个数就是他按下去的那一刻。 */
function clockAt(when: number = Date.now()): string {
  const d = new Date(when);
  const two = (n: number) => String(n).padStart(2, "0");
  return `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`;
}

const clockNow = (): string => clockAt();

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
  /** 这个码是什么时候换来的。卡片上只有码没有时刻，人分不清浏览器里那个是不是新的。 */
  const [codeAt, setCodeAt] = useState(0);
  const [name, setName] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [busy, setBusy] = useState(false);
  /** 最近一次问到的结果，带秒。空字符串表示这一屏还没有问过。 */
  const [note, setNote] = useState("");
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  /** 当前两跳之间的间隔：`slow_down` 会把它加长，所以它不是常数。 */
  const pollGap = useRef(5000);
  /** 轮询还该不该继续。链式 `setTimeout` 每一跳都先看它，停了就不再排下一跳。 */
  const polling = useRef(false);
  /** 这次设备码的到期时刻：码一死，轮询必须停，不能让界面永远问下去。 */
  const deadline = useRef(0);
  /** 排着的那一轮自动取码，和已经连着失败了几轮。 */
  const startRetry = useRef<ReturnType<typeof setTimeout> | null>(null);
  const rounds = useRef(0);
  /** 让排着的那一轮调到最新的 `startLogin`，而不必把它塞进自己的依赖里。 */
  const startLoginRef = useRef<() => Promise<void>>(async () => {});
  /** 同理：链式轮询的下一跳要调到最新的 `schedule`，而它自己排自己。 */
  const scheduleRef = useRef<(deviceCode: string) => void>(() => {});

  const stopPolling = useCallback(() => {
    polling.current = false;
    if (timer.current !== null) {
      clearTimeout(timer.current);
      timer.current = null;
    }
  }, []);

  const clearStartRetry = useCallback(() => {
    if (startRetry.current !== null) {
      clearTimeout(startRetry.current);
      startRetry.current = null;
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
      // 服务说这台机器已经有账号了：之前某一跳的失败属于那一次尝试，而它已经成功了。
      // 实测 2026-12-13：卡片自己走到「选配置」这一步时，上面仍挂着
      // 「登录没能完成（unreachable）」——宿主只能问「到底是成功了还是失败」。
      // 走到这一步的是 refresh（重读状态），不是某一条轮询回包，所以清在这里才盖得住。
      if (answer.loggedIn) {
        setError("");
        setNote("");
      }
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

  // 卸载时两个定时器都要停：一个还在问登录结果，一个还在自己重开下一轮。
  useEffect(
    () => () => {
      stopPolling();
      clearStartRetry();
    },
    [clearStartRetry, stopPolling],
  );

  const finish = useCallback(() => {
    stopPolling();
    setCode(null);
    // 走到这一步说明登录已经成了。之前那几跳失败留下的红字必须一起抹掉：留着它，宿主的
    // 屏幕上就同时写着「登录没能完成（unreachable）」和下一步要选的配置——实测 2026-12-13
    // 就是这样，他只能问「到底是成功了还是失败」。
    setError("");
    setNote("");
    onReady();
    // 走完一步要重读这一屏自己的状态。等 `configured` 触发是不行的：登录和选 profile
    // 之后这台机器仍然缺 Key，`configured` 一直是 false，界面就永远停在这一步。
    void refresh();
  }, [onReady, refresh, stopPolling]);

  /**
   * 问一次登录走到哪了。
   *
   * 三件事在这一处收口，因为它们正是 0.3.101 的宿主卡住的原因：授权在浏览器里成功了，卡片
   * 仍停在"授权完成后这一屏会自己继续"，没有红字也没有按钮。`await` 抛出去没人接，轮询活着
   * 而界面永远不动。所以：**抛出的失败要看得见**；**每一跳都重读一次状态**（daemon 那边把
   * token 写进 key 文件时界面必须往下走，不能等下一条回包说成功）；**码可能还有效**，所以
   * 一次失败只报告，不停表。
   */
  const pollOnce = useCallback(
    async (deviceCode: string) => {
      const c = channels();
      if (!c?.configLoginPoll) return;
      try {
        const poll = await c.configLoginPoll({ deviceCode });
        if (poll?.ok) {
          // 登录成功只说明"有账号了"，profile 与 Key 还差着。这一步的收尾要重读一次
          // 配置，界面才能从"没登录"走到"列出 profile"。
          finish();
          return;
        }
        const kind = poll?.kind || "";
        if (STOPPING_KINDS.has(kind)) {
          stopPolling();
          setCode(null);
          setNote("");
          setError(gateFailure(t, kind));
          return;
        }
        if (kind === "pending" || kind === "slow_down") {
          // 「服务还在等你确认」不是失败，但它绝不能是安静。宿主 2026-12-13 按了
          // 「继续」，界面上一个字都没有——他把这读成按钮坏了。这一行就是那一跳的
          // 回执：几点几秒问的，服务怎么答的。
          pollGap.current = nextPollDelayMs(poll ?? undefined, pollGap.current);
          if (kind === "slow_down") {
            // 服务把 GitHub 的「你问得太快」传过来了：这一跳之后要等更久，而且卡片得说出来。
            // 少了这句，宿主看到的仍是同一个时刻在刷新，还是「没反应」。
            setNote(
              t("gate.pollSlowed", {
                at: clockNow(),
                wait: Math.round(pollGap.current / 1000),
              }),
            );
          } else {
            setNote(t("gate.pollPending", { at: clockNow() }));
          }
          setError("");
        } else if (UNANSWERED_POLL_KINDS.has(kind)) {
          // 这一跳没问到，不等于登录失败：轮询还在跑，下一跳就会知道结果。
          setError("");
          setNote(t("gate.pollFailed", { msg: kind }));
        } else {
          setNote("");
          setError(gateFailure(t, kind));
        }
      } catch (e) {
        setNote("");
        setError(t("gate.pollFailed", { msg: String((e as Error)?.message || e) }));
      }
      // 回包说没说"有账号了"是一回事，daemon 写没写进 key 文件是另一回事。
      void refresh();
    },
    [finish, refresh, stopPolling, t],
  );

  /**
   * 排下一跳。间隔是 `pollGap`，由上一跳的答复决定，所以这里是链式 `setTimeout`。
   *
   * 固定的 `setInterval` 没有地方放这个变化：宿主 2026-12-13 的服务端日志里连着五条
   * `slow_down`，界面按最早的 5 秒一直撞，每一跳都撞在同一个"太快"上。
   */
  const schedule = useCallback(
    (deviceCode: string) => {
      if (!polling.current) return;
      if (Date.now() > deadline.current) {
        stopPolling();
        setCode(null);
        setError(t("gate.expired"));
        return;
      }
      timer.current = setTimeout(() => {
        void pollOnce(deviceCode).then(() => scheduleRef.current(deviceCode));
      }, pollGap.current);
    },
    [pollOnce, stopPolling, t],
  );

  useEffect(() => {
    scheduleRef.current = schedule;
  }, [schedule]);

  const startLogin = useCallback(async () => {
    const c = channels();
    if (!c?.configLoginStart) return;
    // 人自己按了一下，就按人的来：先撤掉排着的那一轮，免得两个请求叠在一起。
    clearStartRetry();
    setBusy(true);
    setError("");
    try {
      const answer = await c.configLoginStart();
      if (!answer || !answer.ok || !answer.deviceCode) {
        const kind = (answer && answer.kind) || "unknown";
        setError(gateFailure(t, kind));
        // 一次失败就写在卡片上，然后自己开下一轮 —— 宿主 2026-12-13 定下的规矩：
        // 每次最多 25 秒报一次失败，总次数不限。轮次也进日志，报障时能数清试了几轮。
        if (RETRYABLE_START_KINDS.has(kind)) {
          rounds.current += 1;
          setNote(t("gate.startRetrying", { kind, n: rounds.current }));
          void c.log?.("warn", `login_start retry round=${rounds.current} kind=${kind}`);
          startRetry.current = setTimeout(() => {
            startRetry.current = null;
            void startLoginRef.current();
          }, START_RETRY_DELAY_MS);
        }
        return;
      }
      rounds.current = 0;
      setNote("");
      setCode({
        deviceCode: answer.deviceCode,
        userCode: answer.userCode || "",
        uri: answer.verificationUri || "",
      });
      setCodeAt(Date.now());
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
      pollGap.current = interval;
      polling.current = true;
      schedule(answer.deviceCode as string);
    } finally {
      setBusy(false);
    }
  }, [clearStartRetry, finish, schedule, stopPolling]);

  // 排着的那一轮两秒后才用到它，所以在 effect 里赋就来得及，也不会让 startLogin 引用自己。
  useEffect(() => {
    startLoginRef.current = startLogin;
  }, [startLogin]);

  /**
   * 「我已经授权了，继续」——由人按下的一次推进。
   *
   * 轮询本来是自动的，但自动那条链断在任何一个环节，卡片就没有第二个出口：宿主在浏览器里
   * 明明授权成功，屏幕上却只有"会自己继续"这一句话。这颗按钮做的就是立刻再问一次登录结果，
   * 并重读状态。
   */
  const checkNow = useCallback(async () => {
    if (!code) return;
    setBusy(true);
    setError("");
    // 先写"在问"再问：一次询问最长可以等三十秒，这段时间里按钮只是变灰，
    // 没有这一行就等于按了个没反应的按钮。
    setNote(t("gate.polling"));
    try {
      await pollOnce(code.deviceCode);
    } finally {
      setBusy(false);
    }
  }, [code, pollOnce, t]);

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
                <div style={{ opacity: 0.7 }} data-testid="login-gate-issued">
                  {t("gate.codeIssued", { at: clockAt(codeAt) })}
                </div>
                <div style={{ opacity: 0.7 }}>{t("gate.waiting")}</div>
              </>
            ) : null}
            {/* 这一行在两种状态下都画：没有码的时候，它正是"为什么没有码、还要不要等"的出口。 */}
            {note ? (
              <div style={{ opacity: 0.85 }} data-testid="login-gate-note">
                {note}
              </div>
            ) : null}
            <div style={{ display: "flex", gap: 8 }}>
              <button style={PRIMARY} onClick={() => void startLogin()} disabled={busy}>
                {code ? t("gate.newCode") : t("gate.login")}
              </button>
              {code ? (
                <button
                  style={BUTTON}
                  onClick={() => void checkNow()}
                  disabled={busy}
                  data-testid="login-gate-resume"
                >
                  {t("gate.resume")}
                </button>
              ) : null}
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
