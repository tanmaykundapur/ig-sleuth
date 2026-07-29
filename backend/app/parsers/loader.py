"""Loader for Instagram export zip files.

Reads the zip's category JSON files into memory, with stem-aware matching
that rejects look-alike filenames (e.g. `pending_followers.json`,
`recently_unfollowed.json` are NOT treated as the `followers` set). Also
provides helpers for partial-export / truncation detection so the
backend can warn the user when the data is likely incomplete.

**Detection caveat (read this before tuning the thresholds):**
Instagram exports do not embed the Date Range they were generated
with. Both `_check_structural_partial_export` and
`_check_temporal_truncation` are heuristic. False positives (genuinely
young accounts whose connections all happen to be from this year) and
false negatives (custom or obscure Date Range presets Instagram
doesn't currently expose) are both possible. These warnings are a
safeguard for the user, not a guarantee — the frontend renders them
loudly in `WarningsBanner` so the affected user can re-download with
"All time" if they want unambiguous counts.
"""
from pathlib import Path
import json
import logging
import zipfile
from collections import defaultdict
from datetime import datetime, timezone

from ..parsers.profile import encode_profile_picture
from ..models.connections import ConnectionsSnapshot
from ..models.common import RelationshipType

logger = logging.getLogger(__name__)


# Top-level Instagram category folders that ONLY appear in fully scoped
# exports. Conspicuously *not* included: "saved", "your_topics", "shopping",
# "ads", "recent_searches" — these are common satellite categories the user
# often adds on top of Connections + Personal info, and they don't change
# the date-range truncation risk for connection data. Only the big media
# categories count as a "full" tell.
#
# Includes common Instagram folder-name aliases across export versions:
# `content` (newer exports), `reels` (newer), `your_content` (older).
_FULL_EXPORT_INDICATOR_FOLDERS: frozenset[str] = frozenset({
    "posts",
    "comments",
    "likes",
    "stories",
    "media",
    "messages",
    "content",
    "reels",
    "your_content",
})


# Heuristic knobs for timestamp-based truncation detection. See the
# docstring of `_check_temporal_truncation` for the reasoning.
#
# Instagram's "Date Range" dropdown exposes multiple presets depending on
# region/account age. Listed in *length order* (shortest first) as a
# stylistic preference — given the per-preset buffers below the windows
# do not actually overlap, so order has no correctness impact. The label
# here matches Instagram's own UI text.
_DATE_RANGE_PRESETS: tuple[tuple[int, str], ...] = (
    (180, "6 months"),
    (365, "1 year"),
    (730, "2 years"),
    (1095, "3 years"),
)
# Per-preset buffer: `max(15, preset_days // 20)` so each window has a
# consistent *relative* tolerance (~5%) regardless of scale. At 180 days
# this becomes 15; at 1095, 54. This stops the 6-month window from being
# silently tighter than the 3-year window — both should forgive the
# same proportional drift.
_WINDOW_BUFFER_RATIO = 20  # divisor; higher = tighter buffer
_MIN_RELATIONSHIPS_FOR_TEMPORAL_CHECK = 30


def _buffer_for(days: int) -> int:
    return max(15, days // _WINDOW_BUFFER_RATIO)

# Human-friendly display name for each RelationshipType so the warning
# reads naturally. e.g. rel_type.value is "close_friend" which reads
# awkwardly as "Your close_friend list looks like..." -- use "Close
# friends" instead. Capitalization matches Instagram's own UI so the
# user recognizes what we're referring to.
_REL_TYPE_DISPLAY: dict[RelationshipType, str] = {
    RelationshipType.FOLLOWER: "Followers",
    RelationshipType.FOLLOWING: "Following",
    RelationshipType.CLOSE_FRIEND: "Close friends",
    RelationshipType.BLOCKED: "Blocked accounts",
    RelationshipType.RESTRICTED: "Restricted accounts",
}


def _windows_to_check() -> tuple[tuple[int, int, str], ...]:
    """Return ((lo, hi, label), ...) per Instagram Date Range preset.

    Each window is `preset ± buffer` where `buffer` grows sub-linearly
    with preset size so relative tolerance stays roughly constant.
    """
    return tuple(
        (days - _buffer_for(days), days + _buffer_for(days), label)
        for days, label in _DATE_RANGE_PRESETS
    )


def _stem_matches(base_name: str, file_name: str) -> bool:
    """
    Match exactly `base_name.json` or numbered chunks like `base_name_1.json`,
    `base_name_1_2.json`. Will not match e.g. `pending_followers.json` or
    `recently_unfollowed_followers.json` because the file must start with
    `base_name`.
    """
    if not file_name.startswith(base_name):
        return False

    suffix = file_name[len(base_name):]
    if suffix == ".json":
        return True
    if suffix.startswith("_") and suffix.endswith(".json"):
        chunk = suffix[1:-len(".json")]
        # Allow `_1`, `_1_2`, etc., but disallow arbitrary suffixes like
        # `_pending`. Each underscore-separated part must be all digits.
        parts = chunk.split("_")
        return all(part.isdigit() for part in parts if part)
    return False


def load_category_files(export_root: Path, base_name: str) -> list[dict]:
    """
    Load every JSON file whose stem matches `base_name` — either the single
    `{base_name}.json` or numbered chunks like `{base_name}_1.json`.
    Safe against overlapping names like `pending_followers.json`.
    """
    res = []
    matching_files = [
        f for f in export_root.rglob("*.json")
        if _stem_matches(base_name, f.name)
    ]

    for file in matching_files:
        file_data = json.loads(file.read_text(encoding="utf-8"))
        res.append(file_data)

    return res


def load_profile_picture(export_root: Path) -> str | None:
    matches = list(export_root.rglob("18130264597577607.jpg"))
    if not matches:
        return None
    return encode_profile_picture(matches[0])


# --------------------------------------------------------------------------------------
# Truncation / partial-export detection
# --------------------------------------------------------------------------------------

def _top_level_folders(zip_path: Path) -> set[str]:
    """Return the effective set of top-level Instagram category folders.

    Instagram wraps every export in a single top-level naming folder —
    typically `instagram-<username>-<YYYY-MM-DD>/` or
    `instagram_data_<YYYY_MM_DD>_<id>/`. Treating that wrapper as the
    "top level" makes `connections`/`posts`/etc. look nested, which
    silently breaks every folder-structure check downstream.

    Logic:
      1. Compute the literal top-level folders AND, if there's a single
         root, its sub-folders, in one pass over the namelist.
      2. If there's exactly one top-level folder (the wrapper), return
         its immediate children as the effective top level.
      3. If there are multiple top-level folders (legacy flat exports,
         weird zips), return them as-is — no descent.

    The zip is *not* extracted; we only read namelist headers. Returns
    an empty set on a bad/corrupt zip so downstream callers treat it
    as "no signal" rather than crashing.
    """
    try:
        with zipfile.ZipFile(zip_path) as zf:
            folders: set[str] = set()
            subfolders_for_root: dict[str, set[str]] = {}
            for name in zf.namelist():
                parts = name.split("/", 1)
                if len(parts) != 2 or not parts[0]:
                    continue
                root, remainder = parts
                folders.add(root)
                # Track the immediate children of each root in case we
                # later need to descend. Single pass — don't iterate
                # namelist twice for large zips.
                sub_parts = remainder.split("/", 1)
                if len(sub_parts) == 2 and sub_parts[0]:
                    subfolders_for_root.setdefault(root, set()).add(sub_parts[0])

            if len(folders) != 1:
                # Multi-root or flat zip — no wrapper to descend into.
                return folders

            # Single root: it's almost certainly the Instagram wrapper
            # folder. Return its immediate children so `connections`,
            # `posts`, etc. are what we evaluate.
            root = next(iter(folders))
            children = subfolders_for_root.get(root, set())
            if not children:
                # Wrapper present but contains no category folders (only
                # stray files). Log loudly so this isn't invisible in
                # production: any user landing here gets "no warning"
                # silently, which is hard to debug later.
                logger.warning(
                    "IG export wrapper %r contains no subfolders; "
                    "structural detection cannot run.", root,
                )
                return folders  # fallback: return the wrapper itself
            return children
    except (zipfile.BadZipFile, OSError):
        return set()


def _check_structural_partial_export(zip_path: Path) -> list[str]:
    """
    Signal 1 of 2: the zip's folder structure looks like a partial
    category export that Instagram would have silently truncated to
    "Last 1 year".

    Heuristic:
      - Contains a `connections/` folder (so we're parsing IG data).
      - <= 3 distinct top-level folders total.
      - None of those folders is one of the typical "full-export"
        category folders (posts, comments, likes, stories, etc.).
    """
    top_level_folders = _top_level_folders(zip_path)
    if not top_level_folders:
        # Bad/corrupt zip — let the existing extractor raise downstream.
        return []

    has_connections = "connections" in top_level_folders
    has_full_indicator = bool(top_level_folders & _FULL_EXPORT_INDICATOR_FOLDERS)
    looks_tiny = len(top_level_folders) <= 3

    if has_connections and looks_tiny and not has_full_indicator:
        return [
            "Looks like a partial Instagram export. Downloading only the "
            "'Connections' and 'Personal info' categories makes Instagram "
            "silently default the Date Range to 'Last 1 year', which "
            "truncates your follower/following counts. For accurate results, "
            "re-download with Date Range set to 'All time' and all data "
            "categories selected."
        ]
    return []


def _check_temporal_truncation(snapshot: ConnectionsSnapshot) -> list[str]:
    """
    Signal 2 of 2: the parsed snapshot spans suspiciously few days. Each
    Instagram relationship entry has a timestamp, so when the *oldest*
    entry of one relationship type sits within `~1 year` or `~3 years`
    of today, that's a strong signal that Instagram applied a Date Range
    filter — even on a full-category export the user thought included all
    history.

    Two refinements over a naive "global min" check:

      1. **Per-type analysis.** Mixed exports where *followers* span a
         decade but *following* only spans 1 year (or vice versa) will be
         caught because we compute the per-type min, not the global one.
         The warning names the affected type so the user knows what to
         trust.

      2. **Multi-window.** Instagram exposes multiple Date Range presets
         depending on the account region/age (commonly 6 months, 1 year,
         2 years, and 3 years). Each preset has a proportional drift
         buffer (~5% via `_WINDOW_BUFFER_RATIO`) so older entries that
         fall within tolerance still trigger a warning.

    Guard rails against false positives:
      - Require >= _MIN_RELATIONSHIPS_FOR_TEMPORAL_CHECK entries total,
        so brand-new accounts with 5 followers don't trip the check.
      - Ignore entries with no usable timestamp.
      - If any type has zero timestamps, skip the check for that type.

    Note: this *cannot* definitively prove the data was truncated — a
    user whose account truly is younger than the window will also look
    suspicious. That's why it pairs with Signal 1 (folder-structure)
    rather than standing alone. False positives are acceptable here
    because the warning text is unambiguous about what to do.
    """
    warnings: list[str] = []

    if len(snapshot.relationships) < _MIN_RELATIONSHIPS_FOR_TEMPORAL_CHECK:
        return warnings

    by_type_timestamps: dict[RelationshipType, list[float]] = defaultdict(list)
    for rel in snapshot.relationships:
        if rel.timestamp is not None:
            by_type_timestamps[rel.relationship_type].append(rel.timestamp.timestamp())

    # Use `snapshot.captured_at` as the reference rather than `datetime.now()`.
    # Why: in production the parse run sets `captured_at`, and this detector
    # runs slightly after -- without anchoring here, a 195-day-old entry can
    # compute to span_days ~ 195.0001 (microseconds later), just barely
    # missing the inclusive `lo <= span_days <= hi` window and silently
    # failing to warn. Anchoring to `captured_at` keeps the comparison
    # self-consistent: parse timestamp ↔ captured_at ↔ detector.
    now = snapshot.captured_at
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    # Iterate in insertion order so warning order matches the data order
    # in the user's export -- sorted-by-value was alphabetically
    # deterministic but unrelated to how the user actually uploaded.
    for rel_type, timestamps in by_type_timestamps.items():
        if not timestamps:
            continue
        # `timestamps` here are POSIX floats gathered in the prior loop;
        # use them directly rather than re-iterating snapshot.relationships.
        oldest_ts_float = min(timestamps)
        span_days = (now.timestamp() - oldest_ts_float) / 86400.0

        if span_days < 0:
            # Future timestamp — Instagram API quirk. Skip this type.
            continue

        for lo, hi, preset_label in _windows_to_check():
            if lo <= span_days <= hi:
                display = _REL_TYPE_DISPLAY.get(rel_type, rel_type.value)
                warnings.append(
                    f"Your {display} list may be truncated by Instagram's "
                    f"'Last {preset_label}' Date Range (oldest ~{int(span_days)} days). "
                    f"Re-download with 'All time'."
                )
                break  # one warning per type is enough, even if 2 windows overlap

    return warnings


def detect_truncation_signals(
    zip_path: Path,
    snapshot: ConnectionsSnapshot | None = None,
) -> list[str]:
    """
    Inspect an uploaded Instagram export zip and return a list of warning
    messages when it shows signs of being truncated. Two independent
    signals are checked:

      1. **Structural** (`_check_structural_partial_export`): the zip's
         top-level folder layout looks like a partial-category download
         where Instagram would have defaulted the Date Range to "Last 1
         year" (or similar).

      2. **Temporal** (`_check_temporal_truncation`): per-type, the
         parsed relationship snapshot's oldest entry sits inside one of
         the known Instagram Date Range windows (≈6 months, 1 year, 2
         years, 3 years). Also catches mixed exports where followers
         are all-time but following was truncated.

    Both signal sources are needed because neither alone is conclusive:
      - The structural check misses the case where the user selected
        ALL categories but the Date Range was still one of the
        non-"All time" presets.
      - The temporal check fires on legitimately young Instagram
        accounts with all followers from this year — relying on it
        alone would generate false positives for new users.

    **IMPORTANT: this is best-effort heuristic detection, not a
    guarantee.** Instagram exports do not embed the Date Range they were
    generated with, so neither signal can be definitive. False
    positives (genuinely young accounts) and false negatives (custom or
    obscure Date Range presets we don't recognize) are both possible.
    The frontend renders every warning via `WarningsBanner` so the user
    sees every applicable reason their data may be incomplete.
    """
    warnings: list[str] = []
    warnings.extend(_check_structural_partial_export(zip_path))
    if snapshot is not None:
        warnings.extend(_check_temporal_truncation(snapshot))
    return warnings


# Back-compat alias: keep the old function name working so existing
# imports don't break.
def detect_partial_connections_export(
    zip_path: Path,
    snapshot: ConnectionsSnapshot | None = None,
) -> list[str]:
    return detect_truncation_signals(zip_path, snapshot)
