"""Tests for `gita setup` (MCP client registration + auto-index Git hooks)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from gita import __version__, api
from gita.cli import main
from gita.index import hooks as index_hooks
from gita.setup import (
    PACKAGE_NAME,
    SetupError,
    client_config_path,
    detect_clients,
    resolve_mcp_command,
    run_setup,
)
from gita.vcs.git import Repo


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    full_env.setdefault("GIT_AUTHOR_NAME", "Test User")
    full_env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    full_env.setdefault("GIT_COMMITTER_NAME", "Test User")
    full_env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env:
        full_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=full_env,
        capture_output=True,
        text=True,
        check=True,
    )


def _commit_file(repo_path: Path, rel: str, content: str, message: str, *, env: dict[str, str] | None = None) -> str:
    target = repo_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo_path, "add", rel, env=env)
    _git(repo_path, "commit", "-m", message, env=env)
    return _git(repo_path, "rev-parse", "HEAD", env=env).stdout.strip()


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-b", "main")
    _commit_file(repo_dir, "app.py", "def alpha(x):\n    return x + 1\n", "initial commit")
    return repo_dir


def _run_cli(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(list(args), out=out)
    return code, out.getvalue()


class TestPathAndCommandResolution:
    def test_global_config_paths_across_platforms(self, tmp_path: Path):
        home = tmp_path / "home"
        root = tmp_path / "repo"

        win_vscode = client_config_path(
            "vscode", "global", root, home=home,
            env={"APPDATA": str(tmp_path / "roaming")}, platform="win32",
        )
        assert win_vscode == tmp_path / "roaming" / "Code" / "User" / "mcp.json"

        mac_vscode = client_config_path("vscode", "global", root, home=home, env={}, platform="darwin")
        assert mac_vscode == home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"

        lin_vscode = client_config_path(
            "vscode", "global", root, home=home,
            env={"XDG_CONFIG_HOME": str(tmp_path / "xdg")}, platform="linux",
        )
        assert lin_vscode == tmp_path / "xdg" / "Code" / "User" / "mcp.json"

        claude_global = client_config_path("claude", "global", root, home=home, env={}, platform="linux")
        assert claude_global == home / ".claude.json"

        codex_env = client_config_path(
            "codex", "global", root, home=home,
            env={"CODEX_HOME": str(tmp_path / "codex_home")}, platform="linux",
        )
        assert codex_env == tmp_path / "codex_home" / "config.toml"

    def test_command_resolution_modes(self, tmp_path: Path):
        assert resolve_mcp_command(uvx=True) == ("uvx", (PACKAGE_NAME, "serve"))
        assert resolve_mcp_command(command="/opt/gita") == ("/opt/gita", ("serve",))

        with pytest.raises(SetupError) as exc:
            resolve_mcp_command(command="gita", uvx=True)
        assert exc.value.code == "invalid_options"

        # Ephemeral uvx cache automatically picks `uvx gita-engine serve`
        uv_exe = tmp_path / "uv" / "cache" / "environments-v2" / "gita-abc" / "bin" / "python"
        assert resolve_mcp_command(
            executable=str(uv_exe),
            which=lambda name: "/usr/bin/uvx" if name == "uvx" else None,
        ) == ("uvx", (PACKAGE_NAME, "serve"))

        # Global PATH `gita` stays portable
        assert resolve_mcp_command(
            executable=str(tmp_path / "venv" / "bin" / "python"),
            which=lambda name: "/usr/local/bin/gita" if name == "gita" else None,
        ) == ("gita", ("serve",))

        # Venv sibling binary when not on PATH
        venv_bin = tmp_path / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        sibling = venv_bin / "gita"
        sibling.write_text("#!/bin/sh\n", encoding="utf-8")
        cmd, args = resolve_mcp_command(
            executable=str(venv_bin / "python"),
            which=lambda _: None,
            platform="linux",
        )
        assert cmd == str(sibling.resolve())
        assert args == ("serve",)

        # Fallback to `python -m gita serve` when no script exists
        bare_bin = tmp_path / "bare" / "bin"
        bare_bin.mkdir(parents=True)
        cmd, args = resolve_mcp_command(
            executable=str(bare_bin / "python"),
            which=lambda _: None,
            platform="linux",
        )
        assert cmd == str((bare_bin / "python").resolve())
        assert args == ("-m", "gita", "serve")


class TestClientConfigsAndPreservation:
    def test_project_setup_all_clients_idempotent_and_uninstall(self, sample_repo: Path, tmp_path: Path):
        home = tmp_path / "empty_home"
        home.mkdir()

        report = run_setup(
            sample_repo,
            clients="all",
            scope="project",
            command="gita",
            home=home,
            env={},
            which=lambda _: None,
        )
        assert report.ok
        assert report.action == "install"
        assert {c.client: c.status for c in report.clients} == {
            "vscode": "created",
            "claude": "created",
            "codex": "created",
        }
        assert report.hooks["status"] == "installed"
        assert report.index["status"] == "not_built"

        vscode = json.loads((sample_repo / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
        assert vscode == {"servers": {"gita": {"type": "stdio", "command": "gita", "args": ["serve"]}}}

        claude = json.loads((sample_repo / ".mcp.json").read_text(encoding="utf-8"))
        assert claude == {"mcpServers": {"gita": {"command": "gita", "args": ["serve"]}}}

        codex = tomllib.loads((sample_repo / ".codex" / "config.toml").read_text(encoding="utf-8"))
        assert codex == {"mcp_servers": {"gita": {"command": "gita", "args": ["serve"]}}}

        # Re-running is idempotent
        second = run_setup(
            sample_repo, clients="all", scope="project", command="gita",
            home=home, env={}, which=lambda _: None,
        )
        assert second.ok
        assert all(c.status == "unchanged" for c in second.clients)
        assert second.hooks["status"] == "updated"

        # Status inspects all three clients + hooks
        st = run_setup(
            sample_repo, scope="project", status_only=True,
            home=home, env={}, which=lambda _: None,
        )
        assert st.ok
        assert all(c.status == "configured" for c in st.clients)
        assert st.hooks["status"] == "installed"

        # Uninstall removes gita-only project files and hooks cleanly
        removed = run_setup(
            sample_repo, scope="project", uninstall=True,
            home=home, env={}, which=lambda _: None,
        )
        assert removed.ok
        assert all(c.status == "removed" for c in removed.clients)
        assert removed.hooks["status"] == "uninstalled"
        assert not (sample_repo / ".vscode" / "mcp.json").exists()
        assert not (sample_repo / ".mcp.json").exists()
        assert not (sample_repo / ".codex" / "config.toml").exists()
        assert index_hooks.hook_status(Repo(sample_repo))["status"] == "not_installed"

    def test_preserves_existing_jsonc_and_toml_and_custom_keys(self, sample_repo: Path, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()

        # Existing VS Code JSONC with comments, URL string, trailing comma, and another server
        (sample_repo / ".vscode").mkdir()
        (sample_repo / ".vscode" / "mcp.json").write_text(
            '{\n'
            '  // keep other servers intact\n'
            '  "servers": {\n'
            '    "docs": { "type": "http", "url": "https://example.com/mcp", },\n'
            '  },\n'
            '  /* user inputs */\n'
            '  "inputs": [{"id": "tok", "type": "promptString"}],\n'
            '}\n',
            encoding="utf-8",
        )

        # Existing Claude .mcp.json with another server
        (sample_repo / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "npx", "args": ["other-mcp"]}}}, indent=2) + "\n",
            encoding="utf-8",
        )

        # Existing Codex config.toml with comments, other settings, and an older multiline gita block
        (sample_repo / ".codex").mkdir()
        (sample_repo / ".codex" / "config.toml").write_text(
            '# Codex project config\n'
            'model = "o3"\n\n'
            '[mcp_servers.other]\n'
            'command = "other"\n'
            'args = ["run"]\n\n'
            '[mcp_servers.gita]\n'
            'command = "old-gita"\n'
            'args = [\n'
            '  "serve",\n'
            ']\n'
            'startup_timeout_sec = 30\n',
            encoding="utf-8",
        )

        win_cmd = r"C:\Users\dev\.venv\Scripts\gita.exe"
        report = run_setup(
            sample_repo,
            clients="all",
            scope="project",
            install_hooks=False,
            command=win_cmd,
            home=home,
            env={},
            which=lambda _: None,
        )
        assert report.ok
        assert {c.client: c.status for c in report.clients} == {
            "vscode": "updated",
            "claude": "updated",
            "codex": "updated",
        }

        vscode = json.loads((sample_repo / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
        assert vscode["servers"]["docs"]["url"] == "https://example.com/mcp"
        assert vscode["inputs"] == [{"id": "tok", "type": "promptString"}]
        assert vscode["servers"]["gita"]["command"] == win_cmd

        claude = json.loads((sample_repo / ".mcp.json").read_text(encoding="utf-8"))
        assert "other" in claude["mcpServers"]
        assert claude["mcpServers"]["gita"] == {"command": win_cmd, "args": ["serve"]}

        codex_text = (sample_repo / ".codex" / "config.toml").read_text(encoding="utf-8")
        assert "# Codex project config" in codex_text
        codex = tomllib.loads(codex_text)
        assert codex["model"] == "o3"
        assert codex["mcp_servers"]["other"] == {"command": "other", "args": ["run"]}
        assert codex["mcp_servers"]["gita"] == {
            "command": win_cmd,
            "args": ["serve"],
            "startup_timeout_sec": 30,
        }

        # Uninstall cleans ONLY gita and keeps all other servers/settings
        removed = run_setup(
            sample_repo, clients="all", scope="project", install_hooks=False,
            uninstall=True, home=home, env={}, which=lambda _: None,
        )
        assert removed.ok
        assert all(c.status == "cleaned" for c in removed.clients)

        vscode_after = json.loads((sample_repo / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
        assert "gita" not in vscode_after["servers"]
        assert "docs" in vscode_after["servers"]

        claude_after = json.loads((sample_repo / ".mcp.json").read_text(encoding="utf-8"))
        assert "gita" not in claude_after["mcpServers"]
        assert "other" in claude_after["mcpServers"]

        codex_after = tomllib.loads((sample_repo / ".codex" / "config.toml").read_text(encoding="utf-8"))
        assert "gita" not in codex_after["mcp_servers"]
        assert codex_after["mcp_servers"]["other"] == {"command": "other", "args": ["run"]}
        assert codex_after["model"] == "o3"

    def test_global_scope_preserves_claude_home_and_skips_hooks_by_default(self, sample_repo: Path, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        (home / ".claude.json").write_text(
            json.dumps({"theme": "dark", "numStartups": 12}, indent=2) + "\n",
            encoding="utf-8",
        )

        report = run_setup(
            sample_repo,
            clients="all",
            scope="global",
            uvx=True,
            home=home,
            env={"XDG_CONFIG_HOME": str(home / ".config")},
            platform="linux",
            which=lambda _: None,
        )
        assert report.ok
        assert report.hooks["status"] == "skipped"
        assert index_hooks.hook_status(Repo(sample_repo))["status"] == "not_installed"

        claude_data = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
        assert claude_data["theme"] == "dark"
        assert claude_data["mcpServers"]["gita"] == {"command": "uvx", "args": [PACKAGE_NAME, "serve"]}

        codex_data = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
        assert codex_data["mcp_servers"]["gita"] == {"command": "uvx", "args": [PACKAGE_NAME, "serve"]}

        # Uninstall in global scope never deletes ~/.claude.json
        uninstalled = run_setup(
            sample_repo,
            clients="claude",
            scope="global",
            uninstall=True,
            home=home,
            env={"XDG_CONFIG_HOME": str(home / ".config")},
            platform="linux",
            which=lambda _: None,
        )
        assert uninstalled.ok
        assert (home / ".claude.json").is_file()
        after = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
        assert after["theme"] == "dark"
        assert "gita" not in after.get("mcpServers", {})

    def test_refuses_to_overwrite_malformed_configs(self, sample_repo: Path, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        (sample_repo / ".mcp.json").write_text("{not valid json", encoding="utf-8")
        (sample_repo / ".codex").mkdir()
        (sample_repo / ".codex" / "config.toml").write_text("[broken\n", encoding="utf-8")

        report = run_setup(
            sample_repo, clients=["claude", "codex"], scope="project",
            install_hooks=False, command="gita", home=home, env={}, which=lambda _: None,
        )
        assert not report.ok
        assert all(c.status == "error" for c in report.clients)
        assert (sample_repo / ".mcp.json").read_text(encoding="utf-8") == "{not valid json"
        assert (sample_repo / ".codex" / "config.toml").read_text(encoding="utf-8") == "[broken\n"


class TestAutoDetectDryRunAndWorkflow:
    def test_auto_detects_only_present_clients(self, sample_repo: Path, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        (sample_repo / ".vscode").mkdir()

        detected = detect_clients(
            sample_repo, home=home, env={}, platform="linux",
            which=lambda name: "/usr/bin/claude" if name == "claude" else None,
        )
        assert detected == ("vscode", "claude")

        report = run_setup(
            sample_repo,
            scope="project",
            install_hooks=False,
            command="gita",
            home=home,
            env={},
            platform="linux",
            which=lambda name: "/usr/bin/claude" if name == "claude" else None,
        )
        assert [c.client for c in report.clients] == ["vscode", "claude"]
        assert report.skipped_clients == ("codex",)
        assert not (sample_repo / ".codex").exists()

    def test_dry_run_touches_nothing(self, sample_repo: Path, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()

        report = run_setup(
            sample_repo,
            clients="all",
            scope="project",
            build_index=True,
            dry_run=True,
            command="gita",
            home=home,
            env={},
            which=lambda _: None,
        )
        assert report.ok
        assert all(c.status == "would_create" for c in report.clients)
        assert report.hooks["status"] == "would_install"
        assert report.index["status"] == "would_build"
        assert not (sample_repo / ".vscode").exists()
        assert not (sample_repo / ".mcp.json").exists()
        assert not (sample_repo / ".codex").exists()
        assert index_hooks.hook_status(Repo(sample_repo))["status"] == "not_installed"

    def test_subdirectory_anchors_at_git_toplevel_and_non_repo_skips_hooks(self, sample_repo: Path, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        nested = sample_repo / "pkg" / "sub"
        nested.mkdir(parents=True)

        report = run_setup(
            nested, clients="vscode", scope="project", command="gita",
            home=home, env={}, which=lambda _: None,
        )
        assert report.ok
        assert report.project_root == sample_repo.resolve()
        assert (sample_repo / ".vscode" / "mcp.json").is_file()
        assert not (nested / ".vscode").exists()

        # Non-git directory still configures MCP and skips hooks cleanly
        plain_dir = tmp_path / "plain"
        plain_dir.mkdir()
        plain_report = run_setup(
            plain_dir, clients="claude", scope="project", command="gita",
            home=home, env={}, which=lambda _: None,
        )
        assert plain_report.ok
        assert not plain_report.is_git_repo
        assert plain_report.hooks["status"] == "skipped"
        assert (plain_dir / ".mcp.json").is_file()

    def test_cli_setup_index_and_live_commit_hook_keeps_index_fresh(self, sample_repo: Path):
        code, out = _run_cli(
            "-C", str(sample_repo),
            "setup", "--client", "vscode,claude", "--index", "--command", "gita", "--json",
        )
        assert code == 0
        payload = json.loads(out)
        assert payload["ok"] is True
        assert payload["hooks"]["status"] == "installed"
        assert payload["index"]["status"] == "ready"
        assert {c["client"] for c in payload["clients"]} == {"vscode", "claude"}

        # A subsequent commit updates the index automatically via the installed post-commit hook
        new_sha = _commit_file(
            sample_repo,
            "app.py",
            "def alpha(x):\n    return x + 1\n\ndef beta(y):\n    return y * 2\n",
            "add beta",
            env={"GITA_HOOK_SYNC": "1"},
        )
        st = api.index(str(sample_repo), action="status", provenance=True)
        assert st["status"] == "ready"
        assert st["revision"]["pinned"]["hex"] == new_sha
        assert st["freshness"]["status"] == "current"

    def test_cli_setup_invalid_client_and_version_and_help_exit_codes(self, sample_repo: Path, capsys):
        code, out = _run_cli("-C", str(sample_repo), "setup", "--client", "unknown", "--json")
        assert code == 2
        payload = json.loads(out)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "invalid_client"

        # --version and --help exit cleanly with code 0
        assert main(["--version"]) == 0
        assert __version__ in capsys.readouterr().out
        assert main(["setup", "--help"]) == 0
        assert "MCP" in capsys.readouterr().out

    def test_ensure_grammars_prefetches_only_missing_languages(self, monkeypatch):
        from gita.index import evidence

        cached = {"python", "json"}
        prefetched: list[list[str]] = []

        def fake_downloaded():
            return sorted(cached)

        def fake_prefetch(langs):
            prefetched.append(list(langs))
            cached.update(langs)

        monkeypatch.setattr(evidence.language_pack, "downloaded_languages", fake_downloaded, raising=False)
        monkeypatch.setattr(evidence.language_pack, "prefetch", fake_prefetch, raising=False)

        added = evidence.ensure_grammars(["python", "rust", "cpp", "json", "rust"])
        assert prefetched == [["rust", "cpp"]]
        assert added == ("rust", "cpp")

        # Second call is a zero-work no-op
        assert evidence.ensure_grammars(["python", "rust", "cpp", "json"]) == ()
        assert len(prefetched) == 1

