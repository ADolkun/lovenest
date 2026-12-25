"""Self-check for backend/.importlinter and imports.sh, on a stand-in tree.

Run directly: uv run --locked --project tools python tools/checks/test_imports.py
"""

from __future__ import annotations

import configparser
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import override

ROOT = Path(__file__).resolve().parents[2]
COPIED = ("backend/.importlinter", "tools/checks/imports.sh", "tools/pyproject.toml", "tools/uv.lock")
MODULES = (
    "app/main",
    "app/api/rules",
    "app/agents/api/chat",
    "app/models/account",
    "app/schemas/account",
    "app/agents/models/agent",
    "app/agents/schemas/agent",
    "app/services/ledger",
    "app/agents/services/runner",
    "mcp_server/tools/rules",
)

REFUSED = {
    "a model imports a service": ("app/models/planted", "from app.services import ledger"),
    "a schema imports an agent service": ("app/schemas/planted", "from app.agents.services import runner"),
    "a service imports a router": ("app/services/planted", "from app.api import rules"),
    "a tool imports an agent router": ("mcp_server/tools/planted", "from app.agents.api import chat"),
    "a service imports FastAPI": ("app/services/planted", "from fastapi import HTTPException"),
    "a FastAPI submodule": ("app/services/planted", "from fastapi.responses import Response"),
    "Starlette underneath": ("app/services/planted", "from starlette.datastructures import UploadFile"),
    "inside a function": ("app/services/planted", "def late():\n    import fastapi"),
    "for types only": (
        "app/services/planted",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import fastapi",
    ),
    "in a new subpackage": ("app/services/new/planted", "import fastapi"),
}
ALLOWED = {
    "a service imports a service": ("app/services/planted", "from app.services import ledger"),
    "a router imports FastAPI": ("app/api/planted", "from fastapi import APIRouter"),
    "app.main imports a router": ("app/main", "from app.api import rules\nfrom app.agents.api import chat"),
}


class ImportContractTests(unittest.TestCase):
    @classmethod
    @override
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.root = Path(directory.name)
        for name in COPIED:
            (cls.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, cls.root / name)
        for module in MODULES:
            cls.write(module, "")
        # import-linter refuses a listed exception that matches nothing.
        config = configparser.ConfigParser()
        config.read(ROOT / "backend/.importlinter")
        listed: dict[str, list[str]] = {}
        for section in config.sections():
            for line in config[section].get("ignored_imports", "").split("\n"):
                if line.strip():
                    importer, imported = (part.strip() for part in line.split("->"))
                    listed.setdefault(importer, []).append(imported)
        # An import of a module the tree lacks counts as one of its package, which matches no line.
        for imported in {name for names in listed.values() for name in names}:
            if imported.startswith(("app.", "mcp_server.")) and imported.replace(".", "/") not in MODULES:
                cls.write(imported.replace(".", "/"), "")
        for importer, names in listed.items():
            cls.write(importer.replace(".", "/"), "".join(f"import {name}\n" for name in names))

    @classmethod
    def write(cls, module: str, body: str) -> None:
        path = cls.root / "backend" / f"{module}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        package = path.parent
        while package != cls.root / "backend":
            (package / "__init__.py").touch()
            package = package.parent
        path.write_text(body)

    def plant(self, module: str, body: str) -> subprocess.CompletedProcess[str]:
        path = self.root / "backend" / f"{module}.py"
        before = path.read_text() if path.exists() else None
        self.write(module, body + "\n")
        try:
            return self.run_contracts()
        finally:
            path.write_text(before) if before is not None else path.unlink()

    def run_contracts(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(self.root / "tools/checks/imports.sh")], capture_output=True, text=True, check=False)

    def test_the_stand_in_tree_passes(self) -> None:
        result = self.run_contracts()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_refused(self) -> None:
        for case, planted in REFUSED.items():
            with self.subTest(case):
                result = self.plant(*planted)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("BROKEN", result.stdout)

    def test_allowed(self) -> None:
        for case, planted in ALLOWED.items():
            with self.subTest(case):
                result = self.plant(*planted)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_directory_without_a_package_marker_fails(self) -> None:
        unmarked = self.root / "backend/app/services/unmarked"
        for name, module in (("holds Python", "thing.py"), ("holds only a package", "deep/thing.py")):
            with self.subTest(name):
                path = unmarked / module
                path.parent.mkdir(parents=True)
                path.write_text("import fastapi\n")
                if path.parent != unmarked:
                    (path.parent / "__init__.py").touch()
                try:
                    result = self.run_contracts()
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("app/services/unmarked\n", result.stderr)
                finally:
                    shutil.rmtree(unmarked)


if __name__ == "__main__":
    unittest.main()
