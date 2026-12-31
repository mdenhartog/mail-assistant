"""U-mail-triage-23: scripts/check.mjs starts the Python tools as modules (its node tests, run here so that CI runs them)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node is needed to run the tests of the script")
def test_given_the_check_script_when_its_node_tests_run_then_all_of_them_pass() -> None:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603
        [NODE, "--test", "scripts/check.test.mjs"], capture_output=True, text=True, cwd=ROOT, timeout=60, check=False
    )

    assert result.returncode == 0, result.stdout + result.stderr
