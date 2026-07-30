export type RelationshipType =
    | "follower"
    | "following"
    | "close_friend"
    | "blocked"
    | "restricted"
    | "pending_sent"
    | "pending_received";

export interface Relationship {
    username: string;
    profile_url: string;
    timestamp: string | null; // ISO date string over the wire, not a Date object
    relationship_type: RelationshipType;
}

export interface ConnectionsSnapshot {
    captured_at: string;
    relationships: Relationship[];
}

export type FollowedFirst = "you" | "them" | "same_time";

export interface ConnectionsAnalysisResult {
    snapshot: ConnectionsSnapshot;
    mutuals: string[];
    not_following_back: string[];
    not_followed_back_by_you: string[];
    followed_first: Record<string, FollowedFirst>;
}

export interface ProfileInfo {
    name: string;
    username: string;
    email: string | null;
    profile_picture_url: string | null;
}

export interface AnalyzeResponse {
    connections: ConnectionsAnalysisResult;
    profile: ProfileInfo;
    warnings?: string[];
}

export interface MutualTimeline {
    username: string;
    followedThemSince: string; // your following.timestamp
    followedYouSince: string; // their follower.timestamp
    gapDays: number;
    followedFirst: "you" | "them" | "same_time";
}

/**
 * Mirror of the backend `UsageStats` pydantic model surfaced at
 * `GET /stats`. Kept in sync manually — the backend is the source of
 * truth (see `backend/app/models/usage.py`). Only fields the frontend
 * reads are typed here; extras from the backend are ignored.
 *
 * Privacy contract (enforced server-side, mirrored here): NO IPs,
 * NO user-agents, NO session ids, NO upload content — just running
 * counters and day-granularity timestamps.
 */
export interface UsageStats {
    total_analyses: number;
    successful_parses: number;
    failed_uploads: number;
    warnings_fired: number;
    first_used_at: string | null; // ISO datetime string over the wire
    last_used_at: string | null;  // ISO datetime string over the wire
    by_day: Record<string, number>; // YYYY-MM-DD -> count
    p50_process_ms: number;
    p95_process_ms: number;
}
