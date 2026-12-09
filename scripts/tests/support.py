"""Shared helpers for the script tests."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1]


def load_script(module_name: str, file_name: str):
    """Load scripts/<file_name> by path under a private module name.

    scripts/secrets.py must never be imported as "secrets" (standard library name).
    """
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS_DIR / file_name)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
