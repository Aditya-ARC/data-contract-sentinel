from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pandas as pd
import pytest

from contractsentinel.contract import ContractError, load_contract, parse_contract
from contractsentinel.validator import validate
from contractsentinel.vendors.generator import generate, new_product_for
from contractsentinel.vendors.mapping import convert_series, map_batch
from contractsentinel.vendors.onboarding import draft_mapping, name_score
from contractsentinel.vendors.pipeline import correlate, run_vendors, scorecard
from contractsentinel.vendors.readers import ReaderError, read_bytes, read_file
from contractsentinel.vendors.registry import load_registry
from contractsentinel.vendors.templates import (
    Template,
    TemplateError,
    check_against_contract,
    load_templates,
)


def _new_product() -> str:
    """A product line the repository's contract does not accept yet."""
    contract = load_contract(Path(__file__).resolve().parents[1] / "contracts" / "commission_statement.yaml")
    return new_product_for(contract.field("product_line").allowed)


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "commission_statement.yaml"
TEMPLATES = ROOT / "vendors" / "templates"


@pytest.fixture(scope="module")
def contract():
    return load_contract(CONTRACT)


@pytest.fixture(scope="module")
def templates():
    return load_templates(TEMPLATES)


@pytest.fixture(scope="module")
def world(tmp_path_factory, templates):
    """60 generated vendors with every scenario injected, plus a finished run."""
    base = tmp_path_factory.mktemp("vendors")
    truth = generate(
        templates,
        base / "landing",
        base / "registry.csv",
        base / "roster.csv",
        vendors=60,
        period="2026-11",
        seed=3, new_product=_new_product())
    # The contract reads the roster relative to its own folder, so point a copy at this roster.
    raw = (CONTRACT).read_text(encoding="utf-8").replace("reference/agent_roster.csv", str(base / "roster.csv"))
    contract_path = base / "contract.yaml"
    contract_path.write_text(raw, encoding="utf-8")
    contract = load_contract(contract_path)
    vendors = load_registry(base / "registry.csv", templates)
    results, correlation = run_vendors(base / "landing", "2026-11", vendors, contract, base / "runs")
    return {
        "base": base,
        "truth": truth,
        "contract": contract,
        "vendors": vendors,
        "results": {r.vendor_id: r for r in results},
        "correlation": correlation,
    }


# ---- contract checks ----------------------------------------------------------------------


def _row(**override):
    row = {
        "vendor_id": "V0001",
        "statement_id": "S0001-2611-01",
        "statement_period_end": "2026-11-30",
        "carrier_id": "CAR01",
        "agent_npn": "1234567",
        "agent_tax_id": "12-3456789",
        "policy_id": "P00000001",
        "product_line": "MA",
        "state": "TX",
        "effective_date": "2026-01-01",
        "commission_type": "new",
        "premium_amount": "100.00",
        "commission_rate": "0.1000",
        "commission_amount": "10.00",
        "statement_total": "10.00",
        "payment_date": "2026-12-10",
    }
    row.update(override)
    return row


@pytest.fixture()
def roster_contract(tmp_path, contract):
    roster = tmp_path / "roster.csv"
    pd.DataFrame({"agent_npn": ["1234567", "7654321"]}).to_csv(roster, index=False)
    raw = CONTRACT.read_text(encoding="utf-8").replace("reference/agent_roster.csv", str(roster))
    path = tmp_path / "c.yaml"
    path.write_text(raw, encoding="utf-8")
    return load_contract(path)


def _rules(result):
    return {v.rule for v in result.error_violations}


def test_clean_row_passes_every_check(roster_contract):
    assert validate(pd.DataFrame([_row()]), roster_contract, "b").passed


@pytest.mark.parametrize(
    "override, rule",
    [
        ({"commission_type": "chargeback"}, "chargeback_sign"),
        ({"commission_amount": "-10.00", "statement_total": "-10.00"}, "chargeback_sign"),
        ({"commission_amount": "12.00", "statement_total": "12.00"}, "commission_matches_rate"),
        ({"effective_date": "2027-01-01", "payment_date": "2027-02-01"}, "effective_before_period_end"),
        ({"payment_date": "2026-11-01"}, "paid_after_period_end"),
        ({"statement_total": "99.00"}, "statement_reconciles"),
        ({"agent_npn": "9999999"}, "agent_is_appointed"),
    ],
)
def test_each_cross_field_check_fires(roster_contract, override, rule):
    result = validate(pd.DataFrame([_row(**override)]), roster_contract, "b")
    assert rule in _rules(result)


def test_unique_together_and_reconciliation_across_lines(roster_contract):
    rows = [_row(statement_total="20.00"), _row(statement_total="20.00", policy_id="P00000002")]
    assert validate(pd.DataFrame(rows), roster_contract, "b").passed
    dup = [_row(statement_total="20.00"), _row(statement_total="20.00")]
    assert "line_is_unique" in _rules(validate(pd.DataFrame(dup), roster_contract, "b"))


def test_checks_skip_rows_with_missing_values(roster_contract):
    result = validate(pd.DataFrame([_row(payment_date="")]), roster_contract, "b")
    assert result.passed


@pytest.mark.parametrize(
    "check, message",
    [
        ({"name": "x", "type": "nope"}, "unsupported check type"),
        ({"name": "x", "type": "unique_together", "columns": ["policy_id"]}, "at least two"),
        ({"name": "x", "type": "date_order", "earlier": "state", "later": "payment_date"}, "must be a date"),
        ({"name": "x", "type": "sign_by_category", "amount": "state", "category": "commission_type",
          "negative_when": ["chargeback"]}, "integer or decimal"),
        ({"name": "x", "type": "in_reference", "field": "nope", "reference": "r.csv"}, "not a contract field"),
    ],
)
def test_bad_checks_are_rejected(check, message):
    import yaml

    raw = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    raw["checks"] = [check]
    with pytest.raises(ContractError, match=message):
        parse_contract(raw)


def test_orders_contract_still_has_no_checks():
    assert load_contract(ROOT / "contracts" / "orders.yaml").checks == ()


# ---- templates, registry, readers, mapping ---------------------------------------------------


def test_all_templates_load_and_fit_the_contract(templates, contract):
    assert len(templates) == 6
    for t in templates.values():
        problems = check_against_contract(t, contract)
        if t.id == "csv_coded":
            assert problems == [f"csv_coded: required field 'carrier_id' has no source column or constant"]
        else:
            assert problems == []


def test_overrides_merge_and_can_clear_a_conversion(templates):
    t = templates["csv_legacy_us"].with_overrides(
        {"columns": {"agent_npn": "Producer NPN"}, "conversions": {"commission_rate": None}}
    )
    assert t.columns["agent_npn"] == "Producer NPN"
    assert "commission_rate" not in t.conversions
    with pytest.raises(TemplateError, match="unknown override keys"):
        templates["csv_standard"].with_overrides({"colour": {}})


def test_registry_rejects_unknown_template(tmp_path, templates):
    path = tmp_path / "r.csv"
    path.write_text(
        "vendor_id,vendor_name,template_id,tier,owner,max_violation_rate,typical_rows,overrides\n"
        "V0001,A,missing,long_tail,o,0.1,10,\n",
        encoding="utf-8",
    )
    with pytest.raises(TemplateError, match="unknown template"):
        load_registry(path, templates)


def test_json_reader_flattens_nested_records(templates):
    data = json.dumps({"statements": [{"statement": {"id": "S1"}, "agent": {"npn": 1234567}}]}).encode()
    frame = read_bytes(data, templates["json_nested_api"])
    assert list(frame.columns) == ["statement.id", "agent.npn"]
    assert frame.iloc[0]["agent.npn"] == "1234567"


def test_reader_errors_are_clear(templates):
    with pytest.raises(ReaderError, match="records_path"):
        read_bytes(b'{"other": []}', templates["json_nested_api"])
    with pytest.raises(ReaderError, match="JSON"):
        read_bytes(b"not json", templates["json_cents"])


@pytest.mark.parametrize(
    "values, conversion, expected, failures",
    [
        (["11/30/2026", "13/01/2026"], {"date_format": "%m/%d/%Y"}, ["2026-11-30", "13/01/2026"], 1),
        (["12345", "abc"], {"unit": "cents"}, ["123.45", "abc"], 1),
        (["5.25"], {"unit": "percent"}, ["0.0525"], 0),
        (["1", "9", "MA"], {"map": {"1": "MA"}}, ["MA", "9", "MA"], 1),
        (["tx", ""], {"case": "upper"}, ["TX", ""], 0),
    ],
)
def test_conversions_keep_unconvertible_values(values, conversion, expected, failures):
    out, count = convert_series(pd.Series(values), conversion)
    assert list(out) == expected
    assert count == failures


# ---- generated world: every template round-trips, scenarios are caught ---------------------------


def test_clean_vendors_of_every_template_pass(world):
    injected = set(world["truth"]["injected"])
    clean = [r for vid, r in world["results"].items() if vid not in injected]
    assert {r.vendor.template_id for r in clean} == {
        "csv_standard", "csv_legacy_us", "csv_coded", "json_nested_api", "json_cents", "excel_offset"
    }
    assert all(r.status == "loaded" for r in clean)


def test_every_injected_problem_is_detected(world):
    for vid, events in world["truth"]["injected"].items():
        result = world["results"][vid]
        expected = {e["expected_root_cause"] for e in events}
        if expected == {None}:
            assert result.status == "loaded" and result.warning_rules(), vid
        else:
            assert result.needs_agent, vid


def test_renamed_column_blocks_only_that_vendor(world):
    renamed = [vid for vid, ev in world["truth"]["injected"].items() if ev[0]["scenario"] == "column_renamed"]
    assert renamed
    for vid in renamed:
        r = world["results"][vid]
        assert r.status == "blocked"
        assert r.mapped.drift.missing_columns == ["Agent NPN"]
        assert r.mapped.drift.unexpected_columns == ["Producer NPN"]
    assert sum(r.status == "loaded" for r in world["results"].values()) > 30


def test_unregistered_vendor_is_held_for_onboarding(world):
    assert world["correlation"]["unregistered_vendors"] == ["V0061"]
    assert world["results"]["V0061"].status == "unregistered_vendor"


def test_correlation_flags_the_widespread_rule(world):
    rules = {r["rule_id"]: r for r in world["correlation"]["rules"]}
    product = rules["commission_statement.product_line.allowed_values"]
    assert product["signal"] == "widespread"
    assert product["vendors_failing"] >= 5


def test_run_outputs_are_written(world):
    run = world["base"] / "runs" / "_run"
    for name in ("run_log.csv", "run_history.csv", "vendor_scorecard.csv", "correlation.json", "summary.md"):
        assert (run / name).is_file(), name
    log = pd.read_csv(run / "run_log.csv", dtype=str)
    assert len(log) == 61
    card = scorecard(pd.read_csv(run / "run_history.csv", dtype=str, keep_default_na=False).astype(
        {"rows_total": int, "rows_quarantined": int}))
    assert set(card["health"]) <= {"green", "amber", "red"}
    summary = json.loads((world["base"] / "runs" / "V0001_2026-11" / "summary.json").read_text())
    assert summary["vendor"]["template_id"] == world["vendors"]["V0001"].template_id


def test_correlation_signals():
    from types import SimpleNamespace

    def fake(vid, template, rules):
        return SimpleNamespace(
            vendor_id=vid,
            status="partially_loaded",
            validation=object(),
            vendor=SimpleNamespace(template_id=template),
            error_rules=lambda rules=rules: rules,
        )

    results = [fake(f"V{i:04d}", "a" if i % 2 else "b", ["r.wide"]) for i in range(1, 7)]
    results += [fake("V0100", "a", ["r.one"])]
    out = {r["rule_id"]: r["signal"] for r in correlate(results)["rules"]}
    assert out == {"r.wide": "widespread", "r.one": "isolated"}


# ---- onboarding -----------------------------------------------------------------------------


def test_name_score_uses_synonyms():
    assert name_score("Producer NPN", "agent_npn") == 1.0
    assert name_score("Stmt #", "statement_id") > 0.6


def test_onboarding_drafts_a_working_mapping_for_a_new_vendor(world, templates):
    contract = world["contract"]
    path = world["base"] / "landing" / "2026-11" / "V0061.csv"
    draft = draft_mapping(path, "V0061", contract, templates)
    assert draft.template_id == "csv_standard"
    assert all(m.column for m in draft.matches)
    template = templates[draft.template_id].with_overrides(draft.overrides)
    vendor = dataclasses.replace(next(iter(world["vendors"].values())), vendor_id="V0061", template=template)
    mapped = map_batch(read_file(path, template), vendor)
    assert validate(mapped.canonical, contract, "V0061").passed


@pytest.mark.parametrize("template_id", ["csv_legacy_us", "json_cents", "excel_offset", "json_nested_api"])
def test_onboarding_recovers_known_layouts(world, templates, template_id):
    injected = set(world["truth"]["injected"])
    vendor = next(v for v in world["vendors"].values() if v.template_id == template_id and v.vendor_id not in injected)
    ext = {"csv": ".csv", "json": ".json", "excel": ".xlsx"}[vendor.template.format]
    draft = draft_mapping(world["base"] / "landing" / "2026-11" / f"{vendor.vendor_id}{ext}", vendor.vendor_id,
                          world["contract"], templates)
    mapping = {m.field: m.column for m in draft.matches}
    assert mapping == vendor.template.columns
