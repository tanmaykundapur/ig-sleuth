"""Anonymous usage counter shape — used by the in-memory state, the
on-disk JSON file, and the GET /stats response. Contains NO PII.
"""
from datetime import datetime
from pydantic import BaseModel, Field


class UsageStats(BaseModel):
    """Aggregate, anonymous usage statistics for InstaSleuth.

    The privacy page promises a "simple count that increments." This
    is that counter, slightly enriched so it can drive a live
    social-proof widget on the landing page and resume-friendly
    engagement numbers without ever storing anything about a specific
    user.

    Privacy contract:
      * NO IP addresses stored.
      * NO user-agent strings stored.
      * NO session cookies / IDs.
      * NO upload content (parsed or unparsed).
      * NO timestamps with sub-second precision (only ISO dates).
    """
    total_analyses: int = 0
    successful_parses: int = 0
    failed_uploads: int = 0
    warnings_fired: int = 0
    first_used_at: datetime | None = None
    last_used_at: datetime | None = None
    by_day: dict[str, int] = Field(default_factory=dict)
    p50_process_ms: int = 0
    p95_process_ms: int = 0
