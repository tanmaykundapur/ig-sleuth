import logging
from datetime import datetime, timezone
from ..models.connections import Relationship, ConnectionsSnapshot
from ..models.common import RelationshipType


logger = logging.getLogger(__name__)


# Maps a top-level JSON key in an Instagram export file to a
# RelationshipType. Instagram ships several schemas historically:
#   - Legacy / structured: "relationships_followers", "relationships_following"
#   - Direct keys: "followers", "following"
#   - Aggregate files in partial exports (Connections + Personal info only):
#       a single `connections.json` may contain "followers", "following",
#       "blocked", "close_friends" all in one file.
# Adding new convertible keys here is the right place when Instagram adds
# new shapes — no other code change needed.
_KEY_TO_REL_TYPE: dict[str, RelationshipType] = {
    # Legacy / structured layouts
    "relationships_followers": RelationshipType.FOLLOWER,
    "relationships_following": RelationshipType.FOLLOWING,
    "close_friends": RelationshipType.CLOSE_FRIEND,
    "blocked": RelationshipType.BLOCKED,
    "restricted": RelationshipType.RESTRICTED,
    # Newer / direct-key / consolidated layouts
    "followers": RelationshipType.FOLLOWER,
    "following": RelationshipType.FOLLOWING,
    "people_you_follow": RelationshipType.FOLLOWING,
    "blocked_profiles": RelationshipType.BLOCKED,
    "restricted_profiles": RelationshipType.RESTRICTED,
}


def _parse_timestamp(ts) -> datetime | None:
    """
    Instagram stores Unix epoch seconds in `string_list_data[].timestamp`.
    Pydantic's default int->datetime coercion is fragile across versions, so
    we parse it ourselves and return None on any failure rather than crash.
    """
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc)
    except (ValueError, TypeError, OSError):
        return None


def unwrap_entries(
    file_data,
    default_type: RelationshipType | None = None,
) -> list[tuple[RelationshipType, dict]]:
    """
    Normalize a single Instagram export file's parsed JSON into a list of
    `(RelationshipType, entry_dict)` pairs.

    Two shapes:
      1. Flat list (newer followers/following exports) — every entry gets
         `default_type`. The caller provides the type because the file
         itself doesn't carry that info.
      2. Dict with typed relationship keys — each entry is typed by the
         key name via `_KEY_TO_REL_TYPE`. Used for legacy single-key files
         like {"relationships_following": [...]} AND for consolidated
         `connections.json` whose top-level keys indicate relation type.

    Returns an empty list (and logs a warning) for any dict whose keys
    don't match anything in `_KEY_TO_REL_TYPE`. This is the loud-failure
    mode we want when Instagram ships a new shape — it shows up in logs
    instead of silently giving the user zero counts.
    """
    pairs: list[tuple[RelationshipType, dict]] = []

    if isinstance(file_data, list):
        if default_type is None:
            logger.warning(
                "Flat-list Instagram file with no default_type; cannot infer "
                "relationship type. entries dropped. pass default_type=..."
            )
            return pairs
        for entry in file_data:
            pairs.append((default_type, entry))
        return pairs

    if isinstance(file_data, dict):
        matched = False
        for key, value in file_data.items():
            if not isinstance(value, list):
                continue
            rel_type = _KEY_TO_REL_TYPE.get(key)
            if rel_type is None:
                continue
            for entry in value:
                pairs.append((rel_type, entry))
            matched = True

        if matched:
            return pairs

        # No typed keys matched — log loudly so future Instagram schema
        # changes are visible in deployment logs.
        logger.warning(
            "Instagram export file has no known relationship keys; dropping. keys=%s",
            list(file_data.keys()),
        )

    return pairs


def _entry_to_relationship(entry: dict, rel_type: RelationshipType) -> Relationship | None:
    """
    Convert a single Instagram relationship entry to a Relationship model.

    Tolerates both export formats:
      - New:  { "string_list_data": [{ "value": "...", "href": "...", "timestamp": ... }] }
      - Old:  { "title": "...", "string_list_data": [{ "href": "...", "timestamp": ... }] }
        or even   { "title": "..." } (oldest format — no usable URL/timestamp)

    Returns None if the entry has no usable username (so we don't create an
    anonymous "" row that would later collapse multiple accounts together).
    """
    string_data = entry.get("string_list_data")

    if string_data:
        first = string_data[0] if isinstance(string_data, list) else string_data
        if not isinstance(first, dict):
            logger.warning("Skipping entry with malformed string_list_data: %r", first)
            return None
        username = entry.get("title") or first.get("value") or ""
        profile_url = first.get("href") or ""
        timestamp = _parse_timestamp(first.get("timestamp"))
    else:
        # Oldest format — title only, no URL/timestamp.
        username = entry.get("title") or ""
        profile_url = entry.get("href") or ""
        timestamp = None

    if not username:
        return None

    return Relationship(
        username=username,
        profile_url=profile_url,
        timestamp=timestamp,
        relationship_type=rel_type,
    )


def parse_connections(
    raw_followers: list[dict],
    raw_following: list[dict],
    raw_close_friends: list[dict] | None = None,
    raw_consolidated: list[dict] | None = None,
) -> ConnectionsSnapshot:
    """
    Parse all the JSON files we extracted from an Instagram export into a
    `ConnectionsSnapshot`.

    Two kinds of inputs:
      - **Per-type** (`raw_followers`, `raw_following`, `raw_close_friends`):
        Already-typed files loaded by base name. Their entries are known to
        be of the named type, so flat lists are accepted as-is.
      - **Consolidated** (`raw_consolidated`): Aggregate exports like
        `connections.json` whose entries' types are inferred from the
        top-level JSON keys via `_KEY_TO_REL_TYPE`. Used for partial exports
        where Instagram bundles followers + following + blocked into one
        file.

    Dedup is on `(username, relationship_type)`. The snapshot is what the
    frontend filter-codes for follower/following counts, so dedup happens
    BEFORE the snapshot is built (the user's reported symptom).
    """
    relationships: list[Relationship] = []
    seen: set[tuple[str, RelationshipType]] = set()

    def _add(rel: Relationship | None) -> None:
        if rel is None:
            return
        identifier = (rel.username, rel.relationship_type)
        if identifier in seen:
            return
        seen.add(identifier)
        relationships.append(rel)

    for default_type, files in (
        (RelationshipType.FOLLOWER, raw_followers),
        (RelationshipType.FOLLOWING, raw_following),
        (RelationshipType.CLOSE_FRIEND, raw_close_friends or []),
    ):
        for file_data in files:
            for rel_type, entry in unwrap_entries(file_data, default_type):
                _add(_entry_to_relationship(entry, rel_type))

    if raw_consolidated:
        for file_data in raw_consolidated:
            # No default_type here — file must carry its own typed keys.
            for rel_type, entry in unwrap_entries(file_data):
                _add(_entry_to_relationship(entry, rel_type))

    captured_at = datetime.now(timezone.utc)
    return ConnectionsSnapshot(captured_at=captured_at, relationships=relationships)
