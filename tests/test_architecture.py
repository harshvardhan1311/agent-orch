"""Architecture guard tests: module line budget, >1200 line warnings, and AST import boundaries."""

import ast
from pathlib import Path
import unittest
import warnings

import pytest

ROOT = Path(__file__).resolve().parent.parent
SESSION_STORE_LINE_BUDGET = 3345  # Exact post-F2 size of session_store.py; zero growth allowed.
LARGE_MODULE_LINE_LIMIT = 1200

STATIC_HELPERS = {
    "redact",
    "fs_utils",
    "safety",
    "sandbox",
    "runner",
    "model_config",
    "failover",
    "optimizer",
    "plan_engine",
    "brain_adapter",
    "comp_engine",
    "apply_service",
    "doctor",
    "server",
}


def _imported_modules(path: Path, *, top_level_only: bool = False) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    nodes = tree.body if top_level_only else ast.walk(tree)
    mods: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".", 1)[0])
    return mods


@pytest.mark.unit
class ArchitectureGuardTests(unittest.TestCase):
    def test_session_store_line_budget_and_large_module_warnings(self) -> None:
        ss_lines = len((ROOT / "session_store.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(
            ss_lines,
            SESSION_STORE_LINE_BUDGET,
            f"session_store.py grew to {ss_lines} lines (budget={SESSION_STORE_LINE_BUDGET}); extract instead of growing it.",
        )

        oversized: dict[str, int] = {}
        for py_file in sorted(ROOT.glob("*.py")):
            n = len(py_file.read_text(encoding="utf-8").splitlines())
            if n > LARGE_MODULE_LINE_LIMIT:
                oversized[py_file.name] = n
                warnings.warn(
                    f"Module {py_file.name} has {n} lines (> {LARGE_MODULE_LINE_LIMIT})",
                    UserWarning,
                    stacklevel=1,
                )

        # Only session_store.py is currently permitted above 1,200 lines until approved Phase F+ splits.
        self.assertEqual(set(oversized.keys()), {"session_store.py"}, f"Unexpected >1200-line module(s): {oversized}")

    def test_module_import_boundaries(self) -> None:
        ui_imports = _imported_modules(ROOT / "ui_server.py")
        self.assertNotIn("runner", ui_imports, "ui_server.py must not import runner directly")
        self.assertNotIn("sandbox", ui_imports, "ui_server.py must not import sandbox directly")

        for mod_name in sorted(STATIC_HELPERS):
            p = ROOT / f"{mod_name}.py"
            if not p.is_file():
                continue
            imps = _imported_modules(p)
            self.assertNotIn("session_store", imps, f"{p.name} must never import session_store")
            self.assertNotIn("ui_server", imps, f"{p.name} must never import ui_server")

        apply_imps = _imported_modules(ROOT / "apply_service.py")
        self.assertNotIn("comp_engine", apply_imps, "apply_service.py must not create cycle with comp_engine")

        cli_top_imps = _imported_modules(ROOT / "cli.py", top_level_only=True)
        self.assertNotIn("ui_server", cli_top_imps, "cli.py must lazy-import ui_server so `orch workers` works lightly")

    def test_ui_state_single_monotonic_assignment(self) -> None:
        import re
        js_txt = (ROOT / "ui_static" / "app.js").read_text(encoding="utf-8")
        hits = re.findall(r"\bapp\.state\s*=(?!=)", js_txt)
        self.assertEqual(len(hits), 1, f"Expected exactly 1 app.state assignment (inside adoptPostState), found {len(hits)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
