"""Direct identity observations only. No database, contact hints or host lookups."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

# Presence-only markers may identify a provider to an operator. Their values
# are never session IDs or inputs to ownership and contact decisions.
_MARKERS = {
    "CODEX_THREAD_ID": ("codex", True),
    "CODEX_SESSION_ID": ("codex", True),
    "CLAUDE_CODE_SESSION_ID": ("claude", True),
    "ANTIGRAVITY_CONVERSATION_ID": ("antigravity", True),
    "CLAUDECODE": ("claude", False),
    "ANTIGRAVITY_HARNESS_PATH": ("antigravity", False),
}
_NATIVE = {k: p for k, (p, identity) in _MARKERS.items() if identity}
_PROFILES = {
    "codex": "CODEX_HOME",
    "claude": "CLAUDE_CONFIG_DIR",
    "antigravity": "ANTIGRAVITY_HOME",
}
_SCOPE = ("T3CODE_ENVIRONMENT_ID", "T3CODE_HOME", "T3CODE_PROVIDER_INSTANCE_ID")
_CHILD = {
    "CLAUDE_CODE_AGENT_ID": "claude",
    "CLAUDE_CODE_SUBAGENT_ID": "claude",
    "CODEX_SUBAGENT_ID": "codex",
}
_ROOT = "ANTIGRAVITY_ROOT_CONVERSATION_ID"
# Set by several programs for the commands they run. Claude Code's starts with its name.
_ANY_AGENT = "AI_AGENT"
AGENT_ENVIRONMENT = (
    "T3CODE_THREAD_ID",
    _ROOT,
    _ANY_AGENT,
    *_MARKERS,
    *_SCOPE,
    *_PROFILES.values(),
    *_CHILD,
)


def provider_hint(env: Mapping[str, str] | None = None) -> str:
    """Report a single detected provider, including presence-only signals."""
    source = os.environ if env is None else env
    active = {provider for key, (provider, _) in _MARKERS.items() if source.get(key)}
    return next(iter(active)) if len(active) == 1 else "unknown"


def agents(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """Every agent that left a sign of itself here, also one that names no session or only a child of it.

    ``t3`` stands for a T3 thread whose program is not named, ``agent`` for a program this module does not know. Nothing
    at all means a person at a terminal. Where a program keeps its files is a setting that people have too, so that is
    no sign."""
    source = os.environ if env is None else env
    found = {name for key, (name, _) in _MARKERS.items() if source.get(key)}
    found |= {name for key, name in _CHILD.items() if source.get(key)}
    if source.get(_ROOT):
        found.add("antigravity")
    if named := source.get(_ANY_AGENT, ""):
        found.add("claude" if named.startswith("claude-code") else "agent")
    if source.get("T3CODE_THREAD_ID") and not found:
        found.add("t3")
    return frozenset(found)


def link_scope(provider: str, env: Mapping[str, str] | None = None) -> str:
    """Keep local routing hints separate across hosts and provider profiles."""
    from harness_core.paths import t3_home

    source = os.environ if env is None else env
    fields = [
        provider,
        source.get("T3CODE_ENVIRONMENT_ID", ""),
        str(t3_home(source)),
        source.get("T3CODE_PROVIDER_INSTANCE_ID", ""),
        source.get(_PROFILES[provider], ""),
    ]
    return hashlib.sha256("\0".join(fields).encode()).hexdigest()


def link_scopes() -> list[str]:
    # A hook with only a session ID has no reliable provider label.
    return [link_scope(provider) for provider in _PROFILES]


@dataclass(frozen=True)
class Actor:
    thread_id: str
    provider: str
    steerable: bool
    # Keep positional construction, equality and logging compatible. A supplied
    # environment or payload is a snapshot, never re-read from a later process.
    observed: frozenset[str] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )


def native_markers(env: Mapping[str, str] | None = None) -> tuple[tuple[str, str], ...]:
    """Provider marker names and values, including distinct thread/session IDs."""
    source = os.environ if env is None else env
    return tuple(
        (key, value) for key in _NATIVE if (value := source.get(key, "").strip())
    )


def is_native_child(*, conversation: object = None, root: object = None) -> bool:
    """A missing root ID alone says nothing about whether a session is a child."""
    conversation = conversation or os.getenv("ANTIGRAVITY_CONVERSATION_ID")
    root = root or os.getenv("ANTIGRAVITY_ROOT_CONVERSATION_ID")
    return any(os.getenv(key) for key in _CHILD) or bool(
        conversation and root and conversation != root
    )


def direct_pairings(actor: Actor) -> dict[str, str]:
    """Only direct CLI observations made by one known root provider can pair."""
    if (
        not actor.steerable
        # harness: allow-raw-thread-equality Observe the actual host ID before associating native IDs.
        or actor.thread_id != os.getenv("T3CODE_THREAD_ID")
        or is_native_child()
    ):
        return {}
    markers = native_markers()
    if {_NATIVE[key] for key, _ in markers} != {actor.provider}:
        return {}
    observed = actor_ids(actor)
    return {
        value: key
        for key, value in markers
        # harness: allow-raw-thread-equality Exclude the literal host ID from the native observations.
        if value in observed and value != actor.thread_id
    }


def current_actor(
    env: Mapping[str, str] | None = None, *, session_id: object = None
) -> Actor:
    """Choose one write ID and retain every co-present ID for compatibility reads."""
    source = os.environ if env is None else env
    host = source.get("T3CODE_THREAD_ID", "").strip()
    markers = native_markers(source)
    payload = session_id.strip() if isinstance(session_id, str) else ""
    observed = frozenset(v for v in (host, payload, *(v for _, v in markers)) if v)
    if not observed:
        return Actor(f"shell:{os.getpid()}", "shell", False, observed=frozenset())
    # Provider selection is independent of whether the T3 ID was supplied.
    native = next(
        (
            (provider, value)
            for provider in ("antigravity", "codex", "claude")
            for key, value in markers
            if _NATIVE[key] == provider
        ),
        None,
    )
    provider, preferred = native or ("t3" if host else "agent", payload)
    return Actor(
        host or preferred,
        provider,
        bool(host),
        observed=observed if env is not None or payload else None,
    )


def actor_ids(actor: Actor) -> frozenset[str]:
    """Only expand manually constructed actors if the supplied ID matches the caller."""
    observed = actor.observed
    if observed is None:
        observed = current_actor(os.environ).observed
    if observed and actor.thread_id in observed:
        return observed
    return frozenset((actor.thread_id,))


def owns_thread(actor: Actor, thread_id: str) -> bool:
    """Use actor_ids once outside a loop when comparing many owners."""
    return thread_id in actor_ids(actor)


def owner_ids(thread_id: str) -> frozenset[str]:
    """Expand a stored owner only if it identifies the current actor."""
    return actor_ids(Actor(thread_id, "agent", False))
