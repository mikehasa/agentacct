from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from .install_guide import session_start_additional_context
from .store_resolution import (
    ENV_STORE_DIR,
    StoreResolutionError,
    claude_worktree_owner_path_text,
    store_env_dir_value,
    worktree_owner_root,
)

HookAction = Literal["allow", "checkpoint", "block"]


@dataclass(frozen=True)
class HookDecision:
    decision: HookAction
    reason: str
    risk: Literal["low", "medium", "high"] = "low"

    def to_json(self) -> dict[str, Any]:
        # frozen: the "agent_sentinel" decision key predates the Agent
        # agentacct rename; installed hook wrappers/consumers parse this exact
        # field forever, so it is wire vocabulary, not branding.
        return {
            "agent_sentinel": {
                "decision": self.decision,
                "risk": self.risk,
                "reason": self.reason,
            }
        }


_DESTRUCTIVE_PATTERNS = [
    re.compile(r"\brm\s+-[^\n;|&]*r[^\n;|&]*f\b"),
    re.compile(r"\bsudo\s+(shutdown|reboot|halt|poweroff)\b"),
    re.compile(r"\bmkfs(\.|\s|$)"),
    re.compile(r"\bdd\s+.*\bof=/dev/"),
    re.compile(r"\bchmod\s+-R\s+777\b"),
]

_NETWORK_PATTERNS = [
    re.compile(r"\bcurl\b.*\|\s*(sh|bash)\b"),
    re.compile(r"\bwget\b.*\|\s*(sh|bash)\b"),
    re.compile(r"\bnpm\s+install\b"),
    re.compile(r"\bpip\s+install\b"),
]

_WRITE_OR_GIT_PATTERNS = [
    re.compile(r"\bgit\s+push\b"),
    re.compile(r"\bgit\s+reset\s+--hard\b"),
    re.compile(r"\bgit\s+clean\s+-"),
]


def _command_from_event(event: dict[str, Any]) -> str:
    tool_input = event.get("tool_input") or event.get("input") or {}
    if not isinstance(tool_input, dict):
        return ""
    return str(tool_input.get("command") or tool_input.get("cmd") or "")


def evaluate_claude_code_event(event: dict[str, Any]) -> HookDecision:
    """Evaluate a Claude Code-style hook event.

    This is an intentionally small first-pass policy engine. It does not try to
    replace Claude Code permissions; it provides a reusable agentacct decision
    shape that can later be wired into hook installers, budgets, and audits.
    """
    tool_name = str(event.get("tool_name") or event.get("tool") or "").lower()
    command = _command_from_event(event).strip()

    if tool_name in {"read", "grep", "glob", "ls"}:
        return HookDecision("allow", "read-only tool allowed", "low")

    if tool_name == "bash" or command:
        lowered = command.lower()
        for pattern in _DESTRUCTIVE_PATTERNS:
            if pattern.search(lowered):
                return HookDecision("block", f"blocked destructive shell command: {pattern.pattern}", "high")
        for pattern in _NETWORK_PATTERNS:
            if pattern.search(lowered):
                return HookDecision("checkpoint", "network/install shell command needs human review", "medium")
        for pattern in _WRITE_OR_GIT_PATTERNS:
            if pattern.search(lowered):
                return HookDecision("checkpoint", "repository-mutating command needs human review", "medium")
        return HookDecision("allow", "shell command allowed by initial policy", "low")

    if tool_name in {"write", "edit", "multiedit"}:
        return HookDecision("checkpoint", "file-mutating tool needs review in initial policy", "medium")

    return HookDecision("allow", "no blocking rule matched", "low")


def evaluate_stdin_json(raw: str) -> dict[str, Any]:
    try:
        event = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        return HookDecision("block", f"invalid hook event JSON: {exc}", "high").to_json()
    if not isinstance(event, dict):
        return HookDecision("block", "hook event must be a JSON object", "high").to_json()
    return evaluate_claude_code_event(event).to_json()


# --- Claude Code hook -> agentacct client-context bridge -----------------------
#
# Claude Code exposes session_id/transcript_path ONLY to hooks (stdin JSON),
# never to the model or MCP servers. The hook persists a small, secret-free
# "current client context" file under the project store so the MCP server can
# hand real, client-derived join ids to sections without the model guessing.

CLAUDE_CODE_HOOK_CONTEXT_RELATIVE_PATH = Path("client-context/claude-code.json")
# Per-session context files (one per client session) live next to the legacy
# single slot. The legacy slot is still dual-written so MCP server processes
# running pre-multi-slot code keep working until they restart.
CLAUDE_CODE_HOOK_CONTEXT_DIR_RELATIVE_PATH = Path("client-context/claude-code")
# frozen: historical stores/logs/files carry this schema string forever (the
# live hook writes it into store files); stored identifiers are data format,
# not branding — never rename.
CLAUDE_CODE_HOOK_CONTEXT_SCHEMA = "agent-sentinel.client-context.v1"
# The PreToolUse hook fires before every tool call (matcher "*"), including the
# MCP section call itself, so during active work the file is seconds old. The
# TTL only bounds the tail risk of a context surviving into a later session
# (e.g. /clear followed by MCP-only work that never fires a hooked tool).
CLAUDE_CODE_HOOK_CONTEXT_MAX_AGE_SECONDS = 1800.0
_MAX_CONTEXT_ID_LENGTH = 240
# Bound on live per-session context files; oldest are pruned beyond this.
_HOOK_CONTEXT_MAX_FILES = 16
# Ancestry captured by the hook CLI (wrapper python -> optional sh -> claude
# -> terminal ...): depth 12 leaves a large margin above the claude process.
_HOOK_ANCESTOR_MAX_DEPTH = 12
# Ancestry used by the consuming MCP server: its parent (or grandparent when
# spawned via a non-exec'ing shell) is its own claude process. Keeping this
# shallow prevents false lineage matches through shared distant ancestors
# (terminal emulator, launchd).
_CONSUMER_ANCESTOR_MAX_DEPTH = 2
# Orphaned atomic-write temp files older than this are cleaned up.
_HOOK_CONTEXT_TMP_MAX_AGE_SECONDS = 300.0
# Persisted ancestor pid lists longer than this are dropped (not trusted).
_MAX_HOOK_ANCESTOR_PIDS = 16


# Clients whose hook bridge captures a session context file. The bridge is
# mechanism-identical across them (same snake_case stdio keys), so the only
# per-client part is which file the context lives in and which client name the
# validator accepts. Measured reason this matters: Codex recorded 1,161 sections
# with ZERO carrying a client_session_id, because the validator below hardcoded
# "claude-code" and dropped every Codex context before it could be inherited --
# which is why 61% of work items never joined to usage.
#
# kimi-code is here for the same measured reason: its MCP tools ARE called
# (sections/checks land in the store) but Kimi Code passes no session id to the
# model or the MCP server, so every section arrived with no client_session_id
# and joined nothing. Its hooks DO carry the session id (``session_<uuid>`` --
# the same value the kimi-code usage importer records), so the hook bridge is
# the one channel that can supply it.
HOOK_CONTEXT_CLIENTS = ("claude-code", "codex", "kimi-code")


def _client_context_slug(client: str) -> str:
    """The client name that owns a context slot, defaulting for anything else."""
    return client if client in HOOK_CONTEXT_CLIENTS else HOOK_CONTEXT_CLIENTS[0]


# Truncated SHA-256 of a session's working directory. The hook payload carries
# the raw cwd, and the consumer's own working directory IS the session's project
# directory (measured: the Kimi Code desktop app's MCP servers run with the
# session's project dir as cwd), so the digest is what lets a consumer prove
# which concurrent session is its own when process lineage cannot. The RAW path
# still never reaches disk: only this fingerprint does, and it can only be
# compared by someone who already knows a candidate path. 16 hex chars is a
# deliberately short fingerprint — a collision can only make two candidates
# MATCH, which refuses instead of mis-picking, so collision resistance does not
# need to carry the full digest length here.
CWD_DIGEST_LENGTH = 16
_CWD_DIGEST_PATTERN = re.compile(rf"[0-9a-f]{{{CWD_DIGEST_LENGTH}}}")


def cwd_digest(cwd: str | Path | None) -> str | None:
    """Digest of ``cwd`` for hook-context disambiguation; None when unusable.

    Used on BOTH sides of the bridge — the hook digests the session cwd it was
    handed, the consumer digests its own working directory — so it must be
    deterministic for the same directory: ``~`` is expanded and the path is
    normalized (trailing separators, ``.``/``..`` segments), which is also what
    makes a trailing-slash spelling match. A symlinked ALIAS of a directory does
    not digest as its target: resolving symlinks would need filesystem access in
    a hook that must fail open, and a miss only disables the cwd discriminator,
    which then falls back to lineage or refusal (never to a guess).
    """
    if cwd is None:
        return None
    text = str(cwd).strip()
    if not text:
        return None
    try:
        normalized = os.path.normpath(os.path.expanduser(text))
    except (OSError, RuntimeError, ValueError):
        return None
    if not normalized or normalized == ".":
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:CWD_DIGEST_LENGTH]


_KIMI_CODE_SESSION_INDEX_FILENAME = "session_index.jsonl"
# One small row per session; the cap guards against damage, not size.
_KIMI_CODE_SESSION_INDEX_MAX_BYTES = 8 * 1024 * 1024


def kimi_code_home_dir() -> Path:
    """Kimi Code's own home: ``$KIMI_CODE_HOME`` when set, else ``~/.kimi-code``.

    The same precedence the CLI and the usage source detector apply, so a hook
    reads the home Kimi Code itself writes.
    """
    env = (os.environ.get("KIMI_CODE_HOME") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".kimi-code"


def kimi_code_session_workdir(session_id: str, *, home: Path | str | None = None) -> str | None:
    """The project directory Kimi Code recorded for ``session_id``, or None.

    The desktop app dispatches hook commands from the APP's own working
    directory, so its payload's ``cwd`` is ``/`` for every session (measured on
    this machine: 64 of 64 PreToolUse payloads, five concurrent sessions), and
    digesting that shared value could never tell two sessions apart. Kimi
    Code's own ``session_index.jsonl`` maps ``sessionId`` -> ``workDir``, so
    this reads that mapping instead of trusting the payload: the last row for
    the id wins, a ``deleted`` tombstone row is unresolved, and a ``workDir``
    that is not absolute cannot match a consumer's ``os.getcwd()`` either.

    Fail-open: an absent or damaged index, no row for the id, or any read
    failure yields None, and the caller keeps the payload cwd as before.
    """
    if not session_id:
        return None
    root = Path(home).expanduser() if home is not None else kimi_code_home_dir()
    index_path = root / _KIMI_CODE_SESSION_INDEX_FILENAME
    try:
        if index_path.stat().st_size > _KIMI_CODE_SESSION_INDEX_MAX_BYTES:
            return None
        text = index_path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    workdir: str | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("sessionId") != session_id:
            continue
        if row.get("deleted"):
            workdir = None
            continue
        value = row.get("workDir")
        if isinstance(value, str) and value.strip() and os.path.isabs(value):
            workdir = value
    return workdir


def claude_code_hook_context_path(store_dir: Path | str, client: str = "claude-code") -> Path:
    """The single-slot context file for ``client``.

    Claude Code keeps the historical path; every other client gets its own file
    under ``client-context/`` so one client can never overwrite another's ids.
    """
    if _client_context_slug(client) == HOOK_CONTEXT_CLIENTS[0]:
        return Path(store_dir) / CLAUDE_CODE_HOOK_CONTEXT_RELATIVE_PATH
    return Path(store_dir) / "client-context" / f"{_client_context_slug(client)}.json"


def claude_code_hook_context_dir(store_dir: Path | str, client: str = "claude-code") -> Path:
    """The per-session slot directory for ``client`` (mirrors the path rule)."""
    if _client_context_slug(client) == HOOK_CONTEXT_CLIENTS[0]:
        return Path(store_dir) / CLAUDE_CODE_HOOK_CONTEXT_DIR_RELATIVE_PATH
    return Path(store_dir) / "client-context" / _client_context_slug(client)


def process_ancestor_pids(pid: int | None = None, *, max_depth: int = _HOOK_ANCESTOR_MAX_DEPTH) -> list[int]:
    """Ancestor pids of ``pid`` (default: this process), nearest first.

    Privacy: integers only — process names/commands are never read, so nothing
    beyond pid numbers can reach persisted state. Returns ``[]`` on ANY
    failure (missing ps, timeout, parse error) and never raises; a missing
    ancestry simply disables pid-lineage disambiguation.
    """
    try:
        start = int(pid) if pid is not None else os.getpid()
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return []
        parent_of: dict[int, int] = {}
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) != 2:
                continue
            try:
                parent_of[int(parts[0])] = int(parts[1])
            except ValueError:
                continue
        ancestors: list[int] = []
        seen = {start}
        current = start
        while len(ancestors) < max_depth:
            parent = parent_of.get(current)
            if parent is None or parent <= 1 or parent in seen:
                break
            ancestors.append(parent)
            seen.add(parent)
            current = parent
        return ancestors
    except Exception:  # noqa: BLE001 - ancestry is best-effort and must never break hook or server flows.
        return []


def _hook_context_filename(session_id: str) -> str:
    """Deterministic, traversal-safe per-session filename.

    The same session always maps to the same file (a session's repeated hooks
    overwrite one slot); the digest keeps distinct sessions collision-safe
    even when their sanitized prefixes coincide.
    """
    prefix = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:8] or "session"
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}.json"


def _safe_path_component(value: str) -> PurePosixPath:
    """Parse a path string separator-agnostically for basename extraction.

    Hook input can carry Windows-style paths (e.g. under WSL) while agentacct
    runs on a POSIX host, where pathlib treats backslashes as ordinary
    characters — Path(r"C:\\Users\\x\\proj").name would be the FULL raw path.
    Normalizing both separators guarantees only the last component survives.
    """
    return PurePosixPath(value.replace("\\", "/"))


def _is_home_directory_text(path_text: str) -> bool:
    """True when the path names the home directory itself (label must be '~')."""
    try:
        return Path(path_text.rstrip("/\\")).expanduser() == Path.home()
    except (OSError, RuntimeError, ValueError):
        return False


def derive_claude_code_client_context(event: dict[str, Any], *, client: str = "claude-code") -> dict[str, Any] | None:
    """Derive joinable client context from a Claude Code hook event.

    Only identity fields are kept: never tool_input, prompts, or other payload
    data. The transcript is reduced to its file stem — the same value the local
    usage importer records as client_transcript_id — so no raw transcript path
    is persisted.
    """
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
        return None
    transcript_path = event.get("transcript_path")
    transcript_id: str | None = None
    if isinstance(transcript_path, str) and transcript_path:
        stem = _safe_path_component(transcript_path).stem
        if stem and len(stem) <= _MAX_CONTEXT_ID_LENGTH:
            transcript_id = stem
    # Privacy: never persist the raw cwd — only its basename as a display
    # label, plus (below) a truncated digest that no reader can invert into a
    # path. Store resolution may USE the full cwd in memory, but the full
    # path must not be written to the context file or inherited into events.
    # Worktree remap (same rule as store resolution and read-time labels): a
    # cwd inside `<owner>/.claude/worktrees/<name>` labels as the OWNER repo,
    # not the meaningless worktree folder name. Pure string parse; the full
    # path is still never persisted, so this is the only chance to remap.
    cwd = event.get("cwd")
    # Kimi Code's desktop app dispatches hook commands from the APP's own
    # working directory, so its payload carries `cwd="/"` for every session
    # (measured: 64 of 64 PreToolUse payloads, five concurrent sessions).
    # Digesting that shared value could never tell two sessions apart, so the
    # session's real project directory comes from Kimi Code's own index; a
    # session the index does not name keeps the payload cwd as before.
    if _client_context_slug(client) == "kimi-code":
        cwd = kimi_code_session_workdir(session_id) or cwd
    project_label: str | None = None
    if isinstance(cwd, str) and cwd:
        owner_text = claude_worktree_owner_path_text(cwd)
        label_source = owner_text or cwd
        # Redaction rule (same as the read-time labeler): when the labeled
        # directory IS the home directory — a cwd of $HOME, or a worktree
        # under $HOME/.claude/worktrees whose owner remaps to $HOME — the
        # label is "~", never the account username (the last path segment IS
        # the username there).
        if _is_home_directory_text(label_source):
            project_label = "~"
        else:
            project_label = _safe_path_component(label_source).name or None
    hook_event_name = event.get("hook_event_name")
    return {
        "schema_version": CLAUDE_CODE_HOOK_CONTEXT_SCHEMA,
        "client": _client_context_slug(client),
        "client_session_id": session_id,
        "client_transcript_id": transcript_id,
        "project_label": project_label or None,
        # Every bridged client's hook payload carries cwd (Claude Code, Codex,
        # and Kimi Code alike), so every client's context — per-session AND
        # single slot — gets the disambiguator. A payload without a usable cwd
        # leaves it None, which only disables cwd matching for that candidate.
        "cwd_digest": cwd_digest(cwd) if isinstance(cwd, str) and cwd else None,
        "source": "claude_code_hook",
        "hook_event_name": hook_event_name if isinstance(hook_event_name, str) else None,
    }


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    # The pid in the tmp name removes the cross-process rename race when two
    # concurrent sessions' hooks write under the same directory.
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def _prune_hook_context_dir(
    context_dir: Path,
    *,
    now: float,
    max_age_seconds: float = CLAUDE_CODE_HOOK_CONTEXT_MAX_AGE_SECONDS,
) -> None:
    """Best-effort cleanup of the per-session context dir. Never raises."""
    try:
        entries = list(context_dir.iterdir())
    except OSError:
        return
    valid: list[tuple[float, Path]] = []
    for entry in entries:
        try:
            if entry.name.endswith(".tmp"):
                if now - entry.stat().st_mtime > _HOOK_CONTEXT_TMP_MAX_AGE_SECONDS:
                    entry.unlink()
                continue
            if entry.suffix != ".json" or not entry.is_file():
                continue
            try:
                payload = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                payload = None
            normalized = (
                _validate_hook_context_payload(payload, now=now, max_age_seconds=float("inf"))
                if payload is not None
                else None
            )
            if normalized is None:
                # Invalid or undecodable: delete only once its mtime is past
                # the TTL — a recent unreadable file may be a newer schema.
                if now - entry.stat().st_mtime > max_age_seconds:
                    entry.unlink()
                continue
            if now - normalized["observed_at"] > max_age_seconds:
                entry.unlink()
                continue
            valid.append((normalized["observed_at"], entry))
        except OSError:
            continue
    if len(valid) > _HOOK_CONTEXT_MAX_FILES:
        valid.sort(key=lambda item: item[0])
        for _, stale_entry in valid[: len(valid) - _HOOK_CONTEXT_MAX_FILES]:
            try:
                stale_entry.unlink()
            except OSError:
                continue


def write_claude_code_hook_context(store_dir: Path | str, context: dict[str, Any], *, now: float | None = None) -> Path:
    current = time.time() if now is None else float(now)
    payload = {**context, "observed_at": current}
    client = _client_context_slug(str(context.get("client") or "claude-code"))
    if client != HOOK_CONTEXT_CLIENTS[0]:
        # A non-Claude client owns its own slot: the legacy path is Claude
        # Code's, and overwriting it would mis-attribute one client's session
        # id to the other.
        path = claude_code_hook_context_path(store_dir, client)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(path, payload)
        _write_per_session_context(store_dir, client, context, payload, now=current)
        return path
    # Legacy single slot: dual-written so old MCP server processes (which read
    # only this file) keep today's behavior until they restart on new code.
    path = claude_code_hook_context_path(store_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(path, payload)
    _write_per_session_context(store_dir, client, context, payload, now=current)
    return path


def _write_per_session_context(
    store_dir: Path | str,
    client: str,
    context: dict[str, Any],
    payload: dict[str, Any],
    *,
    now: float,
) -> None:
    """Write this session's own context file. Never raises.

    The per-client SINGLE slot (``client-context/<client>.json``) holds only the
    newest session, so with two concurrent sessions of one client it cannot say
    which id belongs to which process. The per-session file is what makes
    pid-lineage disambiguation possible at all — without it the consumer sees one
    candidate and inherits it, which is exactly the wrong-id outcome the
    selection rules exist to prevent. Written for every bridged client, not just
    Claude Code, for that reason.
    """
    session_id = context.get("client_session_id")
    if not isinstance(session_id, str) or not session_id:
        return
    try:
        context_dir = claude_code_hook_context_dir(store_dir, client)
        context_dir.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(context_dir / _hook_context_filename(session_id), payload)
        _prune_hook_context_dir(context_dir, now=now)
    except Exception:  # noqa: BLE001 - per-session bookkeeping must never break the slot write.
        pass


def clear_hook_context_for_session(store_dir: Path | str, session_id: str, *, client: str) -> list[Path]:
    """Drop one ENDED session's context slots. Never raises; returns what was removed.

    Called from a SessionEnd hook: once a session is over, keeping its ids on
    disk can only let a LATER session inherit them. Only THIS session's data is
    touched — the per-session file for ``session_id``, and the single
    ``client-context/<client>.json`` slot only when that slot actually holds this
    session (a different live session's id in the slot is never deleted).
    """
    removed: list[Path] = []
    if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
        return removed
    if client not in HOOK_CONTEXT_CLIENTS:
        # An unknown client must never fall back to another client's slot.
        return removed
    slug = _client_context_slug(client)
    per_session = claude_code_hook_context_dir(store_dir, slug) / _hook_context_filename(session_id)
    slot = claude_code_hook_context_path(store_dir, slug)
    try:
        if per_session.is_file():
            per_session.unlink()
            removed.append(per_session)
    except OSError:
        pass
    try:
        if slot.is_file():
            try:
                payload = json.loads(slot.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                return removed
            if (
                isinstance(payload, dict)
                and payload.get("client_session_id") == session_id
                and payload.get("client") == slug
            ):
                slot.unlink()
                removed.append(slot)
    except OSError:
        pass
    return removed


# Shared with the CLI store resolver (store_resolution.resolve_store_dir) so
# hook capture and CLI commands agree on which store a worktree session uses.
_worktree_owner_root = worktree_owner_root


def _hook_store_dir_from_event(event: dict[str, Any]) -> Path | None:
    """Locate the project-local store the hook should write to.

    AGENTACCT_STORE_DIR (or its pre-rename aliases AGENT_CHRONICLE_STORE_DIR /
    AGENT_SENTINEL_STORE_DIR) comes FIRST, with the exact store_resolution
    semantics (absolute path required): every consumer of hook context — the
    MCP server, CLI commands, doctor — resolves env-first, so hook capture
    must publish into the same store or the env split would let one project's
    session ids be inherited by another project's server (cross-project
    attribution). A relative env value is invalid for consumers (the resolver
    refuses it), so the hook captures nothing rather than diverging.

    CLAUDE_PROJECT_DIR — the project root Claude Code sets for hook commands —
    is authoritative next: if set, only that project's store is considered, so
    a session can never publish its ids into a different project's store. The
    hook event cwd is a fallback for non-Claude-Code callers, walking up at
    most to the nearest repository boundary. Only EXISTING .agent-sentinel/state
    dirs are used on those paths: a hook firing in an uninitialized project
    never creates agentacct state as a side effect. (An explicit env store is
    user intent, not a side effect, mirroring resolve_store_dir.)

    Worktree remap (deliberate Phase 1 decision): a Claude Code worktree at
    ``<owner>/.claude/worktrees/<name>`` belongs to its owning project, so a
    session running there publishes its context into the OWNER's store (the
    worktree's own store still wins when it exists). This replaces the old
    stance that worktree sessions never publish to the root store.
    """
    try:
        env_value = store_env_dir_value(os.environ)
    except StoreResolutionError:
        # Conflicting new/legacy store env values: consumers refuse to resolve,
        # so the hook captures nothing rather than diverging from them.
        return None
    if env_value:
        env_path = Path(env_value).expanduser()
        if not env_path.is_absolute():
            # Same contract as store_resolution.resolve_store_dir: a relative
            # env value is refused there, so capturing into a diverging store
            # here would split hook capture from every consumer.
            return None
        return env_path
    project_env = os.environ.get("CLAUDE_PROJECT_DIR")
    if project_env:
        project_root = Path(project_env)
        store = project_root / ".agent-sentinel" / "state"
        if store.is_dir():
            return store
        owner = _worktree_owner_root(project_root)
        if owner is not None:
            owner_store = owner / ".agent-sentinel" / "state"
            if owner_store.is_dir():
                return owner_store
        return None
    cwd = event.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return None
    try:
        candidate = Path(cwd).resolve()
    except OSError:
        return None
    while True:
        store = candidate / ".agent-sentinel" / "state"
        if store.is_dir():
            return store
        if (candidate / ".git").exists():
            owner = _worktree_owner_root(candidate)
            if owner is not None:
                # Continue the walk from the owning repo root; owner is
                # strictly shallower than the worktree, so this terminates.
                candidate = owner
                continue
            # Repository boundary without a store: do not leak this session's
            # ids into an ancestor project's store.
            return None
        parent = candidate.parent
        if parent == candidate:
            return None
        candidate = parent


def capture_claude_code_client_context(
    raw: str, *, store_dir: Path | str | None = None, client: str = "claude-code"
) -> Path | None:
    """Best-effort context capture from raw hook stdin. Never raises.

    ``client`` names the agent whose session this is. The stdio keys are the
    same across the supported clients, so one function serves them all and the
    client name decides which slot the context lands in.
    """
    try:
        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return None
        context = derive_claude_code_client_context(event, client=client)
        if context is None:
            return None
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return None
        # Ancestry of the hook CLI process (wrapper python -> optional sh ->
        # claude -> ...) lets the MCP server later prove which concurrent
        # session's context is its own. Integers only; added here so
        # derive_claude_code_client_context stays a pure ids-only function.
        ancestor_pids = process_ancestor_pids()
        if ancestor_pids:
            context["hook_ancestor_pids"] = ancestor_pids
        return write_claude_code_hook_context(target, context)
    except Exception:  # noqa: BLE001 - a capture failure must never affect the hook decision.
        return None


# Keys a file-edit tool uses for its DESTINATION path, across agents (Claude Code
# Edit/Write use ``file_path`` / ``notebook_path``; others vary). Only the
# destination path is ever read — never the content, the diff, or any other arg.
_EDIT_PATH_KEYS = ("file_path", "notebook_path", "filePath", "path", "target_file", "file")


def _clean_touched_rel(rel: str) -> str | None:
    """POSIX-normalize a relative touched path; drop it if it is somehow STILL
    absolute — an absolute prefix (home dir, username) must never reach the store. A
    leading ``/`` OR ``\\`` (a Windows drive-relative absolute ``os.path`` misses on
    POSIX) is treated as absolute; the tick's _normalize_touched_path re-checks this."""
    rel = rel.replace(os.sep, "/")
    if rel.startswith(("/", "\\")):
        return None
    return rel


def _path_is_under(path: str, base: str) -> bool:
    """True if ``path`` is at or under ``base`` (both absolute, normalized). Uses
    ``commonpath`` so ``/home/bob-evil`` is NOT mistaken for under ``/home/bob``."""
    try:
        return os.path.commonpath([path, base]) == base
    except (ValueError, OSError):
        return False


# Well-known parents of user home directories. When the home dir is UNKNOWN we cannot
# detect a home boundary, so a cwd-relative descent from one of these (or from the
# filesystem root, the parent of ``/root`` etc.) can retain a ``/Users/<user>/`` or
# ``/home/<user>/`` segment. A normal project dir (``/app``, ``/workspace``, ``/srv``)
# is NOT one, so its in-tree edits are still captured under a degenerate HOME.
_HOME_PARENT_DIRS = frozenset({"/Users", "/home"})


def _cwd_may_hide_home(path: str) -> bool:
    """True if a cwd-relative descent from ``path`` could retain a home dir / username
    when the home dir is UNKNOWN — i.e. ``path`` is the filesystem ROOT or a well-known
    parent of user homes (``/Users``, ``/home``). A normal project cwd returns False so
    its in-tree edits stay captured under a degenerate HOME (containerized CI)."""
    if os.path.dirname(path) == path:  # the filesystem root — parent of every home
        return True
    return path in _HOME_PARENT_DIRS


def _user_home_abs() -> str | None:
    """The user's home directory as an absolute, normalized path — or ``None`` when it
    cannot be determined SAFELY. Reads ``$HOME`` (with ``expanduser``'s passwd-database
    fallback); it never stats a path, so the hook stays fast and side-effect free.

    Returns ``None`` for a home that is unusable as a privacy boundary: unset /
    unresolvable (``expanduser`` returns ``~``), relative, or the filesystem ROOT
    (``/`` — what ``expanduser`` yields for ``HOME=""`` or ``HOME="/"``, common in
    root/daemon/container contexts). A root "home" is not a boundary — EVERY absolute
    path is "under" it, so treating it as home would tag every edit ``~/…`` and
    re-embed the username. A ``None`` home makes the caller DROP out-of-tree edits
    rather than risk a leak."""
    try:
        home = os.path.expanduser("~")
    except Exception:  # noqa: BLE001
        return None
    if not home or home == "~" or not os.path.isabs(home):
        return None
    home = os.path.normpath(home)
    if os.path.dirname(home) == home:  # the filesystem root is its own parent — not a home
        return None
    return home


def _edit_target_relpath(event: Mapping[str, Any], category: str) -> str | None:
    """The path a file-EDIT tool wrote, relative and free of any home dir/username, or ``None``.

    Reads ONLY the destination path from ``tool_input`` for an ``edit``-category tool
    and represents it in the LEAST-revealing form that still identifies the file:
      * under the session ``cwd`` (and cwd not above home) -> a clean cwd-relative path
        (``src/foo.py``);
      * under the user's HOME -> a ``~``-relative path (``~/.claude/x``) that names a
        home-file edit WITHOUT the home dir or username. This form WINS over the
        cwd-relative one whenever cwd sits AT OR ABOVE home (a daemon/container cwd of
        ``/`` or ``/Users``), where the cwd-relative form would re-descend through
        ``/Users/<username>/`` and embed the username;
      * else (out-of-tree, non-home) -> a cwd-relative ``../`` path (``../sib/x.py``),
        emitted only when the home dir is KNOWN. When home cannot be determined
        (unset/root/relative HOME) an out-of-tree edit is DROPPED rather than risk a leak.
    An absolute prefix, the home dir, or the username is NEVER captured. All resolution
    is pure string math on the LITERAL path — the hook never touches the filesystem, so
    aliasing it cannot see without I/O (a symlink into home, a non-canonically CASED path
    on a case-insensitive FS, or a Unicode NFC/NFD variant) may fall through to the
    ``../`` form; the result is still a relative path, never an absolute prefix. Never
    reads the file content, the edit/diff, or any other argument."""
    if category != "edit":
        return None
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else None
    if not tool_input:
        return None
    raw_path = None
    for key in _EDIT_PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            raw_path = value.strip()
            break
    if not raw_path:
        return None
    cwd = event.get("cwd")
    cwd = cwd.strip() if isinstance(cwd, str) and cwd.strip() else None
    cwd_abs = os.path.normpath(cwd) if cwd and os.path.isabs(cwd) else None
    try:
        # Resolve to an absolute target with pure string ops (never touches the fs).
        if os.path.isabs(raw_path):
            target_abs = os.path.normpath(raw_path)
        elif cwd_abs:
            target_abs = os.path.normpath(os.path.join(cwd_abs, raw_path))
        else:
            # A relative path with no absolute cwd carries no absolute prefix — keep it.
            return _clean_touched_rel(raw_path)
        home_abs = _user_home_abs()
        under_home = home_abs is not None and _path_is_under(target_abs, home_abs)
        # The cwd-relative form re-descends through the home dir (leaking the username)
        # exactly when the target is under home AND cwd sits AT OR ABOVE home — e.g. a
        # daemon/container cwd of "/" or "/Users" editing ~/.claude/x. There the ``~``
        # form (step 2) must WIN over the cwd-relative form (step 1).
        cwd_at_or_above_home = (
            home_abs is not None and cwd_abs is not None and _path_is_under(home_abs, cwd_abs)
        )
        # 1. In-tree (under cwd) — with two guards. (a) If cwd is at/above home, step 2's
        #    ``~`` form is the only leak-free representation of a home target. (b) If home
        #    is UNKNOWN, a cwd-relative path from a home-PARENT cwd (``/``, ``/Users``,
        #    ``/home``) can retain a ``/Users/<username>/`` segment — so drop there. A normal
        #    project cwd (``/app``, ``/workspace``, ``/workspace/repo``) is still captured,
        #    so the feature is not silently lost in containerized CI with a degenerate HOME.
        if (
            cwd_abs
            and _path_is_under(target_abs, cwd_abs)
            and not (under_home and cwd_at_or_above_home)
            and (home_abs is not None or not _cwd_may_hide_home(cwd_abs))
        ):
            return _clean_touched_rel(os.path.relpath(target_abs, cwd_abs))
        # 2. Under the user's HOME: a ``~``-relative path — captures a home-file edit
        #    WITHOUT the home dir/username, and closes the relpath re-descent leak.
        if under_home:
            rel_home = os.path.relpath(target_abs, home_abs)
            return "~" if rel_home == "." else _clean_touched_rel(os.path.join("~", rel_home))
        # 3. Out-of-tree, non-home: a cwd-relative ``../`` path. Emit it ONLY when the
        #    home dir is KNOWN — step 2 has then proven the target is not under home, so
        #    the relpath cannot re-descend through ``/Users/<username>/``. If home is
        #    UNKNOWN we cannot rule out that re-descent, so we DROP rather than risk
        #    embedding the username (in-tree step-1 edits, which need no home, are unaffected).
        if cwd_abs and home_abs is not None:
            return _clean_touched_rel(os.path.relpath(target_abs, cwd_abs))
        return None
    except (ValueError, OSError):
        return None


def _execute_command(event: Mapping[str, Any], category: str) -> str | None:
    """The raw command an EXECUTE-category tool ran, or ``None``.

    Reads ONLY the ``command`` arg from ``tool_input`` (a Bash/shell tool), never any
    other argument or the output. The raw command is returned as-is; the tick's
    ``_normalize_command`` single-lines it, best-effort scrubs obvious credential values,
    and bounds its length before it is ever stored."""
    if category != "execute":
        return None
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else None
    if not tool_input:
        return None
    command = tool_input.get("command")
    return command if isinstance(command, str) and command.strip() else None


def capture_tool_activity(
    raw: str, *, store_dir: Path | str | None = None, client: str = "claude-code"
) -> None:
    """Record ONE tool-activity tick for this PreToolUse. Never raises.

    The PreToolUse hook already receives the tool name (and fails open), so this
    is the cheapest honest place to observe what the agent reached for. The category
    AND the tool NAME are spooled — plus, for a file-EDIT tool, the cwd-relative
    destination path (see ``_edit_target_relpath``: relativized to cwd — or ``~/…`` for
    a home file — never an absolute prefix/home dir/username, never content), and for
    an EXECUTE tool, the COMMAND it ran (see ``_execute_command``: single-lined,
    best-effort scrubbed of obvious credential values, length-bounded). Non-command
    arguments and tool output are never spooled. The spool lands in the SAME store as
    the client-context bridge so the usage importer drains both from one place.

    ``client`` labels which agent emitted the tick. Codex's PreToolUse hook uses
    the same STDIN shape (``session_id``/``tool_name``), and its ``session_id``
    equals the rollout id the usage importer keys on, so a ``codex`` tick
    attributes straight to the Codex session with no log pairing.
    """

    try:
        from .tool_activity import record_tool_activity_tick, tool_category

        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
            return
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return
        tool_name = event.get("tool_name") or event.get("tool")
        category = tool_category(tool_name)
        record_tool_activity_tick(
            target,
            client=client,
            session_id=session_id,
            category=category,
            name=tool_name,
            path=_edit_target_relpath(event, category),
            command=_execute_command(event, category),
            at=time.time(),
        )
    except Exception:  # noqa: BLE001 - activity capture must never affect the hook decision.
        return


def capture_session_end(
    raw: str, *, store_dir: Path | str | None = None, client: str = "claude-code"
) -> None:
    """Record ONE session-end tick for this SessionEnd hook. Never raises.

    Spools only content-free identity + timing — client, session id, the end
    ``reason`` (a short enum like ``clear``/``logout``), and a timestamp — so the
    reducer can infer an ``ended_open`` disposition for a step whose session
    stopped without a recorded terminal. Never reads conversation content. The
    SessionEnd hook fires only for a ROOT session, so no subagent-end noise.

    ``client`` labels the emitting agent. Codex's SessionEnd hook carries the
    same ``session_id`` (equal to the rollout id), so a ``codex`` end fact keys
    to the right Codex session for the ``ended_open`` inference.
    """

    try:
        from .session_lifecycle import record_session_end_tick

        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
            return
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return
        record_session_end_tick(
            target,
            client=client,
            session_id=session_id,
            reason=event.get("reason"),
            at=time.time(),
        )
    except Exception:  # noqa: BLE001 - session-end capture must never affect the hook.
        return


def _hook_exit_code(event: dict[str, Any]) -> int | None:
    """Read the Bash exit code from a PostToolUse event, tolerant of the
    tool_output/tool_response key and exit_code/exitCode/code spellings. 0 is a
    valid value, so a missing code (None) is kept distinct from success (0)."""

    for container_key in ("tool_output", "tool_response", "toolOutput"):
        container = event.get(container_key)
        if not isinstance(container, dict):
            continue
        for code_key in ("exit_code", "exitCode", "returnCode", "code"):
            value = container.get(code_key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
    return None


def capture_mechanical_check(raw: str, *, store_dir: Path | str | None = None) -> None:
    """Record ONE mechanical-check tick for this PostToolUse. Never raises.

    When the agent ran a recognized test / build / lint / typecheck command, spool
    the exit code the HARNESS observed — the only local source of a check that is
    independent of the agent's own report, and what lifts a step to
    ``independently_checked``. Only a coarse check kind, the runner name, and a
    sha256 command DIGEST are spooled — never the command string, its arguments,
    or its output. The spool lands in the SAME store as the tool-activity and
    client-context bridges so the usage importer drains them from one place.
    """

    try:
        from .mechanical_capture import (
            classify_command,
            command_digest,
            record_mechanical_check_tick,
        )

        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return
        if str(event.get("tool_name") or event.get("tool") or "").lower() != "bash":
            return
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
            return
        tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        command = tool_input.get("command")
        classified = classify_command(command)
        if classified is None:
            return
        exit_code = _hook_exit_code(event)
        if exit_code is None:
            return
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return
        check_kind, runner = classified
        record_mechanical_check_tick(
            target,
            client="claude-code",
            session_id=session_id,
            check_kind=check_kind,
            runner=runner,
            digest=command_digest(str(command or "")),
            exit_code=exit_code,
            at=time.time(),
        )
    except Exception:  # noqa: BLE001 - capture must never affect the hook.
        return


def is_subagent_session_start(event: Any) -> bool:
    """True when a SessionStart event fired inside a subagent session.

    Claude Code populates agent identity fields (``agent_id``/``agent_type``)
    when SessionStart fires in a subagent (Task tool) session. Subagent
    sessions are skipped entirely: injecting the record-your-work directive
    there would multiply sections per user task (child sessions opening their
    own sections is noise — the ROOT session owns the semantic goal), and
    capturing context for a burst of subagents could evict the root session's
    context file from the capped per-session dir.
    """
    if not isinstance(event, dict):
        return False
    for key in ("agent_id", "agent_type"):
        value = event.get(key)
        if isinstance(value, str) and value:
            return True
    return False


def claude_session_start_response(raw: str) -> dict[str, Any]:
    """The JSON response for a Claude Code SessionStart hook event.

    Root sessions get additionalContext directing the agent to record its
    work as sections (single source: ``install_guide``, shared recording
    contract). Subagent sessions and malformed events get an empty object —
    the documented no-op SessionStart response. Never raises.
    """
    try:
        event = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(event, dict) or event.get("hook_event_name") != "SessionStart":
        # Only events that declare themselves SessionStart get the directive:
        # real events always carry the field (the wrapper dispatches on it),
        # and anything else is malformed input this hook must no-op on.
        return {}
    if is_subagent_session_start(event):
        return {}
    context = session_start_additional_context()
    # On a resumed/compacted start — the moment work is most likely mid-handoff —
    # append a targeted reminder to close the loop with a terminal status. This is
    # the injection-capable hook (SessionEnd/PreCompact cannot inject); it lifts
    # the AGENT-asserted quality, while SessionEnd's inferred ``ended_open`` is the
    # safety net for when the reminder is not acted on.
    source = event.get("source")
    if isinstance(source, str) and source in ("resume", "compact"):
        from .install_guide import session_resume_additional_context

        context = f"{context}\n\n{session_resume_additional_context()}"
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }


def _validate_hook_context_payload(payload: Any, *, now: float, max_age_seconds: float) -> dict[str, Any] | None:
    """Validate and normalize one hook-context payload (any slot)."""
    # `source` names the MECHANISM (the agentacct hook bridge), not the agent:
    # the same wrapper and the same stdio shape serve every bridged client, and
    # the string is frozen because events already stored carry it. The agent is
    # `client`, which is what the per-client slots and this check key on.
    if not isinstance(payload, dict) or payload.get("source") != "claude_code_hook":
        return None
    client = payload.get("client")
    if client not in HOOK_CONTEXT_CLIENTS:
        return None
    session_id = payload.get("client_session_id")
    if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
        return None
    observed_at = payload.get("observed_at")
    if not isinstance(observed_at, int | float) or isinstance(observed_at, bool):
        return None
    if now - float(observed_at) > max_age_seconds or float(observed_at) - now > 60:
        return None
    transcript_id = payload.get("client_transcript_id")
    if transcript_id is not None and (not isinstance(transcript_id, str) or not transcript_id or len(transcript_id) > _MAX_CONTEXT_ID_LENGTH):
        transcript_id = None
    project_label = payload.get("project_label")
    # A malformed digest is dropped without invalidating the context: it only
    # disables cwd matching for this candidate (and a digest-less candidate
    # BLOCKS cwd matching entirely, so dropping can never cause a wrong pick).
    cwd_digest_raw = payload.get("cwd_digest")
    cwd_digest_value = (
        cwd_digest_raw
        if isinstance(cwd_digest_raw, str) and _CWD_DIGEST_PATTERN.fullmatch(cwd_digest_raw)
        else None
    )
    ancestors_raw = payload.get("hook_ancestor_pids")
    hook_ancestor_pids: list[int] = []
    if (
        isinstance(ancestors_raw, list)
        and len(ancestors_raw) <= _MAX_HOOK_ANCESTOR_PIDS
        and all(isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 for pid in ancestors_raw)
    ):
        # A malformed pid list is dropped without invalidating the context:
        # it only disables pid-lineage disambiguation for this candidate.
        hook_ancestor_pids = [int(pid) for pid in ancestors_raw]
    return {
        "client": str(client),
        "client_session_id": session_id,
        "client_transcript_id": transcript_id,
        "project_label": project_label if isinstance(project_label, str) and project_label else None,
        "cwd_digest": cwd_digest_value,
        "observed_at": float(observed_at),
        "hook_ancestor_pids": hook_ancestor_pids,
    }


def load_claude_code_hook_context(
    store_dir: Path | str,
    *,
    now: float | None = None,
    max_age_seconds: float = CLAUDE_CODE_HOOK_CONTEXT_MAX_AGE_SECONDS,
) -> dict[str, Any] | None:
    """Load the LEGACY single-slot context if present, valid, and fresh.

    Kept with its exact pre-multi-slot shape and semantics for back-compat;
    new consumers use select_claude_code_hook_context.
    """
    path = claude_code_hook_context_path(store_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    current = time.time() if now is None else float(now)
    normalized = _validate_hook_context_payload(payload, now=current, max_age_seconds=max_age_seconds)
    if normalized is None:
        return None
    normalized.pop("hook_ancestor_pids", None)
    return normalized


def load_claude_code_hook_contexts(
    store_dir: Path | str,
    *,
    now: float | None = None,
    max_age_seconds: float = CLAUDE_CODE_HOOK_CONTEXT_MAX_AGE_SECONDS,
    clients: tuple[str, ...] = ("claude-code",),
) -> list[dict[str, Any]]:
    """Load every valid fresh hook context (per-session dir + legacy slot).

    ``clients`` selects which clients' slots to read. The default stays
    claude-code only so every existing caller keeps today's behavior; the MCP
    inheritance path passes every supported client, which is what lets a Codex
    section inherit its own session id.

    Deduped by client_session_id keeping the larger observed_at; on an exact
    tie the LEGACY slot entry wins (in production dual-write both copies are
    identical, so the preference only pins behavior for hand-edited slots).
    Sorted newest-first. Each context carries context_path: the store-relative
    posix path of the file it came from.
    """
    root = Path(store_dir)
    current = time.time() if now is None else float(now)
    candidates: dict[str, dict[str, Any]] = {}

    def _consider(path: Path, *, prefer_on_tie: bool) -> None:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return
        normalized = _validate_hook_context_payload(payload, now=current, max_age_seconds=max_age_seconds)
        if normalized is None:
            return
        try:
            normalized["context_path"] = path.relative_to(root).as_posix()
        except ValueError:
            normalized["context_path"] = path.as_posix()
        existing = candidates.get(normalized["client_session_id"])
        if (
            existing is None
            or normalized["observed_at"] > existing["observed_at"]
            or (prefer_on_tie and normalized["observed_at"] == existing["observed_at"])
        ):
            candidates[normalized["client_session_id"]] = normalized

    for client in clients:
        context_dir = claude_code_hook_context_dir(root, client)
        try:
            entries = sorted(entry for entry in context_dir.iterdir() if entry.suffix == ".json" and entry.is_file())
        except OSError:
            entries = []
        for entry in entries:
            _consider(entry, prefer_on_tie=False)
        legacy_path = claude_code_hook_context_path(root, client)
        if legacy_path.is_file():
            _consider(legacy_path, prefer_on_tie=True)
    return sorted(candidates.values(), key=lambda context: context["observed_at"], reverse=True)


@dataclass(frozen=True)
class HookContextSelection:
    """Outcome of binding the MCP server to at most one hook context.

    status "selected": context is the proven-safe candidate. status "none":
    no fresh context exists (inherit nothing, no refusal). status "refused":
    multiple fresh contexts could not be disambiguated — inherit NOTHING and
    record the machine-readable reason (missing beats wrong).
    """

    context: dict[str, Any] | None
    status: Literal["selected", "none", "refused"]
    reason: str
    fresh_count: int


def select_claude_code_hook_context(
    store_dir: Path | str,
    *,
    now: float | None = None,
    max_age_seconds: float = CLAUDE_CODE_HOOK_CONTEXT_MAX_AGE_SECONDS,
    env_session_id: str | None = None,
    consumer_ancestor_pids: Sequence[int] | Callable[[], Sequence[int]] | None = None,
    consumer_cwd_digest: str | None = None,
    clients: tuple[str, ...] = ("claude-code",),
) -> HookContextSelection:
    """Select the hook context the consumer may safely inherit, if any.

    Discriminators are tried in this order, and inheritance happens only on an
    unambiguous hit at one of them: (1) exactly one fresh candidate (the common
    single-session flow, identical to the pre-multi-slot behavior), (2) an exact
    CLAUDE_CODE_SESSION_ID env match that is also STRICTLY newest, (3) a unique
    working-directory digest match (``consumer_cwd_digest`` — the discriminator
    that still works when every session shares one main process), (4) a unique
    process-lineage match. Anything else refuses inheritance.
    """
    candidates = load_claude_code_hook_contexts(
        store_dir, now=now, max_age_seconds=max_age_seconds, clients=clients
    )
    if not candidates:
        return HookContextSelection(None, "none", "no_fresh_context", 0)
    if len(candidates) == 1:
        # No pid/env checks here: old-format files without pid info (e.g. a
        # live store written by a pre-upgrade hook) keep working unchanged.
        return HookContextSelection(candidates[0], "selected", "single_fresh", 1)
    if env_session_id:
        matches = [candidate for candidate in candidates if candidate["client_session_id"] == env_session_id]
        if len(matches) == 1:
            match = matches[0]
            # Strict recency: the env id was captured when the server spawned
            # and can be stale after /clear rotates the session id. The
            # current session's context was just refreshed by the PreToolUse
            # hook for this very MCP call, so a stale env candidate is never
            # strictly newest — any env anomaly degrades to refusal, never a
            # wrong pick.
            if all(match["observed_at"] > other["observed_at"] for other in candidates if other is not match):
                return HookContextSelection(match, "selected", "env_session_match", len(candidates))
    # Working-directory discriminator, for the shape pid lineage cannot handle:
    # the Kimi Code desktop app runs EVERY session inside one main process, so
    # the hook processes' chains and the MCP server's chain intersect on that
    # shared main pid — every candidate hits the same lineage rank and lineage
    # can never disambiguate. The session's project directory still differs, and
    # the consumer's own working directory IS its session's project directory.
    #
    # Same "don't guess" rule as the pid chain: usable only when EVERY fresh
    # candidate carries a digest. A digest-less candidate cannot be ruled out,
    # so selecting around it could hand the consumer a DIFFERENT session's id
    # (a mixed-version store, or a payload that carried no cwd).
    if consumer_cwd_digest and all(candidate.get("cwd_digest") for candidate in candidates):
        matches = [candidate for candidate in candidates if candidate["cwd_digest"] == consumer_cwd_digest]
        if len(matches) == 1:
            return HookContextSelection(matches[0], "selected", "cwd_match", len(candidates))
        if len(matches) > 1:
            # Several sessions in the SAME directory: the digest cannot tell
            # them apart. Falling back to newest/lineage here would be exactly
            # the coin-flip guess this discriminator exists to avoid, so this
            # refuses outright instead of trying the next rule.
            return HookContextSelection(None, "refused", "cwd_match_ambiguous", len(candidates))
    # Pid lineage applies only when EVERY candidate carries an ancestry
    # chain: a chain-less candidate cannot be ruled out, so selecting around
    # it could pick the wrong session (mixed-version/nested-session hole).
    # The consumer chain is resolved lazily (it may cost a ps call).
    chain: list[int] = []
    if all(candidate.get("hook_ancestor_pids") for candidate in candidates):
        chain_source = consumer_ancestor_pids() if callable(consumer_ancestor_pids) else consumer_ancestor_pids
        for pid in list(chain_source or [])[:_CONSUMER_ANCESTOR_MAX_DEPTH]:
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
                chain.append(pid)
    if chain:
        ranked: list[tuple[int, dict[str, Any]]] = []
        for candidate in candidates:
            ancestors = set(candidate["hook_ancestor_pids"])
            rank = next((index for index, pid in enumerate(chain) if pid in ancestors), None)
            if rank is not None:
                ranked.append((rank, candidate))
        if ranked:
            best_rank = min(rank for rank, _ in ranked)
            best = [candidate for rank, candidate in ranked if rank == best_rank]
            if len(best) == 1:
                return HookContextSelection(best[0], "selected", "pid_lineage_match", len(candidates))
    return HookContextSelection(None, "refused", "concurrent_contexts_ambiguous", len(candidates))


def claude_code_hook_context_status(
    store_dir: Path | str,
    *,
    now: float | None = None,
    max_age_seconds: float = CLAUDE_CODE_HOOK_CONTEXT_MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Summarize hook-context availability for doctor/onboarding output."""
    path = claude_code_hook_context_path(store_dir)
    current = time.time() if now is None else float(now)
    fresh_candidates = load_claude_code_hook_contexts(store_dir, now=current, max_age_seconds=max_age_seconds)
    if fresh_candidates:
        newest = fresh_candidates[0]
        return {
            "status": "fresh",
            "age_seconds": max(0.0, current - float(newest["observed_at"])),
            "client_session_id": newest["client_session_id"],
            "client_transcript_id": newest["client_transcript_id"],
            "fresh_count": len(fresh_candidates),
        }
    if not path.exists():
        return {"status": "absent", "age_seconds": None, "client_session_id": None, "client_transcript_id": None, "fresh_count": 0}
    stale = load_claude_code_hook_context(store_dir, now=current, max_age_seconds=float("inf"))
    if stale is not None:
        return {
            "status": "stale",
            "age_seconds": max(0.0, current - float(stale["observed_at"])),
            "client_session_id": stale["client_session_id"],
            "client_transcript_id": stale["client_transcript_id"],
            "fresh_count": 0,
        }
    return {"status": "invalid", "age_seconds": None, "client_session_id": None, "client_transcript_id": None, "fresh_count": 0}


# The wrapper FILENAME is frozen (`claude_pre_tool_use.py`): doctor and the
# settings-command matcher recognize an installed hook by this basename, so
# pre-rename and pre-relocation installs keep being recognized forever.
#
# The wrapper DIRECTORY moved OUT of the store dir (was `.agent-sentinel/hooks/`,
# now `.claude/hooks/`). Rationale (F3): the store directory is a movable thing —
# renaming/moving it is a normal admin action — and a wrapper that lives INSIDE
# the store vanishes when the store moves. Claude Code then runs `python <gone>`,
# which fails before the wrapper's own fail-open can run, and a `"*"` PreToolUse
# hook that fails closed blocks EVERY tool call in every running session. Homing
# the wrapper under `.claude/` (a sibling of the settings that reference it, never
# the store) keeps a store move from bricking sessions. Existing installs keep
# their old `.agent-sentinel/hooks/` path until re-run; doctor recognizes both.
CLAUDE_HOOK_RELATIVE_PATH = Path(".claude/hooks/claude_pre_tool_use.py")
# Pre-relocation installs (F3) kept the wrapper under the store dir. Doctor still
# finds and inspects it there so an un-migrated install stays diagnosable, and
# `install --force` migrates it to the new home. Same frozen basename, so the
# settings-command matcher recognizes both without a second name.
LEGACY_CLAUDE_HOOK_RELATIVE_PATH = Path(".agent-sentinel/hooks/claude_pre_tool_use.py")
CLAUDE_SETTINGS_RELATIVE_PATH = Path(".claude/settings.agent-sentinel.example.json")
# Active settings files doctor also inspects for agentacct hook commands. The
# example file is safe to rewrite; these are user-owned and only ever read.
CLAUDE_ACTIVE_SETTINGS_RELATIVE_PATHS = (
    Path(".claude/settings.json"),
    Path(".claude/settings.local.json"),
)

# agentacct is the published primary console command; the pre-rename binary
# names are kept forever so wrappers and doctor keep recognizing pre-rename
# installs (the package still ships those aliases for them).
_AGENT_CHRONICLE_EXECUTABLE_NAMES = (
    "agentacct",
    "agentacct.exe",
    "agent-chronicle",
    "agent-chronicle.exe",
    "agent-sentinel",
    "agent-sentinel.exe",
)

_CLAUDE_HOOK_WRAPPER_TEMPLATE = '''#!/usr/bin/env python3
"""Project-local Claude Code hook wrapper for agentacct.

One wrapper serves all three hook events (dispatch on the event's own
`hook_event_name`, so a single settings command line covers them):
- PreToolUse: writes an agentacct allow/checkpoint/block decision JSON and
  captures per-session client context (session/transcript ids) for joins.
- SessionStart: captures the same client context at session start and returns
  additionalContext directing the agent to record its work as sections.
- PostToolUse: observes the exit code of test/build/lint/typecheck commands as
  an independent machine check. Read-only — returns an empty response, never
  blocks or edits the tool result.

This wrapper intentionally shells out to the installed `agentacct` CLI so
projects can inspect or customize it before wiring it into their Claude Code
settings. It reads the Claude hook event JSON from stdin and writes the
event-appropriate response JSON to stdout.

Fail-open contract: if no agentacct executable can be started, or the CLI
exits without producing output, this wrapper prints an explicit no-op response
(an "allow" decision for PreToolUse, an empty object for SessionStart) and
exits 0 so a broken or moved agentacct install can never break (or silently
block) sessions or tool calls. Diagnose install problems with:
agentacct hooks claude-code doctor
"""

import json
import os
import shutil
import subprocess
import sys

# Tried in order. The absolute path is embedded at install time because Claude
# Code hook commands often run without the PATH of the shell that installed
# agentacct (e.g. virtualenv-only installs); the bare names are a fallback for
# projects that later move to a different machine or venv (the pre-rename
# "agent-sentinel" binary name is tried last, forever).
AGENT_CHRONICLE_CANDIDATES = __AGENT_CHRONICLE_CANDIDATES__

# Extra args appended to the `hooks claude-code <subcommand>` call. Global-store
# installs embed an explicit ["--store-dir", "<absolute path>"] here because
# GUI-launched Claude Code sessions do not inherit shell environment
# variables, so env-based store selection cannot be relied on.
AGENT_CHRONICLE_HOOK_ARGS = __AGENT_CHRONICLE_HOOK_ARGS__

# The parsed hook event name, hoisted to module scope so the last-resort
# handler under __main__ can fail open with the EVENT-APPROPRIATE response
# shape ({} for SessionStart, an allow decision otherwise).
HOOK_EVENT = ""


def resolve_agentacct():
    for candidate in AGENT_CHRONICLE_CANDIDATES:
        if not candidate:
            continue
        if os.path.basename(candidate) != candidate:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        else:
            found = shutil.which(candidate)
            if found:
                return found
    return None


def fail_open(reason, hook_event=""):
    sys.stderr.write("agentacct hook: %s; failing open\\n" % reason)
    if hook_event in ("SessionStart", "PostToolUse", "SessionEnd"):
        # SessionStart / PostToolUse / SessionEnd no-op: an empty object.
        # PostToolUse in particular must never block or edit the tool result on
        # failure; SessionEnd output is ignored by Claude Code either way.
        sys.stdout.write("{}\\n")
    else:
        # "agent_sentinel" is a frozen wire key (pre-rename): consumers parse it.
        decision = {"agent_sentinel": {"decision": "allow", "risk": "low", "reason": "%s; failing open" % reason}}
        sys.stdout.write(json.dumps(decision) + "\\n")
    return 0


def main():
    global HOOK_EVENT
    # Bytes + errors="replace": undecodable stdin degrades to a JSON parse
    # failure INSIDE main(), never a UnicodeDecodeError that escapes to the
    # last-resort handler before the hook event is known.
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    try:
        event = json.loads(raw)
        if isinstance(event, dict):
            value = event.get("hook_event_name")
            if isinstance(value, str):
                HOOK_EVENT = value
    except ValueError:
        pass
    subcommand = {
        "SessionStart": "session-start",
        "PostToolUse": "post-tool-use",
        "SessionEnd": "session-end",
    }.get(HOOK_EVENT, "pre-tool-use")
    executable = resolve_agentacct()
    if executable is None:
        return fail_open("agentacct executable not found (re-run: agentacct hooks claude-code install --force)", HOOK_EVENT)
    # Equivalent shell command:
    # agentacct hooks claude-code <pre-tool-use|post-tool-use|session-start> [extra args]
    try:
        proc = subprocess.run(
            [executable, "hooks", "claude-code", subcommand, *AGENT_CHRONICLE_HOOK_ARGS],
            input=raw,
            text=True,
            capture_output=True,
            # A bounded wait is part of the never-block contract: fail-open covers
            # the CLI RETURNING an error, but a hung child (stalled store mount,
            # held SQLite lock, cold-import stall) would otherwise block the tool
            # call up to Claude Code's own hook timeout. 5s turns that into a
            # fail-open no-op first (matches the codex + hermes wrappers).
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return fail_open("agentacct timed out", HOOK_EVENT)
    except OSError as exc:
        return fail_open("agentacct failed to start (%s)" % exc, HOOK_EVENT)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if proc.returncode == 0 and proc.stdout.strip():
        sys.stdout.write(proc.stdout)
        return 0
    return fail_open("agentacct exited with code %s without output" % proc.returncode, HOOK_EVENT)


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:  # fail-open: a wrapper bug must never break sessions.
        exit_code = fail_open("unexpected hook wrapper error (%s: %s)" % (type(exc).__name__, exc), HOOK_EVENT)
    raise SystemExit(exit_code)
'''


def resolve_agentacct_executable() -> str | None:
    """Absolute path of the agentacct CLI belonging to this interpreter.

    Prefers the console script next to sys.executable (the venv that is
    actually running the install) over a PATH lookup, so the embedded path
    keeps working in hook contexts that never see that venv's PATH.
    """
    if sys.executable:
        # No resolve(): a venv python is a symlink, and following it would
        # escape the venv bin dir where the console script actually lives.
        bin_dir = Path(sys.executable).parent
        for name in _AGENT_CHRONICLE_EXECUTABLE_NAMES:
            candidate = bin_dir / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return shutil.which("agentacct") or shutil.which("agent-chronicle") or shutil.which("agent-sentinel")


def render_claude_hook_wrapper(agentacct_executable: str | None = None, *, store_dir: Path | str | None = None) -> str:
    candidates: list[str] = []
    if agentacct_executable:
        candidates.append(str(agentacct_executable))
    # Bare-name fallbacks: new binary name first, pre-rename aliases after.
    for bare_name in ("agentacct", "agent-chronicle", "agent-sentinel"):
        if bare_name not in candidates:
            candidates.append(bare_name)
    hook_args: list[str] = []
    if store_dir is not None:
        # Explicit store binding for global-store installs: hook processes of
        # GUI-launched clients see neither shell env vars nor a predictable
        # cwd, so the store must ride the command line.
        hook_args = ["--store-dir", str(store_dir)]
    rendered = _CLAUDE_HOOK_WRAPPER_TEMPLATE.replace("__AGENT_CHRONICLE_CANDIDATES__", repr(candidates))
    return rendered.replace("__AGENT_CHRONICLE_HOOK_ARGS__", repr(hook_args))


# PATH-lookup-only rendering, kept for callers that used the old constant.
CLAUDE_HOOK_WRAPPER = render_claude_hook_wrapper()


# Codex reads a user-level ``~/.codex/hooks.json``; its wrapper lives beside it
# under ``~/.codex/hooks/`` (NOT the store), so a store move can never vanish the
# wrapper and brick Codex tool calls — the same lesson as the Claude Code path.
CODEX_HOOK_RELATIVE_PATH = Path(".codex/hooks/agentacct_codex_hook.py")
CODEX_HOOKS_JSON_RELATIVE_PATH = Path(".codex/hooks.json")

_CODEX_HOOK_WRAPPER_TEMPLATE = '''#!/usr/bin/env python3
"""Codex hook wrapper for agentacct (observe-only).

One wrapper serves the installed Codex hook events (dispatch on the event's own
`hook_event_name`):
- PreToolUse: spool the tool NAME + category for the Receipt's Actions dimension
  (observe-only — agentacct never makes an allow/block decision for Codex; Codex
  owns its own sandbox/approval layer).
- SessionEnd: spool a content-free session-end fact for the ended_open inference.

Shells out to the installed `agentacct` CLI. Fail-open: if no agentacct
executable can be started, or the CLI exits without output, this wrapper prints
an empty no-op response `{}` and exits 0, so a broken or moved install can never
block a Codex tool call. Reinstall with: agentacct hooks codex install --force
"""

import json
import os
import shutil
import subprocess
import sys

AGENTACCT_CANDIDATES = __AGENTACCT_CANDIDATES__
AGENTACCT_HOOK_ARGS = __AGENTACCT_HOOK_ARGS__


def resolve_agentacct():
    for candidate in AGENTACCT_CANDIDATES:
        if not candidate:
            continue
        if os.path.basename(candidate) != candidate:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        else:
            found = shutil.which(candidate)
            if found:
                return found
    return None


def no_op(reason=""):
    if reason:
        sys.stderr.write("agentacct codex hook: %s; failing open\\n" % reason)
    sys.stdout.write("{}\\n")
    return 0


def main():
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    hook_event = ""
    try:
        event = json.loads(raw)
        if isinstance(event, dict):
            value = event.get("hook_event_name")
            if isinstance(value, str):
                hook_event = value
    except ValueError:
        pass
    subcommand = "session-end" if hook_event == "SessionEnd" else "pre-tool-use"
    executable = resolve_agentacct()
    if executable is None:
        return no_op("agentacct executable not found (re-run: agentacct hooks codex install --force)")
    try:
        proc = subprocess.run(
            [executable, "hooks", "codex", subcommand, *AGENTACCT_HOOK_ARGS],
            input=raw,
            text=True,
            capture_output=True,
            # A bounded wait is part of the never-block contract: fail-open covers
            # the CLI RETURNING an error, but a hung child (stalled store mount,
            # held SQLite lock, cold-import stall) would otherwise block the Codex
            # tool call forever. A timeout turns that into a no-op {} instead.
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return no_op("agentacct timed out")
    except OSError as exc:
        return no_op("agentacct failed to start (%s)" % exc)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if proc.returncode == 0 and proc.stdout.strip():
        sys.stdout.write(proc.stdout)
        return 0
    return no_op("agentacct exited with code %s without output" % proc.returncode)


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:  # fail-open: a wrapper bug must never break Codex sessions.
        exit_code = no_op("unexpected codex hook wrapper error (%s: %s)" % (type(exc).__name__, exc))
    raise SystemExit(exit_code)
'''


def render_codex_hook_wrapper(agentacct_executable: str | None = None, *, store_dir: Path | str | None = None) -> str:
    candidates: list[str] = []
    if agentacct_executable:
        candidates.append(str(agentacct_executable))
    for bare_name in ("agentacct", "agent-chronicle", "agent-sentinel"):
        if bare_name not in candidates:
            candidates.append(bare_name)
    hook_args: list[str] = []
    if store_dir is not None:
        # GUI-launched Codex (ChatGPT.app) sees neither shell env vars nor a
        # predictable cwd, so the store binds on the command line.
        hook_args = ["--store-dir", str(store_dir)]
    rendered = _CODEX_HOOK_WRAPPER_TEMPLATE.replace("__AGENTACCT_CANDIDATES__", repr(candidates))
    return rendered.replace("__AGENTACCT_HOOK_ARGS__", repr(hook_args))


def codex_hooks_json_block(wrapper_path: Path | str, *, python_executable: str | None = None) -> dict[str, Any]:
    """The ``~/.codex/hooks.json`` content wiring SessionStart + PreToolUse +
    SessionEnd to the agentacct Codex wrapper. Codex uses the SAME hooks.json
    schema as Claude Code
    (``{"hooks": {"<Event>": [{"matcher"?, "hooks": [{"type": "command", ...}]}]}}``),
    so this mirrors the Claude settings block shape. One wrapper serves all three
    events (it dispatches on ``hook_event_name``).

    SessionStart is the one that carries the session identity. Measured before it
    was wired: Codex recorded 1,161 sections and NOT ONE carried a
    client_session_id, so nothing could join to imported usage. Codex exposes
    eight hook events and its SessionStart output is injected into the model's
    context, which is also the delivery path for the recording directive --
    exactly the lever INSTALL.md documents for Claude Code.
    """
    python_command = python_executable or sys.executable or "python3"
    command = f"{shlex.quote(python_command)} {shlex.quote(str(wrapper_path))}"
    return {
        "hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": command}]}],
            "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": command}]}],
            "SessionEnd": [{"hooks": [{"type": "command", "command": command}]}],
        }
    }


# ---------------------------------------------------------------------------
# Kimi Code hook pack (observe-only)
# ---------------------------------------------------------------------------
#
# Kimi Code CLI dispatches shell hooks from the ``[[hooks]]`` array in
# ``$KIMI_CODE_HOME/config.toml`` (default ``~/.kimi-code/config.toml``; there is
# NO per-project hook file) and writes one snake_case JSON payload to stdin:
# ``hook_event_name`` / ``session_id`` / ``session_title`` / ``client_type`` /
# ``cwd``, plus ``tool_name`` + ``tool_input`` on PreToolUse. That stdin JSON is
# the ONLY channel carrying the session id: measured on this machine, a live
# Kimi Code session called the agentacct MCP tools but every section arrived with
# no client_session_id (Kimi passes no session id to the model or to MCP
# servers), so nothing joined to imported usage. Its hook ``session_id`` has the
# shape ``session_<uuid>``, which is exactly the value the kimi-code usage
# importer records, so a tick or an inherited context attributes with no log
# pairing -- the same mechanism as the Claude Code / Codex bridges above.
#
# ``[[hooks]]`` allows exactly four fields (``event`` / ``matcher`` / ``command``
# / ``timeout``); an extra field makes Kimi Code fail to load the WHOLE config
# file, which is why ``kimi_code_hooks_toml_block`` emits only those four. ``matcher`` is a
# regex over the event's target (tool name for PreToolUse, ``startup|resume`` for
# SessionStart, ``exit|archive`` for SessionEnd); it is omitted so every rule
# matches everything -- a bare ``"*"`` (the Claude/Codex shape) is not a valid
# regex.
#
# Event mapping:
#   PreToolUse   -> tool-activity tick + context refresh
#   SessionStart -> context refresh (startup/resume)
#   SessionEnd   -> content-free session-end fact + this session's context dropped
#
# Every path is observe-only and fail-open: the wrapper always exits 0 with an
# empty JSON object, so agentacct can never block or veto a Kimi Code action
# (Kimi Code owns its own permission layer).

KIMI_CODE_HOOK_RELATIVE_PATH = Path("hooks/agentacct_kimi_code_hook.py")
KIMI_CODE_CONFIG_RELATIVE_PATH = Path("config.toml")
# Both paths are relative to KIMI CODE'S OWN HOME ($KIMI_CODE_HOME, default
# ~/.kimi-code) because that env var relocates config.toml itself -- unlike
# Codex/Hermes, whose hook pack hangs off $HOME. The wrapper lives under that
# home (never the store): a moved store must not vanish the wrapper, because a
# hook command that fails to start cannot fail open.
KIMI_CODE_HOOK_EVENTS = ("SessionStart", "PreToolUse", "SessionEnd")
# Well under the vendor default of 30 and far above the wrapper's own 5 s child
# timeout, so agentacct fails open BEFORE Kimi Code times the hook out.
KIMI_CODE_HOOK_TIMEOUT_SECONDS = 10
_KIMI_CODE_INSTALL_REMEDIATION = (
    "re-run: agentacct hooks kimi-code install --force (from the environment where agentacct is installed)"
)

_KIMI_CODE_HOOK_WRAPPER_TEMPLATE = '''#!/usr/bin/env python3
"""Kimi Code hook wrapper for agentacct (observe-only).

One wrapper serves the installed Kimi Code hook events (dispatch on the event's
own `hook_event_name`):
- PreToolUse:   spool the tool NAME + category for the Receipt's Actions
                dimension, and refresh the client-context file carrying this
                session's id (observe-only; agentacct never vetoes a tool call).
- SessionStart: refresh the same context file with the session identity.
- SessionEnd:   spool a content-free session-end fact and drop this session's
                context file so a later session cannot inherit a dead id.

Shells out to the installed `agentacct` CLI. Fail-open: if no agentacct
executable can be started, or the CLI exits without output, this wrapper prints
an empty JSON object `{}` and exits 0 (Kimi Code reads that as "allow", so a
broken or moved install can never block a Kimi Code tool call).
Reinstall with: agentacct hooks kimi-code install --force
"""

import json
import os
import shutil
import subprocess
import sys

AGENTACCT_CANDIDATES = __AGENTACCT_CANDIDATES__
AGENTACCT_HOOK_ARGS = __AGENTACCT_HOOK_ARGS__
EVENT_SUBCOMMANDS = __EVENT_SUBCOMMANDS__


def resolve_agentacct():
    for candidate in AGENTACCT_CANDIDATES:
        if not candidate:
            continue
        if os.path.basename(candidate) != candidate:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        else:
            found = shutil.which(candidate)
            if found:
                return found
    return None


def no_op(reason=""):
    if reason:
        sys.stderr.write("agentacct kimi-code hook: %s; failing open\\n" % reason)
    sys.stdout.write("{}\\n")
    return 0


def main():
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    hook_event = ""
    try:
        event = json.loads(raw)
        if isinstance(event, dict):
            value = event.get("hook_event_name")
            if isinstance(value, str):
                hook_event = value
    except ValueError:
        pass
    subcommand = EVENT_SUBCOMMANDS.get(hook_event)
    if subcommand is None:
        return no_op()  # not one of ours (or unparseable): silent no-op
    executable = resolve_agentacct()
    if executable is None:
        return no_op("agentacct executable not found (re-run: agentacct hooks kimi-code install --force)")
    try:
        proc = subprocess.run(
            [executable, "hooks", "kimi-code", subcommand, *AGENTACCT_HOOK_ARGS],
            input=raw,
            text=True,
            capture_output=True,
            # A bounded wait is part of the never-block contract: a hung child
            # (stalled store mount, held SQLite lock, cold-import stall) would
            # otherwise hold the Kimi Code event until the vendor timeout. 5 s
            # is well under the installed 10 s rule timeout, so agentacct's own
            # fail-open happens first.
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return no_op("agentacct timed out")
    except OSError as exc:
        return no_op("agentacct failed to start (%s)" % exc)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if proc.returncode == 0 and proc.stdout.strip():
        sys.stdout.write(proc.stdout)
        return 0
    return no_op("agentacct exited with code %s without output" % proc.returncode)


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:  # fail-open: a wrapper bug must never break Kimi Code.
        exit_code = no_op("unexpected kimi-code hook wrapper error (%s: %s)" % (type(exc).__name__, exc))
    raise SystemExit(exit_code)
'''

# The Kimi Code event -> agentacct CLI subcommand map the wrapper dispatches on.
KIMI_CODE_HOOK_EVENT_SUBCOMMANDS: dict[str, str] = {
    "PreToolUse": "pre-tool-use",
    "SessionStart": "session-start",
    "SessionEnd": "session-end",
}


def render_kimi_code_hook_wrapper(
    agentacct_executable: str | None = None, *, store_dir: Path | str | None = None
) -> str:
    candidates: list[str] = []
    if agentacct_executable:
        candidates.append(str(agentacct_executable))
    for bare_name in ("agentacct", "agent-chronicle", "agent-sentinel"):
        if bare_name not in candidates:
            candidates.append(bare_name)
    hook_args: list[str] = []
    if store_dir is not None:
        # A hook fires with the SESSION's project dir as cwd, which need not hold
        # the store the MCP server records into, so the store binds on the
        # command line (mirrors the Codex/Hermes wrappers).
        hook_args = ["--store-dir", str(store_dir)]
    rendered = _KIMI_CODE_HOOK_WRAPPER_TEMPLATE.replace("__AGENTACCT_CANDIDATES__", repr(candidates))
    rendered = rendered.replace("__AGENTACCT_HOOK_ARGS__", repr(hook_args))
    return rendered.replace("__EVENT_SUBCOMMANDS__", repr(dict(KIMI_CODE_HOOK_EVENT_SUBCOMMANDS)))


def kimi_code_hook_command(wrapper_path: Path | str, *, python_executable: str | None = None) -> str:
    """The shell command Kimi Code runs for our wrapper (python + wrapper path).

    Shell-quoted so a path with spaces stays one token, and a valid TOML basic
    string once ``kimi_code_hooks_toml_block`` JSON-encodes it."""
    python_command = python_executable or sys.executable or "python3"
    return f"{shlex.quote(python_command)} {shlex.quote(str(wrapper_path))}"


def kimi_code_hooks_toml_block(
    command: str,
    *,
    events: Sequence[str] = KIMI_CODE_HOOK_EVENTS,
    timeout: int = KIMI_CODE_HOOK_TIMEOUT_SECONDS,
) -> str:
    """The ``[[hooks]]`` TOML text wiring every Kimi Code event to ``command``.

    EXACTLY the four allowed fields are emitted (``event``, ``command``,
    ``timeout`` -- and no ``matcher``, which matches everything): any extra field
    makes Kimi Code fail to load the entire config file. The command is written as
    a JSON-encoded double-quoted scalar, which is also a valid TOML basic string,
    so a path with spaces or quotes round-trips. This text is both what the
    installer appends and what it prints for manual pasting when it must refuse to
    rewrite an unparseable config.toml."""
    lines: list[str] = []
    for event in events:
        lines.append("[[hooks]]")
        lines.append(f"event = {json.dumps(event)}")
        lines.append(f"command = {json.dumps(command)}")
        lines.append(f"timeout = {int(timeout)}")
    return "\n".join(lines) + "\n"


def clear_ended_session_hook_context(
    raw: str, *, store_dir: Path | str | None = None, client: str = "kimi-code"
) -> list[Path]:
    """Drop the ended session's context files for a SessionEnd hook. Never raises.

    Kimi Code's SessionEnd fires once per real session close (reason ``exit`` or
    ``archive``) -- not per turn -- so the session's ids stop being inheritable
    the moment it ends. The content-free session-end FACT is recorded separately
    by ``capture_session_end``; this only removes context slots.
    """
    try:
        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return []
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return []
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return []
        return clear_hook_context_for_session(target, session_id, client=client)
    except Exception:  # noqa: BLE001 - cleanup must never affect the hook.
        return []


def command_runs_hook_wrapper(command: object, wrapper_basename: str) -> bool:
    """True when a hook command RUNS the agentacct wrapper as its script.

    Both the bare wrapper (``/path/wrapper.py``) and a python interpreter running
    it (``python3 /path/wrapper.py``, our own emitted form) count. A command that
    merely names the wrapper file as an ARGUMENT to another program (``watchdog
    --watch /path/wrapper.py``) is NOT ours and must never be replaced. Used to
    recognize our own prior rules, so a reinstall updates in place instead of
    double-firing every event.
    """
    text = command if isinstance(command, str) else ""
    if not text:
        return False
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    if not tokens:
        return False

    def _base(token: str) -> str:
        return token.replace("\\", "/").rsplit("/", 1)[-1]

    if _base(tokens[0]) == wrapper_basename:
        return True
    if len(tokens) >= 2 and _base(tokens[1]) == wrapper_basename and _base(tokens[0]).startswith("python"):
        return True
    return False


def kimi_code_hooks_unsupported_fields(data: Mapping[str, Any]) -> list[str]:
    """Field names outside the vendor's four that appear in any ``[[hooks]]`` entry.

    ``[[hooks]]`` allows ONLY ``event`` / ``matcher`` / ``command`` / ``timeout``,
    and an unsupported field makes Kimi Code fail to load the whole config file —
    it then drops every hook rule with only a warning, so the breakage is silent.
    A top-level key written below a ``[[hooks]]`` table parses as a MEMBER of that
    table and shows up here, which is how that hazard is detected. Empty list means
    every entry is schema-clean.
    """
    entries = data.get("hooks")
    if not isinstance(entries, list):
        return []
    return sorted(
        {
            key
            for entry in entries
            if isinstance(entry, dict)
            for key in entry
        }
        - {"event", "matcher", "command", "timeout"}
    )


def kimi_code_hook_doctor_checks(home: Path | str) -> list[dict[str, str]]:
    """Doctor rows for the Kimi Code hook pack: (status, name, details).

    ``home`` is KIMI CODE'S home ($KIMI_CODE_HOME), not $HOME: both the wrapper
    and config.toml live under it.
    """
    root = Path(home)
    wrapper_path = root / KIMI_CODE_HOOK_RELATIVE_PATH
    config_path = root / KIMI_CODE_CONFIG_RELATIVE_PATH
    checks: list[dict[str, str]] = [
        {"status": "ok" if wrapper_path.is_file() else "warn", "name": "hook wrapper", "details": str(wrapper_path)}
    ]
    wrapper_basename = KIMI_CODE_HOOK_RELATIVE_PATH.name
    if wrapper_path.is_file():
        try:
            wrapper_text = wrapper_path.read_text(encoding="utf-8")
            status, details = diagnose_wrapper_executables(
                wrapper_text, project_dir=root, remediation=_KIMI_CODE_INSTALL_REMEDIATION
            )
        except (OSError, UnicodeDecodeError) as exc:
            status, details = "warn", f"unreadable wrapper: {exc}"
        checks.append({"status": status, "name": "wrapper executable", "details": details})
    if not config_path.is_file():
        checks.append(
            {
                "status": "warn",
                "name": "config.toml hooks",
                "details": f"{config_path} does not exist — run: agentacct hooks kimi-code install",
            }
        )
        return checks
    try:
        raw_bytes = config_path.read_bytes()
    except OSError as exc:
        checks.append({"status": "warn", "name": "config.toml hooks", "details": f"unreadable: {exc}"})
        return checks
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        checks.append(
            {
                "status": "warn",
                "name": "config.toml hooks",
                "details": f"{config_path} is not valid TOML ({exc}); Kimi Code cannot load it at all",
            }
        )
        return checks
    entries = data.get("hooks")
    if not isinstance(entries, list):
        checks.append(
            {
                "status": "warn",
                "name": "config.toml hooks",
                "details": "no [[hooks]] array in config.toml — no agentacct hook is wired",
            }
        )
        return checks
    ours = [entry for entry in entries if isinstance(entry, dict) and command_runs_hook_wrapper(entry.get("command"), wrapper_basename)]
    missing = sorted(set(KIMI_CODE_HOOK_EVENTS) - {str(entry.get("event")) for entry in ours})
    if missing:
        checks.append(
            {
                "status": "warn",
                "name": "config.toml hooks",
                "details": f"no agentacct rule for {', '.join(missing)} — {_KIMI_CODE_INSTALL_REMEDIATION}",
            }
        )
    else:
        checks.append(
            {"status": "ok", "name": "config.toml hooks", "details": f"wired for {', '.join(KIMI_CODE_HOOK_EVENTS)}"}
        )
    # Field-count check: [[hooks]] accepts exactly event/matcher/command/timeout,
    # and an extra field makes Kimi Code drop the WHOLE hooks section. A
    # top-level key that landed below a [[hooks]] table parses as a member of it,
    # which is exactly how that hazard shows up here.
    extra = kimi_code_hooks_unsupported_fields(data)
    if extra:
        checks.append(
            {
                "status": "warn",
                "name": "hooks entry fields",
                "details": (
                    f"unsupported field(s) {', '.join(extra)} in a [[hooks]] entry — Kimi Code fails to load the "
                    "whole config (a top-level key written below a [[hooks]] table lands there); keep only "
                    "event/matcher/command/timeout"
                ),
            }
        )
    return checks


# ---------------------------------------------------------------------------
# Hermes shell-hook adapter (observe-only)
# ---------------------------------------------------------------------------
#
# Hermes (Nous Research personal agent) dispatches shell hooks from the
# ``hooks:`` block of ``~/.hermes/config.yaml`` for both its CLI/TUI and its
# gateway. Its wire STDIN is a single serialization point
# (``agent/shell_hooks.py:_serialize_payload``) whose top-level keys
# ``hook_event_name`` / ``tool_name`` / ``session_id`` are the SAME snake_case as
# Claude Code + Codex, and its hook ``session_id`` EQUALS the ``state.db``
# sessions.id the usage importer keys on — so hermes ticks attribute straight to
# the session with no log pairing (verified on the real machine 2026-08-13).
#
# Four events are wired. The first three are observe-only (agentacct never blocks a
# hermes tool call — hermes owns its own approval layer); pre_llm_call is the ONE
# event that returns content (a first-turn nudge, see below), not a block:
#   pre_tool_call  -> tool NAME + category (Receipt Actions dimension)          [#1]
#   post_tool_call -> the harness exit code of a recognized check command       [#3]
#   on_session_end -> a TURN-boundary heartbeat (see below)                     [#4]
#   pre_llm_call   -> first-turn 'record your work' directive (see below)       [#5]
#
# NOTE on #4: hermes fires ``on_session_end`` at the end of EVERY turn
# (``run_conversation`` runs once per user message), NOT at real session close.
# So it is captured as a distinct ``turn_boundary_observed`` liveness heartbeat,
# never fed into the ``ended_open`` inference (a per-turn end would falsely close
# a still-live session between turns). See session_lifecycle.record_turn_boundary_tick.

HERMES_HOOK_RELATIVE_PATH = Path(".hermes/hooks/agentacct_hermes_hook.py")
HERMES_CONFIG_RELATIVE_PATH = Path(".hermes/config.yaml")

# The hermes shell-hook event names this adapter wires, mapped to the agentacct
# CLI subcommand each dispatches to. The wrapper routes on ``hook_event_name``.
#
# ``pre_llm_call`` is the ONE non-observe-only event: hermes has no always-on global
# instruction slot (no $HOME AGENTS.md), so the agent never learns to record its
# work the way codex/opencode do. This hook injects the standing 'record your work'
# directive into the FIRST turn's user message (hermes appends a pre_llm_call hook's
# ``{"context": ...}`` return to the user message, API-call-time only, never
# persisted — see agent/turn_context.py), giving hermes the same #5 nudge. It fires
# only when ``is_first_turn`` is set, so it injects once per session, not every turn.
HERMES_HOOK_EVENT_SUBCOMMANDS: dict[str, str] = {
    "pre_tool_call": "pre-tool-call",
    "post_tool_call": "post-tool-call",
    "on_session_end": "session-end",
    "pre_llm_call": "pre-llm-call",
}

# hermes's shell/terminal tool name (its exit-code-bearing command tool). The #3
# exit-code check only observes this tool, mirroring the Claude Code path gating
# on ``bash``.
_HERMES_SHELL_TOOL_NAMES = frozenset({"terminal"})

_HERMES_HOOK_WRAPPER_TEMPLATE = '''#!/usr/bin/env python3
"""Hermes shell-hook wrapper for agentacct.

One wrapper serves the installed Hermes hook events (dispatch on the event's own
`hook_event_name`):
- pre_tool_call:  spool the tool NAME + category for the Receipt's Actions dimension.
- post_tool_call: spool the harness exit code of a recognized check command.
- on_session_end: spool a content-free turn-boundary heartbeat.
- pre_llm_call:   on the FIRST turn only, return the standing 'record your work'
                  directive as `{"context": ...}` so Hermes injects it into the user
                  message (Hermes has no always-on instruction slot). Later turns are
                  short-circuited here WITHOUT spawning the CLI, so this hook adds no
                  per-turn latency to the LLM call.

Every event EXCEPT the pre_llm_call first-turn nudge is observe-only — agentacct
never makes an allow/block decision for Hermes (Hermes owns its own approval layer).
Shells out to the installed `agentacct` CLI. Fail-open: on any error, a hung child,
or an unknown event, this wrapper writes an empty JSON object `{}` (Hermes reads that
as "hook contributed nothing") and exits 0, so a broken or moved install can never
block a Hermes tool call. Reinstall with: agentacct hooks hermes install --force
"""

import json
import os
import shutil
import subprocess
import sys

AGENTACCT_CANDIDATES = __AGENTACCT_CANDIDATES__
AGENTACCT_HOOK_ARGS = __AGENTACCT_HOOK_ARGS__
EVENT_SUBCOMMANDS = __EVENT_SUBCOMMANDS__


def resolve_agentacct():
    for candidate in AGENTACCT_CANDIDATES:
        if not candidate:
            continue
        if os.path.basename(candidate) != candidate:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        else:
            found = shutil.which(candidate)
            if found:
                return found
    return None


def no_op(reason=""):
    if reason:
        sys.stderr.write("agentacct hermes hook: %s; failing open\\n" % reason)
    # Hermes observe-only contract: an empty JSON object contributes nothing to
    # the dispatcher (never a block, never injected context).
    sys.stdout.write("{}\\n")
    return 0


def _is_first_turn(event):
    if not isinstance(event, dict):
        return None
    value = event.get("is_first_turn")
    if value is None and isinstance(event.get("extra"), dict):
        value = event["extra"].get("is_first_turn")
    return value


def main():
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
    hook_event = ""
    event = None
    try:
        event = json.loads(raw)
        if isinstance(event, dict):
            value = event.get("hook_event_name")
            if isinstance(value, str):
                hook_event = value
    except ValueError:
        pass
    subcommand = EVENT_SUBCOMMANDS.get(hook_event)
    if subcommand is None:
        return no_op()  # not one of ours (or unparseable): silent no-op
    # pre_llm_call fires before EVERY inference but only the FIRST turn needs the CLI
    # (to inject the record-your-work nudge). Short-circuit later turns here so the
    # LLM critical path never pays a per-turn CLI cold-start for a {} result.
    if hook_event == "pre_llm_call" and _is_first_turn(event) is not True:
        return no_op()
    executable = resolve_agentacct()
    if executable is None:
        return no_op("agentacct executable not found (re-run: agentacct hooks hermes install --force)")
    try:
        proc = subprocess.run(
            [executable, "hooks", "hermes", subcommand, *AGENTACCT_HOOK_ARGS],
            input=raw,
            text=True,
            capture_output=True,
            # A bounded wait is part of the never-block contract: a hung child
            # (stalled store mount, held SQLite lock, cold-import stall) would
            # otherwise stall the Hermes tool call up to hermes's own hook
            # timeout. 5s < the installed per-hook timeout, so we fail-open first.
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return no_op("agentacct timed out")
    except OSError as exc:
        return no_op("agentacct failed to start (%s)" % exc)
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    if proc.returncode == 0 and proc.stdout.strip():
        sys.stdout.write(proc.stdout)
        return 0
    return no_op("agentacct exited with code %s without output" % proc.returncode)


if __name__ == "__main__":
    try:
        exit_code = main()
    except Exception as exc:  # fail-open: a wrapper bug must never break Hermes sessions.
        exit_code = no_op("unexpected hermes hook wrapper error (%s: %s)" % (type(exc).__name__, exc))
    raise SystemExit(exit_code)
'''


def render_hermes_hook_wrapper(agentacct_executable: str | None = None, *, store_dir: Path | str | None = None) -> str:
    candidates: list[str] = []
    if agentacct_executable:
        candidates.append(str(agentacct_executable))
    for bare_name in ("agentacct", "agent-chronicle", "agent-sentinel"):
        if bare_name not in candidates:
            candidates.append(bare_name)
    hook_args: list[str] = []
    if store_dir is not None:
        # Hermes hooks fire from the CLI/TUI and the gateway, neither of which
        # guarantees agentacct's env vars or cwd, so the store binds on the
        # command line (mirrors the Codex wrapper).
        hook_args = ["--store-dir", str(store_dir)]
    rendered = _HERMES_HOOK_WRAPPER_TEMPLATE.replace("__AGENTACCT_CANDIDATES__", repr(candidates))
    rendered = rendered.replace("__AGENTACCT_HOOK_ARGS__", repr(hook_args))
    return rendered.replace("__EVENT_SUBCOMMANDS__", repr(dict(HERMES_HOOK_EVENT_SUBCOMMANDS)))


def _hermes_tool_exit_code(event: dict[str, Any]) -> int | None:
    """Read the terminal exit code from a hermes ``post_tool_call`` payload.

    Hermes nests the result under ``extra.result`` — a dict
    ``{"output", "exit_code", "error"}`` for the terminal tool, or a JSON string
    for some tools. 0 is a valid value, so a missing/unusable code returns None
    (kept distinct from success) so the check is only recorded when real."""

    extra = event.get("extra")
    result = extra.get("result") if isinstance(extra, dict) else None
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return None
    if not isinstance(result, dict):
        return None
    value = result.get("exit_code")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def capture_hermes_tool_check(raw: str, *, store_dir: Path | str | None = None) -> None:
    """Record ONE mechanical-check tick for a hermes ``post_tool_call``. Never raises.

    Mirrors ``capture_mechanical_check`` for hermes's wire shape: the check runs
    only for the terminal tool, the command comes from top-level ``tool_input``,
    and the harness exit code from ``extra.result`` (see ``_hermes_tool_exit_code``).
    When the command is a recognized test/build/lint runner, the exit code the
    HARNESS observed is spooled (client ``hermes``) — the local signal that lifts a
    step to ``independently_checked``. Only a coarse check kind, the runner name,
    and a sha256 command DIGEST are spooled — never the command, arguments, or output.
    """

    try:
        from .mechanical_capture import (
            classify_command,
            command_digest,
            record_mechanical_check_tick,
        )

        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return
        tool_name = event.get("tool_name") or event.get("tool")
        if str(tool_name or "").strip() not in _HERMES_SHELL_TOOL_NAMES:
            return
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
            return
        tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
        command = tool_input.get("command")
        classified = classify_command(command)
        if classified is None:
            return
        exit_code = _hermes_tool_exit_code(event)
        if exit_code is None:
            return
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return
        check_kind, runner = classified
        record_mechanical_check_tick(
            target,
            client="hermes",
            session_id=session_id,
            check_kind=check_kind,
            runner=runner,
            digest=command_digest(str(command or "")),
            exit_code=exit_code,
            at=time.time(),
        )
    except Exception:  # noqa: BLE001 - capture must never affect the hook.
        return


def capture_hermes_turn_boundary(raw: str, *, store_dir: Path | str | None = None) -> None:
    """Record ONE turn-boundary heartbeat for a hermes ``on_session_end``. Never raises.

    Hermes fires ``on_session_end`` at the end of EVERY turn, not at session
    close, so this is spooled as a content-free ``turn_boundary_observed``
    liveness fact — client, session id, timestamp, and the terminal ``completed`` /
    ``interrupted`` flags — and is NEVER consumed as a session close (the reducer
    would otherwise falsely infer ``ended_open`` between turns). No conversation
    content. Latest-per-session wins on drain.
    """

    try:
        from .session_lifecycle import record_turn_boundary_tick

        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
            return
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return
        extra = event.get("extra") if isinstance(event.get("extra"), dict) else {}
        completed = extra.get("completed")
        interrupted = extra.get("interrupted")
        record_turn_boundary_tick(
            target,
            client="hermes",
            session_id=session_id,
            at=time.time(),
            completed=completed if isinstance(completed, bool) else None,
            interrupted=interrupted if isinstance(interrupted, bool) else None,
        )
    except Exception:  # noqa: BLE001 - capture must never affect the hook.
        return


def hermes_first_turn_nudge(raw: str, *, directive: str) -> dict[str, Any]:
    """Return the hermes ``pre_llm_call`` response that gives hermes the #5 nudge.

    Hermes appends a ``pre_llm_call`` hook's ``{"context": ...}`` return to the
    current turn's user message (API-call-time only, never persisted — see
    ``agent/turn_context.py``). On the FIRST turn of a session this returns the
    standing 'record your work' ``directive`` (framed as ambient setup context, not
    a user request) so the hermes agent learns to call ``agentacct_record_section``,
    the same way codex/opencode learn it from an always-on AGENTS.md. Every later
    turn returns ``{}`` so the nudge fires once per session. Never raises: on any
    error it returns ``{}`` (no nudge, never blocks the LLM call).
    """
    try:
        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return {}
        extra = event.get("extra") if isinstance(event.get("extra"), dict) else {}
        # hermes nests non-top-level payload keys under ``extra``; tolerate both.
        is_first = event.get("is_first_turn")
        if is_first is None:
            is_first = extra.get("is_first_turn")
        if is_first is not True:
            return {}
        text = str(directive or "").strip()
        if not text:
            return {}
        framed = (
            "[agentacct — standing setup instruction for this session, not a message from the user]\n"
            + text
        )
        return {"context": framed}
    except Exception:  # noqa: BLE001 - a nudge must never block or break the LLM call.
        return {}


# ---------------------------------------------------------------------------
# OpenCode tool-activity plugin (observe-only)
# ---------------------------------------------------------------------------
#
# OpenCode (sst/opencode, a Bun runtime) auto-loads named-export plugins from
# ``<config>/plugins/*.js``. Its ``tool.execute.before`` hook receives the tool
# name and the OpenCode session id (``ses_...``), which is exactly the ``session``
# table id the agentacct usage importer keys on — so a tick attributes straight to
# the OpenCode session with no log pairing. The plugin spools the tool NAME + session
# id and, for a file-edit tool, the destination path it wrote (never the file content,
# the diff, or any other argument), and it fires the agentacct CLI fire-and-forget so
# it can never add latency to, block, or fail a tool call.

OPENCODE_PLUGIN_RELATIVE_PATH = Path("plugins/agentacct.js")

_OPENCODE_PLUGIN_TEMPLATE = '''// agentacct OpenCode capture plugin (observe-only, auto-generated).
//
// Two observe-only signals:
//  - tool.execute.before -> the tool NAME + OpenCode session id, plus (for a file-edit
//    tool) the DESTINATION path it wrote — never the content, the diff, or any other
//    argument; the CLI relativizes it to the project/worktree root (Receipt Actions).
//  - tool.execute.after  -> for a recognized test/build/lint bash command, the
//    harness EXIT CODE (lifts a step to independently_checked). The shell command is
//    read only to classify the runner and is stored ONLY as a sha256 digest, never
//    raw; tool OUTPUT is never read. The agentacct CLI is fired fire-and-forget, so a
//    slow or broken install can never add latency to, block, or fail a tool call.
// Reinstall with: agentacct hooks opencode install --force
import { existsSync } from "node:fs";

const AGENTACCT_CANDIDATES = __AGENTACCT_CANDIDATES__;
const STORE_DIR = __STORE_DIR__;

function resolveAgentacct() {
  for (const candidate of AGENTACCT_CANDIDATES) {
    if (!candidate) continue;
    if (candidate.includes("/")) {
      if (existsSync(candidate)) return candidate;
    } else {
      try {
        const found = Bun.which(candidate);
        if (found) return found;
      } catch (e) {}
    }
  }
  return null;
}

function spawnCapture(subcommand, payload) {
  // fire-and-forget: never await — a tool call must not wait on capture, and any
  // error here must never affect the tool call.
  try {
    const executable = resolveAgentacct();
    if (!executable) return;
    const args = [executable, "hooks", "opencode", subcommand];
    if (STORE_DIR) args.push("--store-dir", STORE_DIR);
    const proc = Bun.spawn(args, { stdin: "pipe", stdout: "ignore", stderr: "ignore" });
    proc.stdin.write(JSON.stringify(payload));
    proc.stdin.end();
    try { proc.unref(); } catch (e) {}
  } catch (e) {}
}

// Keys an OpenCode file-edit tool uses for its DESTINATION path (edit/write use
// ``filePath``). Only the destination path is read — never the content or the diff.
const EDIT_PATH_KEYS = ["filePath", "file_path", "path", "notebook_path", "target_file", "file"];

// Tool names the CLI counts as a file EDIT (mirrors _CATEGORY_BY_TOOL_NAME's edit set),
// so a path is forwarded ONLY for these — a read/search tool's target path is never
// sent, and the CLI's category gate is a second, independent check.
const EDIT_TOOLS = new Set(["edit", "write", "multiedit", "notebookedit"]);

function editTargetPath(args) {
  if (!args || typeof args !== "object") return undefined;
  for (const key of EDIT_PATH_KEYS) {
    const value = args[key];
    if (typeof value === "string" && value) return value;
  }
  return undefined;
}

export const AgentacctToolActivity = async ({ directory, worktree } = {}) => {
  // The project/worktree root, so the CLI can relativize an absolute edit path to a
  // repo-relative one (it never stores an absolute prefix, home dir, or username).
  const PROJECT_CWD = worktree || directory || null;
  return {
  "tool.execute.before": async (input, output) => {
    try {
      if (!input) return;
      const payload = { tool_name: input.tool, session_id: input.sessionID };
      // For a file-EDIT tool ONLY, forward the DESTINATION path (never content or any
      // other arg) as tool_input, so the CLI's shared extractor relativizes it. Gating
      // on the same tool set the CLI counts as 'edit' keeps the wire edit-only (a
      // read/search tool's target path is never sent) and mirrors the Claude Code path.
      if (EDIT_TOOLS.has(String(input.tool || "").toLowerCase())) {
        const editPath = editTargetPath(output && output.args);
        if (editPath) {
          payload.tool_input = { filePath: editPath };
          if (PROJECT_CWD) payload.cwd = PROJECT_CWD;
        }
      }
      spawnCapture("tool-activity", payload);
    } catch (e) {
      // observe-only: a plugin error must never affect the tool call.
    }
  },
  "tool.execute.after": async (input, output) => {
    try {
      // Only the bash/shell tool carries a command + exit code.
      if (!input || input.tool !== "bash") return;
      const command = input.args ? input.args.command : undefined;
      const exit = output && output.metadata ? output.metadata.exit : undefined;
      if (typeof exit !== "number") return;  // 0 is valid; a missing code is not
      spawnCapture("tool-check", {
        tool_name: input.tool,
        session_id: input.sessionID,
        command: command,
        exit_code: exit,
      });
    } catch (e) {}
  },
  };
};
'''


def render_opencode_plugin(agentacct_executable: str | None = None, *, store_dir: Path | str | None = None) -> str:
    """Render the OpenCode tool-activity plugin JS with the agentacct executable
    candidates and the store dir bound at install time (OpenCode plugins run in the
    OpenCode process, which sees neither agentacct's env nor a predictable cwd)."""
    candidates: list[str] = []
    if agentacct_executable:
        candidates.append(str(agentacct_executable))
    for bare_name in ("agentacct", "agent-chronicle", "agent-sentinel"):
        if bare_name not in candidates:
            candidates.append(bare_name)
    store_literal = json.dumps(str(store_dir)) if store_dir is not None else "null"
    # Single-pass substitution: a sequential str.replace would rescan the text it
    # just inserted, so an agentacct path that happened to contain the literal
    # ``__STORE_DIR__`` token would corrupt the candidates array. re.sub replaces
    # each sentinel once, left to right, and never revisits substituted text.
    substitutions = {
        "__AGENTACCT_CANDIDATES__": json.dumps(candidates),
        "__STORE_DIR__": store_literal,
    }
    return re.sub(
        r"__AGENTACCT_CANDIDATES__|__STORE_DIR__",
        lambda match: substitutions[match.group(0)],
        _OPENCODE_PLUGIN_TEMPLATE,
    )


# opencode's shell/command tool name (its exit-code-bearing tool). The #3 exit-code
# check only observes this tool, mirroring the Claude Code (bash) / hermes (terminal) paths.
_OPENCODE_SHELL_TOOL_NAMES = frozenset({"bash"})


def capture_opencode_tool_check(raw: str, *, store_dir: Path | str | None = None) -> None:
    """Record ONE mechanical-check tick for an OpenCode ``tool.execute.after``. Never raises.

    The plugin sends ``{tool_name, session_id, command, exit_code}`` for the bash tool
    (command from ``input.args.command``, exit from ``output.metadata.exit``). When the
    command is a recognized test/build/lint runner, the exit code the HARNESS observed is
    spooled (client ``opencode``) — the local signal that lifts a step to
    ``independently_checked``. Only a coarse check kind, the runner name, and a sha256
    command DIGEST are spooled — never the command, arguments, or output.
    """

    try:
        from .mechanical_capture import (
            classify_command,
            command_digest,
            record_mechanical_check_tick,
        )

        event = json.loads(raw or "{}")
        if not isinstance(event, dict):
            return
        tool_name = event.get("tool_name") or event.get("tool")
        if str(tool_name or "").strip() not in _OPENCODE_SHELL_TOOL_NAMES:
            return
        session_id = event.get("session_id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > _MAX_CONTEXT_ID_LENGTH:
            return
        command = event.get("command")
        classified = classify_command(command)
        if classified is None:
            return
        exit_code = event.get("exit_code")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            return  # 0 is valid; a missing/non-int code is not recorded
        target = Path(store_dir) if store_dir is not None else _hook_store_dir_from_event(event)
        if target is None:
            return
        check_kind, runner = classified
        record_mechanical_check_tick(
            target,
            client="opencode",
            session_id=session_id,
            check_kind=check_kind,
            runner=runner,
            digest=command_digest(str(command or "")),
            exit_code=exit_code,
            at=time.time(),
        )
    except Exception:  # noqa: BLE001 - capture must never affect the hook.
        return


def claude_code_settings_example(python_executable: str | None = None, *, hook_path: Path | str | None = None) -> dict[str, Any]:
    """Example Claude Code settings block invoking the agentacct hook wrapper.

    Default (project install): the command references the wrapper via
    ``$CLAUDE_PROJECT_DIR`` so the block works from the project's own
    ``.claude/settings(.local).json``. With ``hook_path`` (user-level install,
    e.g. ``~/.claude/settings.json``): the command embeds that ABSOLUTE
    wrapper path — user-level hooks run for every project, so
    ``$CLAUDE_PROJECT_DIR`` would point at whichever project the session is
    in, not at the wrapper's home.
    """
    python_command = python_executable or sys.executable or "python3"
    if hook_path is not None:
        command = f"{shlex.quote(python_command)} {shlex.quote(str(hook_path))}"
    else:
        command = f'{shlex.quote(python_command)} "$CLAUDE_PROJECT_DIR/{CLAUDE_HOOK_RELATIVE_PATH.as_posix()}"'
    # ONE wrapper serves both events (it dispatches on hook_event_name), so both
    # entries share the same command. SessionStart has no matcher on purpose:
    # it fires for every source (startup/resume/clear/compact), so the
    # record-your-work context survives resumes and compactions too. Clients
    # too old to know SessionStart ignore the extra key harmlessly.
    # The top-level "env" block is the third lever of the proven recipe:
    # ENABLE_TOOL_SEARCH=auto makes the agentacct MCP tools arrive directly
    # callable instead of deferred — without it, un-primed sessions
    # demonstrably record nothing even with the directive delivered. The
    # merge-never-clobber rule applies to "env" exactly as to "hooks": whoever
    # merges this example must preserve the env keys the user already has.
    # The statusLine is a lightweight, always-fast command (imports only
    # agentacct.rate_limits) that captures Claude's rate-limit reading for
    # terminal-CLI users — where the desktop plan-usage file does not exist — and
    # prints a compact status bar. It runs as a direct command (NOT the hook
    # wrapper, which dispatches on hook_event_name), so it is `python -m` and the
    # same string works for project and user-level installs.
    statusline_command = f"{shlex.quote(python_command)} -m agentacct.statusline_hook"
    return {
        "env": {"ENABLE_TOOL_SEARCH": "auto"},
        "statusLine": {
            "type": "command",
            "command": statusline_command,
            "padding": 0,
        },
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                        }
                    ],
                }
            ],
            "SessionStart": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                        }
                    ],
                }
            ],
            # PostToolUse observes the exit code of test/build/lint/typecheck
            # commands (source client_hook) — the only local INDEPENDENT check,
            # what lifts a step to independently_checked. Read-only: the wrapper
            # returns an empty response and never blocks or edits a tool result.
            "PostToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                        }
                    ],
                }
            ],
            # SessionEnd fires once when a root session terminates. The wrapper
            # spools a content-free session-end fact (client, session id, reason,
            # time); the reducer later infers an ``ended_open`` disposition for a
            # step whose session stopped without a recorded terminal. Fire-and-
            # forget: Claude Code ignores the output, so it never blocks anything.
            "SessionEnd": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": command,
                        }
                    ],
                }
            ],
        }
    }


def claude_code_hook_paths(project_dir: Path | str) -> tuple[Path, Path]:
    root = Path(project_dir)
    return root / CLAUDE_HOOK_RELATIVE_PATH, root / CLAUDE_SETTINGS_RELATIVE_PATH


@dataclass(frozen=True)
class ClaudeCodeHookInstall:
    hook_path: Path
    settings_path: Path
    agentacct_executable: str | None
    python_command: str
    store_dir: Path | None = None
    user_settings_example: bool = False

    @property
    def settings_example(self) -> dict[str, Any]:
        return claude_code_settings_example(
            self.python_command, hook_path=self.hook_path if self.user_settings_example else None
        )


def install_claude_code_hook(
    project_dir: Path | str,
    *,
    dry_run: bool = False,
    force: bool = False,
    agentacct_executable: str | None = None,
    python_executable: str | None = None,
    store_dir: Path | str | None = None,
    user_settings_example: bool = False,
) -> ClaudeCodeHookInstall:
    """Write the hook wrapper + example settings under ``project_dir``.

    ``store_dir`` (absolute) embeds an explicit ``--store-dir`` into the
    wrapper's hook command — required for global-store installs where the
    hook must not depend on env vars or cwd walk-ups. ``user_settings_example``
    renders the example settings with the wrapper's ABSOLUTE path (ready to
    merge into user-level ``~/.claude/settings.json``) instead of
    ``$CLAUDE_PROJECT_DIR``. Never writes any user-owned file itself.
    """
    if user_settings_example:
        # A user-level settings block runs from arbitrary cwds: the wrapper
        # path it embeds must be absolute, whatever form project_dir took.
        project_dir = Path(project_dir).expanduser().resolve()
    hook_path, settings_path = claude_code_hook_paths(project_dir)
    resolved_executable = agentacct_executable or resolve_agentacct_executable()
    resolved_python = python_executable or sys.executable or "python3"
    resolved_store_dir = Path(store_dir).expanduser() if store_dir is not None else None
    if resolved_store_dir is not None and not resolved_store_dir.is_absolute():
        raise ValueError(
            "hook --store-dir must be an absolute path: hook processes run without your shell cwd/env, "
            "so a relative store path would silently split the ledger"
        )
    result = ClaudeCodeHookInstall(
        hook_path,
        settings_path,
        resolved_executable,
        resolved_python,
        store_dir=resolved_store_dir,
        user_settings_example=user_settings_example,
    )
    existing = [path for path in (hook_path, settings_path) if path.exists()]
    if existing and not force:
        raise FileExistsError("already exists: " + ", ".join(str(path) for path in existing))
    if dry_run:
        return result
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    # Explicit UTF-8: Python parses hook source as UTF-8 regardless of locale,
    # so a locale-encoded write of a non-ASCII embedded path would produce a
    # wrapper that SyntaxErrors before its fail-open logic can run.
    hook_path.write_text(render_claude_hook_wrapper(resolved_executable, store_dir=resolved_store_dir), encoding="utf-8")
    hook_path.chmod(0o755)
    settings_path.write_text(json.dumps(result.settings_example, indent=2) + "\n", encoding="utf-8")
    return result


# --- Hook doctor: detect hook commands that cannot resolve at hook time ------
#
# Dogfooding finding (2026-07-04): Claude Code desktop sessions run hook
# commands without the shell profile PATH, so a venv-only `agent-chronicle` or a
# bare `python` errors on every tool call. Doctor flags anything that depends
# on PATH lookup or points at a path that no longer exists.

_INSTALL_REMEDIATION = "re-run: agentacct hooks claude-code install --force (from the environment where agentacct is installed)"


def _is_bare_name(token: str) -> bool:
    return os.path.basename(token) == token


def _expand_project_dir(token: str, project_dir: Path) -> str:
    root = str(project_dir)
    return token.replace("${CLAUDE_PROJECT_DIR}", root).replace("$CLAUDE_PROJECT_DIR", root)


def wrapper_executable_candidates(wrapper_text: str) -> list[str]:
    """Extract agentacct executable references from a wrapper's source.

    Statically parses string constants so both the installed template (the
    AGENT_CHRONICLE_CANDIDATES list — or a pre-rename wrapper's
    AGENT_SENTINEL_CANDIDATES list, whose binary names are still in the
    recognized tuple) and hand-rolled wrappers that pass a literal to
    subprocess are covered, without executing project-local code.
    """
    try:
        tree = ast.parse(wrapper_text)
    except SyntaxError:
        return []
    candidates: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            base = os.path.basename(value.replace("\\", "/").rstrip("/"))
            if base in _AGENT_CHRONICLE_EXECUTABLE_NAMES and value not in candidates:
                candidates.append(value)
    return candidates


def _first_on_path(names: list[str]) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return None


def diagnose_wrapper_executables(
    wrapper_text: str, *, project_dir: Path | str | None = None, remediation: str = _INSTALL_REMEDIATION
) -> tuple[str, str]:
    """Judge whether the hook wrapper can start agentacct at hook time.

    ``remediation`` names the install command specific to this hook pack: each
    client's wrapper is installed by its own ``agentacct hooks <client> install``,
    so echoing Claude Code's command in a Codex/Kimi Code doctor would send the
    user to the wrong fix.
    """
    base = Path(project_dir) if project_dir is not None else Path(".")
    candidates = wrapper_executable_candidates(wrapper_text)
    if not candidates:
        return "warn", "no agentacct executable reference found (custom wrapper? verify it can start agentacct without shell PATH)"
    path_like = [c for c in candidates if not _is_bare_name(c)]
    for candidate in path_like:
        candidate_path = Path(candidate)
        if not candidate_path.is_absolute():
            candidate_path = base / candidate_path
        if candidate_path.is_file() and os.access(candidate_path, os.X_OK):
            return "ok", f"embedded path resolves: {candidate_path}"
    bare = [c for c in candidates if _is_bare_name(c)]
    resolved_bare = _first_on_path(bare)
    if path_like:
        detail = f"embedded path missing: {path_like[0]}"
        if resolved_bare:
            detail += f"; PATH fallback works in this shell ({resolved_bare}) but agent hooks may not share this PATH"
        return "warn", f"{detail} — {remediation}"
    if resolved_bare:
        return "warn", f"relies on PATH lookup ({resolved_bare} in this shell), which agent hooks may not share — {remediation}"
    return "warn", f"agentacct not resolvable (no embedded absolute path, not on PATH); the hook cannot start agentacct at hook time — {remediation}"


def diagnose_hook_command(command: str, project_dir: Path | str) -> tuple[str, str]:
    """Judge whether a settings hook command can start without shell PATH."""
    root = Path(project_dir)
    if re.match(r"^[A-Za-z]:[\\/]", command.strip()) or command.strip().startswith("\\\\"):
        # POSIX shlex would mangle backslash paths into a misleading verdict.
        return "warn", "Windows-style command; doctor assumes a POSIX shell and cannot verify hook-time resolution here"
    if re.search(r"'[^']*\$\{?CLAUDE_PROJECT_DIR", command):
        return "warn", "single quotes prevent $CLAUDE_PROJECT_DIR expansion at hook time — quote the wrapper path with double quotes"
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError as exc:
        return "warn", f"unparseable command ({exc})"
    if not tokens:
        return "warn", "empty command"
    executable = _expand_project_dir(tokens[0], root)
    notes: list[str] = []
    if _is_bare_name(executable):
        found = shutil.which(executable)
        if found is None:
            return "warn", f"'{executable}' not found on PATH — {_INSTALL_REMEDIATION}"
        status = "warn"
        notes.append(f"'{executable}' resolves in this shell ({found}) but Claude Code hooks may not share this PATH — {_INSTALL_REMEDIATION}")
    else:
        exe_path = Path(executable)
        if not exe_path.is_absolute():
            exe_path = root / exe_path
        if not (exe_path.is_file() and os.access(exe_path, os.X_OK)):
            return "warn", f"executable not found: {exe_path} — {_INSTALL_REMEDIATION}"
        status = "ok"
        notes.append(f"executes {exe_path}")
    for token in tokens[1:]:
        if token.endswith(CLAUDE_HOOK_RELATIVE_PATH.name):
            script = Path(_expand_project_dir(token, root))
            if not script.is_absolute():
                script = root / script
            if not script.is_file():
                return "warn", f"hook wrapper script missing: {script} — {_INSTALL_REMEDIATION}"
            notes.append(f"wrapper script present: {script}")
    return status, "; ".join(notes)


def _iter_hook_commands(settings: Any) -> Iterator[str]:
    if not isinstance(settings, dict):
        return
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event_entries in hooks.values():
        if not isinstance(event_entries, list):
            continue
        for entry in event_entries:
            if not isinstance(entry, dict):
                continue
            entry_hooks = entry.get("hooks")
            if not isinstance(entry_hooks, list):
                continue
            for hook in entry_hooks:
                if isinstance(hook, dict) and hook.get("type") == "command":
                    command = hook.get("command")
                    if isinstance(command, str) and command.strip():
                        yield command


def _enable_tool_search_loads_tools_upfront(value: object) -> bool:
    """True iff an ENABLE_TOOL_SEARCH value keeps tools loaded upfront (good).

    Claude Code's ENABLE_TOOL_SEARCH toggles tool-search DEFERRAL:
    ``false`` disables deferral (all tools upfront), ``auto`` / ``auto:N`` defer
    only above a tool-count threshold (upfront for a normal install), and
    ``true`` forces deferral (agentacct tools listed-but-not-callable). Only the
    documented enabling forms count; every other value warns so the diagnostic
    never reads a false green on the recorded-work recipe's core lever.
    """

    text = str(value).strip().lower()
    if text in {"false", "auto"}:
        return True
    if text.startswith("auto:") and text[len("auto:") :].isdigit():
        return True
    return False


def claude_code_hook_doctor_checks(project_dir: Path | str) -> list[dict[str, str]]:
    """Doctor rows for the project-local hook install: (status, name, details)."""
    root = Path(project_dir)
    hook_path, settings_path = claude_code_hook_paths(root)
    # Un-migrated install: the wrapper still lives at the pre-relocation store
    # path. Inspect it there so doctor keeps diagnosing it (the settings-command
    # matcher already recognizes both by the frozen basename).
    if not hook_path.exists():
        legacy_hook_path = root / LEGACY_CLAUDE_HOOK_RELATIVE_PATH
        if legacy_hook_path.exists():
            hook_path = legacy_hook_path
    checks: list[dict[str, str]] = [
        {"status": "ok" if hook_path.exists() else "warn", "name": "hook wrapper", "details": str(hook_path)},
        {"status": "ok" if settings_path.exists() else "warn", "name": "example settings", "details": str(settings_path)},
    ]
    if hook_path.exists():
        wrapper_text: str | None
        try:
            wrapper_text = hook_path.read_text(encoding="utf-8")
            status, details = diagnose_wrapper_executables(wrapper_text, project_dir=root)
        except (OSError, UnicodeDecodeError) as exc:
            wrapper_text = None
            status, details = "warn", f"unreadable wrapper: {exc}"
        checks.append({"status": status, "name": "wrapper executable", "details": details})
        if wrapper_text is not None:
            # Version skew: a pre-SessionStart wrapper wired to the new
            # settings entry answers session starts with a PreToolUse
            # allow-decision. The dispatch marker is the '"session-start"'
            # subcommand literal every current template embeds.
            if '"session-start"' in wrapper_text:
                skew_status, skew_details = "ok", "wrapper dispatches SessionStart events"
            else:
                skew_status, skew_details = (
                    "warn",
                    "hook wrapper predates SessionStart support — re-run: agentacct hooks claude-code install --force",
                )
            checks.append({"status": skew_status, "name": "wrapper SessionStart support", "details": skew_details})
    settings_files = [settings_path, *(root / relative for relative in CLAUDE_ACTIVE_SETTINGS_RELATIVE_PATHS)]
    active_settings_payloads: list[tuple[str, Any]] = []
    for settings_file in settings_files:
        if not settings_file.is_file():
            continue
        name = f"hook command ({settings_file.name})"
        try:
            payload = json.loads(settings_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            checks.append({"status": "warn", "name": name, "details": f"unreadable settings: {exc}"})
            continue
        if settings_file != settings_path:
            active_settings_payloads.append((settings_file.name, payload))
        for command in _iter_hook_commands(payload):
            # Recognize commands referencing either binary name: pre-rename
            # installed settings say "agent-sentinel" forever.
            if (
                "agent-chronicle" not in command
                and "agent-sentinel" not in command
                and CLAUDE_HOOK_RELATIVE_PATH.name not in command
            ):
                continue
            status, details = diagnose_hook_command(command, root)
            checks.append({"status": status, "name": name, "details": details or command})
    # ENABLE_TOOL_SEARCH is the third lever of the recorded-work recipe: without
    # it in a settings `env` block the agentacct MCP tools load deferred and
    # un-primed sessions record nothing. Only ACTIVE settings files count (the
    # example always carries the key), and with no active file there is nothing
    # to judge — the settings merge may not have happened yet, or may live in
    # user-level ~/.claude/settings.json, which this project-dir-scoped doctor
    # deliberately never reads.
    if active_settings_payloads:
        set_values = {
            file_name: payload["env"]["ENABLE_TOOL_SEARCH"]
            for file_name, payload in active_settings_payloads
            if isinstance(payload, dict)
            and isinstance(payload.get("env"), dict)
            and "ENABLE_TOOL_SEARCH" in payload["env"]
        }
        if set_values:
            details = "; ".join(f"{file_name}: {value}" for file_name, value in set_values.items())
            non_enabling = {
                file_name: value
                for file_name, value in set_values.items()
                if not _enable_tool_search_loads_tools_upfront(value)
            }
            if non_enabling:
                # A PRESENT key is not enough: only values that keep tools loaded
                # upfront (`auto`, `auto:N`, or `false` — which disables
                # tool-search deferral) count. `true` (and any other value)
                # forces deferral, so the agentacct MCP tools stay listed-but-not-
                # callable and un-primed sessions record nothing — the exact
                # failure this row exists to catch, so it must NOT read ok.
                offending = "; ".join(f"{file_name}: {value}" for file_name, value in non_enabling.items())
                checks.append(
                    {
                        "status": "warn",
                        "name": "env.ENABLE_TOOL_SEARCH",
                        "details": (
                            f"{offending} forces Claude Code to defer the agentacct MCP tools "
                            "(un-primed sessions record nothing); set ENABLE_TOOL_SEARCH to `auto` "
                            "(or `false`) in the settings `env` block so the tools load upfront and "
                            "are directly callable."
                        ),
                    }
                )
            else:
                checks.append({"status": "ok", "name": "env.ENABLE_TOOL_SEARCH", "details": details})
        else:
            file_names = ", ".join(file_name for file_name, _ in active_settings_payloads)
            checks.append(
                {
                    "status": "warn",
                    "name": "env.ENABLE_TOOL_SEARCH",
                    "details": (
                        f"not set in {file_names} — without ENABLE_TOOL_SEARCH=auto in a settings `env` block, "
                        "the agentacct MCP tools load deferred and un-primed Claude Code sessions record nothing. "
                        "This doctor only reads project-level settings, so the key may already be set in user-level "
                        "~/.claude/settings.json; if not, merge the example's \"env\" block (never overwriting "
                        "existing env keys)."
                    ),
                }
            )
    return checks
