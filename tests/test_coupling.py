"""Tests for WI-15: Cross-Language Temporal Co-Change & Blast-Radius Engine."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from gita import api
from gita.cli import main
from gita.index import coupling
from gita.mcp import tools as mcp_tools


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str | None], message: str) -> str:
    for rel, content in files.items():
        path = repo / rel
        if content is None:
            if path.exists():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _run_cli(repo: Path, *args: str) -> tuple[int, str]:
    buf = io.StringIO()
    code = main(["-C", str(repo), *args], out=buf)
    return code, buf.getvalue()


@pytest.fixture
def coupled_repo(tmp_path: Path):
    """Build a multi-language repo with deterministic co-change history.

    Commits:
      c0 (anchor): initial billing.py, client.ts, TaxService.cs, test_billing.py, unrelated.py
      c1: calc_tax (py) + renderTax (ts) + test_calc_tax (py)
      c2: calc_tax (py) + renderTax (ts) + test_calc_tax (py) + ComputeTax (cs)
      c3: calc_tax (py) + renderTax (ts)
      c4: calc_tax (py) alone (so support_a = 4, co(renderTax)=3, co(test)=2, co(cs)=1)
      c5: bulk formatting commit touching calc_tax + 12 unrelated helpers (filtered by max_commit_entities=10)
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")

    c0 = _commit(repo, {
        "src/billing.py": (
            "def calc_tax(amount: float) -> float:\n"
            "    return amount * 0.10\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 1\n"
        ),
        "web/client.ts": (
            "export function renderTax(value: number): string {\n"
            "  return `$${value.toFixed(2)}`;\n"
            "}\n"
        ),
        "service/TaxService.cs": (
            "public class TaxService {\n"
            "    public double ComputeTax(double amount) {\n"
            "        return amount * 0.10;\n"
            "    }\n"
            "}\n"
        ),
        "tests/test_billing.py": (
            "def test_calc_tax():\n"
            "    assert 10 == 10\n"
        ),
        "src/unrelated.py": "\n".join(
            f"def f_{i}(x):\n    return x + {i}\n" for i in range(12)
        ),
    }, "initial")

    c1 = _commit(repo, {
        "src/billing.py": (
            "def calc_tax(amount: float) -> float:\n"
            "    return round(amount * 0.11, 2)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 1\n"
        ),
        "web/client.ts": (
            "export function renderTax(value: number): string {\n"
            "  return `USD ${value.toFixed(2)}`;\n"
            "}\n"
        ),
        "tests/test_billing.py": (
            "def test_calc_tax():\n"
            "    assert round(10 * 0.11, 2) == 1.1\n"
        ),
    }, "c1: tax rate 11%")

    c2 = _commit(repo, {
        "src/billing.py": (
            "def calc_tax(amount: float) -> float:\n"
            "    return round(amount * 0.12, 2)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 1\n"
        ),
        "web/client.ts": (
            "export function renderTax(value: number): string {\n"
            "  return `Tax: ${value.toFixed(2)}`;\n"
            "}\n"
        ),
        "service/TaxService.cs": (
            "public class TaxService {\n"
            "    public double ComputeTax(double amount) {\n"
            "        return amount * 0.12;\n"
            "    }\n"
            "}\n"
        ),
        "tests/test_billing.py": (
            "def test_calc_tax():\n"
            "    assert round(10 * 0.12, 2) == 1.2\n"
        ),
    }, "c2: tax rate 12% + C# service")

    c3 = _commit(repo, {
        "src/billing.py": (
            "def calc_tax(amount: float) -> float:\n"
            "    return round(amount * 0.13, 2)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 1\n"
        ),
        "web/client.ts": (
            "export function renderTax(value: number): string {\n"
            "  return `Total tax: ${value.toFixed(2)}`;\n"
            "}\n"
        ),
    }, "c3: tax rate 13%")

    c4 = _commit(repo, {
        "src/billing.py": (
            "def calc_tax(amount: float) -> float:\n"
            "    if amount <= 0:\n"
            "        return 0.0\n"
            "    return round(amount * 0.13, 2)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 1\n"
        ),
    }, "c4: guard zero amount")

    # Bulk commit touching calc_tax + 12 unrelated functions
    c5 = _commit(repo, {
        "src/billing.py": (
            "def calc_tax(amount: float) -> float:\n"
            "    if amount <= 0:\n"
            "        return 0.0\n"
            "    return round(amount * 0.13, 3)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 2\n"
        ),
        "src/unrelated.py": "\n".join(
            f"def f_{i}(x):\n    return x + {i + 100}\n" for i in range(12)
        ),
    }, "c5: bulk reformat touching 14 entities")

    code, out = _run_cli(repo, "index")
    assert code == 0, out
    return repo, {"c0": c0, "c1": c1, "c2": c2, "c3": c3, "c4": c4, "c5": c5}


class TestCategoryClassification:
    def test_classifies_tests_configs_docs_and_code(self):
        assert coupling.classify_category("tests/test_billing.py", "function") == "test"
        assert coupling.classify_category("Services/DealServiceTests.cs", "method") == "test"
        assert coupling.classify_category("src/Deal.Tests/Foo.cs", "class") == "test"
        assert coupling.classify_category("web/tax.test.ts", "function") == "test"
        assert coupling.classify_category("config/settings.json", "object") == "config"
        assert coupling.classify_category("arm/ARMTemplateForFactory.json", "section") == "config"
        assert coupling.classify_category(".pipelines/deploy.yml", "section") == "config"
        assert coupling.classify_category("docs/ARCHITECTURE.md", "section") == "doc"
        assert coupling.classify_category("src/billing.py", "function") == "code"


class TestRelatedEntities:
    def test_cross_language_coupling_and_bulk_commit_filtering(self, coupled_repo):
        repo, shas = coupled_repo
        res = api.related(str(repo), "calc_tax", max_commit_entities=10)

        assert res["status"] == "ok"
        assert res["error"] is None
        assert res["target"]["locator"] == "src/billing.py::calc_tax"
        assert res["target"]["support"] == 4  # c1, c2, c3, c4 (c5 skipped as bulk!)

        analysis = res["analysis"]
        assert analysis["kind"] == "historical_co_change"
        assert analysis["excluded_bulk_commits"] == 1
        assert analysis["max_commit_entities"] == 10

        by_loc = {item["locator"]: item for item in res["results"]}
        assert "web/client.ts::renderTax" in by_loc
        assert "tests/test_billing.py::test_calc_tax" in by_loc
        assert "service/TaxService.cs::TaxService::ComputeTax" in by_loc
        # Bulk commit entities must NOT leak in
        assert "src/unrelated.py::f_0" not in by_loc
        assert "src/billing.py::helper_unused" not in by_loc

        ts_item = by_loc["web/client.ts::renderTax"]
        assert ts_item["co_change_count"] == 3
        assert ts_item["support_a"] == 4
        assert ts_item["support_b"] == 3
        assert ts_item["confidence"] == pytest.approx(0.75, abs=1e-4)
        assert ts_item["cross_file"] is True
        assert ts_item["cross_language"] is True
        assert ts_item["category"] == "code"
        assert ts_item["live"] is True
        assert set(ts_item["commits"]) == {shas["c1"], shas["c2"], shas["c3"]}

        test_item = by_loc["tests/test_billing.py::test_calc_tax"]
        assert test_item["category"] == "test"
        assert test_item["co_change_count"] == 2
        assert test_item["confidence"] == pytest.approx(0.5, abs=1e-4)

        cs_item = by_loc["service/TaxService.cs::TaxService::ComputeTax"]
        assert cs_item["cross_language"] is True
        assert cs_item["co_change_count"] == 1
        assert cs_item["commits"] == [shas["c2"]]

        # Ranked by confidence descending -> renderTax (0.75) > test_calc_tax (0.50) > ComputeTax (0.25)
        locators = [item["locator"] for item in res["results"]]
        assert locators[:3] == [
            "web/client.ts::renderTax",
            "tests/test_billing.py::test_calc_tax",
            "service/TaxService.cs::TaxService::ComputeTax",
        ]

    def test_thresholds_filter_results(self, coupled_repo):
        repo, _ = coupled_repo
        res = api.related(
            str(repo), "calc_tax",
            min_co_changes=2, min_confidence=0.6, max_commit_entities=10,
        )
        assert [item["locator"] for item in res["results"]] == ["web/client.ts::renderTax"]

    def test_survives_rename_via_persistent_eid(self, coupled_repo):
        repo, _ = coupled_repo
        # Rename renderTax -> formatTaxLabel without touching calc_tax
        _commit(repo, {
            "web/client.ts": (
                "export function formatTaxLabel(value: number): string {\n"
                "  return `Total tax: ${value.toFixed(2)}`;\n"
                "}\n"
            ),
        }, "c6: rename renderTax -> formatTaxLabel")
        code, out = _run_cli(repo, "index")
        assert code == 0, out

        res = api.related(str(repo), "calc_tax", max_commit_entities=10)
        by_loc = {item["locator"]: item for item in res["results"]}
        # Current renamed name must appear with all 3 historical co-changes preserved!
        assert "web/client.ts::formatTaxLabel" in by_loc
        assert "web/client.ts::renderTax" not in by_loc
        assert by_loc["web/client.ts::formatTaxLabel"]["co_change_count"] == 3

    def test_excludes_removed_entities_by_default_and_can_include_them(self, coupled_repo):
        repo, _ = coupled_repo
        _commit(repo, {"service/TaxService.cs": None}, "c6: drop TaxService.cs")
        code, out = _run_cli(repo, "index")
        assert code == 0, out

        default_res = api.related(str(repo), "calc_tax", max_commit_entities=10)
        assert all(
            item["locator"] != "service/TaxService.cs::TaxService::ComputeTax"
            for item in default_res["results"]
        )

        with_removed = api.related(
            str(repo), "calc_tax", max_commit_entities=10, include_removed=True,
        )
        removed_items = [
            item for item in with_removed["results"]
            if item["locator"] == "service/TaxService.cs::TaxService::ComputeTax"
        ]
        assert len(removed_items) == 1
        assert removed_items[0]["live"] is False

    def test_cosmetic_only_commits_do_not_create_coupling(self, tmp_path: Path):
        repo = tmp_path / "cosmetic"
        repo.mkdir()
        _git(repo, "init")
        _commit(repo, {
            "a.py": "def alpha(x):\n    return x + 1\n",
            "b.py": "def beta(y):\n    return y + 2\n",
        }, "init")
        # Material edit to alpha, whitespace/comment-only edit to beta
        _commit(repo, {
            "a.py": "def alpha(x):\n    return x + 10\n",
            "b.py": "def beta(y):\n    # cosmetic comment\n    return y + 2\n",
        }, "cosmetic beta")
        _commit(repo, {
            "a.py": "def alpha(x):\n    return x + 20\n",
            "b.py": "def beta(y):\n    # another cosmetic comment\n    return y + 2\n",
        }, "cosmetic beta 2")
        code, out = _run_cli(repo, "index")
        assert code == 0, out

        res = api.related(str(repo), "alpha")
        assert res["status"] == "ok"
        assert res["results"] == []

    def test_ambiguous_and_missing_entity_refuse_without_guessing(self, tmp_path: Path):
        repo = tmp_path / "ambig"
        repo.mkdir()
        _git(repo, "init")
        _commit(repo, {
            "a.py": "def dup():\n    return 1\n",
            "b.py": "def dup():\n    return 2\n",
        }, "init")
        code, out = _run_cli(repo, "index")
        assert code == 0, out

        amb = api.related(str(repo), "dup")
        assert amb["status"] == "ambiguous"
        assert amb["error"]["code"] == "ambiguous"
        assert len(amb["results"]) == 2

        missing = api.related(str(repo), "does_not_exist")
        assert missing["status"] == "not_found"
        assert missing["error"]["code"] == "not_found"


class TestImpactAnalysis:
    def test_worktree_impact_surfaces_unedited_coupled_targets(self, coupled_repo):
        repo, _ = coupled_repo
        # Clean worktree -> 0 changed entities, 0 impact alerts
        clean = api.impact(str(repo), max_commit_entities=10)
        assert clean["status"] == "ok"
        assert clean["changed_entities"]["total"] == 0
        assert clean["changed_entities"]["entities"] == []
        assert clean["results"] == []
        assert clean["coverage"]["working_tree"] == "included"

        # Edit ONLY calc_tax in the working tree (uncommitted)
        (repo / "src/billing.py").write_text(
            "def calc_tax(amount: float) -> float:\n"
            "    if amount <= 0:\n"
            "        return 0.0\n"
            "    return round(amount * 0.15, 2)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 2\n",
            encoding="utf-8",
        )
        res = api.impact(str(repo), max_commit_entities=10)
        assert res["status"] == "ok"
        assert res["range"]["head"] == "working_tree"
        assert res["coverage"]["working_tree"] == "included"
        assert [c["locator"] for c in res["changed_entities"]["entities"]] == ["src/billing.py::calc_tax"]

        locators = [item["locator"] for item in res["results"]]
        assert "web/client.ts::renderTax" in locators
        assert "tests/test_billing.py::test_calc_tax" in locators
        # ComputeTax only co-changed once (< default min_co_changes=2)
        assert "service/TaxService.cs::TaxService::ComputeTax" not in locators
        # Each hit cites its trigger and explicit historical caveat
        top = res["results"][0]
        assert top["locator"] == "web/client.ts::renderTax"
        assert top["triggers"][0]["locator"] == "src/billing.py::calc_tax"
        assert "check if an update is needed" in top["reason"]
        assert res["analysis"]["kind"] == "historical_co_change"

        # Now ALSO edit renderTax in the working tree -> disappears from impact!
        (repo / "web/client.ts").write_text(
            "export function renderTax(value: number): string {\n"
            "  return `Tax 15%: ${value.toFixed(2)}`;\n"
            "}\n",
            encoding="utf-8",
        )
        res2 = api.impact(str(repo), max_commit_entities=10)
        locators2 = [item["locator"] for item in res2["results"]]
        assert "web/client.ts::renderTax" not in locators2
        assert "tests/test_billing.py::test_calc_tax" in locators2

    def test_committed_range_impact_is_strictly_leakage_free(self, coupled_repo):
        repo, shas = coupled_repo
        # Add c6 editing ONLY calc_tax, then c7 adding a NEW future pair (calc_tax + helper_unused)
        c6 = _commit(repo, {
            "src/billing.py": (
                "def calc_tax(amount: float) -> float:\n"
                "    return round(amount * 0.14, 2)\n\n"
                "def helper_unused(x: int) -> int:\n"
                "    return x + 2\n"
            ),
        }, "c6: partial PR touching only calc_tax")
        # Future commits c7 & c8 couple calc_tax with helper_unused AFTER c6!
        for step in (1, 2, 3):
            _commit(repo, {
                "src/billing.py": (
                    f"def calc_tax(amount: float) -> float:\n"
                    f"    return round(amount * 0.{14 + step}, 2)\n\n"
                    f"def helper_unused(x: int) -> int:\n"
                    f"    return x + {2 + step}\n"
                ),
            }, f"future coupling {step}")
        code, out = _run_cli(repo, "index")
        assert code == 0, out

        # Evaluate impact on c5..c6: history cutoff MUST be <= c5, so future c7..c9
        # coupling with helper_unused MUST NOT leak into c5..c6!
        res = api.impact(str(repo), base=shas["c5"], head=c6, max_commit_entities=10)
        assert res["status"] == "ok"
        assert res["coverage"]["working_tree"] == "out_of_scope"
        assert res["analysis"]["history_cutoff"] == shas["c5"]
        locators = [item["locator"] for item in res["results"]]
        assert "web/client.ts::renderTax" in locators
        assert "tests/test_billing.py::test_calc_tax" in locators
        assert "src/billing.py::helper_unused" not in locators

        # Verify LEFT...RIGHT merge-base shorthand works via CLI and API
        dot3 = api.impact(str(repo), base=f"{shas['c5']}...{c6}", max_commit_entities=10)
        assert dot3["status"] == "ok"
        assert [item["locator"] for item in dot3["results"]] == locators

        # Verify changed_history surfaces pre-PR commits for changed entities and excludes c6 itself
        history_entries = res.get("changed_history") or []
        assert history_entries
        billing_hist = [h for h in history_entries if h["locator"] == "src/billing.py::calc_tax"]
        assert len(billing_hist) == 1
        assert billing_hist[0]["prior_commits"] >= 1
        returned_shas = [c["sha"] for c in billing_hist[0]["commits"]]
        assert c6[:8] not in returned_shas

    def test_anonymous_react_callback_churn_does_not_bloat_commits_or_pollute_results(self, tmp_path):
        repo = tmp_path / "tsx_enterprise"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test")
        _git(repo, "config", "user.email", "test@example.com")

        def _tsx(version: int) -> str:
            hooks = "\n".join(
                f"  const v{i} = useMemo(() => items.map((x) => x + {version + i}), [items]);"
                for i in range(12)
            )
            return (
                "export function TriageTab(items: number[]) {\n"
                f"{hooks}\n"
                f"  return {version};\n"
                "}\n"
            )

        def _cs(version: int) -> str:
            return (
                "public class TriageService {\n"
                f"    public int GetRecords() {{ return {version}; }}\n"
                "}\n"
            )

        c0 = _commit(repo, {"web/TriageTab.tsx": _tsx(0), "api/TriageService.cs": _cs(0)}, "c0")
        c1 = _commit(repo, {"web/TriageTab.tsx": _tsx(1), "api/TriageService.cs": _cs(1)}, "c1")
        c2 = _commit(repo, {"web/TriageTab.tsx": _tsx(2), "api/TriageService.cs": _cs(2)}, "c2")
        c3 = _commit(repo, {"web/TriageTab.tsx": _tsx(3)}, "c3: frontend only")

        code, out = _run_cli(repo, "index")
        assert code == 0, out

        # Tight max_commit_entities=5 must NOT treat 2-file TSX commits as bulk commits
        rel = api.related(str(repo), "web/TriageTab.tsx::TriageTab", max_commit_entities=5)
        assert rel["status"] == "ok"
        assert rel["analysis"]["excluded_bulk_commits"] == 0
        locators = [item["locator"] for item in rel["results"]]
        assert "api/TriageService.cs::TriageService::GetRecords" in locators
        assert all("(fn)" not in loc and "<anonymous>" not in loc for loc in locators)

        # Impact on c2..c3 (only TriageTab edited) must predict TriageService::GetRecords
        # and report only TriageTab in changed_entities (no useMemo(fn) noise)
        imp = api.impact(str(repo), base=c2, head=c3, max_commit_entities=5)
        assert imp["status"] == "ok"
        assert [c["locator"] for c in imp["changed_entities"]["entities"]] == ["web/TriageTab.tsx::TriageTab"]
        assert [item["locator"] for item in imp["results"]] == ["api/TriageService.cs::TriageService::GetRecords"]
        assert c0 and c1  # keep commits referenced


class TestCLIAndMCP:
    def test_cli_related_and_impact_text_and_json(self, coupled_repo):
        repo, _ = coupled_repo
        code, text = _run_cli(repo, "related", "calc_tax", "--max-commit-entities", "10")
        assert code == 0, text
        assert "related: ok" in text
        assert "target src/billing.py::calc_tax" in text
        assert "web/client.ts::renderTax" in text
        assert "tests/test_billing.py::test_calc_tax" in text

        code, raw = _run_cli(repo, "related", "calc_tax", "--max-commit-entities", "10", "--json")
        assert code == 0, raw
        payload = json.loads(raw)
        assert payload["command"] == "related"
        assert payload["status"] == "ok"
        assert payload["analysis"]["kind"] == "historical_co_change"
        assert "boundary" not in payload  # compact by default

        code, raw_v = _run_cli(
            repo, "related", "calc_tax", "--max-commit-entities", "10", "--json", "--verbose",
        )
        assert code == 0, raw_v
        assert "boundary" in json.loads(raw_v)

        # Dirty worktree impact via CLI
        (repo / "src/billing.py").write_text(
            "def calc_tax(amount: float) -> float:\n"
            "    return round(amount * 0.19, 2)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 2\n",
            encoding="utf-8",
        )
        code, imp_text = _run_cli(repo, "impact", "--max-commit-entities", "10")
        assert code == 0, imp_text
        assert "impact: ok" in imp_text
        assert "working tree included" in imp_text
        assert "web/client.ts::renderTax" in imp_text

        code, imp_json = _run_cli(repo, "impact", "--max-commit-entities", "10", "--json")
        assert code == 0, imp_json
        imp_payload = json.loads(imp_json)
        assert imp_payload["command"] == "impact"
        assert imp_payload["results"][0]["locator"] == "web/client.ts::renderTax"

    def test_cli_rejects_invalid_options(self, coupled_repo):
        repo, _ = coupled_repo
        code, out = _run_cli(repo, "impact", "--at", "HEAD", "--json")
        assert code == 2
        assert json.loads(out)["error"]["code"] == "invalid_options"

        code, out = _run_cli(repo, "related", "calc_tax", "--min-confidence", "1.5", "--json")
        assert code == 2
        assert json.loads(out)["error"]["code"] == "invalid_options"

    def test_mcp_tools_registered_and_functional(self, coupled_repo):
        repo, _ = coupled_repo
        assert "gita_related" in mcp_tools.TOOLS
        assert "gita_impact" in mcp_tools.TOOLS

        rel = mcp_tools.related_tool(str(repo), "calc_tax", max_commit_entities=10)
        assert rel["status"] == "ok"
        assert rel["results"][0]["locator"] == "web/client.ts::renderTax"

        (repo / "src/billing.py").write_text(
            "def calc_tax(amount: float) -> float:\n"
            "    return round(amount * 0.21, 2)\n\n"
            "def helper_unused(x: int) -> int:\n"
            "    return x + 2\n",
            encoding="utf-8",
        )
        imp = mcp_tools.impact_tool(str(repo), max_commit_entities=10)
        assert imp["status"] == "ok"
        assert imp["results"][0]["locator"] == "web/client.ts::renderTax"

    def test_impact_relax_if_empty_surfaces_single_co_change_when_strict_is_empty(self, coupled_repo):
        repo, _ = coupled_repo
        # TaxService::ComputeTax only co-changed once with calc_tax & renderTax (c2).
        # Modifying ComputeTax alone has 0 results at min_co_changes=2, so relax_if_empty=True
        # should fall back to 1 co-change and annotate analysis["relaxed_min_co_changes"].
        (repo / "service/TaxService.cs").write_text(
            "public class TaxService {\n"
            "  public double ComputeTax(double amount) { return amount * 0.25; }\n"
            "}\n",
            encoding="utf-8",
        )
        strict = api.impact(str(repo), max_commit_entities=10, min_co_changes=2, relax_if_empty=False)
        assert strict["status"] == "ok"
        assert strict["results"] == []

        relaxed = api.impact(str(repo), max_commit_entities=10, min_co_changes=2, relax_if_empty=True)
        assert relaxed["status"] == "ok"
        assert relaxed["analysis"].get("relaxed_min_co_changes") is True
        locs = {r["locator"] for r in relaxed["results"]}
        assert "src/billing.py::calc_tax" in locs

