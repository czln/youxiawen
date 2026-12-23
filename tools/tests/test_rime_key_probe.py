"""No macOS toolchain or real dictionaries needed."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rime_key_probe as rime  # noqa: E402


class RimeKeyProbeTest(unittest.TestCase):
    def test_validation_before_any_build(self):
        self.assertEqual(rime.probe([]), [])
        for invalid in ("abc", [None], [""], ["nihao "], ["ni\n"], ["ZH"], ["你"], ["a" * 129],
                        ["1"], ["n0"], ["ni10"], ["n1i"], ["ni22"], ["n５"]):
            with self.assertRaises(ValueError):
                rime.probe(invalid)
        with mock.patch.object(sys, "platform", "linux"), self.assertRaisesRegex(RuntimeError, "macOS"):
            rime.probe(["nh"])

    def test_only_verified_public_profile_is_extracted(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(rime, "BUILD", Path(root)):
            work = Path(root) / "work"
            with self.assertRaisesRegex(FileNotFoundError, "installer"):
                rime._public_assets(work)
            payload = Path(root) / "standalone/offline/有下文安装器.app/Contents/Resources/Youxiawen.zip"
            payload.parent.mkdir(parents=True)
            with zipfile.ZipFile(payload, "w") as archive:
                for name in ("build/default.yaml", "lua/test.lua", "user.yaml", "custom_phrase.txt",
                             "x.userdb/data", "lua/../evil.lua"):
                    archive.writestr(rime.CONTENTS + "Resources/Profile/" + name, b"synthetic")
                for name in ("compact_vocab.bin", "cn_dicts/8105.dict.yaml", "rime_ice.dict.yaml", "personal.bin"):
                    archive.writestr(rime.CONTENTS + "Resources/AI/lexicon/" + name, b"synthetic")
            checksum = payload.with_suffix(".sha256")
            checksum.write_text("0" * 64)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                rime._public_assets(work)
            self.assertFalse(work.exists())
            checksum.write_text(hashlib.sha256(payload.read_bytes()).hexdigest())
            rime._public_assets(work)
            self.assertEqual(sorted(p.name for p in work.rglob("*") if p.is_file()),
                             ["8105.dict.yaml", "compact_vocab.bin", "default.yaml", "rime_ice.dict.yaml", "test.lua"])

    @mock.patch.object(sys, "platform", "darwin")
    @mock.patch.object(rime, "_prepare", side_effect=lambda work: work)
    @mock.patch.object(rime.shutil, "copyfile")
    @mock.patch.object(subprocess, "check_output")
    def test_isolated_rows_and_partial_selection(self, run, _copy, prepare):
        run.side_effect = ["\0".join(fields).encode() for fields in (
            ("你好", "你好", "拟好", "0", "你好"), ("你好v", "你好", "人", "1", "你好"), ("", "0", ""),
        )]
        rows = rime.probe(["nihao", "nihaov", "a" * 128])
        self.assertEqual(rows[0], {"keys": "nihao", "preview": "你好", "candidates": ["你好", "拟好"],
                                   "partial": False, "commit": "你好"})
        self.assertTrue(rows[1]["partial"])
        self.assertEqual(rows[1]["preview"], "你好v")
        self.assertEqual(rows[1]["commit"], "")
        self.assertEqual(rows[2]["candidates"], [])
        self.assertEqual(rows[2]["preview"], "")
        prepare.assert_called_once()
        homes = [call.kwargs["env"]["HOME"] for call in run.call_args_list]
        self.assertEqual(len(set(homes)), 3)
        self.assertFalse(any(Path(home).exists() for home in homes))
        self.assertFalse(prepare.call_args.args[0].exists())

    def test_failed_process_does_not_expose_input(self):
        with (mock.patch.object(sys, "platform", "darwin"), mock.patch.object(rime, "_prepare"),
              mock.patch.object(rime.shutil, "copyfile"),
              mock.patch.object(subprocess, "check_output", side_effect=subprocess.TimeoutExpired("secret", 10)),
              self.assertRaisesRegex(RuntimeError, "10 seconds") as caught):
            rime.probe(["secret"])
        self.assertNotIn("secret", str(caught.exception))

    @mock.patch.object(sys, "platform", "darwin")
    @mock.patch.object(rime, "_prepare", side_effect=lambda work: work)
    @mock.patch.object(rime.shutil, "copyfile")
    @mock.patch.object(subprocess, "check_output")
    def test_numbered_choice_reuses_only_a_live_public_profile(self, run, _copy, prepare):
        run.side_effect = [
            "\0".join(("结束", "结束", "🔚", "借书", "0", "借书")).encode(),
            "\0".join(("服现役下", "服现役下", "服现役", "浮现", "复现", "1", "")).encode(),
            subprocess.CalledProcessError(6, "probe"),
        ]
        with rime.public_profile() as profile:
            choice, = rime.probe(["jieshu3"], profile=profile)
            self.assertEqual(run.call_args.kwargs["input"], b"jieshu3")
            self.assertEqual((choice["preview"], choice["commit"]), ("结束", "借书"))
            partial, = rime.probe(["fuxianyixia4"], profile=profile)
            self.assertTrue(partial["partial"])
            self.assertEqual(partial["commit"], "")
            with self.assertRaisesRegex(ValueError, "candidate"):
                rime.probe(["vii5"], profile=profile)
        prepare.assert_called_once()
        with self.assertRaisesRegex(ValueError, "active"):
            rime.probe(["nihao"], profile=profile)
