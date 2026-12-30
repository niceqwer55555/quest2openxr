"""华为 VR 后处理补丁的单元测试（不依赖 Android 设备，可直接 python3 -m unittest 运行）。"""

from __future__ import annotations

import io
import unittest
import zipfile
from pathlib import Path

import hvr_patch


class LoaderPatchTest(unittest.TestCase):
    def test_replace_keeps_length(self) -> None:
        data = b"header" + b"libopenxr_loader.so\x00" + b"mid" + b"libopenxr_loader.so\x00" + b"tail"
        out = hvr_patch.patch_compat_loader_ref(data)
        self.assertEqual(len(out), len(data))
        self.assertEqual(out.count(b"libopenxr_loader.so"), 0)
        self.assertEqual(out.count(b"libxr_loader.so\x00"), 2)
        self.assertIn(b"headerlibxr_loader.so", out)

    def test_idempotent(self) -> None:
        data = b"libopenxr_loader.so\x00"
        once = hvr_patch.patch_compat_loader_ref(data)
        twice = hvr_patch.patch_compat_loader_ref(once)
        self.assertEqual(once, twice)

    def test_reject_unrelated_so(self) -> None:
        with self.assertRaises(RuntimeError):
            hvr_patch.patch_compat_loader_ref(b"plain library without loader reference")


class ManifestPatchTest(unittest.TestCase):
    SAMPLE = """<?xml version="1.0" encoding="utf-8" standalone="no"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.game">
    <application android:label="@string/app_name">
        <meta-data android:name="com.huawei.android.vr.application.mode" android:value="vr_only" />
        <meta-data android:name="com.huawei.vr.application.freeDegree" android:value="3dof|6dof" />
        <activity android:name="com.unity3d.player.UnityPlayerActivity">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
"""

    def test_adds_hvr_requirements(self) -> None:
        text, changes = hvr_patch.patch_manifest_text(self.SAMPLE)
        self.assertIn('<uses-permission android:name="com.huawei.vrhandle.permission.DEVICE_MANAGER" />', text)
        self.assertIn('<uses-permission android:name="com.huawei.android.permission.VR" />', text)
        self.assertIn('android:name="com.huawei.vr.application.freeDegree" android:value="6dof"', text)
        self.assertNotIn("3dof|6dof", text)
        self.assertIn('android:name="com.huawei.android.vr.action.MAIN"', text)
        self.assertIn('android:name="android.intent.category.DEFAULT"', text)
        self.assertIn('android:name="com.huawei.hvr.HvrInitProvider"', text)
        self.assertIn('android:authorities="com.example.game.hvrinit"', text)
        self.assertIn('<package android:name="com.huawei.hvrsdkserverapp" />', text)
        self.assertTrue(changes)

    def test_idempotent(self) -> None:
        once, _ = hvr_patch.patch_manifest_text(self.SAMPLE)
        twice, changes = hvr_patch.patch_manifest_text(once)
        self.assertEqual(once, twice)
        self.assertEqual(changes, [])

    def test_enables_has_code_for_native_app(self) -> None:
        native = self.SAMPLE.replace(
            'android:label="@string/app_name"',
            'android:hasCode="false" android:label="@string/app_name"')
        out, changes = hvr_patch.patch_manifest_text(native)
        self.assertIn('android:hasCode="true"', out)
        self.assertNotIn('android:hasCode="false"', out)
        self.assertTrue(any("hasCode" in c for c in changes))

    def test_merges_existing_queries(self) -> None:
        text = self.SAMPLE.replace(
            "</application>",
            "</application>\n    <queries>\n        <package android:name=\"com.android.vending\" />\n    </queries>",
        )
        out, _ = hvr_patch.patch_manifest_text(text)
        self.assertEqual(out.count("<queries>"), 1)
        self.assertIn('android:name="com.android.vending"', out)
        self.assertIn('android:name="com.huawei.hvrsdkserverapp"', out)


class DexInjectTest(unittest.TestCase):
    def _make_apk(self, names: list[str]) -> Path:
        import tempfile

        td = tempfile.mkdtemp(prefix="hvr_test_")
        p = Path(td) / "app.apk"
        with zipfile.ZipFile(p, "w") as zf:
            for n in names:
                zf.writestr(n, b"x")
        return p

    def test_next_index(self) -> None:
        apk = self._make_apk(["classes.dex", "classes2.dex", "AndroidManifest.xml"])
        name = hvr_patch.inject_bridge_dex(apk, b"dex-bytes")
        self.assertEqual(name, "classes3.dex")
        with zipfile.ZipFile(apk) as zf:
            self.assertEqual(zf.read("classes3.dex"), b"dex-bytes")

    def test_first_dex(self) -> None:
        apk = self._make_apk(["AndroidManifest.xml"])
        self.assertEqual(hvr_patch.inject_bridge_dex(apk, b"d"), "classes.dex")


class IntegrityTest(unittest.TestCase):
    def _zip(self, files: dict[str, bytes]) -> Path:
        import tempfile

        p = Path(tempfile.mkdtemp(prefix="hvr_it_")) / "a.apk"
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
            for n, b in files.items():
                zf.writestr(n, b)
        return p

    def test_allows_manifest_dex_lib(self) -> None:
        a = self._zip({"AndroidManifest.xml": b"m", "classes.dex": b"d", "assets/data.bin": b"data",
                       "lib/arm64-v8a/libOVRPlugin.so": b"o"})
        b = self._zip({"AndroidManifest.xml": b"m2", "classes.dex": b"d2", "classes2.dex": b"e",
                       "assets/data.bin": b"data", "lib/arm64-v8a/libxr_loader.so": b"l"})
        ok, issues = hvr_patch.integrity_check_hvr(a, b, log_fn=lambda *_: None)
        self.assertTrue(ok, issues)

    def test_tolerates_apktool_resource_normalization(self) -> None:
        # apktool 回编译：目录版本限定符被去掉、res 下二进制 XML 被重编码、标记目录被重写
        a = self._zip({
            "res/drawable-hdpi-v4/icon.png": b"png-bytes",
            "res/anim-v21/fade.xml": b"xml-v1",
            "assets/.q2xr/state.json": b'{"target":"openxr"}',
        })
        b = self._zip({
            "res/drawable-hdpi/icon.png": b"png-bytes",
            "res/anim/fade.xml": b"xml-v2",
            "assets/.q2xr/state.json": b'{"target":"hvr"}',
        })
        ok, issues = hvr_patch.integrity_check_hvr(a, b, log_fn=lambda *_: None)
        self.assertTrue(ok, issues)

    def test_detects_png_change(self) -> None:
        a = self._zip({"res/drawable-hdpi-v4/icon.png": b"png-bytes"})
        b = self._zip({"res/drawable-hdpi/icon.png": b"png-CHANGED"})
        ok, issues = hvr_patch.integrity_check_hvr(a, b, log_fn=lambda *_: None)
        self.assertFalse(ok)
        self.assertTrue(issues)

    def test_detects_asset_corruption(self) -> None:
        a = self._zip({"assets/data.bin": b"data"})
        b = self._zip({"assets/data.bin": b"corrupted"})
        ok, issues = hvr_patch.integrity_check_hvr(a, b, log_fn=lambda *_: None)
        self.assertFalse(ok)
        self.assertTrue(issues)


class VerifyHvrTest(unittest.TestCase):
    def test_minimal_valid_layout(self) -> None:
        import tempfile

        markers = [
            "com.huawei.android.vr.application.mode",
            "com.huawei.vr.application.freeDegree",
            "com.huawei.vrhandle.permission.DEVICE_MANAGER",
            "com.huawei.android.permission.VR",
            "com.huawei.android.vr.action.MAIN",
            "com.huawei.hvr.HvrInitProvider",
            "com.huawei.hvrsdkserverapp",
        ]
        manifest = b"".join(("<s>%s</s>" % m).encode("utf-16-le") for m in markers)
        # 伪造 arm64 ELF 头（EI_DATA=1 小端，e_machine=183）+ libxr_loader.so 字符串
        compat = b"\x7fELF\x02\x01\x01" + b"\x00" * 11 + b"\xb7\x00" + b"\x00" * 1024 + b"libxr_loader.so\x00"
        compat = compat.ljust(600_000, b"\x00")
        loader = (b"\x7fELF\x02\x01\x01" + b"\x00" * 11 + b"\xb7\x00" + b"\x00" * 1000
                  + b'"library_path": "libvrsdk.so"' + b"\x00" * 600_000)
        dex = b"Lcom/huawei/hvr/LibUpdateClient;Lcom/huawei/hvr/HvrInitProvider;"
        p = Path(tempfile.mkdtemp(prefix="hvr_v_")) / "a.hvr.apk"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("AndroidManifest.xml", manifest)
            zf.writestr("lib/arm64-v8a/libOVRPlugin.so", compat)
            zf.writestr("lib/arm64-v8a/libxr_loader.so", loader)
            zf.writestr("classes.dex", dex)
            zf.writestr("META-INF/MANIFEST.MF", b"Manifest-Version: 1.0\n")
        ok, checks = hvr_patch.verify_hvr(p, log_fn=lambda *_: None)
        self.assertTrue(ok, "\n".join(checks))

    def test_native_huawei_app_passthrough(self) -> None:
        # 真实华为 VR 应用：无注入的 HvrInitProvider/queries，但自带 hvrbridge 与华为 loader
        import tempfile

        markers = [
            "com.huawei.android.vr.application.mode",
            "com.huawei.vr.application.freeDegree",
            "com.huawei.vrhandle.permission.DEVICE_MANAGER",
            "com.huawei.android.permission.VR",
            "com.huawei.android.vr.action.MAIN",
        ]
        manifest = b"".join(("<s>%s</s>" % m).encode("utf-16-le") for m in markers)
        loader = (b"\x7fELF\x01\x01\x01" + b"\x00" * 11 + b"\x28\x00" + b"\x00" * 1000
                  + b'"library_path": "libvrsdk.so"' + b"\x00" * 600_000)
        dex = b"Lcom/huawei/hvr/LibUpdateClient;"
        p = Path(tempfile.mkdtemp(prefix="hvr_v2_")) / "native.hvr.apk"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("AndroidManifest.xml", manifest)
            zf.writestr("lib/armeabi-v7a/libxr_loader.so", loader)
            zf.writestr("classes.dex", dex)
            zf.writestr("META-INF/MANIFEST.MF", b"Manifest-Version: 1.0\n")
        ok, checks = hvr_patch.verify_hvr(p, log_fn=lambda *_: None, require_injected=False)
        self.assertTrue(ok, "\n".join(checks))


    def test_is_legacy_hvr_app_detects_hvrcore(self) -> None:
        import tempfile

        p = Path(tempfile.mkdtemp(prefix="hvr_leg_")) / "legacy.apk"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("assets/bin/Data/Managed/HVRCORE.dll", b"HVR_Android_GetHeadPose\x00" * 4)
            zf.writestr("lib/armeabi-v7a/libunity.so", b"\x7fELF")
            zf.writestr("AndroidManifest.xml", b"x")
        self.assertTrue(hvr_patch.is_legacy_hvr_app(p))
        self.assertEqual(hvr_patch.legacy_hvr_abis(p), ["armeabi-v7a"])

    def test_is_legacy_hvr_app_detects_manifest_marker(self) -> None:
        import tempfile

        p = Path(tempfile.mkdtemp(prefix="hvr_leg2_")) / "legacy.apk"
        manifest = "com.huawei.android.vr.application.mode".encode("utf-16-le")
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("AndroidManifest.xml", manifest)
            zf.writestr("lib/armeabi-v7a/libmain.so", b"\x7fELF")
        self.assertTrue(hvr_patch.is_legacy_hvr_app(p))

    def test_is_legacy_hvr_app_rejects_hvr_openxr_pkg(self) -> None:
        # 带华为 OpenXR loader 的包走标准还原链，不属于原生老华为包
        import tempfile

        p = Path(tempfile.mkdtemp(prefix="hvr_leg3_")) / "hvr.apk"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("lib/arm64-v8a/libxr_loader.so", b'"library_path": "libvrsdk.so"')
            zf.writestr("assets/bin/Data/Managed/HVRCORE.dll", b"HVR_Android_GetHeadPose")
            zf.writestr("AndroidManifest.xml", "com.huawei.android.vr.application.mode".encode("utf-16-le"))
        self.assertFalse(hvr_patch.is_legacy_hvr_app(p))

    def test_plugin_blobs_dual_abi(self) -> None:
        blobs = hvr_patch._plugin_blobs()
        self.assertIn("armeabi-v7a", blobs)
        self.assertIn("arm64-v8a", blobs)
        for abi in ("armeabi-v7a", "arm64-v8a"):
            self.assertIn("libPluginProxy.so", blobs[abi])
            self.assertIn("libHuaweiXRPlugin.so", blobs[abi])
            self.assertIn(b"HVR_Android_GetHeadPose", blobs[abi]["libPluginProxy.so"])

    def test_detect_source_legacy_hvr(self) -> None:
        import tempfile
        import xr_convert

        p = Path(tempfile.mkdtemp(prefix="hvr_det_")) / "legacy.apk"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("assets/bin/Data/Managed/HVRCORE.dll", b"HVR_Android_GetHeadPose")
            zf.writestr("lib/armeabi-v7a/libunity.so", b"\x7fELF")
            zf.writestr("AndroidManifest.xml", b"x")
        self.assertEqual(xr_convert.detect_source(p), "hvr")

    def test_equivalent_res_rename(self) -> None:
        import cv10_patch

        # aapt2 短名 -> 可读名：非 xml CRC 多重集一致、xml 数量一致
        a = {"res/0B.webp": (0, 111), "res/2K.9.png": (0, 222), "res/2r.xml": (0, 900)}
        b = {"res/drawable/foo.webp": (0, 222), "res/drawable/bar.9.png": (0, 111),
             "res/anim/x.xml": (0, 901)}
        self.assertTrue(cv10_patch._equivalent_res_rename(list(a), list(b), a, b))
        # 非 xml 内容变化 -> 判为真实破坏
        b2 = dict(b, **{"res/drawable/foo.webp": (0, 999)})
        self.assertFalse(cv10_patch._equivalent_res_rename(list(a), list(b2), a, b2))
        # 差异不在 res/ 下 -> 不视为等价重命名
        a3 = {**a, "assets/data.bin": (0, 333)}
        b3 = {**b, "assets/data2.bin": (0, 333)}
        self.assertFalse(cv10_patch._equivalent_res_rename(list(a3), list(b3), a3, b3))

    def test_strip_unsupported_xr_features(self) -> None:
        import cv10_patch

        manifest = """<manifest>
    <uses-feature android:name="android.software.xr.api.openxr" android:required="true" />
    <uses-feature android:name="android.software.xr.api.spatial" android:required="true" />
    <uses-feature android:name="android.software.xr.input.controller" android:required="false" />
    <application />
</manifest>"""
        text, removed = cv10_patch.strip_unsupported_xr_features(manifest)
        self.assertEqual(set(removed), set(cv10_patch.UNSUPPORTED_XR_FEATURES))
        self.assertNotIn("android.software.xr.api.openxr", text)
        self.assertNotIn("android.software.xr.api.spatial", text)
        self.assertIn("android.software.xr.input.controller", text)
        self.assertIn("<application />", text)


if __name__ == "__main__":
    unittest.main()
