"""runtime_paths 就地解压与资源根解析的单元测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

import runtime_paths


class EnsureExtractedTest(unittest.TestCase):
    def test_source_mode_returns_source_dir(self) -> None:
        with mock.patch.object(sys, "frozen", False, create=True):
            self.assertEqual(runtime_paths.ensure_extracted(), runtime_paths.exe_dir())

    def test_frozen_extracts_to_exe_dir_once(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / "Quest2OpenXR_OneClick.exe"
            exe.write_bytes(b"fake-exe")
            payload = root / "_MEIPASS"
            (payload / "assets").mkdir(parents=True)
            (payload / "assets" / "hvr.json").write_text("{}", encoding="utf-8")
            (payload / "tools" / "android").mkdir(parents=True)
            (payload / "tools" / "android" / "apktool.jar").write_bytes(b"jar")
            # 模拟 exe 所在目录（frozen 时 exe_dir 返回 sys.executable.parent）
            logs = []
            with mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch.object(sys, "executable", str(exe)), \
                 mock.patch.object(sys, "_MEIPASS", str(payload), create=True):
                runtime_paths.ensure_extracted(lambda m: logs.append(m))
                self.assertTrue((root / "assets" / "hvr.json").is_file())
                self.assertTrue((root / "tools" / "android" / "apktool.jar").is_file())
                self.assertTrue((root / runtime_paths.MARKER_NAME).is_file())
                first_logs = list(logs)
                # 第二次调用应跳过解压
                logs.clear()
                runtime_paths.ensure_extracted(lambda m: logs.append(m))
                self.assertEqual(logs, [])
                self.assertEqual(len(first_logs), 1)


class ResourceRootsTest(unittest.TestCase):
    def test_frozen_prefers_exe_dir(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = root / "app.exe"
            exe.write_bytes(b"x")
            payload = root / "_MEI"
            (payload / "assets").mkdir(parents=True)
            with mock.patch.object(sys, "frozen", True, create=True), \
                 mock.patch.object(sys, "executable", str(exe)), \
                 mock.patch.object(sys, "_MEIPASS", str(payload), create=True):
                roots = runtime_paths.resource_roots()
            self.assertEqual(roots[0], root)
            self.assertIn(payload, roots)


if __name__ == "__main__":
    unittest.main()
