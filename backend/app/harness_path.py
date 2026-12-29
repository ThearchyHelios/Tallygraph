"""Expose local Harness packages without loading runtime ports or HTTP routers."""
from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _pkg_src in (
    _REPO_ROOT / "packages" / "harness" / "src",
    _REPO_ROOT / "packages" / "sdk-py" / "src",
    _REPO_ROOT / "packages" / "tui" / "src",
):
    _p = str(_pkg_src)
    if _pkg_src.is_dir() and _p not in sys.path:
        sys.path.insert(0, _p)
