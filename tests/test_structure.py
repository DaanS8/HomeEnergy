"""The measured facts and the bill stay independent of what is read or derived from them."""

import ast
import unittest
from pathlib import Path

import home_energy


ROOT = Path(home_energy.__file__).parent
ABOVE = {"usage": {"prices", "billing", "ev", "reports", "api", "cli"},
         "prices": {"usage", "billing", "ev", "reports", "api", "cli"},
         "billing": {"ev", "reports", "api", "cli"},
         "ev": {"reports", "api", "cli"},
         "reports": {"api", "cli"}}


class StructureTests(unittest.TestCase):
    def test_packages_only_import_the_layers_below_them(self):
        for package, forbidden in ABOVE.items():
            paths = list((ROOT / package).glob("*.py"))
            self.assertTrue(paths, package)
            for path in paths:
                imports = [node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                           if isinstance(node, ast.ImportFrom) and node.level == 2]
                imported = {(node.module or alias.name).split(".")[0] for node in imports for alias in node.names}
                self.assertFalse(imported & forbidden, path.name)
