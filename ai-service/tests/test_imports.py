import subprocess
import sys
from pathlib import Path


def test_product_schema_can_be_imported_before_policy_modules() -> None:
    project_root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", "import app.schemas.products"],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
