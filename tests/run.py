"""Run every required suite in an isolated, offline test environment."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHORTS = ROOT / "plugins/plostack/skills/kpop-shortform-autopilot"


def block_network(event, args):
    if event == "socket.connect":
        raise AssertionError("Unexpected network access in offline tests")


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.addaudithook(block_network)
    with tempfile.TemporaryDirectory() as home:
        for key in list(os.environ):
            if key.startswith(("KPOP_", "PLOSTACK_", "TIKTOK_")) or key == "PYTHONPATH":
                del os.environ[key]
        os.environ.update(HOME=home, USERPROFILE=home, PYTHONDONTWRITEBYTECODE="1")
        sys.path.insert(0, str(SHORTS))
        for folder in (ROOT, SHORTS):
            os.chdir(folder)
            suite = unittest.TestLoader().discover(str(folder / "tests"))
            if not suite.countTestCases():
                raise SystemExit(f"No tests discovered in {folder.name}")
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            if not result.wasSuccessful() or result.skipped:
                raise SystemExit(1)
