#!/usr/bin/env python3
"""
将 quest2openxr.py 打包为 Windows 单文件 Quest2OpenXR.exe

用法：
    python build_exe.py                 # 内嵌 overport CLI jar，运行时按需下载
    python build_exe.py --with-runtime  # 额外内嵌 3.3.0 OpenXR 运行时，完全离线可用

要求：Windows 10/11 + Python 3.10+，需安装 pyinstaller 与 requests：
    pip install -r requirements.txt
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import quest2openxr as app

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
DIST = ROOT / "dist"


def prepare_cli_jar() -> Path:
    target = ASSETS / app.CLI_JAR_NAME
    if target.is_file() and target.stat().st_size > 1_000_000:
        print(f"[准备] 已存在 CLI jar: {target}")
        return target
    ASSETS.mkdir(parents=True, exist_ok=True)
    zip_path = app.download_file(app.CLI_ZIP_URL, ASSETS / "cli-jar.zip")
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.endswith(app.CLI_JAR_NAME)]
        if not names:
            raise RuntimeError("cli-jar.zip 内未找到 CLI jar")
        with zf.open(names[0]) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
    zip_path.unlink(missing_ok=True)
    print(f"[准备] CLI jar 就绪: {target} ({target.stat().st_size / 1024 / 1024:.1f} MB)")
    return target


def prepare_runtime() -> Path | None:
    releases = app.fetch_releases(app.default_cache_dir())
    release = app.select_release(releases, "latest")
    target = ASSETS / f"libraries-{release['version']}.zip"
    if target.is_file() and target.stat().st_size > 1_000_000:
        print(f"[准备] 已存在内嵌运行时: {target.name}")
        return target
    url = release.get("download_url")
    if not url:
        raise RuntimeError("最新运行时缺少下载地址")
    app.download_file(url, target)
    print(f"[准备] 内嵌运行时就绪: {target.name} ({target.stat().st_size / 1024 / 1024:.1f} MB)")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description="打包 Quest2OpenXR.exe")
    parser.add_argument("--with-runtime", action="store_true", help="内嵌最新 OpenXR 运行时 zip（离线可用）")
    parser.add_argument("--console", action="store_true", help="保留控制台窗口，便于排查问题")
    args = parser.parse_args()

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise RuntimeError("缺少 PyInstaller，请先执行: pip install -r requirements.txt")

    jar = prepare_cli_jar()
    add_data = f"{jar}{os_pathsep()}assets"
    if args.with_runtime:
        runtime = prepare_runtime()
        add_data += f"{os_pathsep()}{runtime}{os_pathsep()}assets"
    hvr_dir = ASSETS / "hvr"
    if (hvr_dir / "hvr.json").is_file():
        add_data += f"{os_pathsep()}{hvr_dir}{os_pathsep()}assets/hvr"

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile",
        "--name", "Quest2OpenXR",
        "--add-data", add_data,
        "--hidden-import", "requests",
        "--hidden-import", "hvr_patch",
        "--hidden-import", "cv10_patch",
    ]
    if not args.console:
        cmd.append("--windowed")
    cmd.append(str(ROOT / "quest2openxr.py"))

    print("[打包] " + " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(ROOT))
    exe = DIST / "Quest2OpenXR.exe"
    if exe.is_file():
        print(f"[完成] {exe} ({exe.stat().st_size / 1024 / 1024:.1f} MB)")
    else:
        print("[完成] 打包结束，请检查 dist 目录")


def os_pathsep() -> str:
    # PyInstaller --add-data 在 Windows 用 ';'，Unix 用 ':'
    return ";" if sys.platform == "win32" else ":"


if __name__ == "__main__":
    main()
