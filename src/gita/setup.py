"""Zero-friction setup for gita: register MCP servers and auto-index Git hooks.

One command (`gita setup`) configures the `gita` MCP server across VS Code,
Claude Code, and Codex, and installs lightweight non-destructive Git hooks
(`post-commit`, `post-merge`, `post-checkout`) so the local entity index stays
fresh automatically after every commit without users thinking about `gita index`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .index import hooks as index_hooks
from .index.hooks import HOOK_NAMES, HookError
from .index.store import IndexStore
from .vcs.git import GitError, Repo

PACKAGE_NAME = "gita-engine"
SERVER_NAME = "gita"
SUPPORTED_CLIENTS: tuple[str, ...] = ("vscode", "claude", "codex")
CLIENT_LABELS: dict[str, str] = {
    "vscode": "VS Code",
    "claude": "Claude Code",
    "codex": "Codex",
}
VALID_SCOPES: tuple[str, ...] = ("project", "global")

_TOML_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
_TOML_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(.*)$")


class SetupError(RuntimeError):
    """Structured error raised for invalid setup options or malformed configs."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class ClientResult:
    client: str
    label: str
    scope: str
    path: Path
    status: str
    command: str | None = None
    args: tuple[str, ...] = ()
    detail: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "client": self.client,
            "label": self.label,
            "scope": self.scope,
            "path": str(self.path),
            "status": self.status,
        }
        if self.command is not None:
            out["command"] = self.command
            out["args"] = list(self.args)
        if self.detail:
            out["detail"] = self.detail
        if self.error:
            out["error"] = self.error
        return out


@dataclass(frozen=True, slots=True)
class SetupReport:
    action: str
    scope: str
    project_root: Path
    is_git_repo: bool
    dry_run: bool
    command: str | None
    args: tuple[str, ...]
    clients: tuple[ClientResult, ...]
    detected_clients: tuple[str, ...]
    skipped_clients: tuple[str, ...] = ()
    hooks: dict[str, Any] = field(default_factory=dict)
    index: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        if any(c.status == "error" for c in self.clients):
            return False
        if self.hooks.get("status") == "error":
            return False
        if self.index.get("status") == "error":
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": self.action,
            "ok": self.ok,
            "scope": self.scope,
            "project_root": str(self.project_root),
            "is_git_repo": self.is_git_repo,
            "dry_run": self.dry_run,
            "clients": [c.to_dict() for c in self.clients],
            "detected_clients": list(self.detected_clients),
            "skipped_clients": list(self.skipped_clients),
            "hooks": self.hooks,
            "index": self.index,
        }
        if self.command is not None:
            payload["server"] = {"name": SERVER_NAME, "command": self.command, "args": list(self.args)}
        return payload


# ---------------------------------------------------------------------------
# Path, client detection, and server command resolution
# ---------------------------------------------------------------------------


def resolve_project_root(repo_path: str | Path) -> tuple[Path, Repo, bool]:
    """Return `(project_root, repo, is_git_repo)` anchored at the Git toplevel when available."""
    candidate = Path(repo_path).resolve()
    repo = Repo(candidate)
    if not repo.is_repository():
        return candidate, repo, False
    try:
        raw = repo._run("rev-parse", "--show-toplevel").removesuffix(b"\n")
        toplevel = Path(os.fsdecode(raw)).resolve()
        return toplevel, Repo(toplevel), True
    except (GitError, OSError):
        return candidate, repo, True


def client_config_path(
    client: str,
    scope: str,
    project_root: Path,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """Resolve the target MCP config file path for one client and scope."""
    if client not in SUPPORTED_CLIENTS:
        raise SetupError("invalid_client", f"Unsupported client: {client!r}")
    if scope not in VALID_SCOPES:
        raise SetupError("invalid_scope", f"Unsupported scope: {scope!r}")

    if scope == "project":
        if client == "vscode":
            return project_root / ".vscode" / "mcp.json"
        if client == "claude":
            return project_root / ".mcp.json"
        return project_root / ".codex" / "config.toml"

    user_home = (home or Path.home()).resolve()
    environ = os.environ if env is None else env
    plat = platform or sys.platform

    if client == "vscode":
        if plat == "win32":
            appdata = environ.get("APPDATA")
            base = Path(appdata) if appdata else (user_home / "AppData" / "Roaming")
            return base / "Code" / "User" / "mcp.json"
        if plat == "darwin":
            return user_home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
        xdg = environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else (user_home / ".config")
        return base / "Code" / "User" / "mcp.json"

    if client == "claude":
        return user_home / ".claude.json"

    codex_home = environ.get("CODEX_HOME")
    base = Path(codex_home) if codex_home else (user_home / ".codex")
    return base / "config.toml"


def detect_clients(
    project_root: Path,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, ...]:
    """Detect which supported MCP clients are present in the repo or on this machine."""
    user_home = (home or Path.home()).resolve()
    detected: list[str] = []

    vscode_global = client_config_path("vscode", "global", project_root, home=user_home, env=env, platform=platform)
    if (
        (project_root / ".vscode").exists()
        or vscode_global.parent.exists()
        or which("code") is not None
        or which("code-insiders") is not None
    ):
        detected.append("vscode")

    if (
        (project_root / ".mcp.json").exists()
        or (project_root / ".claude").exists()
        or (user_home / ".claude.json").exists()
        or (user_home / ".claude").exists()
        or which("claude") is not None
    ):
        detected.append("claude")

    codex_global = client_config_path("codex", "global", project_root, home=user_home, env=env, platform=platform)
    if (
        (project_root / ".codex").exists()
        or codex_global.parent.exists()
        or which("codex") is not None
    ):
        detected.append("codex")

    return tuple(detected)


def parse_clients(raw: Sequence[str] | str | None) -> tuple[str, ...] | None:
    """Parse `--client` tokens into a canonical tuple, or `None` for auto-detect."""
    if raw is None:
        return None
    items = [raw] if isinstance(raw, str) else list(raw)
    tokens: list[str] = []
    for item in items:
        for part in item.split(","):
            cleaned = part.strip().lower()
            if cleaned:
                tokens.append(cleaned)
    if not tokens or tokens == ["auto"]:
        return None
    if "all" in tokens:
        return SUPPORTED_CLIENTS

    selected: list[str] = []
    for token in tokens:
        if token == "auto":
            continue
        if token not in SUPPORTED_CLIENTS:
            valid = ", ".join((*SUPPORTED_CLIENTS, "all", "auto"))
            raise SetupError("invalid_client", f"Unknown client {token!r}; choose from: {valid}")
        if token not in selected:
            selected.append(token)
    return tuple(c for c in SUPPORTED_CLIENTS if c in selected) or None


def _is_ephemeral_uvx(executable: Path) -> bool:
    parts = tuple(p.lower() for p in executable.parts)
    if "environments-v2" in parts or "archive-v0" in parts:
        return True
    for i in range(len(parts) - 1):
        if parts[i] == "uv" and parts[i + 1] == "cache":
            return True
    return False


def resolve_mcp_command(
    *,
    command: str | None = None,
    uvx: bool = False,
    executable: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    platform: str | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Determine the most reliable `(command, args)` pair to start `gita serve`."""
    if uvx and command:
        raise SetupError("invalid_options", "Cannot combine --uvx with --command")
    if uvx:
        return "uvx", (PACKAGE_NAME, "serve")
    if command:
        return command, ("serve",)

    plat = platform or sys.platform
    exe_path = Path(executable or sys.executable).resolve()

    if _is_ephemeral_uvx(exe_path) and which("uvx"):
        return "uvx", (PACKAGE_NAME, "serve")

    if which("gita"):
        return "gita", ("serve",)

    script_name = "gita.exe" if plat == "win32" else "gita"
    sibling = exe_path.parent / script_name
    if sibling.is_file():
        return str(sibling), ("serve",)

    return str(exe_path), ("-m", "gita", "serve")


# ---------------------------------------------------------------------------
# JSON / JSONC helpers (VS Code & Claude Code)
# ---------------------------------------------------------------------------


def _strip_jsonc(text: str) -> str:
    """Strip `//`, `/* */` comments and trailing commas from JSONC text."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] not in ("\n", "\r"):
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
                continue
        out.append(ch)
        i += 1

    cleaned = "".join(out)
    # Remove trailing commas before `}` or `]` outside string literals.
    result: list[str] = []
    i = 0
    n = len(cleaned)
    in_string = False
    while i < n:
        ch = cleaned[i]
        if in_string:
            result.append(ch)
            if ch == "\\" and i + 1 < n:
                result.append(cleaned[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and cleaned[j] in (" ", "\t", "\r", "\n"):
                j += 1
            if j < n and cleaned[j] in ("}", "]"):
                i += 1
                continue
        result.append(ch)
        i += 1
    return "".join(result)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json_object(path: Path) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8-sig")
    if not raw.strip():
        return {}
    try:
        data = json.loads(_strip_jsonc(raw))
    except json.JSONDecodeError as error:
        raise SetupError("invalid_config", f"Invalid JSON in {path}: {error}") from error
    if not isinstance(data, dict):
        raise SetupError("invalid_config", f"Expected a JSON object at top level of {path}")
    return data


def _json_server_key(client: str) -> str:
    return "servers" if client == "vscode" else "mcpServers"


def _json_server_entry(client: str, command: str, args: tuple[str, ...]) -> dict[str, Any]:
    if client == "vscode":
        return {"type": "stdio", "command": command, "args": list(args)}
    return {"command": command, "args": list(args)}


def _install_json_client(
    client: str,
    scope: str,
    path: Path,
    command: str,
    args: tuple[str, ...],
    *,
    dry_run: bool,
) -> ClientResult:
    label = CLIENT_LABELS[client]
    container_key = _json_server_key(client)
    desired = _json_server_entry(client, command, args)
    existed = path.exists()

    try:
        data = _read_json_object(path) if existed else {}
    except (SetupError, OSError) as error:
        return ClientResult(client, label, scope, path, "error", error=str(error))

    servers = data.get(container_key)
    if servers is None:
        servers = {}
        data[container_key] = servers
    elif not isinstance(servers, dict):
        return ClientResult(
            client, label, scope, path, "error",
            error=f"Expected {container_key!r} to be a JSON object in {path}",
        )

    existing_entry = servers.get(SERVER_NAME)
    if existing_entry == desired:
        return ClientResult(client, label, scope, path, "unchanged", command=command, args=args)

    had_entry = SERVER_NAME in servers
    servers[SERVER_NAME] = desired
    rendered = json.dumps(data, indent=2) + "\n"

    if dry_run:
        status = "would_update" if (existed or had_entry) else "would_create"
        return ClientResult(client, label, scope, path, status, command=command, args=args)

    try:
        _atomic_write_text(path, rendered)
    except OSError as error:
        return ClientResult(client, label, scope, path, "error", error=f"Cannot write {path}: {error}")

    status = "updated" if existed else "created"
    return ClientResult(client, label, scope, path, status, command=command, args=args)


def _uninstall_json_client(
    client: str,
    scope: str,
    path: Path,
    *,
    dry_run: bool,
) -> ClientResult:
    label = CLIENT_LABELS[client]
    container_key = _json_server_key(client)
    if not path.is_file():
        return ClientResult(client, label, scope, path, "not_configured")

    try:
        data = _read_json_object(path)
    except (SetupError, OSError) as error:
        return ClientResult(client, label, scope, path, "error", error=str(error))

    servers = data.get(container_key)
    if not isinstance(servers, dict) or SERVER_NAME not in servers:
        return ClientResult(client, label, scope, path, "not_configured")

    del servers[SERVER_NAME]
    should_remove_file = scope == "project" and not servers and set(data.keys()) == {container_key}
    if not servers and scope == "project":
        del data[container_key]

    if dry_run:
        return ClientResult(
            client, label, scope, path,
            "would_remove" if should_remove_file else "would_clean",
        )

    try:
        if should_remove_file:
            path.unlink()
            return ClientResult(client, label, scope, path, "removed")
        _atomic_write_text(path, json.dumps(data, indent=2) + "\n")
        return ClientResult(client, label, scope, path, "cleaned")
    except OSError as error:
        return ClientResult(client, label, scope, path, "error", error=f"Cannot update {path}: {error}")


def _status_json_client(client: str, scope: str, path: Path) -> ClientResult:
    label = CLIENT_LABELS[client]
    container_key = _json_server_key(client)
    if not path.is_file():
        return ClientResult(client, label, scope, path, "not_configured")
    try:
        data = _read_json_object(path)
    except (SetupError, OSError) as error:
        return ClientResult(client, label, scope, path, "invalid", error=str(error))

    servers = data.get(container_key)
    if not isinstance(servers, dict) or SERVER_NAME not in servers:
        return ClientResult(client, label, scope, path, "not_configured")
    entry = servers[SERVER_NAME]
    if not isinstance(entry, dict):
        return ClientResult(client, label, scope, path, "invalid", error=f"Malformed {SERVER_NAME!r} entry")
    cmd = entry.get("command")
    raw_args = entry.get("args") or ()
    args_tuple = tuple(str(a) for a in raw_args) if isinstance(raw_args, list) else ()
    return ClientResult(
        client, label, scope, path, "configured",
        command=str(cmd) if cmd is not None else None,
        args=args_tuple,
    )


# ---------------------------------------------------------------------------
# TOML helpers (Codex)
# ---------------------------------------------------------------------------


def _toml_string(value: str) -> str:
    # JSON basic string escaping matches TOML basic strings for control chars, `\"`, and `\\`.
    return json.dumps(value, ensure_ascii=False)


def _toml_array(values: Sequence[str]) -> str:
    return "[" + ", ".join(_toml_string(v) for v in values) + "]"


def _render_codex_section(command: str, args: Sequence[str]) -> str:
    return (
        f"[mcp_servers.{SERVER_NAME}]\n"
        f"command = {_toml_string(command)}\n"
        f"args = {_toml_array(args)}\n"
    )


def _normalize_toml_table_name(header: str) -> tuple[str, ...]:
    parts: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in header.strip():
        if quote is not None:
            if escaped:
                cur.append(ch)
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = None
            else:
                cur.append(ch)
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == ".":
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur).strip())
    return tuple(p for p in parts if p)


def _find_toml_section_bounds(lines: list[str], target: tuple[str, ...]) -> tuple[int, int] | None:
    """Return `(start_idx, end_idx)` of a TOML table section, ignoring triple-quoted strings."""
    in_multiline: str | None = None
    start: int | None = None

    for idx, line in enumerate(lines):
        if in_multiline is not None:
            if in_multiline in line:
                in_multiline = None
            continue

        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        match = _TOML_SECTION_RE.match(line)
        if match:
            header = match.group(1)
            is_array_table = header.startswith("[") and header.endswith("]")
            table_name = _normalize_toml_table_name(header[1:-1] if is_array_table else header)
            if start is not None:
                return start, idx
            if not is_array_table and table_name == target:
                start = idx
                continue

        for delim in ('"""', "'''"):
            if line.count(delim) % 2 == 1:
                in_multiline = delim
                break

    if start is not None:
        return start, len(lines)
    return None


def _upsert_codex_toml(existing: str, command: str, args: tuple[str, ...]) -> str:
    lines = existing.splitlines(keepends=True)
    target = ("mcp_servers", SERVER_NAME)
    bounds = _find_toml_section_bounds(lines, target)

    cmd_line = f"command = {_toml_string(command)}\n"
    args_line = f"args = {_toml_array(args)}\n"

    if bounds is not None:
        start, end = bounds
        body = list(lines[start + 1 : end])
        has_cmd = False
        has_args = False
        new_body: list[str] = []
        idx = 0
        while idx < len(body):
            line = body[idx]
            m = _TOML_KEY_RE.match(line.rstrip("\r\n"))
            if m and m.group(2) == "command":
                new_body.append(f"{m.group(1)}{cmd_line}")
                has_cmd = True
                idx += 1
            elif m and m.group(2) == "args":
                new_body.append(f"{m.group(1)}{args_line}")
                has_args = True
                # Skip continuation lines if the previous `args = [...]` spanned multiple lines.
                rhs = m.group(4)
                bracket_depth = rhs.count("[") - rhs.count("]")
                idx += 1
                while bracket_depth > 0 and idx < len(body):
                    bracket_depth += body[idx].count("[") - body[idx].count("]")
                    idx += 1
            else:
                new_body.append(line)
                idx += 1
        if not has_cmd:
            new_body.insert(0, cmd_line)
        if not has_args:
            insert_at = 1 if new_body and new_body[0].lstrip().startswith("command") else 0
            new_body.insert(insert_at, args_line)
        if new_body and not new_body[-1].endswith("\n"):
            new_body[-1] += "\n"
        updated_lines = lines[: start + 1] + new_body + lines[end:]
        return "".join(updated_lines)

    # Check if `[mcp_servers]` exists with an inline `gita = { ... }` line.
    parent_bounds = _find_toml_section_bounds(lines, ("mcp_servers",))
    if parent_bounds is not None:
        p_start, p_end = parent_bounds
        for i in range(p_start + 1, p_end):
            m = _TOML_KEY_RE.match(lines[i].rstrip("\r\n"))
            if m and m.group(2) == SERVER_NAME:
                inline = (
                    f"{m.group(1)}{SERVER_NAME} = "
                    f"{{ command = {_toml_string(command)}, args = {_toml_array(args)} }}\n"
                )
                updated_lines = lines[:i] + [inline] + lines[i + 1 :]
                return "".join(updated_lines)

    prefix = existing.rstrip("\r\n")
    section = _render_codex_section(command, args)
    if not prefix:
        return section
    return prefix + "\n\n" + section


def _remove_codex_toml(existing: str) -> tuple[str, bool]:
    lines = existing.splitlines(keepends=True)
    bounds = _find_toml_section_bounds(lines, ("mcp_servers", SERVER_NAME))
    if bounds is not None:
        start, end = bounds
        before = "".join(lines[:start]).rstrip("\r\n")
        after = "".join(lines[end:]).lstrip("\r\n")
        if before and after:
            return before + "\n\n" + after, True
        if before:
            return before + "\n", True
        if after:
            return after, True
        return "", True

    parent_bounds = _find_toml_section_bounds(lines, ("mcp_servers",))
    if parent_bounds is not None:
        p_start, p_end = parent_bounds
        for i in range(p_start + 1, p_end):
            m = _TOML_KEY_RE.match(lines[i].rstrip("\r\n"))
            if m and m.group(2) == SERVER_NAME:
                updated = lines[:i] + lines[i + 1 :]
                return "".join(updated), True

    return existing, False


def _install_codex_client(
    scope: str,
    path: Path,
    command: str,
    args: tuple[str, ...],
    *,
    dry_run: bool,
) -> ClientResult:
    label = CLIENT_LABELS["codex"]
    existed = path.exists()
    existing_text = ""

    if existed:
        try:
            existing_text = path.read_text(encoding="utf-8-sig")
            parsed = tomllib.loads(existing_text) if existing_text.strip() else {}
        except (OSError, tomllib.TOMLDecodeError) as error:
            return ClientResult("codex", label, scope, path, "error", error=f"Invalid TOML in {path}: {error}")

        mcp_servers = parsed.get("mcp_servers")
        if mcp_servers is not None and not isinstance(mcp_servers, dict):
            return ClientResult(
                "codex", label, scope, path, "error",
                error=f"Expected [mcp_servers] to be a TOML table in {path}",
            )
        current = mcp_servers.get(SERVER_NAME) if isinstance(mcp_servers, dict) else None
        if isinstance(current, dict) and current.get("command") == command and current.get("args") == list(args):
            return ClientResult("codex", label, scope, path, "unchanged", command=command, args=args)

    updated_text = _upsert_codex_toml(existing_text, command, args)
    try:
        tomllib.loads(updated_text)
    except tomllib.TOMLDecodeError as error:
        return ClientResult(
            "codex", label, scope, path, "error",
            error=f"Refused to write invalid TOML to {path}: {error}",
        )

    if dry_run:
        status = "would_update" if existed else "would_create"
        return ClientResult("codex", label, scope, path, status, command=command, args=args)

    try:
        _atomic_write_text(path, updated_text)
    except OSError as error:
        return ClientResult("codex", label, scope, path, "error", error=f"Cannot write {path}: {error}")

    return ClientResult("codex", label, scope, path, "updated" if existed else "created", command=command, args=args)


def _uninstall_codex_client(scope: str, path: Path, *, dry_run: bool) -> ClientResult:
    label = CLIENT_LABELS["codex"]
    if not path.is_file():
        return ClientResult("codex", label, scope, path, "not_configured")

    try:
        existing_text = path.read_text(encoding="utf-8-sig")
        parsed = tomllib.loads(existing_text) if existing_text.strip() else {}
    except (OSError, tomllib.TOMLDecodeError) as error:
        return ClientResult("codex", label, scope, path, "error", error=f"Invalid TOML in {path}: {error}")

    mcp_servers = parsed.get("mcp_servers")
    if not isinstance(mcp_servers, dict) or SERVER_NAME not in mcp_servers:
        return ClientResult("codex", label, scope, path, "not_configured")

    remaining, changed = _remove_codex_toml(existing_text)
    if not changed:
        return ClientResult(
            "codex", label, scope, path, "error",
            error=f"Could not locate editable [mcp_servers.{SERVER_NAME}] block in {path}",
        )

    try:
        if remaining.strip():
            tomllib.loads(remaining)
    except tomllib.TOMLDecodeError as error:
        return ClientResult("codex", label, scope, path, "error", error=f"Refused to write invalid TOML: {error}")

    should_remove_file = scope == "project" and not remaining.strip()
    if dry_run:
        return ClientResult("codex", label, scope, path, "would_remove" if should_remove_file else "would_clean")

    try:
        if should_remove_file:
            path.unlink()
            return ClientResult("codex", label, scope, path, "removed")
        _atomic_write_text(path, remaining)
        return ClientResult("codex", label, scope, path, "cleaned")
    except OSError as error:
        return ClientResult("codex", label, scope, path, "error", error=f"Cannot update {path}: {error}")


def _status_codex_client(scope: str, path: Path) -> ClientResult:
    label = CLIENT_LABELS["codex"]
    if not path.is_file():
        return ClientResult("codex", label, scope, path, "not_configured")
    try:
        text = path.read_text(encoding="utf-8-sig")
        parsed = tomllib.loads(text) if text.strip() else {}
    except (OSError, tomllib.TOMLDecodeError) as error:
        return ClientResult("codex", label, scope, path, "invalid", error=str(error))

    mcp_servers = parsed.get("mcp_servers")
    if not isinstance(mcp_servers, dict) or SERVER_NAME not in mcp_servers:
        return ClientResult("codex", label, scope, path, "not_configured")
    entry = mcp_servers[SERVER_NAME]
    if not isinstance(entry, dict):
        return ClientResult("codex", label, scope, path, "invalid", error=f"Malformed [mcp_servers.{SERVER_NAME}]")
    cmd = entry.get("command")
    raw_args = entry.get("args") or ()
    args_tuple = tuple(str(a) for a in raw_args) if isinstance(raw_args, list) else ()
    return ClientResult(
        "codex", label, scope, path, "configured",
        command=str(cmd) if cmd is not None else None,
        args=args_tuple,
    )


# ---------------------------------------------------------------------------
# Public setup orchestration
# ---------------------------------------------------------------------------


def _inspect_index_readonly(repo: Repo, *, scope: str) -> dict[str, Any]:
    """Read-only summary of the local entity index without mutating SQLite."""
    try:
        db_path = IndexStore.locate(repo)
    except Exception:
        return {"status": "not_built", "scope": scope}
    if not db_path.is_file():
        return {"status": "not_built", "scope": scope, "path": str(db_path)}

    from . import api

    st = api.index(str(repo.root), action="status", scope=scope, provenance=False)
    if st.get("status") == "ready":
        freshness = st.get("freshness") or {}
        return {
            "status": "ready",
            "scope": scope,
            "generation": st.get("generation"),
            "freshness": freshness.get("summary") or freshness.get("status", "current"),
            "path": str(db_path),
        }
    return {
        "status": st.get("status", "not_built"),
        "scope": scope,
        "path": str(db_path),
    }


def run_setup(
    repo_path: str | Path = ".",
    *,
    clients: Sequence[str] | str | None = None,
    scope: str = "project",
    install_hooks: bool | None = None,
    index_scope: str = "default",
    build_index: bool = False,
    command: str | None = None,
    uvx: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
    status_only: bool = False,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    executable: str | None = None,
) -> SetupReport:
    """Configure, inspect, or remove gita's MCP server registrations and Git hooks."""
    if scope not in VALID_SCOPES:
        raise SetupError("invalid_scope", f"Unsupported scope {scope!r}; choose 'project' or 'global'")
    if uninstall and status_only:
        raise SetupError("invalid_options", "Cannot combine --uninstall with --status")
    if uninstall and build_index:
        raise SetupError("invalid_options", "Cannot combine --uninstall with --index")
    if status_only and build_index:
        raise SetupError("invalid_options", "Cannot combine --status with --index")

    explicit_clients = parse_clients(clients)
    project_root, repo, is_git_repo = resolve_project_root(repo_path)
    detected = detect_clients(project_root, home=home, env=env, platform=platform, which=which)

    if status_only:
        targets = explicit_clients or SUPPORTED_CLIENTS
        client_results = tuple(
            _status_codex_client(scope, client_config_path(c, scope, project_root, home=home, env=env, platform=platform))
            if c == "codex"
            else _status_json_client(c, scope, client_config_path(c, scope, project_root, home=home, env=env, platform=platform))
            for c in targets
        )
        hooks_info: dict[str, Any] = (
            index_hooks.hook_status(repo)
            if is_git_repo
            else {"status": "skipped", "reason": "not a git repository"}
        )
        index_info = (
            _inspect_index_readonly(repo, scope=index_scope)
            if is_git_repo
            else {"status": "skipped", "reason": "not a git repository"}
        )
        return SetupReport(
            action="status",
            scope=scope,
            project_root=project_root,
            is_git_repo=is_git_repo,
            dry_run=dry_run,
            command=None,
            args=(),
            clients=client_results,
            detected_clients=detected,
            hooks=hooks_info,
            index=index_info,
        )

    if uninstall:
        targets = explicit_clients or SUPPORTED_CLIENTS
        results: list[ClientResult] = []
        for client in targets:
            cfg_path = client_config_path(client, scope, project_root, home=home, env=env, platform=platform)
            if client == "codex":
                results.append(_uninstall_codex_client(scope, cfg_path, dry_run=dry_run))
            else:
                results.append(_uninstall_json_client(client, scope, cfg_path, dry_run=dry_run))

        manage_hooks = (scope == "project") if install_hooks is None else install_hooks
        if not manage_hooks:
            hooks_info = {"status": "skipped", "reason": "disabled by option"}
        elif not is_git_repo:
            hooks_info = {"status": "skipped", "reason": "not a git repository"}
        elif dry_run:
            st = index_hooks.hook_status(repo)
            hooks_info = {
                "status": "would_uninstall" if st.get("installed") else "not_installed",
                "hooks_dir": st.get("hooks_dir"),
                "installed": st.get("installed", []),
            }
        else:
            try:
                res = index_hooks.uninstall_hooks(repo)
                hooks_info = {
                    "status": "uninstalled" if (res.removed or res.cleaned) else "not_installed",
                    **res.to_dict(),
                }
            except HookError as error:
                hooks_info = {"status": "error", "code": error.code, "error": str(error)}

        return SetupReport(
            action="uninstall",
            scope=scope,
            project_root=project_root,
            is_git_repo=is_git_repo,
            dry_run=dry_run,
            command=None,
            args=(),
            clients=tuple(results),
            detected_clients=detected,
            hooks=hooks_info,
            index={"status": "unchanged"},
        )

    # Install / configure flow
    resolved_cmd, resolved_args = resolve_mcp_command(
        command=command, uvx=uvx, executable=executable, which=which, platform=platform,
    )
    if explicit_clients is not None:
        targets = explicit_clients
    elif detected:
        targets = detected
    elif scope == "project":
        # Fresh environment / CI with no client markers yet: scaffold all three project configs.
        targets = SUPPORTED_CLIENTS
    else:
        targets = ()

    skipped = tuple(c for c in SUPPORTED_CLIENTS if c not in targets)
    results = []
    for client in targets:
        cfg_path = client_config_path(client, scope, project_root, home=home, env=env, platform=platform)
        if client == "codex":
            results.append(_install_codex_client(scope, cfg_path, resolved_cmd, resolved_args, dry_run=dry_run))
        else:
            results.append(_install_json_client(client, scope, cfg_path, resolved_cmd, resolved_args, dry_run=dry_run))

    manage_hooks = (scope == "project") if install_hooks is None else install_hooks
    if not manage_hooks:
        hooks_info = {"status": "skipped", "reason": "disabled by option"}
    elif not is_git_repo:
        hooks_info = {"status": "skipped", "reason": "not a git repository"}
    elif dry_run:
        st = index_hooks.hook_status(repo)
        hooks_info = {
            "status": "would_update" if st.get("installed") else "would_install",
            "scope": index_scope,
            "hooks_dir": st.get("hooks_dir"),
            "hooks": list(HOOK_NAMES),
        }
    else:
        try:
            res = index_hooks.install_hooks(repo, scope=index_scope)
            action_status = (
                "updated" if (res.updated and not res.installed)
                else "installed"
            )
            hooks_info = {"status": action_status, **res.to_dict()}
        except HookError as error:
            hooks_info = {"status": "error", "code": error.code, "error": str(error)}

    if not dry_run:
        try:
            from .index import evidence as _evidence

            _evidence.ensure_grammars()
        except Exception:
            pass

    if build_index:
        if not is_git_repo:
            index_info = {"status": "skipped", "reason": "not a git repository"}
        elif dry_run:
            index_info = {"status": "would_build", "scope": index_scope}
        else:
            from . import api

            built = api.index(str(project_root), action="build", scope=index_scope, provenance=False)
            if built.get("status") == "ready":
                index_info = {
                    "status": "ready",
                    "scope": index_scope,
                    "generation": built.get("generation"),
                }
            else:
                err = built.get("error") or {}
                index_info = {
                    "status": "error",
                    "scope": index_scope,
                    "code": err.get("code", built.get("status")),
                    "error": err.get("message") or f"index build failed ({built.get('status')})",
                }
    else:
        index_info = (
            _inspect_index_readonly(repo, scope=index_scope)
            if is_git_repo
            else {"status": "skipped", "reason": "not a git repository"}
        )

    return SetupReport(
        action="install",
        scope=scope,
        project_root=project_root,
        is_git_repo=is_git_repo,
        dry_run=dry_run,
        command=resolved_cmd,
        args=resolved_args,
        clients=tuple(results),
        detected_clients=detected,
        skipped_clients=skipped,
        hooks=hooks_info,
        index=index_info,
    )


def _display_path(path: Path, project_root: Path) -> str:
    try:
        return path.relative_to(project_root).as_posix()
    except ValueError:
        return str(path)


def format_setup_text(report: SetupReport) -> str:
    """Format a compact human-readable report for `gita setup`."""
    dry_suffix = " (dry run)" if report.dry_run else ""
    lines = [f"gita setup ({report.action}, {report.scope} scope){dry_suffix}"]

    if report.clients:
        for item in report.clients:
            rel = _display_path(item.path, report.project_root)
            if item.error:
                lines.append(f"  {item.label:<12} {item.status:<14} {rel}  ({item.error})")
            elif item.command:
                cmd_str = " ".join((item.command, *item.args))
                lines.append(f"  {item.label:<12} {item.status:<14} {rel}  [{cmd_str}]")
            else:
                lines.append(f"  {item.label:<12} {item.status:<14} {rel}")
    elif report.action == "install":
        lines.append(
            "  MCP clients  none detected  (pass --client vscode|claude|codex|all to configure)"
        )

    if report.action == "install" and report.skipped_clients:
        skipped_names = ", ".join(report.skipped_clients)
        lines.append(f"  (not detected: {skipped_names}; pass --client all to configure them too)")

    # Hooks summary
    hooks_info = report.hooks or {}
    h_status = hooks_info.get("status", "skipped")
    if h_status == "error":
        lines.append(f"  {'Git hooks':<12} {'error':<14} {hooks_info.get('error', 'failed')}")
    elif h_status == "skipped":
        reason = hooks_info.get("reason", "skipped")
        lines.append(f"  {'Git hooks':<12} {'skipped':<14} {reason}")
    elif h_status in ("installed", "updated", "would_install", "would_update"):
        hook_list = ", ".join(hooks_info.get("hooks") or HOOK_NAMES)
        h_dir = hooks_info.get("hooks_dir")
        dir_text = _display_path(Path(h_dir), report.project_root) if h_dir else ".git/hooks"
        preserved = hooks_info.get("preserved") or []
        extra = f"; preserved user hooks: {', '.join(preserved)}" if preserved else ""
        lines.append(f"  {'Git hooks':<12} {h_status:<14} {dir_text} ({hook_list}){extra}")
    elif h_status in ("uninstalled", "would_uninstall"):
        h_dir = hooks_info.get("hooks_dir")
        dir_text = _display_path(Path(h_dir), report.project_root) if h_dir else ".git/hooks"
        lines.append(f"  {'Git hooks':<12} {h_status:<14} {dir_text}")
    else:
        detail = hooks_info.get("reason") or ""
        suffix = f" ({detail})" if detail else ""
        lines.append(f"  {'Git hooks':<12} {h_status:<14}{suffix}")

    # Index summary
    index_info = report.index or {}
    i_status = index_info.get("status", "skipped")
    if report.action != "uninstall":
        if i_status == "ready":
            freshness = index_info.get("freshness")
            suffix = f" ({freshness})" if freshness else ""
            lines.append(f"  {'Entity index':<12} {'ready':<14} scope={index_info.get('scope', 'default')}{suffix}")
        elif i_status == "not_built":
            hint = (
                "auto-builds on next commit via hooks, or run `gita index`"
                if h_status in ("installed", "updated", "would_install", "would_update")
                else "run `gita index` or `gita setup --index`"
            )
            lines.append(f"  {'Entity index':<12} {'not_built':<14} {hint}")
        elif i_status == "would_build":
            lines.append(f"  {'Entity index':<12} {'would_build':<14} scope={index_info.get('scope', 'default')}")
        elif i_status == "error":
            lines.append(f"  {'Entity index':<12} {'error':<14} {index_info.get('error', 'failed')}")
        elif i_status in ("schema_mismatch", "parse_mismatch", "match_mismatch", "rebuild_required"):
            lines.append(f"  {'Entity index':<12} {i_status:<14} run `gita index --rebuild` to upgrade")
        elif i_status != "unchanged":
            reason = index_info.get("reason", "")
            lines.append(f"  {'Entity index':<12} {i_status:<14} {reason}".rstrip())

    return "\n".join(lines)
