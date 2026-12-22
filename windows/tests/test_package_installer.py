"""Cross-platform checks for exact installer contents and backend routing."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import package_installer as pack


class InstallerTests(unittest.TestCase):
    def test_two_variants_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def variant(name, gpu=False):
                app = root / name
                app.mkdir()
                entries = {"Setup.ps1": b"setup", "Youxiawen.exe": name.encode()}
                if gpu:
                    entries["Resources/AI/bin/cuda/ggml-cuda.dll"] = b"cuda"
                rows = []
                for path, content in entries.items():
                    member = app / path
                    member.parent.mkdir(parents=True, exist_ok=True)
                    member.write_bytes(content)
                    rows.append(f"{hashlib.sha256(content).hexdigest()}  {path}\n")
                (app / "SHA256SUMS").write_text("".join(rows))
                return app
            cpu, cuda = variant("cpu"), variant("cuda", True)
            target = root / "installer.zip"
            pack.package(target, cpu, cuda)
            with zipfile.ZipFile(target) as z:
                prefix = "Youxiawen-Installer/"
                self.assertIn(prefix + "Setup.cmd", z.namelist())
                self.assertTrue(z.read(prefix + "Setup.ps1").startswith(b"\xef\xbb\xbf"))
                for backend in ("CPU", "CUDA"):
                    self.assertEqual(z.read(prefix + f"variants/{backend}/Youxiawen/Youxiawen.exe"), backend.lower().encode())
                self.assertNotIn(prefix + "variants/CPU/Youxiawen/Resources/AI/bin/cuda/ggml-cuda.dll", z.namelist())
                self.assertIn(prefix + "variants/CUDA/Youxiawen/Resources/AI/bin/cuda/ggml-cuda.dll", z.namelist())
            original = target.read_bytes()
            (cpu / "Youxiawen.exe").write_bytes(b"tampered")
            with self.assertRaises(ValueError):
                pack.package(target, cpu, cuda)
            self.assertEqual(target.read_bytes(), original)
