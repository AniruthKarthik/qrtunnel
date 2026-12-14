"""Access static assets bundled with the wheel and source distribution."""

from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=None)
def asset(name):
    return (Path(__file__).with_name("assets") / name).read_text(encoding="utf-8")
