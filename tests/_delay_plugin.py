"""Opt-in slow-runner proof: AP_TEST_DELAY=1.5 pytest -p tests._delay_plugin.

Pause at in-process entry points, after fixture setup and before the application
reads its clocks. Nested entry points share one pause; sleep always uses real time.
The default pytest file pattern does not collect this module.
"""

from __future__ import annotations

import os
import time
from functools import wraps
from math import isfinite

import pytest

_sleep = time.sleep
_WRAPPERS = pytest.StashKey()
_BENCHMARK = pytest.StashKey()


def pytest_configure(config):
    value = os.environ.get("AP_TEST_DELAY")
    if value is None:
        return
    delay = float(value)
    if not isfinite(delay) or delay < 0:
        raise pytest.UsageError("AP_TEST_DELAY must be finite and nonnegative")

    from agent_postmortem import cli, hook_gate, hooks_cli, issues, report, status

    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    active = False

    def delayed(function):
        @wraps(function)
        def call(*args, **kwargs):
            nonlocal active
            if active or config.stash.get(_BENCHMARK, False):
                return function(*args, **kwargs)
            active = True
            try:
                _sleep(delay)
                return function(*args, **kwargs)
            finally:
                active = False

        return call

    config.stash[_WRAPPERS] = (patch, delayed)
    # Install before collection so `from ... import main` keeps the delayed entry.
    for module, names in (
        (cli, ("main",)),
        (hooks_cli, ("dispatch", "post_tool_check")),
        (hook_gate, ("run",)),
        (status, ("snapshot", "render_text")),
        (report, ("render_run_text", "render_scan_triage_text", "render_scan_text")),
        (issues, ("render_text", "scan_lines")),
    ):
        for name in names:
            original = getattr(module, name)
            wrapped = delayed(original)
            patch.setattr(module, name, wrapped)
            # The hook uses identity to pass its already-read session inventory.
            if module is hooks_cli and original is hooks_cli._DEFAULT_POST_TOOL_CHECK:
                patch.setattr(hooks_cli, "_DEFAULT_POST_TOOL_CHECK", wrapped)


def pytest_collection_modifyitems(config, items):
    if _WRAPPERS not in config.stash:
        return
    patch, delayed = config.stash[_WRAPPERS]
    # These helpers capture now before calling an application function that takes
    # an explicit timestamp. Pause before that capture, rather than after it.
    for module in {item.module for item in items}:
        if module.__name__.split(".")[-1] == "test_tool_wait":
            for name in ("_open", "_background"):
                patch.setattr(module, name, delayed(getattr(module, name)))


def pytest_runtest_setup(item):
    if _WRAPPERS in item.config.stash:
        # Execution benchmarks measure application cost, excluding the injected
        # runner pause. Their original budgets remain in force.
        item.config.stash[_BENCHMARK] = item.get_closest_marker("benchmark") is not None
