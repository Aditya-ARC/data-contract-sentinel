# Databricks notebook source
# MAGIC %md
# MAGIC # 02 Ingest to bronze
# MAGIC 1. **Auto Loader** picks up new vendor files from the landing volume, whatever their
# MAGIC    format, and stores each file once in `bronze.vendor_files` (path, bytes, vendor, period).
# MAGIC 2. Each new file is parsed with its vendor's template reader, in parallel, into
# MAGIC    `bronze.raw_records`: one row per source row, kept exactly as received (as JSON).

# COMMAND ----------

# MAGIC %pip install --quiet ../..

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %run ./_config

# COMMAND ----------

from pyspark.sql import functions as F

files_stream = (
    spark.readStream.format("cloudFiles")
    .option("cloudFiles.format", "binaryFile")
    .option("pathGlobFilter", "V[0-9][0-9][0-9][0-9].*")  # vendor files only, not _truth or _artifacts
    .option("recursiveFileLookup", "true")
    .load(VOLUME)
    .withColumn("period", F.regexp_extract("path", r"/(\d{4}-\d{2})/[^/]+$", 1))
    .withColumn("vendor_id", F.regexp_extract("path", r"/(V\d{4})\.[A-Za-z]+$", 1))
    .withColumn("ingested_at", F.current_timestamp())
    .where("period != '' AND vendor_id != ''")
)

(
    files_stream.writeStream.option("checkpointLocation", f"{CHECKPOINTS}/bronze_vendor_files")
    .trigger(availableNow=True)
    .toTable(T["files"])
    .awaitTermination()
)
print("files in bronze:", spark.table(T["files"]).count())

# COMMAND ----------

from pyspark.sql import functions as F

from contractsentinel.vendors.spark_jobs import RAW_SCHEMA, spark_parse

spark.sql(f"CREATE TABLE IF NOT EXISTS {T['raw']} ({RAW_SCHEMA}, parsed_at timestamp)")

# Only files of this period that have not been parsed yet (same path and same content).
already = spark.table(T["raw"]).select("source_file", "source_sha256").distinct()
new_files = (
    spark.table(T["files"])
    .where(F.col("period") == PERIOD)
    .withColumn("source_file", F.col("path"))
    .withColumn("source_sha256", F.sha2("content", 256))
    .join(already, ["source_file", "source_sha256"], "left_anti")
    .select("vendor_id", "period", "path", "content")
)
raw = spark_parse(new_files, VENDORS).withColumn("parsed_at", F.current_timestamp())
raw.write.mode("append").saveAsTable(T["raw"])
print("raw rows for", PERIOD, ":", spark.table(T["raw"]).where(F.col("period") == PERIOD).count())
