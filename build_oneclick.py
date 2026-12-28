#!/usr/bin/env python3
"""
打包 Quest2OpenXR_OneClick.exe（单文件可执行，完全离线）

内嵌：overport CLI jar、OpenXR 运行时、apktool/zipalign/apksigner/debug.keystore/aapt/adb
外置：tools/jdk17（便携 Java 17，304MB，与 exe 同级放置；或用系统 JAVA_HOME）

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
ANDROID_TOOLS = [
    "apktool.jar", "zipalign.exe", "apksigner.jar",
    "debug.keystore", "aapt.exe", "adb.exe",
    "AdbWinApi.dll", "AdbWinUsbApi.dll",
]


def main() -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise RuntimeError("缺少 PyInstaller: pip install pyinstaller")

    for src, _ in ASSETS:
        if not src.is_file():
            raise RuntimeError(f"缺少内嵌资源: {src}")

    add_data = []
    for src, dest in ASSETS:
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
        "--hidden-import", "quest2openxr",
        "--hidden-import", "cv10_patch",
        "--hidden-import", "deploy_cv10",
    ] + add_data + [str(ROOT / "oneclick.py")]

    print("[打包] " + " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))

    exe = DIST / f"{NAME}.exe"
    if exe.is_file():
        print(f"[完成] {exe} ({exe.stat().st_size / 1024 / 1024:.1f} MB)")
        jdk = ROOT / "tools" / "jdk17"
        if jdk.is_dir():
            dst_jdk = DIST / "tools" / "jdk17"
            if not dst_jdk.is_dir():
                print("[随附] 复制便携 JDK 17 到 dist/tools/jdk17 ...")
                shutil.copytree(jdk, dst_jdk)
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
