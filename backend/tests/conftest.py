"""Shared pytest fixtures.

The single most important thing this file does is redirect the
`USAGE_COUNTER_PATH` env var to a file inside pytest's `tmp_path` for
every test, BEFORE `reset_for_tests()` runs. Without this, the
storage module would silently write to `<repo>/dev_data/usage.json`
during tests — polluting the dev workspace and risking a git leak if
the .gitignore is ever re-shaped.

Two things to be careful about:

1. `monkeypatch.setenv` must happen *first*, before `reset_for_tests()`
   is called. The `reset_for_tests()` helper reloads the in-memory
   state and saves the path it's reading from; if the env var is set
   after that, the wrong path persists across the test.

2. We call `reset_for_tests()` both before and after the yield.
   - Before: ensures the current test starts with a clean in-memory
     `_state`, regardless of what leaked from previous tests / other
     processes.
   - After: ensures we don't leak in-memory state into the next test
     in the same process.
"""
import os

import pytest

from app.storage import usage


@pytest.fixture(autouse=True)
def _isolate_counter_path(monkeypatch, tmp_path):
    """Every test gets its own counter file inside pytest's tmp_path."""
    counter = tmp_path / "usage.json"
    # NOTE: must come BEFORE reset_for_tests() — see module docstring.
    monkeypatch.setenv("USAGE_COUNTER_PATH", str(counter))
    usage.reset_for_tests()

    yield

    usage.reset_for_tests()
