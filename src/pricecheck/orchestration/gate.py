"""Quality gate between the silver/history load and the dbt gold build.

Reads the silver run log for the sources processed since a run started and
decides whether the gold layer should be rebuilt. One hospital quarantined is
normal (its last good version stays in history); a large share quarantined at
once usually means a shared cause, such as a contract change or a broken
parser, and rebuilding gold on top of it would publish a silently shrunken
comparison. Kept free of Airflow imports so it is unit-tested in plain CI.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path


class QualityGateFailed(RuntimeError):
    pass


@dataclass
class GateSummary:
    processed: int = 0
    promoted: int = 0
    quarantined: int = 0
    quarantined_slugs: list[str] = field(default_factory=list)
    source_rows_in: int = 0
    rows_out: int = 0
    rejects: int = 0

    @property
    def quarantine_share(self) -> float:
        return self.quarantined / self.processed if self.processed else 0.0

    def as_dict(self) -> dict:
        return {**asdict(self), "quarantine_share": round(self.quarantine_share, 4)}


def summarize_since(run_log: Path, since: datetime) -> GateSummary:
    """Tally silver outcomes logged at or after `since` (timezone-aware)."""
    summary = GateSummary()
    if not run_log.exists():
        return summary
    for line in run_log.read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if datetime.fromisoformat(rec["at"]) < since:
            continue
        summary.processed += 1
        if rec.get("outcome") == "quarantined":
            summary.quarantined += 1
            summary.quarantined_slugs.append(rec["slug"])
        else:
            summary.promoted += 1
            summary.source_rows_in += rec.get("source_rows_in") or 0
            summary.rows_out += rec.get("rows_out") or 0
            summary.rejects += rec.get("rejects") or 0
    return summary


def check(summary: GateSummary, history_ledger: Path, max_quarantine_share: float) -> dict:
    """Raise QualityGateFailed if gold should not be rebuilt; else return the summary."""
    if not history_ledger.exists():
        raise QualityGateFailed(f"No ingestion ledger at {history_ledger}: history has never been loaded.")
    if summary.quarantine_share > max_quarantine_share:
        raise QualityGateFailed(
            f"{summary.quarantined} of {summary.processed} sources quarantined this run "
            f"({summary.quarantine_share:.0%} > {max_quarantine_share:.0%}): {', '.join(summary.quarantined_slugs)}"
        )
    return summary.as_dict()
