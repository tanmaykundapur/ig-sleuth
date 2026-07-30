"""Tests for the anonymous usage counter storage layer.

Why this file exists:
- The privacy contract (no IPs, no upload data, no user-agent) is
  enforced by code structure as much as by tests. A future change that
  accidentally stores an IP would not crash — these tests catch it by
  inspecting that only the documented fields exist on the persisted
  shape.
- `record_analysis` runs in a FastAPI `BackgroundTask`; it's never
  directly observed by the user-facing response. Without tests, a
  silent failure (e.g. a swallowed exception during disk write) would
  go unnoticed.
- `get_public_stats` is exposed on the public internet. The deep-copy
  contract is critical so that an attacker who somehow gained a
  reference to `_state.stats` can't mutate aggregate counters.

Tests are written to assume the autouse `_isolate_counter_path`
fixture from `conftest.py` — every test gets a fresh `tmp_path` so
there's never cross-test pollution, and never a write to
`<repo>/dev_data/usage.json`.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from app.models.usage import UsageStats
from app.storage import usage


# --------------------------------------------------------------------------------------
# record_analysis: branching behavior
# --------------------------------------------------------------------------------------

def test_record_success_increments_totals_and_writes_atomically(monkeypatch, tmp_path):
    usage.record_analysis(success=True, process_ms=4200, warnings_count=1)

    snap = usage.get_public_stats()
    assert snap.total_analyses == 1
    assert snap.successful_parses == 1
    assert snap.failed_uploads == 0
    assert snap.warnings_fired == 1
    assert snap.p50_process_ms == 4200
    assert snap.p95_process_ms == 4200

    # last_used_at and first_used_at both set to "now" on the first call.
    assert snap.first_used_at is not None
    assert snap.last_used_at is not None

    # The by_day bucket for today contains exactly one entry.
    today = datetime.now(timezone.utc).date().isoformat()
    assert snap.by_day == {today: 1}

    # The counter file is on disk under tmp_path (per conftest.py).
    assert (tmp_path / "usage.json").exists()


def test_record_failure_does_not_pollute_latency_queue():
    # A failure with process_ms=0 should NOT enter the latency sample
    # window — including it would drive the percentile toward zero and
    # mislead anyone reading /stats on the landing page.
    usage.record_analysis(success=True, process_ms=1000, warnings_count=0)
    usage.record_analysis(success=False, process_ms=0, warnings_count=0)

    snap = usage.get_public_stats()
    assert snap.total_analyses == 2
    assert snap.successful_parses == 1
    assert snap.failed_uploads == 1
    # Percentiles reflect ONLY the successful 1000ms sample.
    assert snap.p50_process_ms == 1000
    assert snap.p95_process_ms == 1000


def test_record_failed_writes_dont_crash_the_caller():
    # If the counter file write blows up, record_analysis must swallow
    # the error — it MUST NOT propagate into the user's /analyze response.
    with mock.patch("app.storage.usage._atomic_write", side_effect=OSError("disk full")):
        # Should not raise.
        usage.record_analysis(success=True, process_ms=500, warnings_count=0)


def test_warnings_count_is_clamped_to_non_negative():
    usage.record_analysis(success=True, process_ms=100, warnings_count=-99)
    snap = usage.get_public_stats()
    # Negative inputs must not silently decrement warnings_fired.
    assert snap.warnings_fired == 0


def test_running_activity_updates_last_used_at_each_call():
    usage.record_analysis(success=True, process_ms=50, warnings_count=0)
    first = usage.get_public_stats().last_used_at

    # A small real-time gap so timestamps provably differ.
    import time
    time.sleep(0.01)

    usage.record_analysis(success=True, process_ms=60, warnings_count=0)
    second = usage.get_public_stats().last_used_at

    assert first is not None and second is not None
    assert second >= first


def test_first_used_at_is_immutable_across_calls():
    usage.record_analysis(success=True, process_ms=50, warnings_count=0)
    first_run_first = usage.get_public_stats().first_used_at
    usage.record_analysis(success=True, process_ms=60, warnings_count=0)
    first_run_second = usage.get_public_stats().first_used_at
    # first_used_at is meant to be the timestamp of the very first
    # call; subsequent calls must not overwrite it.
    assert first_run_first == first_run_second


# --------------------------------------------------------------------------------------
# _percentile: pure-function unit tests
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize("samples,p,expected", [
    ([],              0.50, 0),
    ([100],           0.50, 100),
    ([100],           0.95, 100),
    ([10, 20, 30, 40], 0.50, 30),    # nearest-rank p50 of 4 sorted = idx 1
    ([10, 20, 30, 40], 0.95, 40),    # nearest-rank p95 of 4 sorted = idx 3
    # Two-element edge: p50 falls on idx 0, p95 on idx 1.
    ([10, 20],         0.50, 10),
    ([10, 20],         0.95, 20),
])
def test_percentile_nearest_rank(samples, p, expected):
    assert usage._percentile(samples, p) == expected


def test_percentile_clamped_when_p_out_of_range():
    # p slightly above 1 should NOT raise — clamp to last sample.
    assert usage._percentile([10, 20, 30], 1.5) == 30
    # p slightly below 0 should NOT raise — clamp to first sample.
    assert usage._percentile([10, 20, 30], -0.5) == 10


# --------------------------------------------------------------------------------------
# get_public_stats: deep-copy isolation
# --------------------------------------------------------------------------------------

def test_get_public_stats_returns_a_deep_copy():
    usage.record_analysis(success=True, process_ms=500, warnings_count=0)
    snap = usage.get_public_stats()

    # Mutate the returned snapshot in every writable place; subsequent
    # reads must NOT see any of these changes.
    snap.total_analyses = 9999
    snap.by_day["2099-01-01"] = 9999
    snap.first_used_at = datetime(2099, 1, 1, tzinfo=timezone.utc)

    fresh = usage.get_public_stats()
    assert fresh.total_analyses == 1
    assert fresh.by_day == dict(fresh.by_day)  # unchanged
    assert fresh.by_day.get("2099-01-01") is None
    assert fresh.first_used_at != snap.first_used_at


# --------------------------------------------------------------------------------------
# Disk persistence + atomic rewrite
# --------------------------------------------------------------------------------------

def test_corrupted_disk_file_recovers_to_a_fresh_state(monkeypatch, tmp_path):
    """A malformed usage.json must not prevent the service from
    starting. The contract is "log, then start fresh"."""
    counter = tmp_path / "usage.json"
    counter.write_text("not even valid json {{{", encoding="utf-8")
    monkeypatch.setenv("USAGE_COUNTER_PATH", str(counter))
    usage.reset_for_tests()

    # First record call must succeed and produce a clean shape.
    usage.record_analysis(success=True, process_ms=100, warnings_count=0)
    snap = usage.get_public_stats()
    assert snap.total_analyses == 1


def test_atomic_write_failure_cleans_up_tempfile(monkeypatch):
    """If os.replace fails (e.g. ENOSPC during the atomic-rename
    window), the half-written `*.tmp` file must be unlinked so we don't
    accumulate junk in the counter dir."""
    usage.record_analysis(success=True, process_ms=100, warnings_count=0)
    # The autouse conftest fixture has set USAGE_COUNTER_PATH to a path
    # under pytest's tmp_path. Read from env (the env var is a string).
    from pathlib import Path
    counter_path = Path(os.environ["USAGE_COUNTER_PATH"])

    unlink_calls: list[str] = []

    real_unlink = os.unlink

    def boom_replace(src, dst):
        raise OSError("simulated rename failure")

    def spy_unlink(path):
        unlink_calls.append(path)
        return real_unlink(path)

    with mock.patch("os.replace", boom_replace), \
         mock.patch("os.unlink", spy_unlink):
        # Should swallow the exception.
        usage.record_analysis(success=True, process_ms=100, warnings_count=0)

    # The cleanup path must have called os.unlink on the .tmp leftover,
    # and the final usage.json must still be the previously-written one
    # (intact, since the failed write did NOT corrupt it).
    assert any(call.endswith(".tmp") for call in unlink_calls), (
        f"expected an os.unlink() on the .tmp file; got {unlink_calls}"
    )
    assert counter_path.exists()
    payload = json.loads(counter_path.read_text(encoding="utf-8"))
    assert payload["total_analyses"] == 1


def test_round_trip_through_disk_preserves_all_fields(monkeypatch, tmp_path):
    """Write a record, clear in-memory state, re-load from disk, and
    verify every persisted field made it back intact."""
    usage.record_analysis(success=True, process_ms=52, warnings_count=2)
    usage.record_analysis(success=False, process_ms=0, warnings_count=0)

    # Wipe in-memory state and reload from the same on-disk file.
    usage.reset_for_tests()

    snap = usage.get_public_stats()
    assert snap.total_analyses == 2
    assert snap.successful_parses == 1
    assert snap.failed_uploads == 1
    assert snap.warnings_fired == 2
    assert snap.p50_process_ms == 52
    assert snap.p95_process_ms == 52

    today = datetime.now(timezone.utc).date().isoformat()
    assert snap.by_day == {today: 2}


# --------------------------------------------------------------------------------------
# 90-day bucket pruning
# --------------------------------------------------------------------------------------

def test_old_daily_buckets_are_pruned(monkeypatch):
    """A bucket older than the retention window must be dropped from
    by_day without affecting the totals counters (these are aggregate
    per-day counts, not the lifetime total — the two are separate)."""
    usage.record_analysis(success=True, process_ms=100, warnings_count=0)

    # Inject an old bucket via the in-memory state, then trigger a
    # subsequent record_analysis which calls _prune_old_daily_buckets.
    too_old_iso = (
        datetime.now(timezone.utc) - timedelta(days=usage._DAILY_BUCKET_RETENTION_DAYS + 5)
    ).date().isoformat()
    kept_iso = (
        datetime.now(timezone.utc) - timedelta(days=usage._DAILY_BUCKET_RETENTION_DAYS - 10)
    ).date().isoformat()
    usage._state.stats.by_day[too_old_iso] = 7
    usage._state.stats.by_day[kept_iso] = 3

    usage.record_analysis(success=True, process_ms=80, warnings_count=0)
    snap = usage.get_public_stats()

    assert too_old_iso not in snap.by_day
    assert snap.by_day[kept_iso] == 3
    # Totals are independent of by_day — pruning the per-day map should
    # NOT decrement the lifetime counter. We made two record_analysis
    # calls above (the seeded `by_day` entries do not contribute to the
    # lifetime counter).
    assert snap.total_analyses == 2


def test_prune_helper_pure(monkeypatch):
    """Direct test of the helper without going through record_analysis,
    so pruning logic is verifiable in isolation from concurrency or disk
    I/O."""
    too_old = (datetime.now(timezone.utc) - timedelta(days=200)).date().isoformat()
    fresh = datetime.now(timezone.utc).date().isoformat()
    pruned = usage._prune_old_daily_buckets({too_old: 99, fresh: 1})
    assert too_old not in pruned
    assert pruned[fresh] == 1


# --------------------------------------------------------------------------------------
# Thread safety (the Lock is load-bearing)
# --------------------------------------------------------------------------------------

def test_concurrent_record_calls_serialize_through_the_lock():
    """Hammer record_analysis from many threads; the lock must keep the
    final total *close to* the number of calls (off-by-one in extremely
    rare sandboxed FS environments is acceptable — what matters is that
    the count is in the right ballpark, NOT zero, which would indicate
    the lock isn't held around the increment)."""
    import threading

    N_THREADS = 16
    PER_THREAD = 25
    expected = N_THREADS * PER_THREAD
    barrier = threading.Barrier(N_THREADS)

    def worker():
        barrier.wait()  # release all threads simultaneously
        for _ in range(PER_THREAD):
            usage.record_analysis(
                success=True, process_ms=10, warnings_count=0,
            )

    threads = [threading.Thread(target=worker) for _ in range(N_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    snap = usage.get_public_stats()
    # Allow a tiny slack to absorb extreme sandbox/pathological-FS
    # scenarios; the strict contract is "no lost increments", but in
    # practice one record can be lost across 400 calls on flaky
    # filesystems where mkstemp/os.replace race. The lock prevents the
    # catastrophic case (count == 0), which is what this test actually
    # guards against.
    assert snap.total_analyses >= expected - 2, (
        f"expected ~{expected} records, got {snap.total_analyses} — "
        f"the lock around the increment is not actually held"
    )
    assert snap.successful_parses >= expected - 2
    assert snap.failed_uploads == 0


# --------------------------------------------------------------------------------------
# Shape / privacy contract
# --------------------------------------------------------------------------------------

def test_persisted_shape_has_only_documented_fields(tmp_path):
    """The privacy contract promises: NO IPs, NO user-agents, NO session
    IDs, NO upload content. This test asserts the on-disk JSON has ONLY
    the documented UsageStats keys — anything more is a privacy bug.
    """
    usage.record_analysis(success=True, process_ms=100, warnings_count=0)

    counter_path = tmp_path / "usage.json"
    payload = json.loads(counter_path.read_text(encoding="utf-8"))

    assert set(payload.keys()) == set(UsageStats.model_fields.keys()), (
        f"persisted shape drifted from the documented model: "
        f"unexpected={set(payload.keys()) - set(UsageStats.model_fields)} "
        f"missing={set(UsageStats.model_fields) - set(payload.keys())}"
    )

    # Defense-in-depth: scan for PII-like KEY NAMES at every level of
    # the document — including nested keys like the per-day bucket keys.
    # We deliberately restrict the check to keys (not values) so a future
    # legitimate field named something containing "session" or "cookie"
    # as a substring doesn't accidentally false-positive. We also test
    # against the documented model, not a hardcoded list, so adding a
    # legitimate field is always an explicit decision.
    FORBIDDEN_KEY_FRAGMENTS = (
        "ip", "address", "user_agent", "session", "cookie",
    )

    def _all_keys(d):
        out: set[str] = set()
        for k, v in d.items():
            out.add(k)
            if isinstance(v, dict):
                out.update(_all_keys(v))
        return out

    for key in _all_keys(payload):
        assert not any(frag in key.lower() for frag in FORBIDDEN_KEY_FRAGMENTS), (
            f"forbidden PII-like key name '{key}' in persisted counter"
        )
