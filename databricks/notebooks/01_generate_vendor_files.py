# Databricks notebook source
# MAGIC %md
# MAGIC # 01 Generate vendor files (demo data)
# MAGIC Writes one synthetic statement file per vendor into the landing volume, in each
# MAGIC vendor's own layout (CSV, nested JSON, Excel), with known problems injected.
# MAGIC In production, vendors drop files here instead and this notebook is not used.

# COMMAND ----------

# MAGIC %pip install --quiet ../..

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %run ./_config

# COMMAND ----------

dbutils.widgets.dropdown("inject_problems", "yes", ["yes", "no"], "Inject problems")

import filecmp
import tempfile

from contractsentinel.vendors.generator import generate, new_product_for

# One file per vendor in the committed registry, so every vendor file matches its registered layout.
count = len(VENDORS)
scratch = Path(tempfile.mkdtemp())
truth = generate(
    TEMPLATES,
    VOLUME,
    scratch / "registry.csv",
    scratch / "agent_roster.csv",
    vendors=count,
    period=PERIOD,
    scenarios=dbutils.widgets.get("inject_problems") == "yes",
    new_product=new_product_for(CONTRACT.field("product_line").allowed),
)
# The generator is deterministic: the registry it describes must be the one in Git.
if not filecmp.cmp(scratch / "registry.csv", REPO_ROOT / "vendors" / "registry.csv", shallow=False):
    raise RuntimeError("vendors/registry.csv was edited by hand; regenerate it with `contractsentinel generate-vendors`")
print(f"wrote {count + 1} vendor files to {VOLUME}/{PERIOD}; {len(truth['injected'])} have injected problems")
