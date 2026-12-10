"""Check the site-capabilities contract and that the skill covers it."""

from pathlib import Path
import re
import unittest

try:
    import yaml
except ImportError:  # the rest of the repository is stdlib-only
    yaml = None

SKILL_DIR = Path(__file__).resolve().parent.parent / "skills" / "site-capabilities"
NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class SiteCapabilitiesContractTests(unittest.TestCase):
    def setUp(self):
        self.contract = yaml.safe_load((SKILL_DIR / "references" / "contract.yaml").read_text(encoding="utf-8"))
        self.skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")

    def test_shape(self):
        self.assertEqual(self.contract["version"], 1)
        capabilities = self.contract["capabilities"]
        self.assertTrue(capabilities)
        for name, cap in capabilities.items():
            self.assertRegex(name, NAME)
            self.assertTrue(cap.get("summary"), name)
            self.assertTrue(cap.get("ops"), name)
            self.assertNotIn("doc", cap["ops"], f"{name}: 'doc' is built into `site`")
            for op, spec in cap["ops"].items():
                self.assertRegex(op, NAME)
                self.assertTrue(spec.get("usage", "").startswith(op), f"{name} {op}: usage must start with the op")
                self.assertTrue(spec.get("does"), f"{name} {op}")

    def test_skill_names_every_capability(self):
        for name in self.contract["capabilities"]:
            self.assertIn(f"site {name}", self.skill, name)


if __name__ == "__main__":
    unittest.main()
