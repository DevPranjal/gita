"""Rigorous temporal-leakage verification suite across all 9 Git topology edge cases (#24).

Every test constructs a real Git repository, indexes it with Gita (including commits
strictly AFTER the evaluation cutoff ``t``), and asserts strict causal invariance:
queries pinned at ``t`` must never observe post-``t`` co-changes, renames, rewrites,
recreations, merges, or cherry-picks.
"""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

from gita import api
from gita.cli import main
from gita.index.query import open_index
from gita.vcs.git import CommittedRepo


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "research@gita.dev")
    _git(path, "config", "user.name", "Gita Research")
    return path


def _commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        if content is None:
            if target.exists():
                target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _index(repo: Path, *extra: str) -> None:
    buf = io.StringIO()
    code = main(["-C", str(repo), "index", *extra], out=buf)
    assert code == 0, buf.getvalue()


def _result_locators(res: dict) -> list[str]:
    assert res.get("status") == "ok", res
    return [item["locator"] for item in res.get("results", [])]


def test_case1_pre_task_strict_le_t_invariance(tmp_path: Path) -> None:
    """Case 1: Indexing future commits beyond t must leave queries at t byte-for-byte identical."""
    repo = _init_repo(tmp_path / "strict_le_t")
    _commit(repo, {
        "src/core.py": "def compute(x):\n    return x + 1\n",
        "src/partner.py": "def helper(x):\n    return x * 2\n",
        "src/future.py": "def later(x):\n    return x - 1\n",
    }, "c0: initial")
    t_sha = _commit(repo, {
        "src/core.py": "def compute(x):\n    return x + 2\n",
        "src/partner.py": "def helper(x):\n    return x * 3\n",
    }, "c1: pre-cutoff co-change core + partner")

    # Index ONLY up to cutoff t and record exact ground-truth query output.
    _index(repo)
    before_future = api.related(str(repo), "compute", at=t_sha, min_co_changes=1)

    # Now add two post-cutoff commits coupling core with future.py, and re-index HEAD.
    _commit(repo, {
        "src/core.py": "def compute(x):\n    return x + 10\n",
        "src/future.py": "def later(x):\n    return x - 10\n",
    }, "c2: post-cutoff co-change 1")
    _commit(repo, {
        "src/core.py": "def compute(x):\n    return x + 20\n",
        "src/future.py": "def later(x):\n    return x - 20\n",
    }, "c3: post-cutoff co-change 2")
    _index(repo)

    after_future = api.related(str(repo), "compute", at=t_sha, min_co_changes=1)

    # Strict causal invariance: results at t MUST be identical and exclude future.py.
    assert _result_locators(before_future) == ["src/partner.py::helper"]
    assert _result_locators(after_future) == ["src/partner.py::helper"]
    assert after_future["target"]["support"] == before_future["target"]["support"] == 1
    assert after_future["results"] == before_future["results"]

    # Confirm future.py IS visible when querying at HEAD (> t) so the test is non-vacuous.
    at_head = api.related(str(repo), "compute", min_co_changes=1)
    assert "src/future.py::later" in _result_locators(at_head)


def test_case2_branch_divergence_no_cross_branch_leakage(tmp_path: Path) -> None:
    """Case 2: Diverged unmerged branch commits never leak into ancestor cutoff t or sibling branch."""
    repo = _init_repo(tmp_path / "branch_diverge")
    _commit(repo, {
        "src/auth.py": "def verify(tok):\n    return bool(tok)\n",
        "src/a_only.py": "def branch_a(x):\n    return x\n",
        "src/b_only.py": "def branch_b(x):\n    return x\n",
    }, "c0: base")
    fork_sha = _commit(repo, {
        "src/auth.py": "def verify(tok):\n    return len(tok) > 0\n",
    }, "c1: fork point")

    # Branch B adds co-changes with b_only.py
    _git(repo, "checkout", "-b", "feature-b")
    _commit(repo, {
        "src/auth.py": "def verify(tok):\n    return len(tok) > 4\n",
        "src/b_only.py": "def branch_b(x):\n    return x + 1\n",
    }, "b1: auth + b_only")

    # Switch back to main (Branch A) and add co-changes with a_only.py
    _git(repo, "checkout", "main")
    _commit(repo, {
        "src/auth.py": "def verify(tok):\n    return tok.startswith('v1')\n",
        "src/a_only.py": "def branch_a(x):\n    return x + 2\n",
    }, "a1: auth + a_only")
    _index(repo)

    # At fork_sha: neither branch_a nor branch_b may appear.
    at_fork = api.related(str(repo), "verify", at=fork_sha, min_co_changes=1)
    assert _result_locators(at_fork) == []

    # At main tip: only branch_a appears, never unmerged branch_b.
    at_main = api.related(str(repo), "verify", min_co_changes=1)
    locs = _result_locators(at_main)
    assert "src/a_only.py::branch_a" in locs
    assert "src/b_only.py::branch_b" not in locs


def test_case3_merge_commit_cutoff_and_side_parent_attribution(tmp_path: Path) -> None:
    """Case 3: Pre-merge cutoff hides merged side-branch changes; post-merge attributes them cleanly."""
    repo = _init_repo(tmp_path / "merge_cutoff")
    _commit(repo, {
        "src/engine.py": "def run():\n    return 1\n",
        "src/side.py": "def side_hook():\n    return 1\n",
    }, "c0: root")

    _git(repo, "checkout", "-b", "side-feat")
    _commit(repo, {
        "src/engine.py": "def run():\n    return 2\n",
        "src/side.py": "def side_hook():\n    return 2\n",
    }, "side1: engine + side_hook")

    _git(repo, "checkout", "main")
    pre_merge = _commit(repo, {
        "src/notes.py": "def note():\n    return 'main'\n",
    }, "m1: unrelated main commit before merge")

    _git(repo, "merge", "--no-ff", "side-feat", "-m", "m2: merge side-feat")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    _index(repo)

    # Strictly before merge commit: side_hook coupling must NOT leak.
    res_pre = api.related(str(repo), "run", at=pre_merge, min_co_changes=1)
    assert _result_locators(res_pre) == []

    # At merge commit: side_hook co-change IS attributed.
    res_post = api.related(str(repo), "run", at=merge_sha, min_co_changes=1)
    assert "src/side.py::side_hook" in _result_locators(res_post)


def test_case4_rename_and_cross_file_move_around_cutoff(tmp_path: Path) -> None:
    """Case 4: A post-cutoff rename/cross-file move must not leak the future path/name at cutoff t."""
    repo = _init_repo(tmp_path / "rename_cutoff")
    _commit(repo, {
        "src/legacy.py": (
            "def price_order(items, tax_rate):\n"
            "    subtotal = sum(items)\n"
            "    return round(subtotal * (1.0 + tax_rate), 2)\n"
        ),
        "src/receipt.py": "def format_receipt(total):\n    return f'Total={total}'\n",
    }, "c0: initial")
    t_sha = _commit(repo, {
        "src/legacy.py": (
            "def price_order(items, tax_rate):\n"
            "    subtotal = sum(items)\n"
            "    discount = 0.05 if subtotal > 100 else 0.0\n"
            "    return round(subtotal * (1.0 - discount) * (1.0 + tax_rate), 2)\n"
        ),
        "src/receipt.py": "def format_receipt(total):\n    return f'USD {total:.2f}'\n",
    }, "c1: co-change legacy::price_order + receipt::format_receipt")

    # Post-cutoff cross-file move & rename of legacy::price_order -> src/pricing.py::price_order
    _commit(repo, {
        "src/legacy.py": None,
        "src/pricing.py": (
            "def price_order(items, tax_rate):\n"
            "    subtotal = sum(items)\n"
            "    discount = 0.05 if subtotal > 100 else 0.0\n"
            "    return round(subtotal * (1.0 - discount) * (1.0 + tax_rate), 2)\n"
        ),
    }, "c2: post-cutoff move legacy.py -> pricing.py")
    _index(repo)

    # At cutoff t_sha: live locator must still be src/legacy.py::price_order, never src/pricing.py!
    res_t = api.related(str(repo), "format_receipt", at=t_sha, min_co_changes=1)
    locs_t = _result_locators(res_t)
    assert "src/legacy.py::price_order" in locs_t
    assert all("pricing.py" not in loc for loc in locs_t)


def test_case5_rewritten_entity_post_cutoff_hidden_at_t(tmp_path: Path) -> None:
    """Case 5: Signature/body rewrite after cutoff t must not alter source or churn at t."""
    repo = _init_repo(tmp_path / "rewrite_cutoff")
    t_sha = _commit(repo, {
        "src/math_ops.py": "def scale(x: int) -> int:\n    return x * 2\n",
    }, "c0: original scale(x)")
    _commit(repo, {
        "src/math_ops.py": (
            "def scale(x: float, factor: float = 3.5, clamp: bool = True) -> float:\n"
            "    val = x * factor\n"
            "    return min(val, 100.0) if clamp else val\n"
        ),
    }, "c1: post-cutoff full signature and body rewrite")
    _index(repo)

    ctx_t = api.context(str(repo), "scale", at=t_sha)
    assert ctx_t["status"] == "ok"
    pack = ctx_t["results"][0]
    src_text = pack["source"]["content"]
    assert "return x * 2" in src_text
    assert "factor: float" not in src_text
    assert pack["churn"]["signature_changes"] == 0


def test_case6_deleted_and_recreated_entity_tombstone_boundary(tmp_path: Path) -> None:
    """Case 6: Entity deleted at cutoff t and recreated at t+1 must appear dead (removed) at t."""
    repo = _init_repo(tmp_path / "tombstone_boundary")
    c0 = _commit(repo, {
        "src/mod.py": "def keep():\n    return 1\n\ndef ephemeral():\n    return 42\n",
    }, "c0: birth of ephemeral")
    c1 = _commit(repo, {
        "src/mod.py": "def keep():\n    return 2\n\ndef ephemeral():\n    return 43\n",
    }, "c1: co-change keep + ephemeral")
    t_deleted = _commit(repo, {
        "src/mod.py": "def keep():\n    return 3\n",
    }, "c2: delete ephemeral at cutoff t")
    # Post-cutoff recreation of a function with the same name
    _commit(repo, {
        "src/mod.py": "def keep():\n    return 4\n\ndef ephemeral():\n    return 999\n",
    }, "c3: post-cutoff recreation of ephemeral")
    _index(repo)

    # At c1 (before deletion): ephemeral is live and coupled to keep.
    res_c1 = api.related(str(repo), "keep", at=c1, min_co_changes=1)
    assert "src/mod.py::ephemeral" in _result_locators(res_c1)

    # At t_deleted: ephemeral is dead, so default include_removed=False MUST NOT return it,
    # proving post-cutoff recreation at c3 did not resurrect it across the tombstone boundary!
    res_t = api.related(str(repo), "keep", at=t_deleted, min_co_changes=1, include_removed=False)
    assert "src/mod.py::ephemeral" not in _result_locators(res_t)
    assert c0 != t_deleted


def test_case7_cherry_pick_after_cutoff_does_not_leak(tmp_path: Path) -> None:
    """Case 7: A commit cherry-picked onto main after cutoff t must not leak into queries at t."""
    repo = _init_repo(tmp_path / "cherry_pick")
    _commit(repo, {
        "src/cache.py": "def get_key(k):\n    return k\n",
        "src/metrics.py": "def record_hit():\n    return 1\n",
    }, "c0: initial")
    t_sha = _commit(repo, {
        "src/cache.py": "def get_key(k):\n    return k.strip()\n",
    }, "c1: cutoff on main")

    # Create a fix commit on hotfix branch and cherry-pick it onto main AFTER cutoff t.
    _git(repo, "checkout", "-b", "hotfix", "HEAD~1")
    cp_sha = _commit(repo, {
        "src/cache.py": "def get_key(k):\n    return k.lower()\n",
        "src/metrics.py": "def record_hit():\n    return 2\n",
    }, "hotfix: co-change cache + metrics")

    _git(repo, "checkout", "main")
    _git(repo, "cherry-pick", "-X", "theirs", cp_sha)
    _index(repo)

    res_t = api.related(str(repo), "get_key", at=t_sha, min_co_changes=1)
    assert "src/metrics.py::record_hit" not in _result_locators(res_t)

    res_head = api.related(str(repo), "get_key", min_co_changes=1)
    assert "src/metrics.py::record_hit" in _result_locators(res_head)


def test_case8_shallow_clone_honest_partial_coverage(tmp_path: Path) -> None:
    """Case 8: Shallow clones report honest boundary='shallow' and never invent pre-boundary history."""
    origin = _init_repo(tmp_path / "origin")
    _commit(origin, {
        "src/a.py": "def fa():\n    return 1\n",
        "src/b.py": "def fb():\n    return 1\n",
    }, "c0: ancient root")
    _commit(origin, {
        "src/a.py": "def fa():\n    return 2\n",
        "src/b.py": "def fb():\n    return 2\n",
    }, "c1: ancient co-change excluded by shallow depth")
    _commit(origin, {
        "src/a.py": "def fa():\n    return 3\n",
    }, "c2: shallow anchor")
    _commit(origin, {
        "src/a.py": "def fa():\n    return 4\n",
    }, "c3: shallow tip")

    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth", "2", origin.as_uri(), str(shallow)],
        capture_output=True,
        text=True,
        check=True,
    )
    _index(shallow)

    with CommittedRepo(shallow) as crepo, open_index(crepo) as session:
        assert session.context.boundary == "shallow"

    # c1 is outside the shallow clone boundary, so fa must NOT hallucinate coupling to fb.
    res = api.related(str(shallow), "fa", min_co_changes=1)
    assert res["status"] == "ok"
    assert "src/b.py::fb" not in _result_locators(res)
    assert res["analysis"]["commits_analyzed"] == 1


def test_case9_sparse_history_zero_hallucinated_coupling(tmp_path: Path) -> None:
    """Case 9: Repositories with sparse/single-commit history emit zero hallucinated couplings."""
    repo = _init_repo(tmp_path / "sparse_repo")
    _commit(repo, {
        "src/alpha.py": "def alpha():\n    return 'a'\n",
        "src/beta.py": "def beta():\n    return 'b'\n",
    }, "c0: single anchor commit")
    _index(repo)

    res = api.related(str(repo), "alpha", min_co_changes=1)
    assert res["status"] == "ok"
    assert res["target"]["support"] == 0
    assert res["results"] == []
    assert res["analysis"]["commits_analyzed"] == 0
