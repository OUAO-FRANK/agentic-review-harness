import subprocess
import sys
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    def test_project_builds_an_installable_wheel(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            build_root = Path(temp_dir) / "project"
            build_root.mkdir()
            for filename in ("pyproject.toml", "requirements.txt", "README.md"):
                shutil.copy2(ROOT / filename, build_root / filename)
            for directory in ("diffledger", "evoagent", "web", "skills", "evaluation_data"):
                shutil.copytree(
                    ROOT / directory, build_root / directory,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            wheel_dir = Path(temp_dir) / "wheelhouse"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-deps",
                    "--no-build-isolation",
                    "--wheel-dir",
                    wheel_dir,
                    str(build_root),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            wheels = list(wheel_dir.glob("diffledger-*.whl"))
            self.assertEqual(1, len(wheels))
            with zipfile.ZipFile(wheels[0]) as archive:
                members = set(archive.namelist())
                for module in ("__init__", "admin", "maintenance", "review/workspace"):
                    self.assertIn(f"evoagent/{module}.py", members)
                for asset in ("skills/reliability-review/SKILL.md", "evaluation_data/pr_diff_100.jsonl"):
                    self.assertIn("diffledger/assets/" + asset, members)
                for asset in (ROOT / "web").iterdir():
                    if asset.suffix in (".html", ".css", ".js"):
                        self.assertIn(f"diffledger/assets/web/{asset.name}", members)
                entry_points = [
                    name for name in archive.namelist() if name.endswith("entry_points.txt")
                ]
                self.assertEqual(1, len(entry_points))
                self.assertIn("diffledger = diffledger.cli:entrypoint", archive.read(entry_points[0]).decode())
                self.assertIn(
                    "agentic-review = evoagent.cli:entrypoint",
                    archive.read(entry_points[0]).decode("utf-8"),
                )


if __name__ == "__main__":
    unittest.main()
