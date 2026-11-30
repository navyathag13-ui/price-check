"""Airflow DAG: the Price Check pipeline end to end, once a week.

    download_bronze -> refresh_contracts -> load_history -> quality_gate -> dbt_build

Every step is incremental, so a weekly run only does real work for hospitals
whose price file changed: the downloader skips sources already stored, and
the history load skips any (hospital, content hash) already in the Delta
ingestion ledger. The quality gate stops the gold rebuild when too many
sources were quarantined at once; dbt build then runs the models and all of
their tests.

Airflow only orchestrates. Each task runs the project's own interpreter and
dbt (PRICECHECK_PYTHON, PRICECHECK_DBT), so Airflow's dependencies never mix
with the pipeline's.

Run one pass locally without a scheduler:
    airflow dags test price_check_pipeline
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

from airflow.decorators import dag, task
from airflow.models.param import Param
from airflow.operators.bash import BashOperator

HOME = Path(os.getenv("PRICECHECK_HOME", Path(__file__).resolve().parents[1]))
PYTHON = os.getenv("PRICECHECK_PYTHON", str(HOME / ".venv/bin/python"))
DBT = os.getenv("PRICECHECK_DBT", str(HOME / ".venv/bin/dbt"))
DATA = HOME / "data"

DBT_ENV = {
    "DBT_PROFILES_DIR": str(HOME / "dbt/profiles"),
    "DBT_DUCKDB_PATH": os.getenv("DBT_DUCKDB_PATH", str(DATA / "gold/pricecheck.duckdb")),
    "PRICE_HISTORY_PATH": os.getenv("PRICE_HISTORY_PATH", str(DATA / "delta/price_history")),
    "QUALITY_SCORES_PATH": os.getenv("QUALITY_SCORES_PATH", str(DATA / "delta/quality_scores")),
    "ANOMALY_FLAGS_PATH": os.getenv("ANOMALY_FLAGS_PATH", str(DATA / "anomaly/flags.parquet")),
    "HOSPITAL_REGISTRY_PATH": os.getenv("HOSPITAL_REGISTRY_PATH", str(DATA / "dbt_sources/hospitals.csv")),
}


@dag(
    dag_id="price_check_pipeline",
    description="Hospital price files -> bronze -> silver -> Delta history -> dbt gold",
    schedule="@weekly",
    start_date=datetime(2026, 11, 1),
    catchup=False,
    # Two runs at once would write the same Delta table and ledger.
    max_active_runs=1,
    default_args={
        "owner": "pricecheck",
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
        "retry_exponential_backoff": True,
        "execution_timeout": timedelta(hours=2),
    },
    params={
        "refetch": Param(False, type="boolean", description="Re-download every source instead of only new ones"),
        "max_quarantine_share": Param(0.25, type="number", minimum=0, maximum=1),
    },
    tags=["pricecheck", "delta", "dbt"],
    doc_md=__doc__,
)
def price_check_pipeline():
    download_bronze = BashOperator(
        task_id="download_bronze",
        bash_command=f"cd '{HOME}' && '{PYTHON}' -m pricecheck.ingest.download "
        "{{ '' if params.refetch else '--skip-existing' }}",
        # Hospital servers are slow and the downloader waits politely between hosts.
        execution_timeout=timedelta(hours=4),
    )

    refresh_contracts = BashOperator(
        task_id="refresh_contracts",
        bash_command=f"cd '{HOME}' && '{PYTHON}' -m pricecheck.silver.make_contracts "
        f"&& '{PYTHON}' scripts/export_hospital_registry.py",
    )

    load_history = BashOperator(
        task_id="load_history",
        # Builds silver for any new content hash, then merges it into the SCD2 history.
        bash_command=f"cd '{HOME}' && '{PYTHON}' -m pricecheck.history.incremental",
        execution_timeout=timedelta(hours=4),
    )

    @task(retries=0)  # a failed gate is a data problem; retrying won't fix it
    def quality_gate(params=None, dag_run=None) -> dict:
        import sys

        # gate.py is stdlib-only, so Airflow's interpreter can import it straight from src/.
        sys.path.insert(0, str(HOME / "src"))
        from pricecheck.orchestration.gate import check, summarize_since

        summary = summarize_since(DATA / "silver/run_log.jsonl", dag_run.start_date)
        result = check(summary, DATA / "delta/ingestion_ledger", float(params["max_quarantine_share"]))
        print(f"quality gate passed: {result}")
        return result

    dbt_build = BashOperator(
        task_id="dbt_build",
        # Models and every dbt test in one command; a failing test fails the task.
        bash_command=f"cd '{HOME}/dbt/pricecheck' && '{DBT}' build",
        env=DBT_ENV,
        # Add to the worker's environment instead of replacing it: DuckDB needs HOME.
        append_env=True,
    )

    download_bronze >> refresh_contracts >> load_history >> quality_gate() >> dbt_build


price_check_pipeline()
