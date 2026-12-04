"""The model-facing name of one MCP tool.

An MCP server names its own tools, and the two namespaces it draws from are not
the ones the model API accepts: a server may publish ``read file`` or a 90
character name, while a function name is ``[A-Za-z0-9_-]`` within a bounded
length. The public name is therefore derived, and the derivation has to be a
*function* — same identity in, same name out — because the name is what the
model calls and what the registry is keyed by.

The identity is the pair ``(server, raw)``, never the public name alone: the raw
name is what goes back on the wire, and parsing it out of a normalized public
name is lossy the moment replacement fires. So the mapping is stored beside the
executor that needs it, and this module only answers the forward direction.

Two identities must not collapse into one public name. Normalization can do that
on its own — ``a.b`` and ``a b`` both become ``a_b`` — so whenever replacement
or truncation actually changed the clean spelling, a digest of the identity is
appended. A name that survives verbatim keeps no digest, which is what makes the
common case readable.
"""

from __future__ import annotations

import hashlib
import re

#: Longest public name the function-calling API accepts. A wire constant, not a
#: setting: the model is the reader, and no host can raise its limit.
MAX_PUBLIC_NAME_LENGTH = 64

#: Hex characters of the identity digest appended when normalization is lossy.
DIGEST_LENGTH = 12

_INVALID = re.compile(r"[^A-Za-z0-9_-]")

#: Server names are interpolated into the public name, so they carry the same
#: restriction minus the length budget the whole name spends.
SERVER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def public_tool_name(server: str, raw: str) -> str:
    """The name the model sees and calls for one MCP tool.

    :param server: the configured server name — the local namespace.
    :param raw: the tool's own name, as the server published it.
    :returns: ``mcp__<server>__<raw>`` when that already fits the function-name
        contract, otherwise the same string normalized and shortened, with a
        digest of the identity appended so two tools cannot share a name.
    """
    clean = f"mcp__{server}__{raw}"
    normalized = _INVALID.sub("_", clean)
    if normalized == clean and len(clean) <= MAX_PUBLIC_NAME_LENGTH:
        return clean
    digest = hashlib.sha256(
        f"{server}\x00{raw}".encode("utf-8")
    ).hexdigest()[:DIGEST_LENGTH]
    budget = MAX_PUBLIC_NAME_LENGTH - DIGEST_LENGTH - 1
    return f"{normalized[:budget]}_{digest}"


def valid_server_name(name: str) -> bool:
    """Whether ``name`` can serve as the namespace in a public tool name."""
    return bool(SERVER_NAME_PATTERN.match(name))
