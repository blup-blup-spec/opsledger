"""Checks that the two lists of packages are the same. Vercel reads pyproject.toml, Docker reads requirements.txt."""
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent


class Packages(unittest.TestCase):
    def test_both_lists_are_the_same(self):
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        self.assertEqual(project["dependencies"], (ROOT / "requirements.txt").read_text(encoding="utf-8").split())
