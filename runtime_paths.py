#!/usr/bin/env python3
"""
PyInstaller 单文件 exe 的「就地解压」与统一资源根目录解析。

打包后的 Quest2OpenXR_OneClick.exe 采用 --onefile 模式，启动时 bootloader 会把
内嵌负载解压到系统临时目录（%TEMP%/_MEIxxxxx），退出即删除。为了让离线工具链
（精简 JRE、overport CLI/运行时、华为 VR 资源、Android 工具）在 exe 所在目录
就地可见、可复用、且避免每次启动都重复释放，本模块在首次运行时把内嵌的
assets/ 与 tools/ 解压到 exe 所在目录，并用标记文件跳过后续重复解压。

所有资源解析模块统一通过 resource_roots() 获取候选根目录，优先级为：
    exe 所在目录（就地解压结果） > _MEIPASS（临时解压） > 源码目录
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

MARKER_NAME = ".q2xr_extracted"
EXTRACT_DIRS = ("assets", "tools")

# keep in sync with build_oneclick.py / oneclick.py
BUNDLE_VERSION = "1.0"


def exe_dir() -> Path:
    """exe 所在目录（frozen）或源码目录（源码运行）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _sig(exe_path: Path) -> str:
    try:
        st = exe_path.stat()
        return f"{BUNDLE_VERSION}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return BUNDLE_VERSION


def ensure_extracted(log_fn=None) -> Path:
    """首次启动单文件 exe 时，把内嵌 assets/tools 解压到 exe 所在目录。

    已解压且标记匹配时直接返回，不重复释放；exe 所在目录只读或解压失败时
    静默回退到 _MEIPASS，保证不影响程序运行。
    """
    target = exe_dir()
    meipass = getattr(sys, "_MEIPASS", None)
    if not getattr(sys, "frozen", False) or not meipass:
        return target

    src_root = Path(meipass)
    exe_path = Path(sys.executable).resolve()
    sig = _sig(exe_path)
    marker = target / MARKER_NAME

    # 关键文件就绪 + 标记匹配 -> 跳过解压
    key_ok = any((target / d).is_dir() for d in EXTRACT_DIRS)
    if marker.is_file() and key_ok:
        try:
            if marker.read_text(encoding="utf-8").strip() == sig:
                return target
        except OSError:
            pass

    # 确认临时负载内确实有内嵌目录
    present = [d for d in EXTRACT_DIRS if (src_root / d).is_dir()]
    if not present:
        return target

    try:
        for d in present:
            shutil.copytree(src_root / d, target / d, dirs_exist_ok=True)
        marker.write_text(sig + "\n", encoding="utf-8")
        msg = f"[就地解压] 已将内嵌资源释放到 {target}（{'、'.join(present)}）"
        if log_fn:
            log_fn(msg)
        else:
            print(msg)
    except OSError as exc:
        # 只读目录等场景：回退使用 _MEIPASS，不阻断程序
        try:
            print(f"[就地解压] 跳过（{exc}），改用临时负载目录", file=sys.stderr)
        except Exception:
            pass
    return target


def resource_roots() -> list[Path]:
    """统一的资源根目录候选列表（去重保序）。"""
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        roots.append(ensure_extracted())
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.append(Path(__file__).resolve().parent)
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        s = str(r)
        if s not in seen:
            seen.add(s)
            out.append(r)
    return out
