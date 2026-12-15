import { useEffect, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";

/**
 * ModelChip — 输入框上方那一行里，显示并切换**这条会话**用哪个模型。
 *
 * 此前这里是一个 `<span>`：它把 daemon 报的全局模型念出来，宿主点不动它，于是
 * 「这条会话用 deepseek-flash」在 GUI 里没有任何入口——daemon 与 TUI 两边都早就能
 * 做（`_handle_set_model` 的会话作用域、`/model <name>`），缺的只是这半边。
 *
 * 两条权威规则，与旁边的沙箱档位芯片同一套：
 *
 * 1. **显示的是 daemon 说过的，不是这里记的。** `sessionModel` 由 `session_model_set`
 *    帧与 `resume_result.meta.model` 写进 store，这个组件只渲染。`null` = 这条会话
 *    跟随全局（一个和「被设成了全局当前那个模型」不同的状态，全局一动两者就分开），
 *    `undefined` = daemon 还没说过——后者退回显示全局模型名，但**不**声称自己知道
 *    这条会话的选择。
 * 2. **清单是问出来的，不是缓存的。** 模型表来自配置，配置可以热重载；每次打开都重新
 *    问一遍，于是这一屏不会拿着一份过期的名单让宿主选一个已经不存在的模型。
 *
 * 选「跟随全局」发的是空模型名——daemon 把它存成**没有选择**，而不是存成一个恰好等于
 * 当前全局的名字，理由同上。
 */

/** `models_list` 帧里的一条（daemon `_handle_list_models`）。 */
export interface ModelEntry {
  name: string;
  context_window?: number;
}

/** 打开选择器时问到的清单。`null` = 问不到（没接线、没连接、daemon 拒绝）。 */
export interface ModelList {
  models: ModelEntry[];
  /** 这条会话当前生效的模型名。 */
  current: string;
  /** true = 跟随全局，此时 `current` 是全局模型的名字而不是它自己的选择。 */
  inheritsGlobal: boolean;
}

export interface ModelChipProps {
  connected: boolean;
  /** daemon 自己的模型——每条会话跟随的那个。 */
  globalModel: string;
  /** 生效的图片能力；`null` = 还没人报过，于是这个徽标不渲染。 */
  vision: boolean | null;
  /**
   * 这条会话自己的模型选择：`null` = 跟随全局，`undefined` = daemon 还没说过。
   * 两者显示同一个名字（全局那个），但只有前者是这条会话的事实。
   */
  sessionModel?: string | null;
  /** 当前会话 id；没有会话时这个芯片不可点——没有东西可以切。 */
  sid: string | null;
  /** 问清单。返回 `null` 表示问不到。 */
  onList: () => Promise<ModelList | null>;
  /** 切模型：空串 = 跟随全局。store 由回帧写，不由这里写。 */
  onChoose: (model: string) => Promise<boolean>;
}

export function ModelChip({
  connected,
  globalModel,
  vision,
  sessionModel,
  sid,
  onList,
  onChoose,
}: ModelChipProps) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [list, setList] = useState<ModelList | null>(null);
  const [failed, setFailed] = useState(false);
  const wrapRef = useRef<HTMLSpanElement | null>(null);
  // 一次点击只应用一次：打开期间宿主连点两个模型，第二个不该把第一个的结果盖掉。
  const reqSeq = useRef(0);

  // 显示的名字：这条会话自己的选择，否则全局那个。`sessionModel === undefined`
  // 时也显示全局名——那是「还不知道」最诚实的显示，因为跟随全局正是它最可能的状态。
  const shown = sessionModel || globalModel;
  const own = Boolean(sessionModel);
  const clickable = connected && Boolean(sid);
  /**
   * Which row the picker marks, and whether the conversation follows the global
   * model. The store's answer wins, because it is the most recent thing the daemon
   * said about *this* conversation; when the store has not been told (`undefined` —
   * a session opened before any frame named its model), the list's own
   * `inheritsGlobal`/`current` is the daemon's answer to the same question, asked a
   * moment ago. Marking nothing in that case would leave the host guessing which of
   * the two states they are in, and the list already knows.
   */
  const following = sessionModel === undefined
    ? list?.inheritsGlobal !== false
    : sessionModel === null;
  /** The entry to mark, or "" for none: the session's own name, else the list's. */
  const marked = sessionModel === undefined && list && !list.inheritsGlobal
    ? list.current
    : (sessionModel || "");

  // 点外面 / Esc 关掉。挂在 window 上而不是父级：这个芯片在输入框那一行里，
  // 宿主点输入框、点发送、点别的会话都该把它收起来。
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  async function toggle() {
    if (!clickable) return;
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    setLoading(true);
    setFailed(false);
    const seq = ++reqSeq.current;
    let answer: ModelList | null = null;
    try {
      answer = await onList();
    } catch {
      answer = null;
    }
    // await 期间宿主可能已经关掉又开了第二次：只有最新那次的结果可以落地。
    if (seq !== reqSeq.current) return;
    setList(answer);
    setFailed(answer === null);
    setLoading(false);
  }

  async function choose(model: string) {
    const seq = ++reqSeq.current;
    setOpen(false);
    await onChoose(model);
    // 不在这里写显示值：`session_model_set` 回帧才是 daemon 的答案，自己先改一遍
    // 会在 daemon 拒绝时显示一个没有生效的模型。
    if (seq !== reqSeq.current) return;
  }

  const title = clickable
    ? own
      ? t("composer.modelTitleOwn", { model: shown })
      : t("composer.modelTitleGlobal", { model: shown })
    : t("composer.modelTitleDisabled");

  return (
    <span className="model-chip-wrap" ref={wrapRef}>
      <button
        type="button"
        className={`conn-chip model-chip${own ? " own" : ""}`}
        data-testid="conn-status"
        title={title}
        aria-label={title}
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={!clickable}
        onClick={() => void toggle()}
      >
        <span className={`conn-dot ${connected ? "green" : "gray"}`} />
        {connected ? shown : t("copy.disconnected")}
        {connected && vision !== null ? (
          <span
            className={`conn-vision ${vision ? "on" : "off"}`}
            data-testid="conn-vision"
            title={t("app.visionTitle")}
          >
            {vision ? t("app.visionOn") : t("app.visionOff")}
          </span>
        ) : null}
      </button>
      {open ? (
        <div
          className="model-menu"
          role="menu"
          aria-label={t("composer.switchModel")}
          data-testid="model-menu"
        >
          {loading ? (
            <div className="model-menu-empty" data-testid="model-menu-loading">
              {t("composer.modelLoading")}
            </div>
          ) : failed || list === null ? (
            <div className="model-menu-empty" data-testid="model-menu-failed">
              {t("composer.modelLoadFailed")}
            </div>
          ) : (
            <>
              <button
                type="button"
                role="menuitem"
                className={`model-menu-item${following ? " active" : ""}`}
                data-testid="model-item-global"
                aria-pressed={following}
                title={t("composer.modelFollowGlobalTitle", { model: list.current || globalModel })}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => void choose("")}
              >
                <span className="model-menu-name">{t("composer.modelFollowGlobal")}</span>
                <span className="model-menu-hint">{list.current || globalModel}</span>
              </button>
              {list.models.map((m) => {
                const active = !following && marked === m.name;
                return (
                  <button
                    key={m.name}
                    type="button"
                    role="menuitem"
                    className={`model-menu-item${active ? " active" : ""}`}
                    data-testid={`model-item-${m.name}`}
                    aria-pressed={active}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => void choose(m.name)}
                  >
                    <span className="model-menu-name">{m.name}</span>
                    {typeof m.context_window === "number" && m.context_window > 0 ? (
                      <span className="model-menu-hint">
                        {t("composer.modelContext", {
                          n: String(Math.round(m.context_window / 1000)),
                        })}
                      </span>
                    ) : null}
                  </button>
                );
              })}
            </>
          )}
        </div>
      ) : null}
    </span>
  );
}
