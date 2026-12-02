"""V2.18 Phase 5 item 1: requirements.txt must pin every package.

An unpinned install drifts: a new yfinance/pandas/requests/matplotlib
release can silently change bot behaviour on the next Actions run.
"""
import re
from importlib import metadata
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([0-9][^ \s]*)$")


def _pins():
    pins = {}
    for line in (REPO / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = PIN_RE.match(line)
        assert m, f"unpinned requirement: {line!r}"
        pins[m.group(1).lower()] = m.group(2)
    return pins


def test_all_requirements_pinned():
    pins = _pins()
    assert set(pins) == {"yfinance", "pandas", "requests", "matplotlib",
                         "numpy"}, f"unexpected pins: {sorted(pins)}"


def test_pinned_versions_match_installed():
    """The pinned versions are the ones the suite actually runs against."""
    for name, version in _pins().items():
        installed = metadata.version(name)
        assert installed == version, f"{name}: pinned {version}, installed {installed}"
