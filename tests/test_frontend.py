"""Executable browser-logic contracts, without a browser or network access."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize("script", ["loading_regression.cjs", "plan_contract.cjs"])
def test_frontend_contract(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js18+ is required for frontend VM regression tests")
    result = subprocess.run([node, str(Path(__file__).parent / "frontend" / script)],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS:" in result.stdout
