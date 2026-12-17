"""The Databricks layer must give the same answers as the local pipeline.

The pandas functions are always tested. The Spark glue is tested too when pyspark is
installed (pip install pyspark); otherwise those tests are skipped.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from contractsentinel.contract import load_contract
from contractsentinel.vendors.generator import generate, new_product_for
from contractsentinel.vendors.pipeline import run_vendors
from contractsentinel.vendors.registry import load_registry
from contractsentinel.vendors.spark_jobs import (
    correlation_from_summaries,
    export_artifacts,
    outcome_schema,
    parse_files,
    process_vendor_file,
    typed_columns,
)
from contractsentinel.vendors.templates import load_templates


def _new_product() -> str:
    """A product line the repository's contract does not accept yet."""
    contract = load_contract(Path(__file__).resolve().parents[1] / "contracts" / "commission_statement.yaml")
    return new_product_for(contract.field("product_line").allowed)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    base = tmp_path_factory.mktemp("spark")
    templates = load_templates(ROOT / "vendors" / "templates")
    generate(templates, base / "landing", base / "registry.csv", base / "roster.csv", vendors=40, seed=9, new_product=_new_product())
    raw = (ROOT / "contracts" / "commission_statement.yaml").read_text().replace(
        "reference/agent_roster.csv", str(base / "roster.csv"))
    (base / "contract.yaml").write_text(raw)
    contract = load_contract(base / "contract.yaml")
    vendors = load_registry(base / "registry.csv", templates)
    local, local_corr = run_vendors(base / "landing", "2026-11", vendors, contract, base / "runs")
    files = sorted((base / "landing" / "2026-11").iterdir())
    files_pdf = pd.DataFrame(
        [{"vendor_id": p.stem, "period": "2026-11", "path": str(p), "content": p.read_bytes()} for p in files]
    )
    return {"base": base, "contract": contract, "vendors": vendors, "files": files_pdf,
            "local": {r.vendor_id: r for r in local}, "local_corr": local_corr}


def _process_all(world):
    raw = parse_files(world["files"], world["vendors"])
    outputs = [
        process_vendor_file(group, world["vendors"], world["contract"], "run-1")
        for _, group in raw.groupby("source_file")
    ]
    return raw, pd.concat(outputs, ignore_index=True)


def test_outcome_schema_matches_the_frame(world):
    _, out = _process_all(world)
    assert list(out.columns) == [c.split()[0] for c in outcome_schema(world["contract"]).split(", ")]


def test_pandas_layer_matches_the_local_pipeline(world):
    _, out = _process_all(world)
    summaries = {s["batch_id"].split("_")[0]: s for s in map(json.loads, out[out.record_type == "summary"].summary_json)}
    assert set(summaries) == set(world["local"])
    for vid, local in world["local"].items():
        s = summaries[vid]
        assert s["status"] == local.status, vid
        assert s["counts"]["rows_loaded"] == local.rows_loaded, vid
        assert s["counts"]["rows_quarantined"] == local.rows_quarantined, vid
    rows = out[out.record_type == "row"]
    clean = rows[rows.outcome == "clean"].groupby("vendor_id").size()
    for vid, local in world["local"].items():
        assert int(clean.get(vid, 0)) == local.rows_loaded, vid


def test_correlation_and_exported_artifacts_match(world, tmp_path):
    _, out = _process_all(world)
    sums = out[out.record_type == "summary"]
    summaries = [json.loads(x) for x in sums.summary_json]
    violations = [json.loads(x) for x in sums.violations_json]
    assert correlation_from_summaries(summaries, violations)["rules"] == world["local_corr"]["rules"]
    corr = export_artifacts(summaries, violations, tmp_path / "export", pd.DataFrame({"vendor_id": []}))
    assert (tmp_path / "export" / "_run" / "correlation.json").is_file()
    assert corr["unregistered_vendors"] == world["local_corr"]["unregistered_vendors"]
    some = next((tmp_path / "export").glob("V0001_*/summary.json"))
    assert json.loads(some.read_text())["vendor"]["vendor_id"] == "V0001"


def test_typed_columns_cover_every_field(world):
    names = [c for c, _ in typed_columns(world["contract"])]
    assert names == list(world["contract"].field_names)


pyspark = pytest.importorskip("pyspark")


@pytest.fixture(scope="module")
def spark():
    from pyspark.sql import SparkSession

    session = (
        SparkSession.builder.master("local[2]")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.shuffle.partitions", "4")
        .getOrCreate()
    )
    session.sparkContext.setLogLevel("ERROR")
    yield session
    session.stop()


def test_spark_glue_gives_the_same_result(world, spark):
    from contractsentinel.vendors.spark_jobs import spark_parse, spark_process

    files_df = spark.createDataFrame(world["files"])
    raw = spark_parse(files_df, world["vendors"])
    out = spark_process(raw, world["vendors"], world["contract"], "run-1").cache()
    summaries = [json.loads(r.summary_json) for r in out.where("record_type = 'summary'").collect()]
    statuses = {s["batch_id"].split("_")[0]: s["status"] for s in summaries}
    assert statuses == {vid: r.status for vid, r in world["local"].items()}

    clean = out.where("record_type = 'row' AND outcome = 'clean'")
    typed = clean.selectExpr(*[f"{expr} AS {name}" for name, expr in typed_columns(world["contract"])])
    assert typed.count() == sum(r.rows_loaded for r in world["local"].values())
    assert dict(typed.dtypes)["commission_amount"] == "decimal(18,2)"
    assert typed.where("statement_period_end IS NULL").count() == 0
