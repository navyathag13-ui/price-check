"""Quality gate between the history load and the dbt gold build (pricecheck.orchestration.gate)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from pricecheck.orchestration.gate import QualityGateFailed, check, summarize_since

START = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def write_log(path, records):
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def rec(slug, outcome, minutes, rows_in=100, rows_out=98, rejects=2):
    return {"slug": slug, "outcome": outcome, "at": (START + timedelta(minutes=minutes)).isoformat(),
            "source_rows_in": rows_in, "rows_out": rows_out, "rejects": rejects}


@pytest.fixture()
def ledger(tmp_path):
    p = tmp_path / "ingestion_ledger"
    p.mkdir()
    return p


def test_counts_only_records_from_this_run(tmp_path):
    log = tmp_path / "run_log.jsonl"
    write_log(log, [rec("old", "quarantined", -60), rec("a", "promoted", 1), rec("b", "quarantined", 2)])
    s = summarize_since(log, START)
    assert (s.processed, s.promoted, s.quarantined, s.quarantined_slugs) == (2, 1, 1, ["b"])
    assert (s.source_rows_in, s.rows_out, s.rejects) == (100, 98, 2)


def test_quiet_week_with_nothing_new_passes(tmp_path, ledger):
    s = summarize_since(tmp_path / "missing.jsonl", START)
    assert check(s, ledger, 0.25)["processed"] == 0


def test_one_quarantined_source_out_of_five_passes(tmp_path, ledger):
    log = tmp_path / "run_log.jsonl"
    write_log(log, [rec(f"h{i}", "promoted", i) for i in range(4)] + [rec("bad", "quarantined", 9)])
    assert check(summarize_since(log, START), ledger, 0.25)["quarantine_share"] == 0.2


def test_many_quarantined_sources_block_the_gold_build(tmp_path, ledger):
    log = tmp_path / "run_log.jsonl"
    write_log(log, [rec("a", "promoted", 1), rec("b", "quarantined", 2), rec("c", "quarantined", 3)])
    with pytest.raises(QualityGateFailed, match="2 of 3 sources quarantined.*b, c"):
        check(summarize_since(log, START), ledger, 0.25)


def test_exactly_at_the_threshold_passes(tmp_path, ledger):
    log = tmp_path / "run_log.jsonl"
    write_log(log, [rec(f"h{i}", "promoted", i) for i in range(3)] + [rec("bad", "quarantined", 9)])
    assert check(summarize_since(log, START), ledger, 0.25)["quarantined"] == 1


def test_missing_ledger_fails_even_with_clean_silver(tmp_path):
    with pytest.raises(QualityGateFailed, match="never been loaded"):
        check(summarize_since(tmp_path / "none.jsonl", START), tmp_path / "no_ledger", 0.25)

