"""Shared test setup.

Without Home Assistant installed (the quick protocol job), the HA-dependent package
``__init__`` cannot be imported, so placeholder packages are registered and only the
HA-free submodules (``const``, ``protocol``) are loaded from their files. With Home
Assistant installed (pytest-homeassistant-custom-component), the real package is used.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = ROOT / "custom_components" / "playfi"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

HAS_HA = importlib.util.find_spec("homeassistant") is not None

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if not HAS_HA:

    def _register_package(name: str, path: Path) -> None:
        module = types.ModuleType(name)
        module.__path__ = [str(path)]
        sys.modules[name] = module

    _register_package("custom_components", ROOT / "custom_components")
    _register_package("custom_components.playfi", PACKAGE_DIR)
else:

    @pytest.fixture(autouse=True)
    def auto_enable_custom_integrations(enable_custom_integrations):
        """Let Home Assistant load custom_components/playfi in every HA test."""
        yield


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES
