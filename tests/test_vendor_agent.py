from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from contractsentinel.agent.investigate import (
    DRY_RUN,
    ISSUE,
    PULL_REQUEST,
    SKIPPED,
    InvestigationSettings,
    investigate_vendor_run,
    verify_vendor_fix,
)
from contractsentinel.agent.tools import ToolBox
from contractsentinel.contract import load_contract
from contractsentinel.llm.scripted import ScriptedLLMClient, tool_response
from contractsentinel.vendors.generator import generate, new_product_for
from contractsentinel.vendors.pipeline import run_vendors
from contractsentinel.vendors.registry import load_registry
from contractsentinel.vendors.templates import load_templates

from conftest import FakeGitHub, git


def _new_product() -> str:
    """A product line the repository's contract does not accept yet."""
    contract = load_contract(Path(__file__).resolve().parents[1] / "contracts" / "commission_statement.yaml")
    return new_product_for(contract.field("product_line").allowed)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def vendor_repo(tmp_path):
    """A git repo (with a bare origin) holding templates, a generated registry and the
    commission contract, plus a finished multi-vendor run with every scenario injected."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Dev")
    git(repo, "config", "user.email", "dev@example.com")
    shutil.copytree(ROOT / "vendors" / "templates", repo / "vendors" / "templates")
    (repo / "contracts").mkdir()
    shutil.copy(ROOT / "contracts" / "commission_statement.yaml", repo / "contracts")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (repo / ".gitignore").write_text("__pycache__/\n")

    templates = load_templates(repo / "vendors" / "templates")
    truth = generate(
        templates,
        tmp_path / "landing",
        repo / "vendors" / "registry.csv",
        repo / "contracts" / "reference" / "agent_roster.csv",
        vendors=60,
        seed=3, new_product=_new_product())
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Initial")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "-u", "origin", "main")

    contract = load_contract(repo / "contracts" / "commission_statement.yaml")
    vendors = load_registry(repo / "vendors" / "registry.csv", templates)
    runs = tmp_path / "runs"
    run_vendors(tmp_path / "landing", "2026-11", vendors, contract, runs)
    renamed = sorted(v for v, ev in truth["injected"].items() if ev[0]["scenario"] == "column_renamed")
    return SimpleNamespace(repo=repo, runs=runs, contract=contract, truth=truth, renamed=renamed)


def _settings(env, dry_run=False):
    return InvestigationSettings(
        repo_root=env.repo,
        contract=env.contract,
        dry_run=dry_run,
        test_runner=lambda root: (True, "ok"),
    )


def test_vendor_tools_are_offered_and_mask_sensitive_values(vendor_repo):
    vid = vendor_repo.renamed[0]
    box = ToolBox(vendor_repo.repo, vendor_repo.runs / f"{vid}_2026-11", vendor_repo.contract)
    names = {spec.name for spec in box.specs()}
    assert {"get_vendor_config", "get_cross_vendor_impact", "get_vendor_history", "preview_source_file"} <= names

    config = json.loads(box.call("get_vendor_config", {}))
    assert config["template_id"] == "csv_legacy_us"
    assert config["columns"]["agent_npn"] == "Agent NPN"

    impact = json.loads(box.call("get_cross_vendor_impact", {}))
    missing = next(r for r in impact["rules"] if r["rule_id"].endswith("agent_npn.missing_column"))
    assert missing["vendors_failing"] == len(vendor_repo.renamed)

    preview = box.call("preview_source_file", {"rows": 3})
    assert "Producer NPN" in preview
    assert "99-9999999" in preview  # the agency EIN column is masked

    assert "not part of this incident" in box.call("get_vendor_history", {"vendor_id": "V9999"})


def test_orders_batches_do_not_get_vendor_tools(incident_env, contract):
    box = ToolBox(incident_env.repo, incident_env.batch_dir, contract)
    assert "get_vendor_config" not in {s.name for s in box.specs()}


def test_vendor_run_groups_widespread_rules_and_onboards_new_vendors(vendor_repo):
    results = investigate_vendor_run(vendor_repo.runs, _settings(vendor_repo, dry_run=True), None, None, max_incidents=100)
    by_id = {r.batch_id: r for r in results}

    group = by_id["group-product_line.allowed_values"]
    assert group.action == DRY_RUN
    assert group.title.startswith("Cross-vendor incident: commission_statement.product_line.allowed_values")

    onboarding = by_id["V0061_2026-11"]
    assert onboarding.title == "New vendor needs onboarding: V0061"
    assert "Closest template: `csv_standard`" in onboarding.body

    covered = [r for r in results if r.action == SKIPPED and "cross-vendor" in " ".join(r.notes)]
    assert covered, "vendors whose only failure is the widespread rule are not investigated again"
    for vid in vendor_repo.renamed:
        assert by_id[f"{vid}_2026-11"].action == DRY_RUN


def test_verify_vendor_fix_needs_the_override_to_work(vendor_repo):
    vid = vendor_repo.renamed[0]
    batch = vendor_repo.runs / f"{vid}_2026-11"
    summary = json.loads((batch / "summary.json").read_text())
    violations = json.loads((batch / "violations.json").read_text())

    ok, note = verify_vendor_fix(vendor_repo.repo, summary, violations, "commission_statement")
    assert not ok and vid in note

    override = vendor_repo.repo / "vendors" / "overrides" / f"{vid}.yaml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text("columns:\n  agent_npn: Producer NPN\n")
    ok, note = verify_vendor_fix(vendor_repo.repo, summary, violations, "commission_statement")
    assert ok, note


def _submit(vid, column):
    return tool_response(
        "submit_incident_report",
        {
            "root_cause": "vendor_schema_drift",
            "confidence": "high",
            "summary": "The vendor renamed Agent NPN to Producer NPN.",
            "evidence": ["preview_source_file shows a Producer NPN column and no Agent NPN column"],
            "impact": "The whole statement was blocked.",
            "recommended_actions": ["Map agent_npn to the new column for this vendor"],
            "fix": {
                "summary": "Map agent_npn to Producer NPN for this vendor.",
                "edits": [{"path": f"vendors/overrides/{vid}.yaml", "old": "",
                           "new": f"columns:\n  agent_npn: {column}\n"}],
            },
        },
        call_id="submit",
    )


def test_working_vendor_fix_becomes_a_pull_request(vendor_repo):
    vid = vendor_repo.renamed[0]
    llm = ScriptedLLMClient([tool_response("get_cross_vendor_impact", {}), _submit(vid, "Producer NPN")])
    gh = FakeGitHub()
    results = investigate_vendor_run(vendor_repo.runs, _settings(vendor_repo), llm, gh, only_batch=f"{vid}_2026-11")
    assert [r.action for r in results] == [PULL_REQUEST]
    assert gh.prs[0]["head"].startswith(f"sentinel/fix-{vid}_2026-11")
    assert "the incident's rules now pass" in gh.prs[0]["body"]
    pushed = git(vendor_repo.repo, "ls-remote", "--heads", "origin")
    assert f"sentinel/fix-{vid}_2026-11" in pushed


def test_vendor_fix_that_does_not_fix_the_data_is_not_published(vendor_repo):
    vid = vendor_repo.renamed[0]
    llm = ScriptedLLMClient([_submit(vid, "Wrong Column")])
    gh = FakeGitHub()
    results = investigate_vendor_run(vendor_repo.runs, _settings(vendor_repo), llm, gh, only_batch=f"{vid}_2026-11")
    assert [r.action for r in results] == [ISSUE]
    assert not gh.prs
    assert "did not fix the vendor data" in gh.issues[0]["body"]
