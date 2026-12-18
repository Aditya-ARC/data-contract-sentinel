"""Vendor config check: catches contract and mapping changes that would block vendors, before any file arrives."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from contractsentinel.cli import EXIT_ERROR, EXIT_OK, EXIT_VIOLATIONS, main
from contractsentinel.contract import load_contract, parse_contract
from contractsentinel.vendors.config_check import check_repo_configs

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "commission_statement.yaml"
TEMPLATES = ROOT / "vendors" / "templates"
REGISTRY = ROOT / "vendors" / "registry.csv"


def _raw():
    return yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))


def _field(raw, name):
    fields = raw["fields"] if "fields" in raw else raw["contract"]["fields"]
    return next(f for f in fields if f["name"] == name)


def _fields(raw):
    return raw["fields"] if "fields" in raw else raw["contract"]["fields"]


@pytest.fixture()
def vendor_dir(tmp_path):
    """A copy of the real registry and an empty overrides folder, safe to edit."""
    (tmp_path / "overrides").mkdir()
    shutil.copy(REGISTRY, tmp_path / "registry.csv")
    return tmp_path


def test_repo_vendor_configs_fit_the_contract():
    """Every registered vendor, with its overrides, can supply what the current contract requires."""
    report = check_repo_configs(load_contract(CONTRACT), TEMPLATES, REGISTRY)
    assert report.ok, report.to_markdown()
    assert report.vendors_checked >= 1000


def test_new_required_field_is_reported_for_every_vendor(vendor_dir):
    raw = _raw()
    _fields(raw).append({"name": "writing_agent_id", "type": "string", "nullable": False})
    report = check_repo_configs(parse_contract(raw), TEMPLATES, vendor_dir / "registry.csv")
    assert not report.ok
    assert report.vendors_affected == report.vendors_checked
    assert all("writing_agent_id" in text for text in report.problems)


def test_removing_an_allowed_value_flags_vendors_whose_value_map_produces_it(vendor_dir):
    raw = _raw()
    product = _field(raw, "product_line")
    product["allowed"] = [v for v in product["allowed"] if v != "DENTAL"]
    report = check_repo_configs(parse_contract(raw), TEMPLATES, vendor_dir / "registry.csv")
    assert list(report.problems) == [
        f"csv_coded: product_line map '4' -> 'DENTAL' not one of {product['allowed']}"
    ]
    # only vendors on the coded template send DENTAL through a value map
    assert 0 < report.vendors_affected < report.vendors_checked


def test_constant_that_breaks_a_new_pattern_is_reported(vendor_dir):
    raw = _raw()
    _field(raw, "carrier_id")["pattern"] = r"^CARR\d{3}$"
    report = check_repo_configs(parse_contract(raw), TEMPLATES, vendor_dir / "registry.csv")
    assert list(report.problems) == [r"csv_coded: constant carrier_id does not match ^CARR\d{3}$"]


def test_override_that_maps_an_unknown_field_is_reported(vendor_dir):
    (vendor_dir / "overrides" / "V0003.yaml").write_text("columns:\n  agent_email: Email\n", encoding="utf-8")
    report = check_repo_configs(load_contract(CONTRACT), TEMPLATES, vendor_dir / "registry.csv")
    assert report.problems == {
        "csv_legacy_us: 'agent_email' is not a field in contract commission_statement": ["V0003"]
    }


def test_override_for_an_unregistered_vendor_is_reported(vendor_dir):
    (vendor_dir / "overrides" / "V9999.yaml").write_text("columns:\n  agent_npn: NPN\n", encoding="utf-8")
    report = check_repo_configs(load_contract(CONTRACT), TEMPLATES, vendor_dir / "registry.csv")
    assert report.orphan_overrides == ["V9999.yaml"]
    assert not report.ok


def test_cli_exit_codes_and_step_summary(vendor_dir, tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    args = ["check-vendors", "--contract", str(CONTRACT), "--templates", str(TEMPLATES)]
    assert main(args + ["--registry", str(vendor_dir / "registry.csv")]) == EXIT_OK
    assert "map cleanly" in summary.read_text(encoding="utf-8")

    (vendor_dir / "overrides" / "V0003.yaml").write_text("columns:\n  agent_email: Email\n", encoding="utf-8")
    assert main(args + ["--registry", str(vendor_dir / "registry.csv")]) == EXIT_VIOLATIONS
    assert "1 of" in capsys.readouterr().out

    (vendor_dir / "overrides" / "V0003.yaml").write_text("columns: [not, a, mapping\n", encoding="utf-8")
    assert main(args + ["--registry", str(vendor_dir / "registry.csv")]) == EXIT_ERROR
