#!/usr/bin/env python3
"""
GitHub Actions / 离线编译前置：用 JDK 17 的 jlink 裁剪出便携精简 JRE 17（tools/jre）。

与 build_oneclick.py 内嵌需求一致，裁剪后仅约 68MB，可运行 apktool、apksigner、
overport CLI 等全部 Java 工具。

用法：
    python ci/prepare_jre.py                 # 自动查找 JAVA_HOME / PATH 中的 jlink
    python ci/prepare_jre.py --jlink <路径>  # 指定 jlink.exe
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tools" / "jre"

MODULES = ",".join([
    "java.se", "java.compiler",
    "jdk.compiler", "jdk.unsupported", "jdk.unsupported.desktop",
    "jdk.crypto.ec", "jdk.crypto.cryptoki", "jdk.crypto.mscapi",
    "jdk.zipfs", "jdk.charsets", "jdk.localedata", "jdk.jartool", "jdk.net",
])


def find_jlink(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise RuntimeError(f"指定的 jlink 不存在: {explicit}")
    candidates = []
    jh = os.environ.get("JAVA_HOME")
    if jh:
        candidates.append(Path(jh) / "bin" / "jlink")
        candidates.append(Path(jh) / "bin" / "jlink.exe")
    found = shutil.which("jlink")
    if found:
        candidates.append(Path(found))
    for c in candidates:
        if c.is_file():
            return c
    raise RuntimeError("找不到 jlink，请先安装 JDK 17 并设置 JAVA_HOME")


def main() -> None:
    ap = argparse.ArgumentParser(description="裁剪便携精简 JRE 17 到 tools/jre")
    ap.add_argument("--jlink", help="jlink / jlink.exe 路径")
    ap.add_argument("--force", action="store_true", help="即使 tools/jre 已存在也重新裁剪")
    args = ap.parse_args()

    java_exe = "java.exe" if sys.platform == "win32" else "java"
    if (OUT / "bin" / java_exe).is_file() and not args.force:
        print(f"[跳过] tools/jre 已存在: {OUT}")
        return

    jlink = find_jlink(args.jlink)
    print(f"[jlink] {jlink}")
    if OUT.exists():
        shutil.rmtree(OUT)
    cmd = [
        str(jlink),
        "--add-modules", MODULES,
        "--strip-debug",
        "--compress=2",
        "--no-header-files",
        "--no-man-pages",
        "--output", str(OUT),
    ]
    subprocess.run(cmd, check=True)

    java = OUT / "bin" / java_exe
    if not java.is_file():
        raise RuntimeError(f"裁剪后未找到 {java}")
    ver = subprocess.run([str(java), "-version"], capture_output=True, text=True)
    print("[完成] tools/jre 就绪")
    print((ver.stderr or ver.stdout).strip())


if __name__ == "__main__":
    main()
