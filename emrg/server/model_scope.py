"""Which model a set of requests is sent to, and where that answer came from.

A conversation may name its own model (host request, 2026-12-14): "this session
uses X", and "back to the global model" is the same switch with no name. The
daemon's model state is one shared object (`self.llm.config`), so *storing* a
session's choice there would be a second way to write the global model — two
sessions running at once would overwrite each other's answer mid-turn.

So the choice travels beside the work rather than on the shared object: a context
variable, set by the turn's own wrapper (`EmrgServer._run_tool_loop_locked`) and
read where the request is built. `asyncio` gives every turn its own task, and a
task's context is its own, so two concurrent sessions cannot see each other's
choice; the reset in that wrapper's `finally` is what keeps a later call made
outside any turn (a title, a summary) on the global model instead of inheriting
the last turn's.

`ModelChoice` is the resolved triple, not the name the host typed: a name becomes
an API id, a context window and an image capability, and a reader that resolved
two of the three would send one model's request at another model's budget. The
resolver that fills it in is `emrg.config.find_model_entry` /
`resolve_model_vision`, the same pair `/model` already goes through.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Iterator, Optional


@dataclass(frozen=True)
class ModelChoice:
    """One model, resolved: what to ask for, and what it can do.

    ``name`` is the spelling the host used (what a `/model` switch received, and
    what `[[llm.models]]` entries are matched by); ``api_model`` is what the
    request's ``model`` field carries. They differ whenever a profile gives an
    entry a display name — and the difference is why one field is not enough.
    """

    name: str = ""
    api_model: str = ""
    context_window: int = 0
    vision: bool = False
    #: ``"entry"`` or ``"top-level-default"`` — which of the two decided ``vision``
    #: (rant 2026-09-17T16:53:02). Carried, never re-derived by a reader.
    vision_source: str = ""
    #: True when nothing was chosen for this session and the global profile's
    #: model applies. A frame says so rather than sending the global name again:
    #: "this session follows the global model" and "this session was set to the
    #: model the global one happens to be right now" are different states that
    #: would otherwise read the same (the moment the global model moves, they part).
    inherits_global: bool = True


_current: ContextVar[Optional[ModelChoice]] = ContextVar(
    "emrg_model_scope", default=None
)


def current() -> Optional[ModelChoice]:
    """The choice the work now being done belongs to, or ``None`` for the global one."""
    return _current.get()


def enter(choice: Optional[ModelChoice]) -> Optional[Token]:
    """Make ``choice`` the model for this task until :func:`leave`.

    ``None`` sets nothing, so a caller that has no answer (a session-less path)
    leaves whatever was there — and there is nothing to restore.
    """
    if choice is None:
        return None
    return _current.set(choice)


def leave(token: Optional[Token]) -> None:
    """Undo one :func:`enter`. An absent token is a no-op, never a reset to None."""
    if token is not None:
        _current.reset(token)


@contextmanager
def scoped(choice: Optional[ModelChoice]) -> Iterator[None]:
    """`enter` / `leave` as a block, for callers that can hold one."""
    token = enter(choice)
    try:
        yield
    finally:
        leave(token)
