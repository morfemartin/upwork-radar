"""Command plugins. Each module here exposes ``register(app)`` and owns its commands,
so parallel streams add CLI commands without touching ``cli.py``."""

from __future__ import annotations

import importlib
import pkgutil


def register_all(app) -> None:
    for mod in sorted(m.name for m in pkgutil.iter_modules(__path__)):
        module = importlib.import_module(f"{__name__}.{mod}")
        if hasattr(module, "register"):
            module.register(app)
