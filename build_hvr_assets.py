#!/usr/bin/env python3
"""
从华为 VR SDK（OpenXR 版）压缩包生成 assets/hvr 离线资源包。

资源包结构（随 EXE 内嵌 / 随源码分发）：
    assets/hvr/lib/arm64-v8a/libxr_loader.so     华为 OpenXR loader（arm64）
    assets/hvr/lib/armeabi-v7a/libxr_loader.so   华为 OpenXR loader（arm32）
    assets/hvr/hvrbridge.jar                     华为 VR Java 桥（原始 jar）
    assets/hvr/hvrbridge.dex                     hvrbridge.jar 经 d8 转换的 dex
    assets/hvr/plugin/<abi>/libPluginProxy.so    华为 HVR_* 桥接（Unity XR Plugin）
    assets/hvr/plugin/<abi>/libHuaweiXRPlugin.so 华为 Unity XR 子系统插件
    assets/hvr/hvr.json                          版本与校验信息

用法：
    python build_hvr_assets.py --sdk hvrsdk-openxr-3.5.0.79.zip
    python build_hvr_assets.py --sdk hvrsdk-openxr-3.5.0.79.zip --plugin-sdk hvr_sdk_for_unity_xr_plugin_main.zip
    python build_hvr_assets.py --sdk ./hvrsdk --d8 D:/Android/build-tools/34.0.0/d8.bat
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "assets" / "hvr"
ABIS = ("arm64-v8a", "armeabi-v7a")
SDK_DEMO_DIR = "sdkDemo/HVRSDK_XrDemo"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _bundle_roots() -> list[Path]:
    """兼容 PyInstaller 单文件：优先 exe 内嵌资源，其次 exe 所在目录，最后源码目录。"""
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(ROOT)
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        s = str(r)
        if s not in seen:
            seen.add(s)
            out.append(r)
    return out


def find_d8(explicit: str | None) -> Path:
    """查找 d8：优先内嵌 tools/android/d8.jar / d8.exe / d8.bat / d8，其次 PATH。"""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    for root in _bundle_roots():
        for name in ("d8.exe", "d8.bat", "d8", "d8.jar"):
            candidates.append(root / "tools" / "android" / name)
    found = shutil.which("d8")
    if found:
        candidates.append(Path(found))
    for c in candidates:
        if c.is_file():
            return c
    raise RuntimeError(
        "未找到 d8（Android build-tools 34+）。可用 --d8 指定，"
        "或把 d8/d8.bat/d8.jar 放到 tools/android/ 下"
    )


def parse_sdk_version(sdk: Path) -> str:
    m = re.search(r"hvrsdk-openxr-(\d+(?:\.\d+)*)", sdk.name, re.I)
    if m:
        return m.group(1)
    return "unknown"


def read_sdk_blobs(sdk: Path) -> tuple[dict[str, bytes], bytes]:
    """从 SDK 压缩包或解压目录中取出各 ABI 的 libxr_loader.so 与 hvrbridge.jar。"""
    loaders: dict[str, bytes] = {}
    jar: bytes | None = None

    if sdk.is_dir():
        bases = [sdk / SDK_DEMO_DIR, sdk]
        for base in bases:
            for abi in ABIS:
                p = base / "jni" / abi / "libxr_loader.so"
                if p.is_file() and abi not in loaders:
                    loaders[abi] = p.read_bytes()
            for p in (base / "libs" / "hvrbridge.jar", base / "libs" / "hvrbridge.jar"):
                if p.is_file() and jar is None:
                    jar = p.read_bytes()
            if jar is None:
                hits = list(base.glob("**/hvrbridge.jar"))
                if hits:
                    jar = hits[0].read_bytes()
    elif sdk.is_file() and sdk.suffix.lower() == ".zip":
        with zipfile.ZipFile(sdk) as zf:
            names = zf.namelist()
            for abi in ABIS:
                suffix = f"jni/{abi}/libxr_loader.so"
                hits = [n for n in names if n.endswith(suffix)]
                if hits:
                    loaders[abi] = zf.read(hits[0])
            jar_hits = [n for n in names if n.endswith("libs/hvrbridge.jar")]
            if not jar_hits:
                jar_hits = [n for n in names if n.endswith("/hvrbridge.jar")]
            if jar_hits:
                jar = zf.read(jar_hits[0])
    else:
        raise RuntimeError(f"SDK 路径不存在或格式不支持: {sdk}")

    if not loaders:
        raise RuntimeError(f"未在 SDK 中找到 jni/<abi>/libxr_loader.so: {sdk}")
    if jar is None:
        raise RuntimeError(f"未在 SDK 中找到 libs/hvrbridge.jar: {sdk}")
    return loaders, jar


PLUGIN_ABI_MAP = {"arm32": "armeabi-v7a", "arm64": "arm64-v8a"}
PLUGIN_LIBS = ("libPluginProxy.so", "libHuaweiXRPlugin.so")
PLUGIN_BASE = "hvr-sdk-for-unity-xr-plugin-main/com.unity.xr.hvrsdk/Runtime/Android"


def read_plugin_blobs(plugin_sdk: Path) -> dict[str, dict[str, bytes]]:
    """从 hvr_sdk_for_unity_xr_plugin_main.zip 取出各 ABI 的 Unity XR Plugin 桥接库。"""
    out: dict[str, dict[str, bytes]] = {}
    if plugin_sdk.is_file() and plugin_sdk.suffix.lower() == ".zip":
        with zipfile.ZipFile(plugin_sdk) as zf:
            names = zf.namelist()
            for src_abi, abi in PLUGIN_ABI_MAP.items():
                for lib in PLUGIN_LIBS:
                    hits = [n for n in names if n.endswith(f"/Runtime/Android/{src_abi}/{lib}")]
                    if hits:
                        out.setdefault(abi, {})[lib] = zf.read(hits[0])
    elif plugin_sdk.is_dir():
        for src_abi, abi in PLUGIN_ABI_MAP.items():
            for lib in PLUGIN_LIBS:
                p = plugin_sdk / PLUGIN_BASE / src_abi / lib
                if p.is_file():
                    out.setdefault(abi, {})[lib] = p.read_bytes()
    else:
        raise RuntimeError(f"Unity XR Plugin SDK 路径不存在或格式不支持: {plugin_sdk}")
    if not out:
        raise RuntimeError(f"未在 Unity XR Plugin SDK 中找到桥接库: {plugin_sdk}")
    return out


def build_dex(d8: Path, jar_path: Path, out_dex: Path,
              java: str | None = None) -> bytes:
    with tempfile.TemporaryDirectory(prefix="hvr_d8_") as td:
        out_dir = Path(td) / "out"
        out_dir.mkdir()
        if d8.suffix.lower() == ".jar":
            if not java:
                raise RuntimeError("使用 d8.jar 需要 Java 17（tools/jre）")
            cmd = [str(java), "-cp", str(d8), "com.android.tools.r8.D8",
                   "--min-api", "24", "--output", str(out_dir), str(jar_path)]
        elif d8.suffix.lower() in (".bat", ".cmd"):
            cmd = ["cmd", "/c", str(d8), "--min-api", "24", "--output", str(out_dir), str(jar_path)]
        else:
            cmd = [str(d8), "--min-api", "24", "--output", str(out_dir), str(jar_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        produced = out_dir / "classes.dex"
        if proc.returncode != 0 or not produced.is_file():
            raise RuntimeError(f"d8 转换 hvrbridge.jar 失败: {(proc.stdout or '') + (proc.stderr or '')[-2000:]}")
        data = produced.read_bytes()
    out_dex.write_bytes(data)
    return data


def main() -> None:
    ap = argparse.ArgumentParser(description="生成 assets/hvr 华为 VR 资源包")
    ap.add_argument("--sdk", required=True, help="hvrsdk-openxr-x.y.z.zip 或其解压目录")
    ap.add_argument("--plugin-sdk", help="hvr_sdk_for_unity_xr_plugin_main.zip（可选，补齐 HVR_* 桥接库）")
    ap.add_argument("--d8", help="d8 可执行文件路径（默认 tools/android/d8 或 PATH）")
    args = ap.parse_args()

    sdk = Path(args.sdk).resolve()
    version = parse_sdk_version(sdk)
    loaders, jar_bytes = read_sdk_blobs(sdk)

    if OUT.exists():
        shutil.rmtree(OUT)
    (OUT / "lib").mkdir(parents=True)

    meta: dict = {
        "name": "Huawei VR SDK (OpenXR)",
        "sdk_version": version,
        "source": sdk.name,
        "generated_by": "build_hvr_assets.py",
        "abis": {},
        "bridge": {},
    }
    for abi, data in loaders.items():
        d = OUT / "lib" / abi
        d.mkdir(parents=True, exist_ok=True)
        (d / "libxr_loader.so").write_bytes(data)
        meta["abis"][abi] = {
            "loader": f"lib/{abi}/libxr_loader.so",
            "size": len(data),
            "sha256": sha256_bytes(data),
        }
        print(f"[资源] {abi}/libxr_loader.so  {len(data) / 1024 / 1024:.2f} MB  sha256={meta['abis'][abi]['sha256'][:16]}...")

    jar_path = OUT / "hvrbridge.jar"
    jar_path.write_bytes(jar_bytes)
    d8 = find_d8(args.d8)
    dex_path = OUT / "hvrbridge.dex"
    dex_bytes = build_dex(d8, jar_path, dex_path)
    meta["bridge"] = {
        "jar": "hvrbridge.jar",
        "dex": "hvrbridge.dex",
        "jar_sha256": sha256_bytes(jar_bytes),
        "dex_sha256": sha256_bytes(dex_bytes),
    }
    print(f"[资源] hvrbridge.jar ({len(jar_bytes)} B) -> hvrbridge.dex ({len(dex_bytes)} B)")

    if args.plugin_sdk:
        plugin = read_plugin_blobs(Path(args.plugin_sdk).resolve())
        pmeta: dict[str, dict] = {}
        for abi, libs in plugin.items():
            d = OUT / "plugin" / abi
            d.mkdir(parents=True, exist_ok=True)
            pmeta[abi] = {}
            for lib, data in libs.items():
                (d / lib).write_bytes(data)
                pmeta[abi][lib] = {"size": len(data), "sha256": sha256_bytes(data)}
                print(f"[资源] plugin/{abi}/{lib}  {len(data)} B  sha256={pmeta[abi][lib]['sha256'][:16]}...")
        meta["plugin"] = {
            "name": "Huawei Unity XR Plugin (HVR_* bridge)",
            "source": Path(args.plugin_sdk).name,
            "abis": pmeta,
        }

    (OUT / "hvr.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[完成] 资源包已生成: {OUT} (SDK {version})")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)
