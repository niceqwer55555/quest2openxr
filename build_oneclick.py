#!/usr/bin/env python3
"""
打包 Quest2OpenXR_OneClick.exe（单文件可执行，完全离线，无需任何外部依赖）

内嵌：精简 JRE 17（tools/jre，44MB）、overport CLI jar、OpenXR 运行时、
      华为 VR SDK 资源（assets/hvr）、apktool/zipalign/apksigner/debug.keystore/
      aapt/aapt2/d8.jar/adb

用法：python build_oneclick.py
产物：dist/Quest2OpenXR_OneClick.exe
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
NAME = "Quest2OpenXR_OneClick"

ASSETS = [
    (ROOT / "assets" / "overportcli-1.2.3-all.jar", "assets"),
    (ROOT / "assets" / "libraries-3.3.0.zip", "assets"),
]
# 目录型资源：华为 VR SDK 资源包（loader/bridge dex/hvr.json）、便携精简 JRE
ASSET_DIRS = [
    (ROOT / "assets" / "hvr", "assets/hvr"),
    (ROOT / "tools" / "jre", "tools/jre"),
]
ANDROID_TOOLS = [
    "apktool.jar", "zipalign.exe", "apksigner.jar",
    "debug.keystore", "aapt.exe", "aapt2.exe", "d8.jar", "adb.exe",
    "AdbWinApi.dll", "AdbWinUsbApi.dll",
]


def main() -> None:
    for _s in (sys.stdout, sys.stderr):
        if hasattr(_s, "reconfigure"):
            try:
                _s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise RuntimeError("缺少 PyInstaller: pip install pyinstaller")

    for src, _ in ASSETS:
        if not src.is_file():
            raise RuntimeError(f"缺少内嵌资源: {src}")
    for src, _ in ASSET_DIRS:
        if src.name == "hvr":
            if not (src / "hvr.json").is_file():
                raise RuntimeError(f"缺少华为 VR 资源包（先运行 build_hvr_assets.py）: {src}")
        elif not (src / "bin" / "java.exe").is_file():
            raise RuntimeError(f"缺少便携精简 JRE: {src}（需包含 bin/java.exe）")

    add_data = []
    for src, dest in ASSETS:
        add_data += ["--add-data", f"{src}{_sep()}{dest}"]
    for src, dest in ASSET_DIRS:
        add_data += ["--add-data", f"{src}{_sep()}{dest}"]
    for name in ANDROID_TOOLS:
        p = ROOT / "tools" / "android" / name
        if p.is_file():
            add_data += ["--add-data", f"{p}{_sep()}tools/android"]

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile",
        "--name", NAME,
        "--console",
        "--hidden-import", "requests",
        "--hidden-import", "runtime_paths",
        "--hidden-import", "quest2openxr",
        "--hidden-import", "cv10_patch",
        "--hidden-import", "deploy_cv10",
        "--hidden-import", "hvr_patch",
        "--hidden-import", "deploy_hvr",
        "--hidden-import", "build_hvr_assets",
        "--hidden-import", "xr_convert",
    ] + add_data + [str(ROOT / "oneclick.py")]

    print("[打包] " + " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))

    exe = DIST / f"{NAME}.exe"
    if exe.is_file():
        print(f"[完成] {exe} ({exe.stat().st_size / 1024 / 1024:.1f} MB)")
        print("[离线] 已内嵌精简 JRE、overport CLI/运行时、华为 VR SDK 与全部 Android 工具，单文件即可断网使用")
        cache = ROOT / "offline_cache"
        dst_cache = DIST / "offline_cache"
        if cache.is_dir() and not dst_cache.is_dir():
            print("[随附] 复制离线缓存到 dist/offline_cache ...")
            shutil.copytree(cache, dst_cache)
    else:
        raise RuntimeError("未生成 exe")


def _sep() -> str:
    return ";" if sys.platform == "win32" else ":"


if __name__ == "__main__":
    main()
