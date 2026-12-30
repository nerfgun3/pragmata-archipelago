"""Patch a name in every live_runner module that imports it (a patch on only one of them would pass silently)."""

from __future__ import annotations

import contextlib
import importlib
import pkgutil
import sys
from unittest import mock

import live_runner


def _modules_with(name: str) -> list:
    """Every live_runner module (and the runner entry while it still defines it) that has the attribute."""
    for info in pkgutil.iter_modules(live_runner.__path__):
        importlib.import_module(f"live_runner.{info.name}")
    mods = [m for n, m in sorted(sys.modules.items()) if n.startswith("live_runner.") and hasattr(m, name)]
    # tests import the entry script as `live_session` or as `tools.live_session`
    mods += [m for n, m in sorted(sys.modules.items()) if n.split(".")[-1] == "live_session" and hasattr(m, name)]
    return mods


@contextlib.contextmanager
def patch_everywhere(name: str, replacement):
    """Replace ``name`` with ``replacement`` in every runner module that looks it up."""
    with contextlib.ExitStack() as stack:
        for mod in _modules_with(name):
            stack.enter_context(mock.patch.object(mod, name, replacement))
        yield


def patch_grant_kind_of(replacement):
    return patch_everywhere("grant_kind_of", replacement)


def patch_delivery_states(replacement):
    return patch_everywhere("delivery_states", replacement)
