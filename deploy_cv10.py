#!/usr/bin/env python3
"""
CV10 / Monado 一键部署与验证（参考 quest-to-openxr-porting-guide.md §3~§6）

自动完成：确认 OBB、推送 OBB、卸载重装、授予运行时权限、让出 display 8、
干净启动并按 §6 判据检查 logcat。全程使用 USB，Git Bash 下自动处理路径转换。

用法：
    python deploy_cv10.py --apk game.openxr.apk --obb main.432.com.CrustaceanInteractive.Strayed.obb
    python deploy_cv10.py --apk game.openxr.apk --obb <obb> --device <serial> --no-verify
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
ADB = ROOT / "tools" / "android" / "adb.exe"


def log(msg: str) -> None:
    print(msg, flush=True)


def adb(args: list[str], device: str | None = None, check: bool = True) -> str:
    cmd = [str(ADB)]
    if device:
        cmd += ["-s", device]
    # 关键：MSYS_NO_PATHCONV=1 防止 Git Bash 把 /sdcard/... 转成 Windows 路径（指南 §3.2）
    env = os.environ.copy()
    env["MSYS_NO_PATHCONV"] = "1"
    proc = subprocess.run(cmd + args, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if check and proc.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} 失败:\n{out[-1500:]}")
    return out


def get_pkg(apk: Path) -> str:
    aapt = ROOT / "tools" / "android" / "aapt.exe"
    if not aapt.is_file():
        aapt = Path(shutil.which("aapt") or "")
    if aapt.is_file():
        out = subprocess.run([str(aapt), "dump", "badging", str(apk)],
                             capture_output=True, text=True, errors="replace").stdout
        m = re.search(r"package: name='([^']+)'", out)
        if m:
            return m.group(1)
    raise RuntimeError("无法从 APK 解析包名，请确认 tools/android/aapt.exe 存在")


def main() -> None:
    ap = argparse.ArgumentParser(description="CV10 / Monado 一键部署与验证")
    ap.add_argument("--apk", required=True, help="转换产物 *.openxr.apk")
    ap.add_argument("--obb", required=False, help="main.<ver>.<pkg>.obb 路径")
    ap.add_argument("--device", "-s", help="adb 设备序列号（USB）")
    ap.add_argument("--no-verify", action="store_true", help="跳过 logcat 判据检查")
    ap.add_argument("--save-path", help="存档备份目录（可选，恢复后自动修正 uid，指南 §5.2）")
    args = ap.parse_args()

    apk = Path(args.apk)
    if not apk.is_file():
        raise SystemExit(f"[错误] 找不到 APK: {apk}")
    if not ADB.is_file():
        raise SystemExit(f"[错误] 找不到 adb: {ADB}")

    pkg = get_pkg(apk)
    log(f"[信息] 包名: {pkg}  APK: {apk.name}")

    devices = [ln.split()[0] for ln in adb(["devices"]).splitlines()
               if ln.strip() and not ln.startswith(("List", "daemon", "*")) and "\t" in ln]
    if not devices:
        raise SystemExit("[错误] 未检测到 adb 设备，请连接 USB 并开启调试")
    dev = args.device or devices[0]
    log(f"[信息] 设备: {dev}")

    # §5.1 卸载重装（签名变化）
    # 注意：adb uninstall 会清空 /sdcard/Android/obb/<pkg>/，因此 OBB 必须在重装之后再推送
    log("[安装] 卸载旧包并重装 ...")
    adb(["uninstall", pkg], dev, check=False)
    adb(["install", "-r", str(apk)], dev)

    # §3 推送 OBB（放在卸载重装之后，避免被 uninstall 清空）
    if args.obb:
        obb = Path(args.obb)
        if not obb.is_file():
            raise SystemExit(f"[错误] 找不到 OBB: {obb}")
        remote = f"/sdcard/Android/obb/{pkg}/{obb.name}"
        log(f"[OBB] 推送 {obb.name} ({obb.stat().st_size / 1024 / 1024:.1f} MB) -> {remote}")
        adb(["shell", "mkdir", "-p", f"/sdcard/Android/obb/{pkg}"], dev)
        adb(["push", str(obb), remote], dev)
        # 校验设备端大小与本地一致
        remote_size = adb(["shell", "stat", "-c", "%s", remote], dev).strip()
        if remote_size.isdigit() and int(remote_size) == obb.stat().st_size:
            log(f"[OBB] 校验通过：{int(remote_size) / 1024 / 1024:.1f} MB")
        else:
            log(f"[OBB] 警告：大小不一致 本地={obb.stat().st_size} 设备={remote_size!r}")

    # §5.2 存档恢复与 uid 修正
    if args.save_path:
        save = Path(args.save_path)
        if save.is_dir():
            uid = re.search(r"userId=(\d+)", adb(["shell", "dumpsys", "package", pkg], dev)).group(1)
            log(f"[存档] 恢复到 /data/user/0/{pkg}，修正 uid={uid} ...")
            adb(["shell", "su", "-c", f"mkdir -p /data/user/0/{pkg}"], dev)
            adb(["push", str(save) + "/.", f"/data/user/0/{pkg}"], dev)
            adb(["shell", "su", "-c", f"chown -R {uid}:{uid} /data/user/0/{pkg}"], dev)
            adb(["shell", "su", "-c", f"chgrp {uid} /data/user/0/{pkg}/cache /data/user/0/{pkg}/code_cache"], dev, check=False)

    # §5.3 运行时权限
    log("[权限] 授予存储/麦克风权限 ...")
    for p in ("READ_EXTERNAL_STORAGE", "WRITE_EXTERNAL_STORAGE", "RECORD_AUDIO"):
        adb(["shell", "pm", "grant", pkg, f"android.permission.{p}"], dev, check=False)

    # §4 让出眼镜屏 display 8
    log("[显示] force-stop org.cv10.pocketxr 让出 display 8 ...")
    adb(["shell", "am", "force-stop", "org.cv10.pocketxr"], dev, check=False)

    if args.no_verify:
        log("[完成] 部署结束（已跳过验证）")
        return

    # §6 干净启动 + logcat 判据
    log("[验证] 清日志并启动游戏 ...")
    adb(["logcat", "-c"], dev)
    adb(["shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"], dev)
    time.sleep(15)
    out = adb(["logcat", "-d", "-b", "main"], dev)
    checks = [
        ("CreateInstance succeeded", "OpenXR Loader 创建实例"),
        ("xrCreateInstance() succeeded", "OVRPlugin Initialize"),
        ("XR_SESSION_STATE_FOCUSED", "会话进入 FOCUSED"),
    ]
    all_ok = True
    for key, label in checks:
        ok = key in out
        log(f"  [{'OK' if ok else 'FAIL'}] {label} ({key})")
        all_ok &= ok
    tmp = len(re.findall(r"TMP_Settings.*NullReference|NullReferenceException.*TMP_Settings", out))
    log(f"  [{'OK' if tmp == 0 else 'FAIL'}] TMP_Settings 空引用计数 = {tmp} (期望 0)")
    log("[完成] " + ("判据全部满足，VR 画面应已落到眼镜屏" if all_ok and tmp == 0
                     else "部分判据未满足，请对照指南 §6 排查"))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)
