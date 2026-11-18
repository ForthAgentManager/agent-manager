"""Sub-agent dispatcher package."""

from pathlib import Path

HUB_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_ROOT = Path(__file__).resolve().parent
SCHEMAS_DIR = PACKAGE_ROOT / "schemas"
RENDERED_DIR = PACKAGE_ROOT / "rendered"
DEFAULT_LANES_PATH = HUB_ROOT / "lanes.json"
DEFAULT_HUB_CONFIG_PATH = HUB_ROOT / "config.json"
DEFAULT_HOSTS_DIR = HUB_ROOT / "hosts"

__all__ = [
    "HUB_ROOT",
    "PACKAGE_ROOT",
    "SCHEMAS_DIR",
    "RENDERED_DIR",
    "DEFAULT_LANES_PATH",
    "DEFAULT_HUB_CONFIG_PATH",
    "DEFAULT_HOSTS_DIR",
]
