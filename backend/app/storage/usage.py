"""Anonymous aggregate usage counter.

Persists a single, non-PII `UsageStats` record to JSON with atomic
rename writes. Updates are serialised through a `threading.Lock` so
concurrent /analyze calls don't race.

Privacy contract (also enforced by the privacy page):
* No IP, no user-agent, no session id.
* No upload content (the zip is gone from disk before this is called).
* Only counts, day-granularity timestamps, and process-time stats.

Public API:
* `record_analysis(success, process_ms, warnings_count)` — call from a
  FastAPI background task after /analyze. Errors here are logged but
  never propagated.
* `get_public_stats()` — return a deep copy of the current `UsageStats`
  for the GET /stats endpoint.

Storage location:
* Default (dev): `<repo>/dev_data/usage.json` (already gitignored).
* Override in prod: set `USAGE_COUNTER_PATH` to a durable absolute
  path. On FastAPI Cloud, configure a writable volume and point this
  env var at it; ephemeral /tmp will reset on redeploy.
"""
from collections import deque
from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import logging
import os
import tempfile
import threading
from typing import Optional

from ..models.usage import UsageStats

logger = logging.getLogger(__name__)

# How many recent process-time samples to retain for rolling percentiles.
_RECENT_SAMPLE_WINDOW = 100

# How many days of per-day bucket counts to retain before pruning.
_DAILY_BUCKET_RETENTION_DAYS = 90

# Default location for the dev environment. `dev_data/` is already
# in the repo .gitignore so this file won't be checked in. In prod,
# set USAGE_COUNTER_PATH to a writable durable path.
_DEV_DEFAULT_PATH = Path(__file__).resolve().parents[2] / "dev_data" / "usage.json"


# --------------------------------------------------------------------------------------
# Disk IO
# --------------------------------------------------------------------------------------

def _counter_path() -> Path:
    """Resolve the JSON file path. Env var override beats the dev default."""
    env = os.environ.get("USAGE_COUNTER_PATH")
    return Path(env) if env else _DEV_DEFAULT_PATH


def _load_from_disk(path: Path) -> UsageStats:
    """Load the counter from disk; start fresh if missing or unreadable."""
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return UsageStats.model_validate(data)
    except (OSError, json.JSONDecodeError, ValueError) as e:
        logger.warning("Could not load usage counter from %s: %s", path, e)
    return UsageStats()


def _atomic_write(path: Path, data: dict) -> None:
    """Write JSON to disk atomically via tempfile + os.replace.

    `os.replace` is atomic on POSIX when source and destination are
    on the same filesystem — that's why we put `mkstemp` in `path.parent`.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".usage_", suffix=".json.tmp", dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp_path, path)
    except Exception:
        # Best-effort cleanup of the half-written tempfile before re-raise.
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _prune_old_daily_buckets(by_day: dict[str, int]) -> dict[str, int]:
    """Drop per-day buckets older than the retention window."""
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=_DAILY_BUCKET_RETENTION_DAYS)
    ).date().isoformat()
    return {k: v for k, v in by_day.items() if k >= cutoff}


# --------------------------------------------------------------------------------------
# In-memory state
# --------------------------------------------------------------------------------------

class _State:
    """Process-local state holding the counter plus rolling-sample buffers.

    `successful_recent_ms` is separate from any failed-sample buffer so
    percentiles truly reflect user-perceived latency. We don't keep a
    deque of failed samples — failures contribute to `failed_uploads`
    (a count) and nothing else.
    """
    def __init__(self) -> None:
        self.stats = UsageStats()
        self.successful_recent_ms: deque[int] = deque(maxlen=_RECENT_SAMPLE_WINDOW)
        self._loaded_from: Optional[Path] = None


_state = _State()
_lock = threading.Lock()


def _ensure_loaded() -> None:
    """Load from disk on first access or when the configured path changes."""
    path = _counter_path()
    if _state._loaded_from == path:
        return
    _state.stats = _load_from_disk(path)
    _state.successful_recent_ms.clear()
    _state._loaded_from = path


# --------------------------------------------------------------------------------------
# Percentiles
# --------------------------------------------------------------------------------------

def _percentile(samples: list[float], p: float) -> int:
    """Standard nearest-rank percentile on the supplied samples. Returns 0
    for empty input. Rounded to nearest int because we're displaying ms."""
    if not samples:
        return 0
    s = sorted(samples)
    idx = max(0, min(len(s) - 1, int(round(p * (len(s) - 1)))))
    return int(round(s[idx]))


# --------------------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------------------

def record_analysis(success: bool, process_ms: int, warnings_count: int) -> None:
    """Increment the counter for one /analyze call.

    Holds the lock briefly (sub-millisecond on a normal disk). Errors
    here MUST NOT break the user-facing response — any exception is
    logged and swallowed.

    **Single-process only.** `_state` and `_lock` live in this Python
    process. Running uvicorn with `--workers > 1` gives each worker
    its own counter and they race on the same JSON file —
    last-write-wins will clobber values. Run a single worker for
    accurate counts, or wrap the read-modify-write in a cross-process
    lock (e.g. `fcntl.flock`) before scaling out.
    """
    try:
        _ensure_loaded()
        with _lock:
            now = datetime.now(timezone.utc)
            today = now.date().isoformat()
            s = _state.stats

            s.total_analyses += 1
            s.last_used_at = now
            if s.first_used_at is None:
                s.first_used_at = now
            s.by_day[today] = s.by_day.get(today, 0) + 1
            s.by_day = _prune_old_daily_buckets(s.by_day)

            if success:
                s.successful_parses += 1
            else:
                s.failed_uploads += 1

            s.warnings_fired += max(0, warnings_count)

            # Only successful uploads feed the latency percentiles.
            # A failed attempt's "0ms" is the time it took us to reject
            # the upload, not the time a real user would've waited —
            # including it would skew the median toward zero and mislead
            # anyone reading /stats on the landing page.
            if success:
                _state.successful_recent_ms.append(max(0, int(process_ms)))
                samples = list(_state.successful_recent_ms)
                s.p50_process_ms = _percentile(samples, 0.50)
                s.p95_process_ms = _percentile(samples, 0.95)

            _atomic_write(
                _state._loaded_from,
                s.model_dump(mode="json"),
            )
    except Exception as e:
        logger.warning("Failed to record usage counter: %s", e)


def get_public_stats() -> UsageStats:
    """Snapshot the current stats. The Lock guards `_state.stats` against
    a concurrent `record_analysis` mid-deepcopy; mirror writes that hold
    the same lock."""
    try:
        _ensure_loaded()
        with _lock:
            return _state.stats.model_copy(deep=True)
    except Exception as e:
        logger.warning("Failed to read usage counter: %s", e)
        return UsageStats()


def reset_for_tests() -> None:
    """Test-only hook: reload from disk as if the process just started."""
    global _state
    _state = _State()
