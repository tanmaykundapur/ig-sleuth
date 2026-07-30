"""
Smoke tests for `app.main`: importing the module succeeds and the
public `/stats` route is registered.

These tests guard against *decoration-time* regressions — most
notably slowapi's `@limiter.limit`, which raises `Exception(
"No \"request\" or \"websocket\" argument on function ...")` at
import time when its wrapped handler lacks a parameter literally
named `request` or `websocket`. Storage-layer unit tests don't
trigger this because they never import `app.main`.

If you remove any of these tests, please add a CI step that
boots the FastAPI app (`uvicorn app.main:app`) — otherwise a
similar decorator-time regression can ship undetected.
"""

import inspect

from fastapi import FastAPI
from fastapi.routing import APIRoute


def test_app_module_imports_without_raising():
    """The FastAPI app instance is constructed successfully.

    Catches slowapi / FastAPI / pydantic import-time errors that
    no other test in this suite exercises.

    NOTE: the import is INSIDE the test body (not at module top)
    on purpose. A module-top import would run during pytest
    collection, BEFORE the autouse tmp_path / USAGE_COUNTER_PATH
    fixture has redirected storage. Currently safe because
    `main.py` doesn't call storage at import time, but if anyone
    ever adds a top-level `_ = get_public_stats()` warmup, the
    test would silently write to `dev_data/usage.json` — exactly
    the kind of landmine this fixture exists to prevent.
    """
    from app.main import app
    assert isinstance(app, FastAPI)


def test_stats_route_is_registered_as_get():
    """The `/stats` endpoint is registered and accepts GET.

    Decorator ordering matters: `@limiter.limit` is applied BEFORE
    `@app.get`, and slowapi validates the underlying function's
    signature at decoration time. This test asserts the right
    thing survived that validation.
    """
    from app.main import app
    stats_routes = [
        r for r in app.routes
        if isinstance(r, APIRoute) and getattr(r, "path", None) == "/stats"
    ]
    assert len(stats_routes) == 1, (
        f"Expected exactly one /stats route, found {len(stats_routes)}"
    )
    methods = stats_routes[0].methods or set()
    assert "GET" in methods, f"/stats must accept GET; methods={methods}"


def test_stats_handler_accepts_a_request_param():
    """The /stats handler MUST accept a parameter literally named
    `request` for slowapi's `@limiter.limit` to work. This guards
    against future "cleanup" renames that would silently re-break
    the server at import time.

    `inspect.signature` (not `co_varnames[:co_argcount]`) follows
    `__wrapped__` chains on decorator-wrapped functions and is
    resilient to a refactor like `def stats(*, request: Request)`
    where `request` becomes KEYWORD_ONLY.
    """
    from app.main import app
    stats_routes = [
        r for r in app.routes
        if isinstance(r, APIRoute) and getattr(r, "path", None) == "/stats"
    ]
    assert len(stats_routes) == 1
    sig = inspect.signature(stats_routes[0].endpoint)
    assert "request" in sig.parameters, (
        f"/stats handler must accept a `request` parameter "
        f"(slowapi inspects by NAME, not by type); got "
        f"{list(sig.parameters)}"
    )
