from datetime import UTC, datetime, timedelta

import pytest

from autofreeagent.reports import WeeklyReportService, format_weekly_snapshot


def test_weekly_report_persists_aggregate_snapshots_and_skips_missed_intervals(tmp_path):
    database = str(tmp_path / "report.sqlite3")
    current_time = [datetime(2026, 1, 1, tzinfo=UTC)]
    calls = []

    def build_snapshot():
        calls.append(1)
        return {
            "window_days": 7,
            "tasks": {"completed": len(calls)},
            "resources": {"source-a": 2},
            "approvals": {},
            "skill_feedback": {"total": 1, "positive": 1, "negative": 0},
            "research": {"research_runs": 3, "unique_queries": 2},
            "api_candidates": {"pending_review": 1},
        }

    service = WeeklyReportService(
        database,
        build_snapshot,
        interval_seconds=60,
        clock=lambda: current_time[0],
    )
    assert service.run_if_due() is None
    current_time[0] += timedelta(seconds=60)
    first = service.run_if_due()
    assert first["tasks"] == {"completed": 1}
    service.close()

    current_time[0] += timedelta(seconds=10 * 60)
    restarted = WeeklyReportService(
        database,
        build_snapshot,
        interval_seconds=60,
        clock=lambda: current_time[0],
    )
    second = restarted.run_if_due()
    assert second["tasks"] == {"completed": 2}
    latest = restarted.latest()
    assert latest["report_id"] == second["report_id"]
    assert len(calls) == 2
    assert "Resource requests: source-a: 2" in format_weekly_snapshot(second)
    restarted.close()


def test_weekly_report_rejects_non_aggregate_payloads(tmp_path):
    service = WeeklyReportService(
        str(tmp_path / "report.sqlite3"),
        lambda: {"tasks": "private task description"},
        interval_seconds=1,
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="aggregate counters"):
        service.generate_now()
    service.close()
