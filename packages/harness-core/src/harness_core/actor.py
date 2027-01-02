from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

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
_CHILD = {
    "CLAUDE_CODE_AGENT_ID": "claude",
    "CLAUDE_CODE_SUBAGENT_ID": "claude",
    "CODEX_SUBAGENT_ID": "codex",
}
_ROOT = "ANTIGRAVITY_ROOT_CONVERSATION_ID"
_T3_AGENT = "T3CODE_LISTENER_OWNER"
ONLY_AGENTS = (*(key for key, name in _NATIVE.items() if name != "codex"), _ROOT, _T3_AGENT)
_ANY_AGENT = "AI_AGENT"
_OTHERS = {
    "COPILOT_AGENT_SESSION_ID": "copilot",
    "COPILOT_CLI": "copilot",
    "CURSOR_CONVERSATION_ID": "cursor",
    "CURSOR_AGENT": "cursor",
    "OPENCODE": "opencode",
}
_ALSO_A_PERSONS = {"OPENCODE": "OPENCODE_TERMINAL"}
_SESSIONS = {
    "codex": ("codex", "CODEX_THREAD_ID"),
    "claude": ("claudeAgent", "CLAUDE_CODE_SESSION_ID"),
    "antigravity": ("antigravity", "ANTIGRAVITY_CONVERSATION_ID"),
    "copilot": ("githubCopilot", "COPILOT_AGENT_SESSION_ID"),
}
_CHILD_HAS_ITS_OWN_SESSION = {"codex": True, "claude": False, "antigravity": False, "copilot": False}


class Session(NamedTuple):
    driver: str
    native: str
    child_has_its_own: bool


def agents(env: Mapping[str, str] | None = None) -> frozenset[str]:
    source = os.environ if env is None else env
    found = {name for key, (name, _) in _MARKERS.items() if source.get(key)}
    found |= {name for key, name in _CHILD.items() if source.get(key)}
    if source.get(_ROOT):
        found.add("antigravity")
    if named := source.get(_ANY_AGENT, ""):
        found.add("claude" if named.startswith("claude-code") else "agent")
    found = found or set(others(source).values())
    if not found and (source.get("T3CODE_THREAD_ID") or source.get(_T3_AGENT)):
        found.add("t3")
    return frozenset(found)


def others(env: Mapping[str, str]) -> dict[str, str]:
    return {key: name for key, name in _OTHERS.items() if env.get(key) and not env.get(_ALSO_A_PERSONS.get(key, ""))}


def named(env: Mapping[str, str] | None = None) -> frozenset[str]:
    source = os.environ if env is None else env
    names = (agents(source) | frozenset(others(source).values())) - {"t3"}
    clear = names - {"agent"}
    return clear if source.get(_ANY_AGENT) in clear else names


def session(env: Mapping[str, str] | None = None) -> Session:
    source = os.environ if env is None else env
    names = named(source)
    return _session(source, next(iter(names)) if len(names) == 1 else "")


def told_apart_from_children(env: Mapping[str, str] | None = None) -> list[Session]:
    source = os.environ if env is None else env
    return [who for name in _SESSIONS if (who := _session(source, name)).native and who.child_has_its_own]


def _session(source: Mapping[str, str], name: str) -> Session:
    driver, key = _SESSIONS.get(name, ("", ""))
    native = source.get(key, "")
    if name == "antigravity" and native != source.get(_ROOT):
        native = ""
    return Session(driver, native, _CHILD_HAS_ITS_OWN_SESSION.get(name, False))


def link_scope(provider: str, env: Mapping[str, str] | None = None) -> str:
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
    return [link_scope(provider) for provider in _PROFILES]


@dataclass(frozen=True)
class Actor:
    thread_id: str
    provider: str
    steerable: bool
    observed: frozenset[str] | None = field(default=None, kw_only=True, repr=False, compare=False)


def native_markers(env: Mapping[str, str] | None = None) -> tuple[tuple[str, str], ...]:
    source = os.environ if env is None else env
    return tuple((key, value) for key in _NATIVE if (value := source.get(key, "").strip()))


def is_native_child(*, conversation: object = None, root: object = None) -> bool:
    conversation = conversation or os.getenv("ANTIGRAVITY_CONVERSATION_ID")
    root = root or os.getenv("ANTIGRAVITY_ROOT_CONVERSATION_ID")
    return any(os.getenv(key) for key in _CHILD) or bool(conversation and root and conversation != root)


def direct_pairings(actor: Actor) -> dict[str, str]:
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


def current_actor(env: Mapping[str, str] | None = None, *, session_id: object = None) -> Actor:
    source = os.environ if env is None else env
    host = source.get("T3CODE_THREAD_ID", "").strip()
    markers = native_markers(source)
    payload = session_id.strip() if isinstance(session_id, str) else ""
    observed = frozenset(v for v in (host, payload, *(v for _, v in markers)) if v)
    if not observed:
        return Actor(f"shell:{os.getpid()}", "shell", False, observed=frozenset())
    native = next(
        ((provider, value) for provider in ("antigravity", "codex", "claude") for key, value in markers if _NATIVE[key] == provider),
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
    observed = actor.observed
    if observed is None:
        observed = current_actor(os.environ).observed
    if observed and actor.thread_id in observed:
        return observed
    return frozenset((actor.thread_id,))


def owns_thread(actor: Actor, thread_id: str) -> bool:
    return thread_id in actor_ids(actor)


def owner_ids(thread_id: str) -> frozenset[str]:
    return actor_ids(Actor(thread_id, "agent", False))
