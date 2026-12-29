#!/usr/bin/env python3
"""
华为 VR 框架（Huawei VR）一键部署与验证

在华为 VR 设备（VR Glass + 华为/荣耀手机，或搭载华为 VR 框架的 HarmonyOS 设备）上：
  1. 校验设备是否具备华为 VR 框架（com.huawei.hvrsdkserverapp / com.huawei.vrframework）
  2. 卸载旧包并重装（签名变化必须卸载重装）
  3. 推送 OBB 到 /sdcard/Android/obb/<pkg>/
  4. 授予存储/麦克风运行时权限
  5. 干净启动并按 logcat 判据检查：HvrInitProvider -> LibUpdateClient -> libvrsdk -> OpenXR 会话

用法：
    python deploy_hvr.py --apk game.hvr.apk --obb main.432.com.xxx.obb
    python deploy_hvr.py --apk game.hvr.apk --device <serial> --no-verify
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _tool(name: str) -> Path | None:
    """查找 tools/android 下工具（兼容 .exe 与无后缀）。"""
    stem = name[:-4] if name.lower().endswith(".exe") else name
    for v in (name, stem, stem + ".exe"):
        p = ROOT / "tools" / "android" / v
        if p.is_file():
            return p
    found = shutil.which(stem)
    return Path(found) if found else None


def log(msg: str) -> None:
    print(msg, flush=True)


def adb(args: list[str], device: str | None = None, check: bool = True) -> str:
    adb_path = _tool("adb")
    if adb_path is None:
        raise RuntimeError("未找到 adb，请把 adb 放到 tools/android/ 或加入 PATH")
    cmd = [str(adb_path)]
    if device:
        cmd += ["-s", device]
    env = os.environ.copy()
    env["MSYS_NO_PATHCONV"] = "1"
    proc = subprocess.run(cmd + args, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if check and proc.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} 失败:\n{out[-1500:]}")
    return out


def get_pkg(apk: Path) -> str:
    aapt = _tool("aapt")
    if aapt is not None:
        out = subprocess.run([str(aapt), "dump", "badging", str(apk)],
                             capture_output=True, text=True, errors="replace").stdout
        m = re.search(r"package: name='([^']+)'", out)
        if m:
            return m.group(1)
    raise RuntimeError("无法从 APK 解析包名，请确认 tools/android/aapt 存在")


def deploy_one(apk: Path, obb: Path | None = None, device: str | None = None,
               verify: bool = True, log_fn=log) -> bool:
    """部署与验证；供 oneclick.py 调用。返回是否全部判据通过。"""
    apk = Path(apk).resolve()
    if not apk.is_file():
        raise RuntimeError(f"找不到 APK: {apk}")

    devices = [ln.split()[0] for ln in adb(["devices"], check=False).splitlines()
               if ln.strip() and not ln.startswith(("List", "daemon", "*")) and "\t" in ln]
    if not devices:
        log_fn("[部署] 未检测到 adb 设备，请连接华为手机并开启 USB 调试")
        return False
    dev = device or devices[0]
    pkg = get_pkg(apk)
    log_fn(f"[部署] 设备 {dev}，包名 {pkg}")

    packages = adb(["shell", "pm", "list", "packages"], dev, check=False)
    has_server = "com.huawei.hvrsdkserverapp" in packages
    has_framework = "package:com.huawei.vrframework" in packages
    if has_server:
        log_fn("[部署] 已检测到华为 VR SDK 服务组件 com.huawei.hvrsdkserverapp")
    else:
        log_fn("[部署] 警告：未检测到 com.huawei.hvrsdkserverapp，该设备可能没有安装华为 VR 框架，"
               "libvrsdk.so 可能无法加载")
    if not has_framework:
        log_fn("[部署] 提示：未检测到 com.huawei.vrframework（非华为 VR 系统或包名不同）")

    log_fn("[安装] 卸载旧包并重装 ...")
    adb(["uninstall", pkg], dev, check=False)
    adb(["install", "-r", str(apk)], dev)

    if obb is not None and Path(obb).is_file():
        obb = Path(obb).resolve()
        remote = f"/sdcard/Android/obb/{pkg}/{obb.name}"
        log_fn(f"[OBB] 推送 {obb.name} ({obb.stat().st_size / 1024 / 1024:.1f} MB) -> {remote}")
        adb(["shell", "mkdir", "-p", f"/sdcard/Android/obb/{pkg}"], dev)
        adb(["push", str(obb), remote], dev)

    log_fn("[权限] 授予存储/麦克风权限 ...")
    for p in ("READ_EXTERNAL_STORAGE", "WRITE_EXTERNAL_STORAGE", "RECORD_AUDIO"):
        adb(["shell", "pm", "grant", pkg, f"android.permission.{p}"], dev, check=False)

    if not verify:
        log_fn("[完成] 部署结束（已跳过验证）")
        return True

    log_fn("[验证] 清日志并启动应用 ...")
    adb(["logcat", "-c"], dev)
    adb(["shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"], dev)
    time.sleep(15)
    out = adb(["logcat", "-d", "-b", "main"], dev)

    checks = [
        ("HvrInit", "HvrInitProvider 已执行（ContentProvider 启动钩子）"),
        ("LibUpdate", "LibUpdateClient 已从华为 VR 框架加载 libvrsdk"),
        ("xrCreateInstance", "OpenXR 示例创建调用已发生"),
        ("XR_SESSION_STATE_FOCUSED", "OpenXR 会话进入 FOCUSED"),
    ]
    all_ok = True
    for key, label in checks:
        ok = key in out
        log_fn(f"  [{'OK' if ok else 'FAIL'}] {label} ({key})")
        all_ok &= ok
    if not all_ok:
        log_fn("[验证] 未满足全部判据，常见排查：")
        log_fn("       1) 设备需为华为 VR 设备且已安装华为 VR 框架（com.huawei.hvrsdkserverapp）")
        log_fn("       2) 查看 logcat 中 LibUpdateCall / libxr_loader / hvr 关键字定位加载失败原因")
        log_fn("       3) 若为 Android 11+，确认 manifest 已包含 queries 声明（本工具已自动添加）")
    log_fn("[完成] " + ("判据全部满足，华为 VR 运行时已接管" if all_ok else "部分判据未满足，请查看上方提示"))
    return all_ok


def main() -> None:
    ap = argparse.ArgumentParser(description="华为 VR 框架一键部署与验证")
    ap.add_argument("--apk", required=True, help="华为 VR 转换产物 *.hvr.apk")
    ap.add_argument("--obb", help="main.<ver>.<pkg>.obb 路径")
    ap.add_argument("--device", "-s", help="adb 设备序列号")
    ap.add_argument("--no-verify", action="store_true", help="跳过 logcat 判据检查")
    args = ap.parse_args()
    try:
        deploy_one(Path(args.apk), obb=Path(args.obb) if args.obb else None,
                   device=args.device, verify=not args.no_verify)
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
