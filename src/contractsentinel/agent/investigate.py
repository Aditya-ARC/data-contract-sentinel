"""Orchestrates one incident: investigate, validate any fix, then open a PR or an Issue.

Order of preference:
  1. Pull request, when the agent proposed a fix that passed validation and the
     full test suite on a throwaway branch.
  2. Issue, in every other case (source defects, no fix, rejected fix, failing
     tests, no LLM, LLM errors).

The agent never merges. A human reviews every PR and every Issue.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from contractsentinel.agent.fixes import FixError, apply_fix, run_tests, touches_contract, validate_fix
from contractsentinel.agent.github import GitHubError
from contractsentinel.agent.loop import AgentConfig, investigate
from contractsentinel.agent.mask import mask_violations
from contractsentinel.agent.report import (
    INCIDENT_LABEL,
    ReportMeta,
    fingerprint,
    incident_marker,
    incident_title,
    render_body,
)
from contractsentinel.agent.schema import Analysis
from contractsentinel.agent.tools import ToolBox
from contractsentinel.contract import Contract
from contractsentinel.llm.base import LLMClient

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


def commit_identity() -> tuple[str, str]:
    """Name and email for fix commits: COMMIT_AUTHOR_NAME / COMMIT_AUTHOR_EMAIL when set
    (the repository owner, so fixes are attributed to them), otherwise the Actions bot."""
    name = os.environ.get("COMMIT_AUTHOR_NAME", "").strip() or BOT_NAME
    email = os.environ.get("COMMIT_AUTHOR_EMAIL", "").strip() or BOT_EMAIL
    return name, email

GIT_TIMEOUT_SECONDS = 120

SKIPPED = "skipped"
DUPLICATE = "duplicate"
ISSUE = "issue"
PULL_REQUEST = "pull_request"
DRY_RUN = "dry_run"


def recheck_in_repo(root: Path, contract_name: str, members: dict[str, str]) -> dict[str, list[str]]:
    """Run the repository's own code (as changed by the fix) on the incident's vendor files."""
    code = (
        "import json, sys; from contractsentinel.vendors.pipeline import recheck; "
        "print(json.dumps(recheck(sys.argv[1], sys.argv[2], json.loads(sys.argv[3]))))"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(root / "src"), env.get("PYTHONPATH", "")]).strip(os.pathsep)
    files = {vid: str(Path(src).resolve()) for vid, src in members.items()}
    result = subprocess.run(
        [sys.executable, "-c", code, str(root), str(root / "contracts" / f"{contract_name}.yaml"), json.dumps(files)],
        cwd=root, env=env, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS * 5,
    )
    if result.returncode != 0:
        raise GitFailure(f"recheck failed: {result.stderr.strip()[-300:]}")
    return json.loads(result.stdout.strip().splitlines()[-1])


def incident_members(summary: dict[str, Any], limit: int = 10) -> dict[str, str]:
    if summary.get("group"):
        return {m["vendor_id"]: m["source_file"] for m in summary["group"].get("members", [])[:limit]}
    vendor = summary.get("vendor") or {}
    if vendor.get("vendor_id"):
        return {vendor["vendor_id"]: summary.get("source_file", "")}
    return {}


def verify_vendor_fix(
    root: Path, summary: dict[str, Any], violations: dict[str, Any], contract_name: str
) -> tuple[bool, str]:
    """After a fix is applied: the incident's own error rules must be gone for its vendors."""
    members = {vid: src for vid, src in incident_members(summary).items() if src and Path(src).is_file()}
    if not members:
        return True, "No vendor source files were available to re-check."
    if summary.get("group"):
        targets = {summary["group"]["rule_id"]}
    else:
        targets = {v["rule_id"] for v in violations.get("violations", []) if v.get("severity") == "error"}
    remaining = {vid: sorted(set(rules) & targets) for vid, rules in recheck_in_repo(root, contract_name, members).items()}
    still = {vid: rules for vid, rules in remaining.items() if rules}
    if still:
        return False, f"After the fix, these vendors still fail the incident's rules: {still}"
    return True, f"Re-ran {len(members)} vendor file(s) with the fix: the incident's rules now pass."


@dataclass
class InvestigationSettings:
    repo_root: Path
    contract: Contract
    dry_run: bool = False
    run_url: str | None = None
    agent_config: AgentConfig = field(default_factory=AgentConfig)
    test_runner: Callable[[Path], tuple[bool, str]] = run_tests
    vendor_verifier: Callable[[Path, dict[str, Any], dict[str, Any], str], tuple[bool, str]] = verify_vendor_fix


@dataclass
class IncidentResult:
    batch_id: str
    action: str
    title: str = ""
    body: str = ""
    url: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class FixAttempt:
    ok: bool
    notes: list[str]
    branch: str | None = None
    changed: list[str] = field(default_factory=list)


class GitFailure(Exception):
    pass


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
        env=env,
    )
    if check and result.returncode != 0:
        raise GitFailure(f"git {args[0]} failed: {result.stderr.strip()[:300]}")
    return result


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")[:60]


def build_brief(summary: dict[str, Any], violations_doc: dict[str, Any]) -> str:
    counts = summary["counts"]
    decision = summary["decision"]
    lines = []
    vendor = summary.get("vendor")
    if vendor:
        drift = vendor.get("drift") or {}
        lines += [
            f"Vendor: {vendor.get('vendor_id')} (template {vendor.get('template_id')}, tier {vendor.get('tier')}, "
            f"registered: {vendor.get('registered')})",
        ]
        if drift.get("detected"):
            lines.append(
                f"Source column drift: missing {drift.get('missing_columns')}, unexpected {drift.get('unexpected_columns')}"
            )
        if vendor.get("conversion_failures"):
            lines.append(f"Values that could not be converted, by field: {vendor['conversion_failures']}")
    group = summary.get("group")
    if group:
        lines += [
            f"Cross-vendor incident: rule {group['rule_id']} failed at {group['vendors_failing']} vendors "
            f"({group['signal']}), templates {group.get('templates')}.",
            "Samples below come from a few of those vendors.",
        ]
    lines += [
        f"Batch: {summary['batch_id']}",
        f"Status: {summary['status']} ({decision['action']}: {decision['reason']})",
        f"Rows: {counts['rows_total']} total, {counts['rows_loaded']} loaded, "
        f"{counts['rows_quarantined']} quarantined",
        f"Contract: {summary['contract']['name']} {summary['contract']['version']}",
        "Failed rules:",
    ]
    for v in violations_doc.get("violations", []):
        lines.append(f"- {v['rule_id']} ({v['severity']}) x{v['count']}: {v['description']}")
    lines.append("Investigate, then call submit_incident_report.")
    return "\n".join(lines)


def _attempt_fix(
    settings: InvestigationSettings,
    analysis: Analysis,
    batch_id: str,
    fp: str,
    summary: dict[str, Any] | None = None,
    violations: dict[str, Any] | None = None,
) -> FixAttempt:
    """Apply the fix on a throwaway branch, run the tests, and push only if they pass."""
    root = settings.repo_root
    fix = analysis.fix
    assert fix is not None

    if _git(root, "status", "--porcelain").stdout.strip():
        return FixAttempt(False, ["Fix not attempted: the working tree has uncommitted changes."])

    head = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    original = head if head != "HEAD" else _git(root, "rev-parse", "HEAD").stdout.strip()
    branch = f"sentinel/fix-{_slug(batch_id)}-{fp[:7]}"

    try:
        _git(root, "checkout", "-q", "-b", branch)
    except GitFailure as exc:
        return FixAttempt(False, [f"Fix not attempted: could not create branch ({exc})."])

    pushed = False
    try:
        changed = apply_fix(fix, root)
        passed, output = settings.test_runner(root)
        if not passed:
            return FixAttempt(
                False,
                [
                    "The proposed fix failed the test suite and was discarded.",
                    f"Test output (tail): `{output[-300:].replace('`', chr(39))}`",
                ],
            )
        verify_note = None
        if summary is not None and (summary.get("vendor") or summary.get("group")):
            ok, verify_note = settings.vendor_verifier(root, summary, violations or {}, settings.contract.name)
            if not ok:
                return FixAttempt(False, ["The proposed fix passed the tests but did not fix the vendor data.", verify_note])
        _git(root, "add", "--", *changed)
        author_name, author_email = commit_identity()
        _git(
            root,
            "-c", f"user.name={author_name}",
            "-c", f"user.email={author_email}",
            "commit", "-q",
            "-m", f"Fix data contract incident {batch_id}",
            "-m", fix.summary,
        )
        _git(root, "push", "-q", "origin", f"{branch}:{branch}")
        pushed = True
        return FixAttempt(True, [verify_note] if verify_note else [], branch=branch, changed=changed)
    except (FixError, GitFailure) as exc:
        return FixAttempt(False, [f"Fix not applied: {exc}"])
    finally:
        _git(root, "checkout", "-q", "-f", original, check=False)
        _git(root, "clean", "-fdq", check=False)
        if not pushed:
            _git(root, "branch", "-D", branch, check=False)


def investigate_batch(
    batch_dir: str | Path,
    settings: InvestigationSettings,
    llm: LLMClient | None,
    gh: Any | None,
) -> IncidentResult:
    batch_dir = Path(batch_dir)
    summary = json.loads((batch_dir / "summary.json").read_text(encoding="utf-8"))
    batch_id = summary["batch_id"]

    if not summary.get("needs_agent"):
        return IncidentResult(batch_id, SKIPPED, notes=["Batch passed the contract."])

    violations = json.loads((batch_dir / "violations.json").read_text(encoding="utf-8"))
    masked = mask_violations(violations, settings.contract)
    fp = fingerprint(masked)
    marker = incident_marker(batch_id, fp)

    live = gh is not None and not settings.dry_run
    if live:
        existing = gh.find_open_incident(marker, INCIDENT_LABEL)
        if existing:
            return IncidentResult(
                batch_id,
                DUPLICATE,
                url=existing.get("html_url"),
                notes=["An open incident already exists for this batch and rule set."],
            )

    meta = ReportMeta(llm_configured=llm is not None)
    analysis: Analysis | None = None
    if llm is not None:
        toolbox = ToolBox(settings.repo_root, batch_dir, settings.contract)
        outcome = investigate(llm, toolbox, build_brief(summary, masked), settings.agent_config)
        analysis = outcome.analysis
        meta.model = outcome.model
        meta.stop_reason = outcome.stop_reason
        meta.steps = outcome.steps
        meta.input_tokens = outcome.usage.input_tokens
        meta.output_tokens = outcome.usage.output_tokens
        meta.llm_error = outcome.error

    notes: list[str] = []
    attempt: FixAttempt | None = None
    if analysis is not None and analysis.fix is not None:
        problems = validate_fix(analysis.fix, analysis.root_cause, settings.repo_root)
        if problems:
            notes.append("The proposed fix was rejected: " + "; ".join(problems) + ".")
        elif settings.dry_run:
            notes.append("Dry run: the fix passed validation and would be tested, then opened as a PR.")
        elif gh is None:
            notes.append("No GitHub client configured, so the fix was not attempted.")
        else:
            attempt = _attempt_fix(settings, analysis, batch_id, fp, summary, violations)
            notes.extend(attempt.notes)

    title = incident_title(summary)

    if settings.dry_run:
        body = render_body(summary, masked, analysis, meta, marker, settings.run_url, notes)
        return IncidentResult(batch_id, DRY_RUN, title, body, notes=notes)

    assert gh is not None

    if attempt is not None and attempt.ok and analysis is not None and analysis.fix is not None:
        pr_notes = notes + [
            "Tests passed in the agent job before this PR was opened.",
            "A human must review before merging. The agent never merges.",
            "CI does not start automatically for PRs opened with the workflow token. "
            "Push an empty commit or close and reopen this PR to run it.",
        ]
        labels = [INCIDENT_LABEL, "needs-human-review"]
        if touches_contract(analysis.fix):
            labels.append("contract-change")
        body = render_body(summary, masked, analysis, meta, marker, settings.run_url, pr_notes)
        try:
            base = gh.default_branch()
            pr = gh.create_pull_request(
                f"Fix for data contract incident {batch_id}", body, attempt.branch, base, labels
            )
            return IncidentResult(batch_id, PULL_REQUEST, title, body, pr.get("html_url"), pr_notes)
        except GitHubError as exc:
            notes.append(
                f"The fix passed tests and was pushed to branch `{attempt.branch}`, but opening a PR "
                f"failed ({exc.message}). If this is a 403, enable Settings > Actions > General > "
                "Allow GitHub Actions to create and approve pull requests."
            )

    labels = [INCIDENT_LABEL]
    if analysis is not None:
        labels.append("root-cause:" + analysis.root_cause.replace("_", "-"))
    body = render_body(summary, masked, analysis, meta, marker, settings.run_url, notes)
    issue = gh.create_issue(title, body, labels)
    return IncidentResult(batch_id, ISSUE, title, body, issue.get("html_url"), notes)


def investigate_runs(
    runs_dir: str | Path,
    settings: InvestigationSettings,
    llm: LLMClient | None,
    gh: Any | None,
    only_batch: str | None = None,
) -> list[IncidentResult]:
    results = []
    for summary_path in sorted(Path(runs_dir).glob("*/summary.json")):
        batch_dir = summary_path.parent
        if only_batch and batch_dir.name != only_batch:
            continue
        results.append(investigate_batch(batch_dir, settings, llm, gh))
    return results


# ---- multi-vendor runs ----------------------------------------------------------------------

GROUP_SIGNALS = ("widespread", "template_wide")
MAX_GROUP_SAMPLE_VENDORS = 3


def build_group_incident(runs_dir: Path, rule: dict[str, Any], correlation: dict[str, Any]) -> Path:
    """Write summary.json and violations.json for one rule that failed at many vendors,
    so it is investigated once instead of once per vendor."""
    slug = _slug(rule["rule_id"].split(".", 1)[-1])
    out = runs_dir / "_run" / "groups" / slug
    out.mkdir(parents=True, exist_ok=True)
    members, samples, total_rows, total_bad = [], [], 0, 0
    contract_info = None
    for vid in rule["vendor_ids"]:
        vdir = next(iter(sorted(runs_dir.glob(f"{vid}_*"))), None)
        if vdir is None:
            continue
        summary = json.loads((vdir / "summary.json").read_text(encoding="utf-8"))
        violations = json.loads((vdir / "violations.json").read_text(encoding="utf-8"))
        contract_info = summary["contract"]
        members.append({"vendor_id": vid, "source_file": summary["source_file"],
                        "template_id": summary["vendor"]["template_id"]})
        total_rows += summary["counts"]["rows_total"]
        for v in violations["violations"]:
            if v["rule_id"] == rule["rule_id"]:
                total_bad += v["count"]
                if len(samples) < MAX_GROUP_SAMPLE_VENDORS * 3:
                    for s in v.get("samples", [])[:3]:
                        samples.append({**s, "vendor_id": vid})
                description = v["description"]
                column = v["column"]
                rule_name = v["rule"]
    group = {**rule, "members": members, "period": correlation.get("period")}
    summary = {
        "batch_id": f"group-{slug}",
        "status": "blocked_or_quarantined_at_many_vendors",
        "source_file": f"{len(members)} vendor files",
        "source_sha256": hashlib.sha1(json.dumps(rule["vendor_ids"]).encode()).hexdigest(),
        "contract": contract_info or {"name": "", "version": ""},
        "decision": {"action": "per_vendor", "reason": "Each vendor was quarantined or blocked on its own."},
        "needs_agent": True,
        "counts": {"rows_total": total_rows, "rows_loaded": 0, "rows_quarantined": total_bad, "rows_invalid": total_bad},
        "group": group,
    }
    violations_doc = {
        "batch_id": summary["batch_id"],
        "contract": summary["contract"],
        "total_rows": total_rows,
        "invalid_rows": total_bad,
        "passed": False,
        "violations": [{
            "rule_id": rule["rule_id"], "column": column, "rule": rule_name, "description": description,
            "severity": "error", "scope": "row", "count": total_bad, "samples": samples,
        }],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    (out / "violations.json").write_text(json.dumps(violations_doc, indent=2), encoding="utf-8")
    return out


def onboarding_incident(
    batch_dir: Path, settings: InvestigationSettings, gh: Any | None
) -> IncidentResult:
    """A file from a vendor we do not know: draft its registry entry deterministically."""
    from contractsentinel.vendors.onboarding import draft_mapping
    from contractsentinel.vendors.templates import load_templates

    summary = json.loads((batch_dir / "summary.json").read_text(encoding="utf-8"))
    vid = summary["vendor"]["vendor_id"]
    title = f"New vendor needs onboarding: {vid}"
    marker = incident_marker(summary["batch_id"], "onboarding")
    lines = [f"# {title}", "", f"A file arrived from `{vid}`, which is not in `vendors/registry.csv`.",
             "Nothing from it was loaded. Below is a drafted registry entry for review.", ""]
    try:
        templates = load_templates(settings.repo_root / "vendors" / "templates")
        draft = draft_mapping(summary["source_file"], vid, settings.contract, templates).to_dict()
        lines += [f"Closest template: `{draft['template_id']}` ({draft['format']}).", "",
                  "| Field | Source column | Confidence | Conversion | Review |", "|---|---|---|---|---|"]
        for f in draft["fields"]:
            lines.append(f"| `{f['field']}` | {f['column'] or '(none)'} | {f['confidence']} | "
                         f"{f['conversion'] or ''} | {'yes' if f['needs_review'] else ''} |")
        if draft["unmapped_fields"]:
            lines += ["", f"No source column found for: {', '.join(draft['unmapped_fields'])}. "
                      "Set these as constants or ask the vendor."]
        row = draft["registry_row"]
        lines += ["", "Draft registry row (set tier, owner and typical_rows before adding):", "", "```csv",
                  ",".join(row), ",".join(f'"{v}"' if "," in v or '"' in v else v for v in
                                          (x.replace('"', '""') for x in row.values())), "```"]
    except Exception as exc:  # noqa: BLE001 - the issue is still useful without a draft
        lines += [f"A mapping could not be drafted automatically: {exc}"]
    lines += ["", "---", "_The draft is generated deterministically from the sample file. A person reviews it "
              "before the vendor is added._", "", marker]
    body = "\n".join(lines) + "\n"
    if settings.dry_run or gh is None:
        return IncidentResult(summary["batch_id"], DRY_RUN, title, body)
    existing = gh.find_open_incident(marker, INCIDENT_LABEL)
    if existing:
        return IncidentResult(summary["batch_id"], DUPLICATE, url=existing.get("html_url"))
    issue = gh.create_issue(title, body, [INCIDENT_LABEL, "new-vendor"])
    return IncidentResult(summary["batch_id"], ISSUE, title, body, issue.get("html_url"))


def investigate_vendor_run(
    runs_dir: str | Path,
    settings: InvestigationSettings,
    llm: LLMClient | None,
    gh: Any | None,
    only_batch: str | None = None,
    max_incidents: int = 25,
) -> list[IncidentResult]:
    """Investigate a multi-vendor run: one incident per cross-vendor rule, then the
    remaining vendors one by one, and an onboarding issue for unknown vendors."""
    runs_dir = Path(runs_dir)
    correlation = json.loads((runs_dir / "_run" / "correlation.json").read_text(encoding="utf-8"))
    results: list[IncidentResult] = []

    grouped_rules = {r["rule_id"] for r in correlation["rules"] if r["signal"] in GROUP_SIGNALS}
    for rule in correlation["rules"]:
        if rule["rule_id"] not in grouped_rules:
            continue
        group_dir = build_group_incident(runs_dir, rule, correlation)
        if only_batch and group_dir.name != only_batch and f"group-{group_dir.name}" != only_batch:
            continue
        results.append(investigate_batch(group_dir, settings, llm, gh))

    vendor_dirs = []
    for summary_path in sorted(runs_dir.glob("*/summary.json")):
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if not summary.get("needs_agent") or "vendor" not in summary:
            continue
        if only_batch and summary_path.parent.name != only_batch:
            continue
        vendor_dirs.append((summary, summary_path.parent))
    # Most urgent and most fixable first: blocked vendors whose file layout changed (renamed columns
    # or values the mapping can no longer convert; a mapping fix unblocks them), then other blocked
    # vendors, then partial loads.
    def _priority(item):
        vendor = item[0].get("vendor") or {}
        failures = vendor.get("conversion_failures") or {}
        layout_changed = bool((vendor.get("drift") or {}).get("detected")) or bool(
            sum(failures.values()) if isinstance(failures, dict) else failures
        )
        return (item[0]["status"] != "blocked", not layout_changed, item[0]["batch_id"])

    vendor_dirs.sort(key=_priority)

    for summary, batch_dir in vendor_dirs:
        batch_id = summary["batch_id"]
        if summary["status"] == "unregistered_vendor":
            results.append(onboarding_incident(batch_dir, settings, gh))
            continue
        violations = json.loads((batch_dir / "violations.json").read_text(encoding="utf-8"))
        errors = {v["rule_id"] for v in violations["violations"] if v["severity"] == "error"}
        if errors and errors <= grouped_rules:
            results.append(IncidentResult(batch_id, SKIPPED, notes=["Covered by a cross-vendor incident."]))
            continue
        llm_calls = sum(r.action not in (SKIPPED, DUPLICATE) for r in results)
        if llm_calls >= max_incidents:
            results.append(IncidentResult(batch_id, SKIPPED, notes=[f"Incident limit of {max_incidents} reached for this run."]))
            continue
        results.append(investigate_batch(batch_dir, settings, llm, gh))
    return results
