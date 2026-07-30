/**
 * Resolve the backend API base URL.
 *
 * Order of precedence:
 *   1. `import.meta.env.PUBLIC_API_URL` — set in production deploys
 *      (FastAPI Cloud exposes the backend at a separate origin).
 *   2. `window.location.origin` — the local dev case where Astro
 *      proxies `/analyze` to the FastAPI server via Vite's dev
 *      middleware, so the same origin works.
 *
 * Server-side rendering (Astro build) skips the `window` branch.
 *
 * Both `UploadForm` and `StatsCounter` import this — keep them in sync.
 *
 * If called from a context where neither env nor window is available
 * (Astro SSR / build), this returns "" and emits a single
 * `console.warn` for the lifetime of the bundle. The warn is guarded
 * by `_apiBaseWarned` (declared below this doc comment) so it doesn't
 * flood the console on every poll.
 */

// Module-private: warn-once guard for the SSR fallback path. Declared
// at the top of the module (not after the function that uses it) so
// `no-use-before-define` linter rules don't trip. The flag persists for
// the lifetime of the JS bundle, so successive `apiBase()` calls that
// hit the SSR path only warn the first time.
let _apiBaseWarned = false;

export function apiBase(): string {
    if (import.meta.env.PUBLIC_API_URL) {
        return import.meta.env.PUBLIC_API_URL;
    }
    if (typeof window !== "undefined") {
        return window.location.origin;
    }
    // SSR / build-time fallback. Warn-once per process (the warn is
    // diagnostic, not load-bearing — emitting it on every poll would
    // spam the browser console every 5 minutes without adding signal).
    // `PUBLIC_API_URL` missing in CI / Astro build is the only realistic
    // path that gets here, so a single warning is enough.
    if (typeof console !== "undefined" && !_apiBaseWarned) {
        _apiBaseWarned = true;
        console.warn(
            "[InstaSleuth] apiBase(): no PUBLIC_API_URL and no window — " +
                "returning empty string. Check your deployment env.",
        );
    }
    return "";
}
