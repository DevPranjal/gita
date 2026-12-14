"""Tests for WI-16: Entity churn hotspots (`gita hotspots`) and one-shot pre-edit context packs (`gita context`)."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess

import pytest

from gita import api
from gita.cli import main as cli_main
from gita.mcp.tools import context_tool, hotspots_tool
from gita.web.__main__ import DemoView


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = None
    if env_extra:
        import os
        env = {**os.environ, **env_extra}
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return out.stdout.strip()


def _commit(repo: Path, files: dict[str, str | None], message: str, *, date: str) -> str:
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            if path.exists():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo, "commit", "-m", message,
        env_extra={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
    )
    return _git(repo, "rev-parse", "HEAD")


def _build_hotspot_repo(tmp_path: Path) -> dict[str, object]:
    """Create a realistic repo with:
    - high-churn `compute_price` (edited 4 times, 1 signature change, coupled with `test_compute_price` and `config/pricing.json`)
    - oscillatory `flaky_retry` (v1 -> v2 -> v1 structural oscillation + revert commit message)
    - stable `helper_noop` (anchor only, never modified after creation)
    - bulk commit touching >10 entities (excluded when max_commit_entities=8)
    - ambiguous `validate` in two files
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    c0 = _commit(
        repo,
        {
            "src/pricing.py": (
                "def compute_price(amount: int) -> int:\n"
                "    return amount * 100\n\n"
                "def helper_noop() -> int:\n"
                "    return 1\n"
            ),
            "src/retry.py": (
                "def flaky_retry(attempts: int) -> int:\n"
                "    return max(1, attempts)\n"
            ),
            "tests/test_pricing.py": (
                "def test_compute_price():\n"
                "    assert compute_price(2) == 200\n"
            ),
            "config/pricing.json": '{"tax_rate": 0.05}\n',
            "src/a.py": "def validate(x):\n    return x > 0\n",
            "src/b.py": "def validate(x):\n    return x is not None\n",
        },
        "initial commit",
        date="2026-01-01T12:00:00Z",
    )

    # C1 (old, > 90d before tip): edit compute_price + test_compute_price
    c1 = _commit(
        repo,
        {
            "src/pricing.py": (
                "def compute_price(amount: int) -> int:\n"
                "    return amount * 105\n\n"
                "def helper_noop() -> int:\n"
                "    return 1\n"
            ),
            "tests/test_pricing.py": (
                "def test_compute_price():\n"
                "    assert compute_price(2) == 210\n"
            ),
        },
        "feat: adjust tax multiplier",
        date="2026-01-15T12:00:00Z",
    )

    # C2 (within 90d, outside 30d): change flaky_retry v1 -> v2
    c2 = _commit(
        repo,
        {
            "src/retry.py": (
                "def flaky_retry(attempts: int) -> int:\n"
                "    return max(3, attempts * 2)\n"
            ),
        },
        "feat: double retry backoff",
        date="2026-05-01T12:00:00Z",
    )

    # C3 (within 30d): revert flaky_retry v2 -> v1 (BOTH structural oscillation AND revert commit)
    c3 = _commit(
        repo,
        {
            "src/retry.py": (
                "def flaky_retry(attempts: int) -> int:\n"
                "    return max(1, attempts)\n"
            ),
        },
        "Revert \"feat: double retry backoff\"",
        date="2026-06-10T12:00:00Z",
    )

    # C4 (within 30d): signature change on compute_price + test + config
    c4 = _commit(
        repo,
        {
            "src/pricing.py": (
                "def compute_price(amount: int, discount: int = 0) -> int:\n"
                "    return max(0, amount * 105 - discount)\n\n"
                "def helper_noop() -> int:\n"
                "    return 1\n"
            ),
            "tests/test_pricing.py": (
                "def test_compute_price():\n"
                "    assert compute_price(2, discount=10) == 200\n"
            ),
            "config/pricing.json": '{"tax_rate": 0.05, "max_discount": 50}\n',
        },
        "feat: add discount parameter to compute_price",
        date="2026-06-15T12:00:00Z",
    )

    # C5 (within 30d): body change on compute_price + test + config
    c5 = _commit(
        repo,
        {
            "src/pricing.py": (
                "def compute_price(amount: int, discount: int = 0) -> int:\n"
                "    capped = min(discount, 50)\n"
                "    return max(0, amount * 105 - capped)\n\n"
                "def helper_noop() -> int:\n"
                "    return 1\n"
            ),
            "tests/test_pricing.py": (
                "def test_compute_price():\n"
                "    assert compute_price(2, discount=999) == 160\n"
            ),
            "config/pricing.json": '{"tax_rate": 0.05, "max_discount": 50, "strict": true}\n',
        },
        "fix: cap discount in compute_price",
        date="2026-06-20T12:00:00Z",
    )

    # C6 (within 30d): bulk commit touching 12 generated functions
    bulk_src = "\n\n".join(f"def bulk_fn_{i}() -> int:\n    return {i}" for i in range(12)) + "\n"
    c6 = _commit(
        repo,
        {"src/bulk.py": bulk_src},
        "chore: generate 12 helper functions",
        date="2026-06-21T12:00:00Z",
    )

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(["-C", str(repo), "index"])
    assert rc == 0, buf.getvalue()

    return {"repo": repo, "commits": [c0, c1, c2, c3, c4, c5, c6]}


@pytest.fixture(scope="module")
def hotspot_repo(tmp_path_factory):
    return _build_hotspot_repo(tmp_path_factory.mktemp("wi16"))


class TestHotspots:
    def test_ranks_churn_oscillation_and_excludes_bulk_commits(self, hotspot_repo):
        repo = str(hotspot_repo["repo"])

        # max_commit_entities=8 excludes C6 (12 bulk functions)
        res = api.hotspots(repo, max_commit_entities=8)
        assert res["status"] == "ok"
        assert res["analysis"]["excluded_bulk_commits"] == 1

        by_loc = {item["locator"]: item for item in res["results"]}
        # Bulk functions must NOT pollute hotspots
        assert not any("bulk_fn_" in loc for loc in by_loc)

        # compute_price had 3 material post-anchor commits (1 old >90d, 2 in 30d) + 1 signature change
        price = by_loc["src/pricing.py::compute_price"]
        assert price["churn_count"] == 3
        assert price["commits_30d"] == 2
        assert price["commits_90d"] == 2
        assert price["breakdown"]["signature_changed"] == 1
        assert price["category"] == "code"
        assert price["risk_level"] in ("high", "medium")
        assert price["hotspot_percentile"] > 0.0

        # flaky_retry had 2 commits, 1 structural oscillation (v1 -> v2 -> v1), and 1 revert commit
        retry = by_loc["src/retry.py::flaky_retry"]
        assert retry["churn_count"] == 2
        assert retry["oscillations"] == 1
        assert retry["revert_commits"] == 1
        assert retry["risk_level"] == "high"
        assert any("oscillation" in r for r in retry["risk_reasons"])
        assert any("revert" in r for r in retry["risk_reasons"])

        # helper_noop was never touched after anchor
        assert "src/pricing.py::helper_noop" not in by_loc

    def test_since_windows_and_filters(self, hotspot_repo):
        repo = str(hotspot_repo["repo"])

        # 30d window excludes C1 (Jan 15) and C2 (May 1), keeping C3/C4/C5
        r30 = api.hotspots(repo, since="30d", max_commit_entities=8)
        by_loc_30 = {item["locator"]: item for item in r30["results"]}
        assert by_loc_30["src/pricing.py::compute_price"]["churn_count"] == 2
        assert by_loc_30["src/retry.py::flaky_retry"]["churn_count"] == 1

        # Commit-count window: last 2 commits (C5 + C6, where C6 is bulk-excluded -> only C5)
        r2 = api.hotspots(repo, since="2 commits", max_commit_entities=8)
        by_loc_2 = {item["locator"]: item for item in r2["results"]}
        assert by_loc_2["src/pricing.py::compute_price"]["churn_count"] == 1
        assert "src/retry.py::flaky_retry" not in by_loc_2

        # ISO date window
        r_iso = api.hotspots(repo, since="2026-06-14", max_commit_entities=8)
        assert r_iso["analysis"]["window"]["kind"] == "date"
        assert "src/retry.py::flaky_retry" not in {i["locator"] for i in r_iso["results"]}

        # Category and path filter
        r_test = api.hotspots(repo, category="test", max_commit_entities=8)
        assert len(r_test["results"]) == 1
        assert r_test["results"][0]["locator"] == "tests/test_pricing.py::test_compute_price"

        r_filt = api.hotspots(repo, path_filter="retry", max_commit_entities=8)
        assert [i["locator"] for i in r_filt["results"]] == ["src/retry.py::flaky_retry"]

        # Invalid category fails honestly
        bad = api.hotspots(repo, category="bogus")
        assert bad["error"]["code"] == "invalid_options"


class TestEntityContext:
    def test_one_shot_briefing_with_worktree_delta_history_churn_and_coupling(self, hotspot_repo):
        repo_path: Path = hotspot_repo["repo"]  # type: ignore[assignment]
        repo = str(repo_path)

        original = (repo_path / "src/pricing.py").read_text(encoding="utf-8")
        try:
            # Dirty compute_price in working tree without committing
            (repo_path / "src/pricing.py").write_text(
                "def compute_price(amount: int, discount: int = 0) -> int:\n"
                "    capped = min(discount, 75)\n"
                "    return max(0, amount * 105 - capped)\n\n"
                "def helper_noop() -> int:\n"
                "    return 1\n",
                encoding="utf-8",
            )

            res = api.context(repo, "compute_price", max_commit_entities=8, budget=3000)
            assert res["status"] == "ok"
            assert res["coverage"]["working_tree"] == "included"
            assert len(res["results"]) == 1
            pack = res["results"][0]

            # 1. Identity + source
            assert pack["identity"]["locator"] == "src/pricing.py::compute_price"
            assert pack["identity"]["kind"] == "function"
            assert pack["identity"]["language"] == "python"
            assert pack["identity"]["category"] == "code"
            assert "def compute_price" in pack["source"]["content"]

            # 2. Live single-file working-tree delta
            assert pack["worktree"]["status"] == "modified"
            assert pack["worktree"]["file_dirty"] is True
            assert "75" in pack["worktree"]["patch"]
            assert "50" in pack["worktree"]["patch"]

            # 3. Churn & risk
            assert pack["churn"]["total_commits"] == 3
            assert pack["churn"]["signature_changes"] == 1
            assert pack["churn"]["hotspot_percentile"] > 0.0

            # 4. Recent material history with patches (3 post-anchor changes + initial add)
            events = pack["recent_history"]["events"]
            assert len(events) == 4
            assert events[0]["change_kind"] == "body_changed"
            assert events[1]["change_kind"] == "signature_changed"
            assert events[-1]["change_kind"] == "added"
            assert any("patch" in ev for ev in events)

            # 5. Coupled siblings & tests
            coupled_locs = {c["locator"] for c in pack["coupled"]}
            assert "tests/test_pricing.py::test_compute_price" in coupled_locs
            assert "config/pricing.json::pricing.json" not in coupled_locs  # synthetic root excluded
            assert any(t["locator"] == "tests/test_pricing.py::test_compute_price" for t in pack["coupled_tests"])

            # 6. Budget metadata honest and under limit
            assert pack["budget"]["estimated_tokens"] <= 3000
        finally:
            (repo_path / "src/pricing.py").write_text(original, encoding="utf-8")

    def test_ambiguous_name_refuses_without_guessing(self, hotspot_repo):
        res = api.context(str(hotspot_repo["repo"]), "validate")
        assert res["status"] == "ambiguous"
        assert res["error"]["code"] == "ambiguous"
        assert len(res["results"]) == 2

    def test_tight_budget_progressively_trims_without_failing(self, hotspot_repo):
        res = api.context(str(hotspot_repo["repo"]), "compute_price", max_commit_entities=8, budget=650)
        assert res["status"] == "ok"
        pack = res["results"][0]
        assert pack["budget"]["estimated_tokens"] <= 650
        assert pack["budget"]["trimmed"]  # explicitly discloses what was trimmed

    def test_cli_mcp_and_web_surfaces(self, hotspot_repo):
        repo = str(hotspot_repo["repo"])

        # CLI text + JSON for hotspots
        buf = io.StringIO()
        code = cli_main(["-C", repo, "hotspots", "--max-commit-entities", "8"], out=buf)
        assert code == 0
        assert "src/pricing.py::compute_price" in buf.getvalue()
        assert "src/retry.py::flaky_retry" in buf.getvalue()

        buf_json = io.StringIO()
        code = cli_main(["-C", repo, "hotspots", "--json", "--max-commit-entities", "8"], out=buf_json)
        assert code == 0
        hs_json = json.loads(buf_json.getvalue())
        assert hs_json["command"] == "hotspots"
        assert hs_json["status"] == "ok"

        # CLI text + JSON for context
        buf_ctx = io.StringIO()
        code = cli_main(["-C", repo, "context", "compute_price", "--max-commit-entities", "8"], out=buf_ctx)
        assert code == 0
        out_text = buf_ctx.getvalue()
        assert "entity src/pricing.py::compute_price" in out_text
        assert "coupled_tests: tests/test_pricing.py::test_compute_price" in out_text
        assert "context_budget" in out_text

        buf_ctx_json = io.StringIO()
        code = cli_main(["-C", repo, "context", "compute_price", "--json", "--max-commit-entities", "8"], out=buf_ctx_json)
        assert code == 0
        ctx_json = json.loads(buf_ctx_json.getvalue())
        assert ctx_json["command"] == "context"
        assert ctx_json["status"] == "ok"

        # MCP tools
        mcp_hs = hotspots_tool(repo, max_commit_entities=8)
        assert mcp_hs["status"] == "ok"
        mcp_ctx = context_tool(repo, "compute_price", max_commit_entities=8)
        assert mcp_ctx["status"] == "ok"
        assert mcp_ctx["results"][0]["identity"]["locator"] == "src/pricing.py::compute_price"

        # Web Explorer API routes (/api/hotspots, /api/related, /api/context)
        explorer = DemoView(Path(repo), scope="default")
        try:
            web_hs = explorer.api("/api/hotspots", {"at": [explorer.head], "limit": ["10"]})
            assert web_hs["status"] == "ok"
            web_rel = explorer.api("/api/related", {"entity": ["compute_price"], "at": [explorer.head]})
            assert web_rel["status"] == "ok"
            web_ctx = explorer.api("/api/context", {"entity": ["compute_price"], "at": [explorer.head], "budget": ["3000"]})
            assert web_ctx["status"] == "ok"
            assert web_ctx["results"][0]["identity"]["locator"] == "src/pricing.py::compute_price"
        finally:
            explorer.close()


class TestContainerAndFileContextFallback:
    def test_container_class_aggregates_descendant_commits_and_file_coupling(self, tmp_path):
        repo = tmp_path
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        _commit(
            repo,
            {
                "src/box.py": "class Box:\n    def area(self, w, h):\n        return w * h\n",
                "tests/test_box.py": "def test_area():\n    assert True\n",
            },
            "init box",
            date="2026-01-01T10:00:00Z",
        )
        c2 = _commit(
            repo,
            {
                "src/box.py": "class Box:\n    def area(self, w, h):\n        return max(0, w) * max(0, h)\n",
                "tests/test_box.py": "def test_area():\n    assert 2 == 2\n",
            },
            "clamp negative dimensions in Box.area",
            date="2026-01-05T10:00:00Z",
        )
        _commit(
            repo,
            {
                "src/box.py": "class Box:\n    def area(self, w, h):\n        return float(max(0, w) * max(0, h))\n",
                "tests/test_box.py": "def test_area():\n    assert 2.0 == 2.0\n",
            },
            "return float from Box.area",
            date="2026-01-10T10:00:00Z",
        )

        from gita import api

        api.index(str(repo), action="build", workers=1)
        res = api.context(str(repo), "src/box.py::Box", include_source=False)
        assert res["status"] == "ok"
        assert res["engine"] == "indexed"
        pack = res["results"][0]
        assert pack["churn"]["total_commits"] == 2
        assert len(pack["recent_history"]["events"]) >= 2
        assert any("clamp negative" in ev["subject"] for ev in pack["recent_history"]["events"])
        assert any("return float" in ev["subject"] for ev in pack["recent_history"]["events"])
        assert any(c["locator"] == "tests/test_box.py" for c in pack["coupled"])

        # Historical @c2 query must not leak c3
        res_at_c2 = api.context(str(repo), "src/box.py::Box", at=c2, include_source=False)
        pack_c2 = res_at_c2["results"][0]
        assert pack_c2["churn"]["total_commits"] == 1
        assert all("return float" not in ev["subject"] for ev in pack_c2["recent_history"]["events"])

    def test_unparsed_live_file_path_returns_indexed_file_context(self, tmp_path):
        repo = tmp_path
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "user.email", "test@example.com")
        _git(repo, "config", "user.name", "Test")
        _commit(
            repo,
            {
                "notes.txt": "line 1\n",
                "code.py": "def run():\n    return 1\n",
            },
            "init notes",
            date="2026-02-01T10:00:00Z",
        )
        _commit(
            repo,
            {
                "notes.txt": "line 1\nline 2\n",
                "code.py": "def run():\n    return 2\n",
            },
            "update notes and code",
            date="2026-02-05T10:00:00Z",
        )

        from gita import api

        api.index(str(repo), action="build", workers=1)
        res = api.context(str(repo), "notes.txt", include_source=False)
        assert res["status"] == "ok"
        assert res["engine"] == "indexed"
        pack = res["results"][0]
        assert pack["identity"]["kind"] == "file"
        assert pack["churn"]["total_commits"] == 1
        assert pack["recent_history"]["events"][0]["subject"] == "update notes and code"
        assert any(c["locator"] == "code.py" for c in pack["coupled"])
