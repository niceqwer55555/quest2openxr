#!/usr/bin/env python3
"""
打包「使用的源代码 + 离线构建资产」为 zip，随 GitHub Release 一并上传。

包含：全部 .py / .bat / .md / .txt / .yml / .gitignore / 测试 / ci 脚本 /
      固定版本的离线构建资产（assets/overportcli、assets/libraries、
      assets/hvr、tools/android）。
排除：.git、dist、build、tools/jre、__pycache__、.pytest_cache、.workbuddy 等。

用法：
    python ci/pack_source.py --output dist/source.zip [--tag v20261230-120000]
"""

from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXCLUDE_DIRS = {
    ".git", "dist", "build", ".pytest_cache", "__pycache__", ".workbuddy",
    "tools/jre", "tools/jdk17", "offline_cache",
}
EXCLUDE_FILES = {"assets/hvr/hvrbridge.jar", "*.spec"}
INCLUDE_TOP_FILES = {".gitignore", "requirements.txt", "README.md"}


def _should_skip(rel: Path) -> bool:
    parts = rel.parts
    for i in range(1, len(parts) + 1):
        if "/".join(parts[:i]) in EXCLUDE_DIRS:
            return True
    s = rel.as_posix()
    if s in EXCLUDE_FILES or s.endswith(".pyc"):
        return True
    return False


def main() -> None:
    ap = argparse.ArgumentParser(description="打包源代码与离线构建资产")
    ap.add_argument("--output", required=True, help="输出 zip 路径")
    ap.add_argument("--tag", help="顶层目录名（默认源码根，不带目录前缀）")
    args = ap.parse_args()

    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    prefix = f"{args.tag}/" if args.tag else ""

    files = []
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if _should_skip(rel):
            continue
        if rel.parent == Path(".") and rel.name not in INCLUDE_TOP_FILES and rel.suffix not in {".py", ".bat", ".md", ".yml"}:
            continue
        files.append((p, rel))

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for src, rel in files:
            zf.write(src, arcname=prefix + rel.as_posix())

    print(f"[源码包] {out}  ({len(files)} 个文件, {out.stat().st_size / 1024 / 1024:.1f} MB)")


if __name__ == "__main__":
    main()
