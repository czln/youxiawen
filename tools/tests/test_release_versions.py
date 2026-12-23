"""Keep the macOS IME, preview and Windows build on the same release."""
import plistlib
from pathlib import Path
import re
import unittest
from xml.etree import ElementTree


ROOT = Path(__file__).resolve().parents[2]


class ReleaseVersionTests(unittest.TestCase):
    def test_desktop_versions_match(self):
        ime = plistlib.loads((ROOT / "ime/Info.plist").read_bytes())
        preview = plistlib.loads((ROOT / "ime/preview/Info.plist").read_bytes())
        version = ime["CFBundleShortVersionString"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertEqual(preview["CFBundleShortVersionString"], version)
        self.assertEqual(preview["CFBundleVersion"], ime["CFBundleVersion"])

        cmake = (ROOT / "windows/CMakeLists.txt").read_text(encoding="utf-8")
        project = re.search(r"project\(\s*Youxiawen\s+VERSION\s+([\d.]+)\b", cmake)
        self.assertIsNotNone(project)
        self.assertEqual(project[1], version)
        manifest = ElementTree.parse(ROOT / "windows/src/app.manifest")
        identity = manifest.find("{urn:schemas-microsoft-com:asm.v1}assemblyIdentity")
        self.assertIsNotNone(identity)
        self.assertEqual(identity.get("version"), version + ".0")
