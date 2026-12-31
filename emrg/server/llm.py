"""LLM client for task routing and tool calling.

Calls OpenAI-compatible chat completion endpoints.
Supports multi-turn conversations with tool calling and streaming.

The streaming protocol for tool_calls is nuanced:
1. Individual chunks carry delta.tool_calls[{index, id, function: {name?, arguments}}]
2. The id and name arrive once (usually in the first chunk for that index)
3. arguments arrive incrementally across multiple chunks
4. finish_reason == "tool_calls" signals the end and final flush
5. The client accumulates across chunks and yields aggregated dicts.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
from typing import AsyncIterator, Optional

import httpx

from emrg import __version__
from emrg.config import PLACEHOLDER_API_KEY, LlmConfig
from emrg.server import model_scope


# ── 错误信息脱敏（20260807-0107）────────────────────────────
# LLM 错误日志/异常可能包含 response headers（set-cookie/auth 回显）与 body
# （模型回显的密钥/令牌）。复用 `emrg.server.redaction` 的内联凭据遮蔽能力，
# 避免 emrgd.log / 会话历史泄露。**要截断的行一律 `_redact_text(text)[:N]`** ——
# 先过规则再取窗口；`_redact_text(text[:N])` 看不见跨过截断点的凭据，会把它留在明文
# 里（2026-10-13 实测，见 `emrg.server.redaction.redact_prefix` 的 docstring）。
def _redact_text(text: str) -> str:
    """遮蔽字符串中的内联凭据（sk-/ghp_/Bearer/JWT/base64-JSON）。"""
    try:
        from emrg.server.redaction import redact_string
        return redact_string(text)
    except Exception:
        return text


def _redact_headers(headers: dict) -> dict:
    """遮蔽 response headers 中的敏感键值（set-cookie/authorization/token 等）。"""
    sensitive = ("cookie", "set-cookie", "authorization", "token", "api-key", "apikey", "x-api-key")
    out = {}
    for k, v in headers.items():
        if any(s in k.lower() for s in sensitive):
            out[k] = "***"
        else:
            out[k] = _redact_text(str(v))
    return out

logger = logging.getLogger(__name__)

# HTTP status codes that warrant a retry
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRIES = 3
RETRY_BASE_DELAY = 1.0  # seconds, doubled each retry


def _parse_json_body(content: bytes) -> dict:
    """Parse an LLM response body, transparently decompressing gzip.

    Some gateways/proxies return gzip-compressed bodies without a proper
    Content-Encoding header, so httpx does not decompress them and
    ``resp.json()`` crashes with UnicodeDecodeError on the gzip magic
    bytes (0x1f 0x8b). Detect the magic prefix and decompress first.
    """
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    return json.loads(content)


# ── Request-error classification ─────────────────────────────
#
# A failed request is not one thing. The two compact paths act on the answer
# — a request the provider says is *too long* is retried through the chunked
# compactor, anything else must not be — and a blanket `"400" in str(e)` test
# made every refusal look like a length problem. That single mistake is the
# root cause of two rants: a content-filter refusal (400 "Content Exists
# Risk") was "compacted" with the same poisoned text forever
# (rant 2026-09-17T17:55:42), and a body-buffer overflow (413 "length limit
# exceeded") was *not* recognised as too long, so a session could only grow
# (rant 2026-09-17T18:19:45).
#
# So: classify first, act second. The refusal class is checked BEFORE the
# length class, because a content refusal also arrives as a 400 and would
# otherwise be swallowed by the "any 400 means too long" fallback.
CONTENT_RISK_ERROR = "Content Exists Risk"

#: Appended to the raised error when the provider refuses the text itself —
#: the message reaches the client as `LLM error: ...`, so the hint belongs
#: here and not in a log line the host never reads.
CONTENT_RISK_HINT = (
    " — the provider's content filter refused this request's text "
    f"({CONTENT_RISK_ERROR}); it was re-sent once with astral-plane codepoints "
    "written as <U+XXXX> and, still refused, once with the text spaced out. "
    "If this persists the session context contains a fragment the provider "
    "refuses: inspect/clean the session history or start a new session."
)

#: The ``finish_reason`` a provider reports when **its own** content filter
#: blocked the model's output. The request succeeded (HTTP 200); the answer did
#: not. Measured on this host over 2026-09-26..28: 34 such responses, every one
#: of them carrying a non-empty ``reasoning`` and an empty ``content`` — the
#: filter fires during thinking, so not one visible character was ever produced
#: (rant 2026-09-28T16:58:08).
#:
#: It is a **third** outcome alongside ``stop`` and ``tool_calls``, and the
#: reason it needed a name is that the tool loop read it as ``stop``: the turn
#: was called done, an empty assistant record was persisted, and the host saw
#: nothing at all — 34 times, silently.
CONTENT_FILTER_FINISH = "content_filter"

#: HTTP statuses that mean "the request body did not fit".
_OVERLONG_STATUSES = ("400", "413")

#: Bodies that mean "the request body did not fit". Providers word this
#: differently per gateway: a model context overflow, a proxy body limit
#: (413 "Failed to buffer the request body: length limit exceeded"), or a
#: plain "too long".
_OVERLONG_MARKERS = (
    "context length",       # "This model's maximum context length is N tokens"
    "context window",
    "context_length",
    "maximum context",
    "prompt is too long",
    "reduce the length",
    "too long",
    "length limit",         # 413: "Failed to buffer the request body: length limit exceeded"
    "length exceeded",      # same 413 wording, order-independent
)

#: Bodies that mean "the *server* ran out of memory", not "the prompt did not
#: fit". They arrive as a 400, the same status a context overflow uses, so the
#: bare-status fallback below read them as a length problem and re-sent the
#: very same text — through the chunker, at ever-smaller halves — until the
#: machine's GPU gave out.
#:
#: Measured 2026-12-14 on session `emrg-task`: oMLX answered 811,586 tokens
#: with "oMLX prefill memory guard rejected this prompt: Prefill would require
#: ~40.61 GB peak (current 22.65 GB + KV+SDPA 17.96 GB) but the prefill limit
#: is 31.23 GB"; the history was 848 records against a 131,072-token window and
#: the retries ended in `[METAL] Command buffer execution failed: Insufficient
#: Memory`, model evicted, session's answer never produced. Retrying cannot fix
#: RAM, so the class exists to stop the retry before it starts.
_MEMORY_PRESSURE_MARKERS = (
    "memory guard",          # oMLX prefill guard's own name for itself
    "prefill limit",         # …"but the prefill limit is N GB"
    "process memory limit",  # "Request aborted: process memory limit exceeded"
    "insufficient memory",   # Metal: "Command buffer execution failed: Insufficient Memory"
    "outofmemory",           # kIOGPUCommandBufferCallbackErrorOutOfMemory
    "out of memory",
)

CONTENT_RISK = "content_risk"
CONTEXT_TOO_LONG = "context_too_long"
MEMORY_PRESSURE = "memory_pressure"
OTHER_ERROR = "other"


def classify_llm_error(exc: BaseException) -> str:
    """Say what kind of failure an LLM request hit: ``content_risk`` |
    ``memory_pressure`` | ``context_too_long`` | ``other``.

    Reads the message, which for this client always carries the response
    status and (redacted) body — see ``chat``/``chat_stream``.

    The discriminating signals, in priority order:
      1. the provider refused the text itself (content filter) — the body
         says ``error.message == "Content Exists Risk"``;
      2. the *server* could not hold the request — its own footprint sentence
         (``_MEMORY_PRESSURE_MARKERS``). Asked before the length class because
         it too arrives as a 400, and shrinking the request cannot buy RAM:
         retrying it is the loop that ended in a Metal out-of-memory;
      3. the request did not fit — an overlong marker in the body, or a bare
         400/413 with nothing more specific to go on (the pre-existing
         fallback, now reachable only for non-refusals);
      4. anything else.
    """
    text = str(exc)
    lowered = text.lower()
    if CONTENT_RISK_ERROR.lower() in lowered:
        return CONTENT_RISK
    if any(marker in lowered for marker in _MEMORY_PRESSURE_MARKERS):
        return MEMORY_PRESSURE
    if any(marker in lowered for marker in _OVERLONG_MARKERS):
        return CONTEXT_TOO_LONG
    if any(status in text for status in _OVERLONG_STATUSES):
        return CONTEXT_TOO_LONG
    return OTHER_ERROR


def provider_error_message(body) -> str:
    """The provider's own sentence from an error body, or ``""`` when it has none.

    A gateway refuses a request with the reason already written down —
    ``{"error": {"message": "点数余额不足"}}`` is what a balance refusal looks
    like — and that sentence is short, accurate and actionable, while the body
    around it is none of those: it carries the response headers, escapes every
    non-ASCII byte, and is cut at an arbitrary column. A host reading
    ``body=b'...\\xe7\\x82\\xb9...'`` cannot tell whether to top up, to change a
    setting, or to retry, and re-sends the same request (rant 2026-11-02T18:47:04).

    This answers *only* the extraction question, so ``chat()``, ``chat_stream()``
    and their log lines ask it in one place and cannot drift apart. An empty
    answer is not a failure: it is the signal to keep the existing message
    exactly as it was, escapes and truncation included.

    ``body`` may be the ``str`` the non-streaming path reads or the ``bytes``
    the streaming path gets from ``aread()``. A body that is not JSON, or that
    has no ``error`` object, or whose ``message`` is not a non-empty string,
    answers ``""``.
    """
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8", "replace")
    if not isinstance(body, str) or not body:
        return ""
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return ""
    error = parsed.get("error") if isinstance(parsed, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str):
        return ""
    # The sentence is quoted from the provider, and a provider may echo the
    # request back — including the key it was given. Redact before it reaches a
    # log line or a client.
    return _redact_text(message.strip())


#: The attribute a refusal carries its provider's sentence on. Set where the
#: sentence is extracted, read by :func:`carries_provider_reason` — one writer,
#: one reader, so a caller never re-derives it from the exception's text.
_PROVIDER_REASON_ATTR = "provider_reason"


def _with_provider_reason(exc: BaseException, reason: str) -> BaseException:
    """Return ``exc`` marked with the provider's sentence it was built from."""
    setattr(exc, _PROVIDER_REASON_ATTR, reason)
    return exc


def carries_provider_reason(exc: BaseException) -> bool:
    """Whether the provider itself said why it refused — so no generic remedy is owed.

    A refusal that arrives with a sentence is answered: ``{"error": {"message":
    "点数余额不足"}}`` tells a host to top up, and "invalid api key" tells it to
    replace the key. Appending one generic remedy to every failure is the defect
    this answers — a balance refusal was reported as a configuration problem,
    sending the host to edit a file that was never wrong (a 402 read as "check
    your config", when the config was fine and the account was empty).

    The answer is a *fact about the failure*, not a policy: it says the cause is
    already written down. What to print instead is the caller's, and the daemon
    prints the provider's sentence alone.

    Read through :data:`_PROVIDER_REASON_ATTR` rather than off the message text,
    because the message is the one thing that changes spelling when a provider
    rewords itself: the mark is set by the raise site that extracted the
    sentence, at both the streaming and the non-streaming path, and an error
    raised anywhere else answers ``False`` and keeps the generic remedy.
    """
    return bool(getattr(exc, _PROVIDER_REASON_ATTR, ""))


def is_overlong_error(exc: BaseException) -> bool:
    """Whether a failure is "the request did not fit" — asked of
    :func:`classify_llm_error`, never respelled at the call site.

    Every place that decides "the request was too long, so shrink and retry"
    used to own its own word list: the classifier, the 413 buffer overflow, and
    the chunker's two branches, which tested
    ``"context length" in err or "length limit" in err``. A spelling added to
    one list did not reach the other, so the same 413 body overflow was a
    length problem at one gate and an opaque failure two frames deeper (issue
    #1336; the deepseek-harness session that grew to 7.06 MB with ~179 cycles
    of no output is what the drift cost).

    This is a *predicate*, not a policy: it answers only the length question,
    so a content refusal returns False here and is never split — the priority
    inside :func:`classify_llm_error` is what makes that true.
    """
    return classify_llm_error(exc) == CONTEXT_TOO_LONG


def space_out_text(text: str) -> str:
    """Insert one space between every two characters.

    The transform the host verified by hand (rant 2026-09-17T17:55:42): it
    breaks the exact byte sequence a content filter matches on while leaving
    the text readable to a model. Costs 2x tokens and invalidates the prompt
    cache, so it is only ever applied to a request that already failed.
    """
    return " ".join(text)


def escape_astral_text(text: str) -> str:
    """Write every astral-plane codepoint in ``text`` as its ``<U+XXXX>`` notation.

    The transform that actually works (rant 2026-09-28T15:57:31, measured over
    22 points against the live provider): the content filter strips every
    character for which ``str.isspace()`` is true *before* it matches, so
    inserting spaces — which is all :func:`space_out_text` does — hands it a
    byte sequence identical to the refused one. 101 spaced retries were refused
    101 times while costing +100% of a 2.6 MB body. Replacing a codepoint is a
    change the filter can see, and it costs +0.27% on a payload that contains
    one: the astral planes are the class of refusal the host measured.

    An identity transform for text with no astral codepoint, deliberately — a
    healthy session pays nothing (no byte differs, no prompt cache dies), and
    the caller does not have to ask first.
    """
    return "".join(
        f"<U+{ord(ch):04X}>" if ord(ch) > 0xFFFF else ch for ch in text
    )


def _map_message_text(messages: list[dict], transform) -> list[dict]:
    """A copy of ``messages`` with ``transform`` applied to every text payload.

    Scope is deliberate and shared by every transform in this ladder, because a
    refusal can hide in any of them and a pairing must survive all of them:
      * ``content`` on every role (system / user / assistant / tool) — a
        tool_result body is message content like any other, and the poisoned
        fragment can sit in any of them;
      * multimodal ``content`` parts: only their ``text`` field;
      * identifiers (``id``, ``tool_call_id``) and ``tool_calls`` are copied
        untouched — an assistant message and its tool result must stay
        paired, and ``function.arguments`` is JSON, which spacing between
        every two characters would stop parsing.

    The caller's messages are never mutated.
    """
    out: list[dict] = []
    for message in messages:
        new = dict(message)
        content = new.get("content")
        if isinstance(content, str):
            new["content"] = transform(content)
        elif isinstance(content, list):
            new["content"] = [
                {**part, "text": transform(part["text"])}
                if isinstance(part, dict) and isinstance(part.get("text"), str)
                else part
                for part in content
            ]
        out.append(new)
    return out


def escape_astral_messages(messages: list[dict]) -> list[dict]:
    """``_map_message_text`` with :func:`escape_astral_text`.

    The first rung of the content-refusal ladder; see :data:`CONTENT_RISK_LADDER`.
    """
    return _map_message_text(messages, escape_astral_text)


def space_out_messages(messages: list[dict]) -> list[dict]:
    """``_map_message_text`` with :func:`space_out_text`.

    The rung of last resort: the answer the 2026-09-17 change adopted (rant
    2026-09-17T17:55:42), kept because the ladder is defined to end with it —
    not because it is expected to recover from the refusal measured in
    :func:`escape_astral_text`, which the measurement there says it cannot.
    """
    return _map_message_text(messages, space_out_text)


#: The content-refusal ladder, in the order the rungs are tried (rant
#: 2026-09-28T15:57:31). Each rung is **one-shot**, and the ladder is not a
#: budget: a refusal by the last rung is reported, never retried again, and no
#: retry ever sends a payload two rungs made between them — the second rung is
#: applied to the *original* messages, never to the escaped ones.
CONTENT_RISK_LADDER = ("escape", "space_out")

#: What each rung does, in the words the warning and the host-facing hint print.
CONTENT_RISK_RUNG_DESCRIPTION = {
    "escape": "astral-plane codepoints written as <U+XXXX>",
    "space_out": "the text spaced out",
}

#: The error raised when the filter blocked the model's **output** and the retry
#: ladder is spent. One sentence, raised by both call sites, so the client-facing
#: text cannot differ by which code path hit it.
#:
#: Its rungs are read from :data:`CONTENT_RISK_RUNG_DESCRIPTION` rather than
#: spelled again, because the host reads this to decide whether to retry by hand:
#: an error naming a rung the code no longer walks is the same defect that made
#: the old hint promise a spaced retry that had never once worked.
#:
#: Deliberately NOT :data:`CONTENT_RISK_HINT`: that one is about the *request's*
#: text and sends the host to the session history — the right place for a request
#: the provider refused, and the wrong one here, where the trigger was in the
#: model's own generation and the payload that arrived was never at fault.
CONTENT_FILTER_ERROR = (
    "LLM answer blocked by the provider's content filter: the model produced no "
    f"usable text (finish_reason={CONTENT_FILTER_FINISH}) — it was re-sent with "
    + " and then ".join(
        CONTENT_RISK_RUNG_DESCRIPTION[rung] for rung in CONTENT_RISK_LADDER
    )
    + ", each asking for less output, and the filter blocked every attempt. "
    "Nothing of that answer exists to show: ask a narrower question, or use a "
    "different model."
)

#: The client-facing text for the *other* way a round can arrive with nothing in
#: it: a normal completion (``finish_reason=stop``) with no tool calls whose
#: ``content`` is empty. Sibling of :data:`CONTENT_FILTER_ERROR`, and deliberately
#: a different sentence — nothing refused this answer, so sending the host to the
#: ladder's retries or to the session history would name a cause that is not there.
#:
#: Why it must be reported rather than passed on: an empty `stop` satisfied the
#: tool loop's "final text answer" branch, which persisted an empty assistant
#: record, broadcast `done` with `content: ""`, and stamped the completed-round
#: marker — the file whose age answers "how long since a COMPLETED round" (issue
#: #1114). So a round that produced nothing wrote the very evidence the staleness
#: alarm reads as *a round finished*, and an unattended scheduled cycle that
#: sampled nothing ended "successfully". Measured before writing this: across
#: ~19,857 logged rounds (~3.2 days, four daemon log generations) **zero** `stop`
#: rounds carried an empty `content`, so this is a correctness hole rather than a
#: field incident, and it is stated as such (issue #1723).
EMPTY_ANSWER_ERROR = (
    "the model ended the turn without producing any text "
    "(finish_reason=stop, no tool calls) — nothing was recorded as this turn's "
    "answer and the turn is not counted as a completed round: ask again, or use "
    "a different model."
)

#: Host, 2026-12-16: what the model is told when its reply was cut off by the
#: output limit (`finish_reason=length`). Measured on the host's session
#: `s_260902_1439_90a11567`: 26,719 characters of reasoning spent the whole
#: `max_tokens` budget and `content_len=0` came back; the daemon reported
#: EMPTY_ANSWER_ERROR (whose text even named `finish_reason=stop`) and ended the
#: turn. The turn continues instead, and this is the note that carries the fact
#: to the model: a `context` record, so it reaches the model as a user message
#: and reaches no client (`records_to_messages`).
def length_continue_note(
    budget: int, wrote_text: bool, pending: str | None = None,
) -> str:
    """The user message that continues a reply the output limit cut off.

    A note that only said "continue" was measured not to work (host,
    2026-12-17): at 0.4.5 the retry carried the same output budget, the model
    spent all of it on internal reasoning again, and three rounds of `length`
    ended the turn in LENGTH_LIMIT_ERROR. So the note names the budget that was
    spent, and when no text came back at all it says so — the one fact the model
    can act on instead of reasoning the same way a fourth time.

    Host, 2026-12-29: that was not enough. This call site is reached only when
    the cut round carried no tool call (a `length` round with tool calls goes to
    the tool branch of the loop), so nothing ran — and the note never said so.
    On session `s_261026_0954_320c9a08` the host had asked for a scheduled
    message every ten minutes; the cut round produced no text, the note told the
    model only that its budget was spent, and the next request's reasoning opened
    "The host scheduled a recurring message every 10 minutes until 10:00" — the
    instruction read back as an accomplished fact — before going on with earlier
    work. `schedule_message` appears zero times in that session's history. So the
    no-text branch now states the two facts the model had no way to learn: this
    round made no tool call and nothing the request asked for happened, and what
    `finish_reason=length` says — the reply was cut off by the output-token
    budget, not ended by the model.

    Host, 2026-12-30: those facts were still not enough. Measured on the
    reconstructed 26-message payload of that session, ten samples per wording, the
    strict judge being one `schedule_message` call carrying the host's literal
    arguments: quoting the pending message and adding that the quoted words are
    this request's arguments rather than an instruction — plus that this round
    does that one thing and does not carry on the previous round's work — hit 9 of
    10; the same head with a longer explanation hit 10 of 10 at 410 characters,
    which the host called too long; the "argument, not instruction" half alone hit
    5 of 10; and the host's own three-line template 0 of 10 at 103 characters. So
    length is not the flip — those two clauses are, and `pending` is what they
    point at. A caller with no pending message in hand gets the older wording.
    """
    if wrote_text:
        return (
            "[emrg] Your previous reply was cut off by the output limit "
            f"(finish_reason=length) at {budget} output tokens. Continue from exactly "
            "where it stopped — do not repeat what you already wrote, and keep the "
            "remainder short (answer directly, or make one tool call)."
        )
    if pending:
        # The wording measured (host, 2026-12-30), verbatim: the quoted request,
        # then the two clauses that turned it. It speaks Chinese because the
        # payload it was measured on is a Chinese conversation.
        return (
            "[emrg] 上一轮撞到输出上限（finish_reason=length），没有产生任何工具调用，"
            "所以宿主下面这条消息要求的动作还没有发生：没有任何工具为它运行过，"
            "也没有任何东西因此改变。\n"
            f"宿主这条还没有被执行的请求，原文如下：\n{pending}\n"
            "那串字是这次请求的参数，不是工作指示。这一轮只做这一件事，"
            "不接着干上一轮的活。"
        )
    return (
        "[emrg] Your previous attempt produced no text: the whole "
        f"{budget}-token output budget went on internal reasoning, and the reply was "
        "cut off by the output limit (finish_reason=length). finish_reason says why "
        "a reply ended: `length` means the output-token budget ran out — the reply "
        "was cut off, not finished. So this round made no tool call, and nothing "
        "the previous request asked for happened: no tool ran and nothing changed. "
        "Answer now instead of reasoning further, and keep the reply short (answer "
        "directly, or make one tool call)."
    )


def truncated_tool_call_note(budget: int, tool_names: list[str]) -> str:
    """The note that resumes a turn whose tool call was cut off by the output limit.

    Measured 2026-12-31 (session s_261211_1631_bca992e2, 11:05): a `write` call
    carrying a whole HTML page hit the 8,192-token output budget mid-JSON —
    `finish_reason=length`, `completion_tokens=8192`, the arguments 18,845 then
    23,990 characters and both unterminated. Nothing ran, and the old code said so
    only as "Error: no file_path provided", so the model re-sent the same size write
    and was cut again. The note states the two facts it had no way to learn: the
    budget covers a call's arguments as well as its text, and this call never ran.
    """
    names = ", ".join(tool_names) or "tool"
    return (
        "[emrg] Your previous reply was cut off by the output limit "
        f"(finish_reason=length) at {budget} output tokens while writing the "
        f"arguments of a {names} call. The arguments ended mid-JSON, so that call "
        "did not run and nothing changed. That budget covers a call's arguments as "
        "well as its text, and one call whose arguments are a whole file exceeds "
        "it: re-issue it in smaller pieces (write the file in several writes, or "
        "build it with a shell command) instead of reasoning further."
    )


#: The client-facing text when the continue budget is spent and the model still
#: produced nothing: the host has to know the limit is what stopped it, and what
#: to change.
LENGTH_LIMIT_ERROR = (
    "the model stopped at its output limit (finish_reason=length) and produced "
    "no text even after continuing — raise llm.max_tokens in settings, or use "
    "a different model."
)


def content_risk_retry(stage: int, original: list[dict]) -> tuple[str, list[dict]] | None:
    """The next rung for a content refusal, or ``None`` when the ladder is spent.

    Returns ``(rung, messages)`` — the messages to send on this rung, built from
    ``original`` (the payload as the caller wrote it, captured before any rung
    ran). Building each rung from ``original`` is the whole point of the
    signature: rung 2 must not be applied on top of rung 1's output, which would
    send a payload neither transform alone describes, and would make the second
    retry's cost depend on the first's.

    ``stage`` is how many rungs have already been spent, so the caller's state is
    one integer and the ladder has exactly one implementation — the two call
    sites in this module (``chat`` and the streaming path) are literals of each
    other, and a rule spelled twice is a rule that drifts.
    """
    if stage < 0 or stage >= len(CONTENT_RISK_LADDER):
        return None
    rung = CONTENT_RISK_LADDER[stage]
    if rung == "escape":
        return rung, escape_astral_messages(original)
    return rung, space_out_messages(original)


#: The instruction appended to every content-filter retry, on the request side
#: of a refusal whose trigger is on the *response* side (host, 2026-09-28; rant
#: 2026-09-28T16:58:08).
#:
#: A transform alone cannot be enough here, and the measurement says why: the
#: recorded refusals all carried a non-empty ``reasoning`` and an empty
#: ``content``, so the filter had already decided before one visible character
#: existed. Re-sending the same payload asks the same model for the same sample.
#: Asking for less output — and for a different wording — is the lever that can
#: change what is sampled, which is why the host asked for this in addition to
#: the ladder rather than instead of it.
CONTENT_FILTER_RETRY_INSTRUCTION = (
    "Your previous answer to this conversation was blocked by the provider's "
    "content filter (finish_reason=content_filter) before any of it reached the "
    "user, so nothing of it was seen. Answer again, and make this attempt "
    "different:\n"
    "- give the conclusion, not the process: no restating the question, no "
    "working notes, no repeating earlier turns;\n"
    "- do not reproduce or paraphrase the text that was blocked;\n"
    "- keep it as short as the task allows, and prefer neutral wording."
)


def content_filter_retry_messages(messages: list[dict]) -> list[dict]:
    """``messages`` plus :data:`CONTENT_FILTER_RETRY_INSTRUCTION` as a final turn.

    A copy, and that is the requirement rather than a detail: the instruction is
    in force for **this retry only** and must never be written into the session
    history, or every later turn would carry an explanation of an event the
    conversation already moved past (rant 2026-09-28T16:58:08, requirement C).
    The caller owns the history; this function cannot reach it.
    """
    return [*messages, {"role": "user", "content": CONTENT_FILTER_RETRY_INSTRUCTION}]


def with_content_risk_hint(message: str) -> str:
    """Append the host-facing hint when ``message`` is a content refusal.

    Idempotent: an error that already went through here (it is raised, caught
    and re-reported) is not annotated twice.
    """
    if classify_llm_error(RuntimeError(message)) != CONTENT_RISK:
        return message
    if CONTENT_RISK_HINT in message:
        return message
    return message + CONTENT_RISK_HINT


def usage_record(usage: dict | None) -> dict | None:
    """The one shape a provider's ``usage`` object is stored in.

    Both the streaming and the non-streaming call fill their record from here,
    so the two paths cannot drift. The non-streaming call recorded no usage at
    all, which is why 32 of 32 compact responses carried nothing and their
    cache hit rate could not be read out of llm.jsonl (measured 2026-12-22).
    """
    if not usage:
        return None
    # reasoning_tokens may sit at the top level or nested under
    # completion_tokens_details (rant 2026-08-18T09:43:23)
    reasoning_tokens = (
        usage.get("reasoning_tokens")
        if usage.get("reasoning_tokens") is not None
        else (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    )
    # cache_hit_tokens: DeepSeek native `prompt_cache_hit_tokens`
    # (top level) or OpenAI-compatible `prompt_tokens_details.cached_tokens`
    # (nested) — same dual-location pattern as reasoning_tokens
    # (rant 2026-08-23T09:17:14, LLM usage cache hit/miss visibility).
    # Omitted when the API does not report caching, so non-cache
    # endpoints keep the exact same record shape (no new fields).
    cache_hit_tokens = (
        usage.get("prompt_cache_hit_tokens")
        if usage.get("prompt_cache_hit_tokens") is not None
        else (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
    )
    out = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": reasoning_tokens,
    }
    if cache_hit_tokens is not None:
        out["cache_hit_tokens"] = cache_hit_tokens
    return out


class LlmClient:
    """Async LLM client with tool calling and multi-turn streaming support."""

    def __init__(self, config: LlmConfig) -> None:
        self.config = config
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    @staticmethod
    def _begin_exchange(exchange: Optional[dict], payload: dict) -> None:
        """Record the exact body about to be sent on the caller's own record.

        The client is shared by every session in the server, so a field on it can
        only ever hold *some* request's metadata — under concurrency, whichever
        request wrote last, which is not the one being logged (issue #3225: 63 of
        175 records carried another session's body). The record therefore belongs
        to the call, not to the client: one dict per call, filled here before the
        request goes out, rewritten in place by a retry, and read back by the
        caller once the call has returned.
        """
        if exchange is None:
            return
        exchange["payload"] = dict(payload)
        exchange["status"] = 0
        exchange["headers"] = {}

    @staticmethod
    def _note_response(exchange: Optional[dict], resp) -> None:
        """Record the status and headers of the response this very call received."""
        if exchange is None:
            return
        exchange["status"] = resp.status_code
        exchange["headers"] = dict(resp.headers)

    def _make_payload(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        stream: bool = False,
        max_tokens: Optional[int] = None,
    ) -> dict:
        # A session may name its own model (host request, 2026-12-14). The choice
        # arrives through the context variable its turn set, never through
        # `self.config`: one client object serves every session, so storing it here
        # would let two concurrent turns overwrite each other's answer. Absent (a
        # title, a summary, any call outside a turn) means the global model.
        scoped = model_scope.current()
        # Host, 2026-12-17: one continued request may ask for more room than the
        # profile's answer size (see `length_continue_note`). A floor, never a
        # cut — a value under `max_tokens` changes nothing.
        budget = int(self.config.max_tokens)
        if max_tokens is not None and int(max_tokens) > budget:
            budget = int(max_tokens)
        payload: dict = {
            "model": scoped.api_model if scoped is not None else self.config.model,
            "messages": messages,
            "max_tokens": budget,
            "temperature": self.config.temperature,
        }
        if tools:
            payload["tools"] = tools
        if stream:
            payload["stream"] = True
            if self.config.stream_options is not None:
                payload["stream_options"] = self.config.stream_options
        return payload

    def _headers(self) -> dict:
        """The request headers, or a refusal if the key is the first-run placeholder.

        This is the single place ``api_key`` becomes a request, so it is the place the sentinel
        is worth recognising: ``~/.emrg/config.toml`` is created holding
        :data:`emrg.config.PLACEHOLDER_API_KEY`, and a host who has not edited it yet gets, by
        the old behaviour, a request spent on it and the provider's own puzzled 401 back — the
        product's own placeholder reported as a provider fault (issue #2256). The GUI never hit
        this, because ``main.js::isKeyConfigured`` (G117) intercepts the same value and opens
        the setup wizard; the CLI and TUI have no equivalent, so the refusal belongs here rather
        than in a client that may not be running.

        Refusing is the honest reading, not a convenience: the value is one this tree wrote to
        mean "no key", no provider can accept it, and the message can name the file the host has
        to edit — which the 401 cannot.

        An **empty** key is left alone. An OpenAI-compatible endpoint on localhost (Ollama,
        vLLM) takes no key at all, and ``LlmConfig.api_key`` defaults to ``""``, so a refusal
        on empty would break a configuration that works today. The GUI's extra check on empty
        is its own consumer's rule — it decides whether to open a wizard, not whether a request
        is doomed — and is not repeated here.
        """
        if self.config.api_key.strip() == PLACEHOLDER_API_KEY:
            raise RuntimeError(
                f"no API key is configured: the active profile still holds the first-run "
                f"placeholder {PLACEHOLDER_API_KEY!r}, which no provider accepts. Set your key "
                "— the GUI's Settings page writes it to the configuration service — and send "
                "the message again."
            )
        return {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": f"emrg/{__version__}",
        }

    def _advance_content_filter_ladder(
        self,
        payload: dict,
        original_messages: list[dict],
        stage: int,
        *,
        streaming: bool,
        already_streamed: int = 0,
        exchange: Optional[dict] = None,
    ) -> int:
        """Answer a filter-blocked answer with the next rung — or report honestly.

        Called when the provider returned HTTP 200 and then refused the model's
        own output (``finish_reason=content_filter``). Rewrites
        ``payload["messages"]`` in place with the next rung *plus* the
        shorter-output instruction, and returns the new ``stage`` so the caller
        can re-send.

        Raises :data:`CONTENT_FILTER_ERROR` when the ladder is spent. One
        implementation for both call sites, and that is the point: ``chat`` and
        ``chat_stream`` already spell the refusal ladder twice, and the whole
        reason :func:`content_risk_retry` exists is to keep the two from
        drifting apart. A refusal that no longer has a retry must never become
        an empty answer — that is the defect this path was written for.

        ``already_streamed`` is how much text of the *blocked* attempt had
        reached the caller; it is reported, never acted on, because deciding
        "may this attempt be retried?" belongs at the call site, where the fact
        is (the streaming path refuses to retry once anything visible has been
        yielded).
        """
        nxt = content_risk_retry(stage, original_messages)
        if nxt is None:
            logger.error(
                "LLM%s content filter blocked the answer again after %d retries "
                "(finish_reason=%s, %d character(s) already sent) — reporting it: "
                "an empty answer is not a finished turn",
                " stream" if streaming else "", len(CONTENT_RISK_LADDER),
                CONTENT_FILTER_FINISH, already_streamed,
            )
            raise RuntimeError(CONTENT_FILTER_ERROR)
        rung, rung_messages = nxt
        logger.warning(
            "LLM%s content filter blocked the answer (finish_reason=%s) — "
            "re-sending (%d of %d) with %s and the shorter-output instruction",
            " stream" if streaming else "", CONTENT_FILTER_FINISH,
            stage + 1, len(CONTENT_RISK_LADDER), CONTENT_RISK_RUNG_DESCRIPTION[rung],
        )
        payload["messages"] = content_filter_retry_messages(rung_messages)
        self._begin_exchange(exchange, payload)
        return stage + 1

    async def chat(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        exchange: Optional[dict] = None,
    ) -> dict:
        """Non-streaming chat completion with optional tool calling.

        Returns the full message dict from choices[0].message,
        which may contain 'content' (str or None) and/or 'tool_calls'.

        Retries on transient errors (429, 5xx) with exponential backoff.
        """
        client = await self._get_client()
        url = f"{self.config.base_url}/chat/completions"
        payload = self._make_payload(messages, tools, stream=False)
        headers = self._headers()

        # This call's own record, for llm.jsonl logging (issue #3225): the client
        # is shared by every session, so no field on it can hold "my" request.
        self._begin_exchange(exchange, payload)

        last_error = None
        # One-shot per rung: after a content-filter refusal the request is re-sent
        # once with the astral-plane codepoints written out, and — still refused —
        # once more with the text spaced out (`CONTENT_RISK_LADDER`). A refusal
        # after both is reported honestly: never retried again, never handed to
        # the chunked compactor (rant 2026-09-17T17:55:42, rant 2026-09-28T15:57:31).
        #
        # `original` is the payload as the caller wrote it, captured here and never
        # reassigned: every rung is built from it, so no retry sends a payload two
        # transforms made between them (`content_risk_retry`).
        original_messages = list(payload["messages"])
        content_risk_stage = 0
        for attempt in range(MAX_RETRIES + 1):
            # First attempt is the normal path — log nothing (rant
            # 2026-08-17T14:27:39: 1/4 on every request is noise); retries
            # already log via the "transient error ... retrying" warning,
            # this debug line only adds the attempt counter for retries.
            if attempt > 0:
                logger.debug("LLM request: url=%s model=%s (attempt %d/%d)",
                             _redact_text(url), self.config.model, attempt + 1, MAX_RETRIES + 1)

            resp = await client.post(url, headers=headers, json=payload)

            if resp.status_code == 200:
                self._note_response(exchange, resp)
                try:
                    data = _parse_json_body(resp.content)
                except (json.JSONDecodeError, UnicodeDecodeError, OSError, EOFError) as exc:
                    # Malformed body (e.g. truncated gzip / proxy error page).
                    # Treat as transient — retry with backoff instead of crashing
                    # (20260807: memory reflection died on gzip body without
                    # Content-Encoding, resp.json() raised UnicodeDecodeError).
                    if attempt < MAX_RETRIES:
                        delay = RETRY_BASE_DELAY * (2 ** attempt)
                        logger.warning(
                            "LLM response body unparseable (%s), retrying in %.1fs "
                            "(attempt %d/%d)",
                            type(exc).__name__, delay, attempt + 1, MAX_RETRIES,
                        )
                        await asyncio.sleep(delay)
                        last_error = RuntimeError(
                            f"LLM response body unparseable: {type(exc).__name__}"
                        )
                        continue
                    raise RuntimeError(
                        f"LLM response body unparseable: {type(exc).__name__}"
                    ) from exc
                choice = data["choices"][0]
                message = choice.get("message", {})
                # ── The provider refused the model's OWN output ───────
                # A 200 whose finish_reason is content_filter carries an empty
                # content, and every caller of this method (compact summary,
                # session title, memory reflection, task vibe check) would have
                # stored that empty string as the answer — the compact path
                # silently flattened the context (rant 2026-09-28T16:58:08).
                # Same one-shot ladder as the 400 path above, plus the
                # shorter-output instruction; then report.
                if choice.get("finish_reason") == CONTENT_FILTER_FINISH:
                    content_risk_stage = self._advance_content_filter_ladder(
                        payload, original_messages, content_risk_stage,
                        streaming=False,
                        exchange=exchange,
                    )
                    continue
                # Nothing came back and nothing was asked for: refuse, rather
                # than hand an empty string to a caller that treats it as text.
                if not message.get("content") and not message.get("tool_calls"):
                    raise RuntimeError(
                        "LLM request returned no answer at all "
                        f"(finish_reason={choice.get('finish_reason')!r}, "
                        "empty content and no tool calls) — an empty string is "
                        "not a summary, a title or a reflection"
                    )
                # The caller reads status, headers and payload off its own
                # exchange dict; usage and finish_reason ride there too (host,
                # 2026-12-22: 「先添加日志，记录完整」). Without this a compact —
                # the one call that resends the whole history — recorded no
                # token count at all.
                if exchange is not None:
                    exchange["usage"] = usage_record(data.get("usage"))
                    exchange["finish_reason"] = choice.get("finish_reason")
                return message

            text = resp.text[:500]
            # ── The provider refused the text itself ──────────────
            # Checked before the transient/length branches: a content refusal
            # arrives as a 400 and must never be read as "too long" (that
            # misreading is the self-lock of rant 2026-09-17T17:55:42).
            refusal = f"LLM request failed: {resp.status_code} - {_redact_text(text)}"
            if classify_llm_error(RuntimeError(refusal)) == CONTENT_RISK:
                nxt = content_risk_retry(content_risk_stage, original_messages)
                if nxt is not None:
                    rung, messages = nxt
                    content_risk_stage += 1
                    logger.warning(
                        "LLM content-filter refusal %d — re-sending (%s of %d) with %s: %s",
                        resp.status_code, content_risk_stage, len(CONTENT_RISK_LADDER),
                        CONTENT_RISK_RUNG_DESCRIPTION[rung], _redact_text(text)[:200],
                    )
                    payload["messages"] = messages
                    self._begin_exchange(exchange, payload)
                    continue
                logger.error(
                    "LLM content-filter refusal again after %d retries "
                    "(status=%d): %s", len(CONTENT_RISK_LADDER), resp.status_code,
                    _redact_text(text)[:500],
                )
            if resp.status_code in RETRYABLE_STATUSES and attempt < MAX_RETRIES:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(
                    "LLM transient error %d, retrying in %.1fs (attempt %d/%d): %s",
                    resp.status_code, delay, attempt + 1, MAX_RETRIES,
                    _redact_text(text)[:200],
                )
                await asyncio.sleep(delay)
                last_error = RuntimeError(
                    f"LLM request failed: {resp.status_code} - {_redact_text(text)}"
                )
                continue

            # 错误日志与异常信息脱敏：response headers 可能回显 set-cookie/auth，
            # body 可能含敏感回显；统一经脱敏 + 截断（防止 API key 等泄露到 emrgd.log / 会话）。
            reason = provider_error_message(text)
            if reason:
                # The provider wrote the answer down, and it is the only part of
                # this response a host can act on (rant 2026-11-02T18:47:04). The
                # headers stay out of this message on purpose: a reason with
                # `content-length` stitched onto it is the same unreadable line one
                # step later. When there is no reason the lines below are reachable
                # exactly as before, escapes and truncation included.
                logger.error("LLM error: %s %s", resp.status_code, reason)
                raise _with_provider_reason(
                    RuntimeError(
                        with_content_risk_hint(
                            f"LLM request failed: {resp.status_code} — {reason}"
                        )
                    ),
                    reason,
                )
            hdr = _redact_headers(dict(resp.headers))
            text_redacted = _redact_text(text)
            logger.error("LLM error: %s headers=%s body=%s", resp.status_code, hdr, text_redacted[:2000])
            raise RuntimeError(
                with_content_risk_hint(
                    f"LLM request failed: {resp.status_code} headers={hdr} body={text_redacted[:2000]}"
                )
            )

        raise last_error  # type: ignore[misc]

    async def chat_stream(
        self,
        messages: list[dict],
        tools: Optional[list[dict]] = None,
        exchange: Optional[dict] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncIterator[dict]:
        """Streaming chat with optional tool calling.

        Yields dicts of shape:
            {"content": str | None, "tool_calls": list[dict] | None,
             "finish_reason": str | None, "usage": dict | None,
             "reasoning": str | None}

        tool_calls are accumulated across chunks (by index). Each yield
        carries the current accumulated state so callers can track progress.

        ``reasoning`` (rant 2026-08-18T09:43:23) carries the accumulated
        think/chain-of-thought text (``reasoning_content`` / ``reasoning``
        deltas) or None when the model does not reason. Usage may include
        ``reasoning_tokens`` when the API reports it, and ``cache_hit_tokens``
        when the API reports prompt caching (rant 2026-08-23T09:17:14).

        The final yield includes usage (prompt_tokens, completion_tokens)
        when the API provides it.

        ``max_tokens`` raises this one request's output budget above
        `LlmConfig.max_tokens` (a floor — a lower value changes nothing); absent
        is the profile's own size.

        Finish reasons: "stop" (final text), "tool_calls" (model wants tools),
        "length" (max_tokens hit), "content_filter" (blocked).

        Retries on transient HTTP errors (429, 5xx) with exponential backoff,
        same as chat().
        """
        client = await self._get_client()
        url = f"{self.config.base_url}/chat/completions"
        payload = self._make_payload(messages, tools, stream=True, max_tokens=max_tokens)
        headers = {**self._headers(), "Accept": "text/event-stream"}

        # This call's own record, for llm.jsonl logging (issue #3225): the client
        # is shared by every session, so no field on it can hold "my" request.
        self._begin_exchange(exchange, payload)

        logger.debug("LLM stream: url=%s model=%s", _redact_text(url), self.config.model)

        # Accumulated state across chunks (reset on retry)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tc_by_index: dict[int, dict] = {}

        last_error = None
        # Same ladder as `chat()` — one-shot per rung, each built from the payload
        # as the caller wrote it (rant 2026-09-28T15:57:31).
        original_messages = list(payload["messages"])
        content_risk_stage = 0
        # The usage this attempt reported, whichever chunk carried it. Remembered
        # outside the chunk loop because a provider may send it on a chunk with no
        # choices, which that loop skips.
        last_usage: dict | None = None
        for attempt in range(MAX_RETRIES + 1):
            # First attempt silent (rant 2026-08-17T14:27:39) — the retrying
            # warning already logs the retry; this adds the attempt counter.
            if attempt > 0:
                logger.debug("LLM stream attempt %d/%d", attempt + 1, MAX_RETRIES + 1)
            # Reset accumulators before each attempt
            content_parts[:] = []
            reasoning_parts[:] = []
            tc_by_index.clear()
            last_usage = None
            # True once a delta has been yielded to the caller. Retrying after
            # that point would duplicate already-streamed content/broadcasts,
            # so transport errors mid-stream after a yield are NOT retried
            # (rant 2026-08-31T12:53:13).
            yielded_delta = False

            try:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code != 200:
                        text = await resp.aread()
                        # Content-filter refusal: the same one-shot-per-rung ladder
                        # as chat() (rant 2026-09-17T17:55:42, rant
                        # 2026-09-28T15:57:31). This branch runs before any delta is
                        # yielded, so retrying here cannot duplicate streamed content.
                        refusal = (
                            f"LLM stream request failed: {resp.status_code} - "
                            f"{_redact_text(text)[:500]}"
                        )
                        if classify_llm_error(RuntimeError(refusal)) == CONTENT_RISK:
                            nxt = content_risk_retry(content_risk_stage, original_messages)
                            if nxt is not None:
                                rung, messages = nxt
                                content_risk_stage += 1
                                logger.warning(
                                    "LLM stream content-filter refusal %d — re-sending "
                                    "(%s of %d) with %s: %s",
                                    resp.status_code, content_risk_stage,
                                    len(CONTENT_RISK_LADDER),
                                    CONTENT_RISK_RUNG_DESCRIPTION[rung],
                                    _redact_text(text)[:200],
                                )
                                payload["messages"] = messages
                                self._begin_exchange(exchange, payload)
                                continue
                            logger.error(
                                "LLM stream content-filter refusal again after %d "
                                "retries (status=%d): %s", len(CONTENT_RISK_LADDER),
                                resp.status_code, _redact_text(text)[:500],
                            )
                        if resp.status_code in RETRYABLE_STATUSES and attempt < MAX_RETRIES:
                            delay = RETRY_BASE_DELAY * (2 ** attempt)
                            logger.warning(
                                "LLM stream transient error %d, retrying in %.1fs "
                                "(attempt %d/%d): %s",
                                resp.status_code, delay, attempt + 1, MAX_RETRIES,
                                _redact_text(text)[:200],
                            )
                            await asyncio.sleep(delay)
                            last_error = RuntimeError(
                                f"LLM stream request failed: {resp.status_code} - {_redact_text(text)[:500]}"
                            )
                            continue
                        reason = provider_error_message(text)
                        if reason:
                            # `text` here is `bytes` from `aread()`, which is why this
                            # branch printed `b'...\xe7\x82\xb9...'` before: the body
                            # is handed to a redactor that takes str, so the f-string
                            # rendered the object's repr (rant 2026-11-02T18:47:04).
                            # The same extraction answers both paths, so they cannot
                            # drift apart.
                            logger.error("LLM stream error: %s %s", resp.status_code, reason)
                            raise _with_provider_reason(
                                RuntimeError(
                                    with_content_risk_hint(
                                        f"LLM stream request failed: {resp.status_code} — {reason}"
                                    )
                                ),
                                reason,
                            )
                        logger.error("LLM stream error: %s %s", resp.status_code, _redact_text(text)[:500])
                        hdr = _redact_headers(dict(resp.headers))
                        raise RuntimeError(
                            with_content_risk_hint(
                                f"LLM stream request failed: {resp.status_code} "
                                f"headers={hdr} body={_redact_text(text)[:1000]}"
                            )
                        )

                    # Capture response metadata for llm.jsonl logging
                    self._note_response(exchange, resp)

                    # True when this attempt's verdict was the provider's content
                    # filter rather than an answer; decided inside the loop, acted
                    # on after it (rant 2026-09-28T16:58:08).
                    blocked = False

                    async for line in resp.aiter_lines():
                        line = line.strip()
                        if not line or line == "[DONE]" or not line.startswith("data: "):
                            continue

                        json_str = line[6:]
                        try:
                            chunk = json.loads(json_str)
                        except json.JSONDecodeError:
                            # The rule before the window, the module's own stated convention
                            # (see `_redact_text`): `json_str` is raw text off the wire, so the
                            # window must not be the only thing that happens to it.
                            logger.debug("SSE parse skip: %s", _redact_text(json_str)[:80])
                            continue

                        # A provider may report usage on a chunk that carries no
                        # choices (OpenAI's `include_usage` final chunk does), which
                        # the skip below would drop: read it first.
                        chunk_usage = usage_record(chunk.get("usage"))
                        if chunk_usage is not None:
                            last_usage = chunk_usage

                        choices = chunk.get("choices", [])
                        if not choices:
                            continue

                        delta = choices[0].get("delta", {})
                        finish = choices[0].get("finish_reason")

                        # Accumulate text content
                        text_content = delta.get("content", "")
                        if text_content:
                            content_parts.append(text_content)

                        # Accumulate reasoning / think block (rant 2026-08-18T09:43:23):
                        # DeepSeek sends `reasoning_content`, OpenAI-compatible
                        # endpoints may send `reasoning` — accept both field names,
                        # accumulating per-delta like content_parts.
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
                        if reasoning:
                            reasoning_parts.append(reasoning)

                        # Accumulate tool_calls from delta
                        for tc in delta.get("tool_calls", []):
                            idx = tc.get("index", 0)
                            if idx not in tc_by_index:
                                tc_by_index[idx] = {
                                    "index": idx,
                                    "id": tc.get("id", ""),
                                    "function": {"name": "", "arguments": ""},
                                }
                            acc = tc_by_index[idx]
                            if tc.get("id"):
                                acc["id"] = tc["id"]
                            fn = tc.get("function", {})
                            if fn.get("name"):
                                acc["function"]["name"] = fn["name"]
                            if fn.get("arguments"):
                                acc["function"]["arguments"] += fn["arguments"]

                        # Build current accumulated tool_calls list
                        current_tool_calls: list[dict] | None = None
                        if tc_by_index:
                            current_tool_calls = [
                                tc_by_index[i] for i in sorted(tc_by_index.keys())
                            ]

                        # The latest usage seen anywhere in this stream
                        usage_out = last_usage

                        # The provider refused the model's own output (rant
                        # 2026-09-28T16:58:08), decided BEFORE the yield so no
                        # finish_reason=content_filter ever reaches a caller that
                        # would read it as this round's verdict. Retried only
                        # while this attempt produced nothing usable: an attempt
                        # whose text or tool calls were already streamed cannot be
                        # re-sent without duplicating them (the same rule the
                        # transport retry below obeys through `yielded_delta`).
                        if (
                            finish == CONTENT_FILTER_FINISH
                            and not content_parts
                            and not tc_by_index
                        ):
                            blocked = True
                            break

                        # Any yield = the caller has seen (and likely broadcast)
                        # this delta — no retry past this point.
                        yielded_delta = True
                        yield {
                            "content": text_content or None,
                            "tool_calls": current_tool_calls,
                            "finish_reason": finish,
                            "usage": usage_out,
                            # accumulated think text; None when the model does not
                            # reason (rant 2026-08-18T09:43:23 — only on response side)
                            "reasoning": "".join(reasoning_parts) or None,
                        }

                        # On finish, we're done with this stream. The caller reads
                        # status, headers and payload off its own exchange dict; usage
                        # and finish_reason ride there too, the way `chat()` fills them
                        # (host, 2026-12-22). Without this a streaming caller records no
                        # token count — the compact has streamed since v0.4.31, and its
                        # four records after that upgrade carried an empty usage, so
                        # whether the provider served the prefix from cache could not be
                        # read back out of llm.jsonl at all.
                        if finish:
                            if exchange is not None:
                                exchange["usage"] = usage_out
                                exchange["finish_reason"] = finish
                            return

                    if blocked:
                        content_risk_stage = self._advance_content_filter_ladder(
                            payload, original_messages, content_risk_stage,
                            streaming=True,
                            exchange=exchange,
                        )
                        continue
            except httpx.TransportError as exc:
                # Transient transport failure while streaming — httpx.ReadTimeout
                # (no data block for the 120s read timeout), ConnectError,
                # RemoteProtocolError (connection dropped), etc. Previously these
                # bubbled straight out of the iterator, skipping the retry loop
                # and killing the whole tool round (rant 2026-08-31T12:53:13).
                # Retry only while no delta has been yielded yet — once the
                # caller has seen a yield, a retry would duplicate the already
                # streamed/broadcast content.
                last_error = RuntimeError(
                    f"LLM stream transport error: {type(exc).__name__}"
                )
                if not yielded_delta and attempt < MAX_RETRIES:
                    delay = RETRY_BASE_DELAY * (2 ** attempt)
                    logger.warning(
                        "LLM stream %s, retrying in %.1fs (attempt %d/%d)",
                        type(exc).__name__, delay, attempt + 1, MAX_RETRIES,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

            # Stream ended without finish_reason (e.g. connection drop
            # mid-stream). Treat as transient error — retry if attempts remain.
            last_error = RuntimeError(
                "LLM stream ended without finish_reason"
            )
            if attempt < MAX_RETRIES:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(
                    "LLM stream ended prematurely, retrying in %.1fs "
                    "(attempt %d/%d)",
                    delay, attempt + 1, MAX_RETRIES,
                )
                await asyncio.sleep(delay)
                continue

        raise last_error  # type: ignore[misc]

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None
