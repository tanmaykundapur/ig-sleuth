// islands/StatsCounter.tsx
//
// Live "Over X accounts analyzed" social-proof widget for the Hero,
// driven by the anonymous GET /stats endpoint. No cookies, no
// fingerprinting, no localStorage — every render is a fresh request.
//
// The component is intentionally tiny: a single `fetch` on mount and
// every 5 minutes thereafter, a rolling ease-out animation on the
// displayed total, and a friendly "Be the first to try InstaSleuth."
// fallback when the backend isn't reachable, isn't configured for the
// current deploy, or genuinely has zero traffic so far.
//
// Subtitle-style social-proof line: shown right under the caption
// (above DashboardPreview + CTA) so it reads as a quiet continuation
// of "why upload?" rather than a competing headline. The number sits
// one step up in size (`text-base md:text-lg` vs surrounding
// `text-sm md:text-base`) and adds `font-bold` + `text-gray-900` for
// emphasis — the visual weight stays with the h1 above and the CTA
// below. The sparkline (14-day activity) and the manual refresh
// button sit inline alongside the count, separated by quiet gaps,
// and wrap onto a second line on narrow viewports.
import { useEffect, useRef, useState } from "react";
import type { UsageStats } from "../lib/types";
import { apiBase } from "../lib/api";

const REFRESH_INTERVAL_MS = 5 * 60 * 1000;

function easeOutCubic(t: number) {
    return 1 - Math.pow(1 - t, 3);
}

function AnimatedNumber({ value }: { value: number }) {
    const [display, setDisplay] = useState(value);
    const rafRef = useRef<number | null>(null);

    useEffect(() => {
        // Cancel any in-flight animation so two rapid prop updates don't
        // compete for the same animation frame.
        if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);

        const from = display;
        const start = performance.now();
        const duration = 900;

        const tick = (now: number) => {
            const p = Math.min(1, (now - start) / duration);
            const eased = easeOutCubic(p);
            const v = Math.round(from + (value - from) * eased);
            setDisplay(v);
            if (p < 1) {
                rafRef.current = requestAnimationFrame(tick);
            } else {
                rafRef.current = null;
            }
        };

        rafRef.current = requestAnimationFrame(tick);
        return () => {
            if (rafRef.current !== null) cancelAnimationFrame(rafRef.current);
        };
        // We deliberately exclude `display` from deps; it changes every
        // animation frame and would cause the effect to re-run constantly.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [value]);

    return <>{display.toLocaleString()}</>;
}

/**
 * Tiny inline sparkline of the last 14 days of analyses. Pure SVG,
 * inherits text color so it adapts to dark/light themes automatically.
 * No axis, no labels — bars communicate "active and growing" at a
 * glance without competing with the headline number.
 *
 * IMPORTANT: date arithmetic runs in UTC, matching the server's
 * `datetime.now(timezone.utc).date().isoformat()` bucket key. Doing
 * the loop in *local* time and serialising via `toISOString()` would
 * silently mis-align the rightmost bar by one day for anyone west of
 * UTC — the server bucket key would never match a local-time key.
 */
function RecentActivitySparkline({
    byDay,
}: {
    byDay: Record<string, number>;
}) {
    if (Object.keys(byDay).length === 0) return null;

    // Anchor "today" in UTC (matches the server's bucket key format).
    const DAYS = 14;
    const MS_PER_DAY = 86400000;
    const series: number[] = [];
    const now = new Date();
    const todayUtcMs = Date.UTC(
        now.getUTCFullYear(),
        now.getUTCMonth(),
        now.getUTCDate(),
    );
    for (let i = DAYS - 1; i >= 0; i--) {
        const d = new Date(todayUtcMs - i * MS_PER_DAY);
        // YYYY-MM-DD in UTC, identical to the server's date().isoformat().
        const key = d.toISOString().slice(0, 10);
        series.push(byDay[key] ?? 0);
    }
    const max = Math.max(...series, 1);
    const W = 14 * 4; // 14 bars × 4px stride
    const H = 14;
    return (
        <svg
            className="text-emerald-500"
            width={W}
            height={H}
            viewBox={`0 0 ${W} ${H}`}
            aria-hidden="true"
        >
            {series.map((v, i) => {
                const h = Math.max(2, (v / max) * (H - 2));
                return (
                    <rect
                        key={i}
                        x={i * 4}
                        y={H - h}
                        width={2}
                        height={h}
                        rx={1}
                        fill="currentColor"
                        opacity={v > 0 ? 0.85 : 0.15}
                    />
                );
            })}
        </svg>
    );
}

export default function StatsCounter() {
    const [stats, setStats] = useState<UsageStats | null>(null);
    const [unreachable, setUnreachable] = useState(false);
    const [tick, setTick] = useState(0); // bumped on manual refresh

    useEffect(() => {
        // `active` prevents state updates after unmount during the fetch
        // round-trip — important because /analyze workers may redeploy
        // while a poll is in flight.
        let active = true;
        let timer: number | undefined;

        const fetchOnce = async () => {
            try {
                const r = await fetch(`${apiBase()}/stats`, {
                    // No cookies, no credentials. The privacy-respecting
                    // choice AND avoids needing CORS credential support.
                    credentials: "omit",
                    cache: "no-store",
                    headers: { Accept: "application/json" },
                });
                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                const data: UsageStats = await r.json();
                if (!active) return;
                setStats(data);
                setUnreachable(false);
            } catch {
                if (!active) return;
                setUnreachable(true);
            }
        };

        fetchOnce();
        timer = window.setInterval(fetchOnce, REFRESH_INTERVAL_MS);
        return () => {
            active = false;
            if (timer !== undefined) window.clearInterval(timer);
        };
    }, [tick]);

    const onRefresh = () => setTick((n) => n + 1);

    if (unreachable) {
        // Degraded mode: don't show a broken "..." or an alarming number.
        // Just announce ourselves subtly so the layout stays intact.
        return (
            <span
                className="inline-flex items-center gap-1.5 text-xs text-gray-400"
                title="Stats endpoint unreachable — try again later"
            >
                <span className="size-1.5 rounded-full bg-gray-300" />
                InstaSleuth
            </span>
        );
    }

    if (!stats) {
        // Skeleton — indistinguishable from a quiet pre-hydration moment.
        // `aria-atomic="true"` makes screen readers announce the FULL
        // skeleton text once, not the diff each time the dot colour
        // changes (it pulses) or a re-render swaps a child text node.
        return (
            <span
                className="inline-flex items-center gap-1.5 text-xs text-gray-400"
                aria-live="polite"
                aria-atomic="true"
            >
                <span className="size-1.5 rounded-full bg-emerald-300 animate-pulse" />
                <span className="font-medium tabular-nums">…</span>
                <span>accounts analyzed</span>
            </span>
        );
    }

    const total = stats.total_analyses;

    // Zero-traffic: — say so explicitly instead of showing "0 accounts
    // analyzed", which reads as broken and undermines the social-proof
    // signal we worked to build. This is also our honest first-impression
    // copy when the counter is brand-new (e.g. immediately after deploy).
    if (total === 0) {
        return (
            <span className="inline-flex items-center gap-1.5 text-xs text-gray-500">
                <span
                    className="size-1.5 rounded-full bg-emerald-500 animate-pulse"
                    aria-hidden="true"
                />
                <span>
                    <span className="font-semibold text-gray-800">
                        Be the first
                    </span>{" "}
                    to analyze your Instagram data
                </span>
            </span>
        );
    }

    // Hero variant: shown right under the caption (above DashboardPreview
    // + CTA) as a quiet subtitle-style social-proof line. The number is
    // only modestly larger than its surrounding text — visual weight
    // stays with the h1 above and the CTA below.
    //
    // Aggregates (per-analysis success rate, p50/p95 latency, daily
    // bucketing) remain exposed on the JSON endpoint `/stats` for
    // self-monitoring via curl, but the public Hero counter is
    // intentionally narrow — just count + sparkline + manual refresh.
    return (
        <div
            className="flex items-center justify-center gap-3 sm:gap-4 text-sm md:text-base text-gray-500 flex-wrap"
            aria-live="polite"
            aria-atomic="true"
        >
            <div className="inline-flex items-center gap-1.5">
                <span
                    className="size-1.5 rounded-full bg-emerald-500"
                    aria-hidden="true"
                />
                <span className="text-gray-700">
                    Over{" "}
                    <span className="font-bold text-gray-900 tabular-nums text-base md:text-lg">
                        <AnimatedNumber value={total} />
                    </span>{" "}
                    {total === 1 ? "account analyzed" : "accounts analyzed"}
                </span>
            </div>

            {Object.keys(stats.by_day).length > 0 && (
                <div
                    className="inline-flex items-center"
                    title="Analyses per day, last 14 days"
                >
                    <RecentActivitySparkline byDay={stats.by_day} />
                </div>
            )}

            <button
                type="button"
                onClick={onRefresh}
                aria-label="Refresh usage stats"
                title="Refresh stats"
                className="inline-flex items-center gap-1 text-gray-300 hover:text-gray-600 transition-colors"
            >
                <svg
                    width="11"
                    height="11"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                >
                    <path d="M21 12a9 9 0 1 1-3-6.7" />
                    <path d="M21 4v5h-5" />
                </svg>
            </button>
        </div>
    );
}
