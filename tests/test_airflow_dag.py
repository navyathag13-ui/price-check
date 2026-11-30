"""Structure of the Airflow DAG in dags/. Skips where Airflow isn't installed;
CI's airflow-dag job installs it and runs these."""
import os
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest

os.environ.setdefault("AIRFLOW_HOME", tempfile.mkdtemp(prefix="airflow-home-"))
os.environ.setdefault("AIRFLOW__CORE__LOAD_EXAMPLES", "False")
airflow = pytest.importorskip("airflow")
from airflow.models import DagBag  # noqa: E402

DAGS = Path(__file__).resolve().parents[1] / "dags"
ORDER = ["download_bronze", "refresh_contracts", "load_history", "quality_gate", "dbt_build"]


@pytest.fixture(scope="module")
def dag():
    bag = DagBag(dag_folder=str(DAGS), include_examples=False)
    assert bag.import_errors == {}
    return bag.dags["price_check_pipeline"]  # dict lookup: get_dag() would need a metadata DB


def test_tasks_run_in_one_straight_line(dag):
    assert sorted(dag.task_ids) == sorted(ORDER)
    for upstream, downstream in zip(ORDER, ORDER[1:]):
        assert dag.get_task(upstream).downstream_task_ids == {downstream}
    assert dag.get_task("download_bronze").upstream_task_ids == set()


def test_runs_weekly_one_at_a_time_without_backfill(dag):
    assert dag.max_active_runs == 1
    assert dag.catchup is False
    assert dag.timetable.summary == "0 0 * * 0"  # @weekly: midnight UTC each Sunday


def test_retries_with_backoff_except_the_quality_gate(dag):
    for tid in ORDER:
        t = dag.get_task(tid)
        assert t.execution_timeout is not None
        if tid == "quality_gate":
            assert t.retries == 0
        else:
            assert t.retries == 2 and t.retry_exponential_backoff and t.retry_delay == timedelta(minutes=5)


def test_download_is_incremental_unless_refetch_is_set(dag):
    cmd = dag.get_task("download_bronze").bash_command
    assert "--skip-existing" in cmd and "params.refetch" in cmd
    assert dag.params["refetch"] is False


def test_dbt_build_points_at_the_project_profile(dag):
    t = dag.get_task("dbt_build")
    assert t.bash_command.rstrip().endswith("build")
    assert t.env["DBT_PROFILES_DIR"].endswith("dbt/profiles")
    assert {"DBT_DUCKDB_PATH", "PRICE_HISTORY_PATH", "HOSPITAL_REGISTRY_PATH"} <= set(t.env)
    # Regression: without append_env the task ran with only these variables and DuckDB failed on a missing HOME.
    assert t.append_env is True
