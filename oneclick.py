#!/usr/bin/env python3
"""
Quest2OpenXR OneClick - Quest APK 一键转 OpenXR（CV10/Monado 或 华为 VR 框架）

整合：
  1. overport 3.3.0 补丁（OVRPlugin -> OpenXR 兼容层）
  2. 目标框架后处理：
       - cv10：CV10 <queries> 补齐 + 完整性校验 + zipalign + apksigner（指南 §2）
       - hvr ：华为 VR 框架适配（华为 libxr_loader.so + hvrbridge/LibUpdateClient +
               华为 VR manifest 要求），见 hvr_patch.py
  3. 可选：adb 一键部署 + logcat 判据验证

全程离线，纯 ASCII 临时路径规避 Java CLI 中文路径编码问题。
双击 exe 打开图形界面；命令行：python oneclick.py --input game.apk --target hvr
"""

from __future__ import annotations

import argparse
import os
import queue
import shutil
import sys
import tempfile
import threading
import traceback
from pathlib import Path

import quest2openxr as ovr
import cv10_patch
import hvr_patch
import xr_convert
import deploy_cv10
import deploy_hvr

APP_TITLE = "Quest2OpenXR OneClick 离线版  —  Quest / OpenXR / 华为 VR 互转"
TARGETS = ("quest", "openxr", "hvr")
TARGET_LABELS = {
    "华为 VR 框架 (HVR SDK)": "hvr",
    "OpenXR (CV10 / Monado)": "openxr",
    "Quest (Meta Oculus 原生)": "quest",
}
SUFFIXES = xr_convert.SUFFIXES

# Windows 下 PyInstaller 控制台默认 GBK，overport CLI 输出含中文/乱码会触发编码异常
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def bundle_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BUNDLE = bundle_dir()


def find_python() -> str:
    """打包后为 exe 自身；源码运行为当前解释器。"""
    return sys.executable


def resolve_assets() -> tuple[Path, Path]:
    jar = ovr.resource_path(ovr.CLI_JAR_NAME)
    runtime = ovr.resource_path("libraries-3.3.0.zip")
    if not jar or not jar.is_file():
        raise RuntimeError(f"缺少内嵌 CLI: assets/{ovr.CLI_JAR_NAME}")
    if not runtime or not runtime.is_file():
        raise RuntimeError("缺少内嵌运行时: assets/libraries-3.3.0.zip")
    return jar, runtime


def resolve_cache() -> Path:
    """优先项目随附离线缓存，其次默认缓存目录。"""
    candidates = [BUNDLE, Path(__file__).resolve().parent]
    if getattr(sys, "frozen", False):
        candidates.insert(0, Path(sys.executable).resolve().parent)
    for base in candidates:
        c = base / "offline_cache"
        if (c / "cli" / ovr.CLI_JAR_NAME).is_file() or (c / "libraries" / "3.3.0" / "lib").is_dir():
            return c
    return ovr.default_cache_dir()


def make_output_name(input_apk: Path, output_dir: Path | None = None,
                     suffix: str = ".openxr.apk") -> Path:
    """输出文件名 = 原始文件名 + 目标后缀（.openxr.apk / .hvr.apk / .quest.apk），默认输入同目录。"""
    src = Path(input_apk).resolve()
    stem = src.stem
    if stem.endswith(".output"):
        stem = stem[:-7]
    for tag in (".openxr", ".hvr", ".quest"):
        while stem.endswith(tag):
            stem = stem[:-len(tag)]
    dst_dir = Path(output_dir).resolve() if output_dir else src.parent
    return dst_dir / f"{stem}{suffix}"


def convert_one(input_apk: Path, output_apk: Path | None = None,
                output_dir: Path | None = None, target: str = "openxr",
                hvr_sdk: Path | None = None, source: str = "auto",
                log=print) -> Path:
    """统一转换入口：自动识别源格式（Quest/OpenXR/华为）并转换到目标格式。"""
    target_norm = xr_convert.normalize_target(target)
    suffix = SUFFIXES[target_norm]

    input_apk = Path(input_apk).resolve()
    if not input_apk.is_file() or input_apk.suffix.lower() != ".apk":
        raise RuntimeError(f"输入不是有效的 APK: {input_apk}")

    if output_apk is not None:
        p = Path(output_apk)
        # 传入的是目录（已存在或以分隔符结尾）时，按命名规则拼接文件名
        if p.is_dir() or str(output_apk).endswith(("/", "\\")):
            output_apk = make_output_name(input_apk, p, suffix)
        else:
            output_apk = p.resolve()
    else:
        output_apk = make_output_name(input_apk, output_dir, suffix)
    output_apk = Path(output_apk).resolve()

    jar, runtime = resolve_assets()
    java = cv10_patch.find_java()
    cache = resolve_cache()
    # 全程离线：禁止任何路径回退到在线下载（内嵌 JRE/CLI/运行时/华为 SDK 已齐备）
    os.environ.setdefault("QUEST2OPENXR_OFFLINE", "1")
    log(f"[环境] 模式 : 离线（内嵌 Java / CLI / 运行时 / 华为 SDK，无需网络）")
    log(f"[环境] Java : {java}")
    log(f"[环境] CLI  : {jar.name}")
    log(f"[环境] 运行时: {runtime.name}")
    log(f"[环境] 缓存 : {cache}")
    log(f"[环境] 目标 : {xr_convert.TARGET_LABELS[target_norm]}")

    return xr_convert.convert_to(
        input_apk=input_apk,
        output_apk=output_apk,
        target=target_norm,
        source=source,
        hvr_sdk=hvr_sdk,
        cache=cache,
        runtime=runtime,
        java=java,
        log_fn=log,
    )


def deploy_one(apk: Path, obb: Path | None = None, device: str | None = None,
               target: str = "cv10", log=print) -> bool:
    """连接设备后一键部署并验证（按目标框架选择部署脚本）。"""
    if target == "hvr":
        try:
            return deploy_hvr.deploy_one(Path(apk), obb=obb, device=device, log_fn=log)
        except Exception as exc:
            log(f"[部署] 华为 VR 部署失败: {exc}")
            return False
    if not deploy_cv10.ADB.is_file():
        log("[部署] 未找到 tools/android/adb.exe，跳过设备部署")
        return False
    out = deploy_cv10.adb(["devices"], check=False)
    devices = [ln.split()[0] for ln in out.splitlines()
               if "\t" in ln and "device" in ln and "offline" not in ln]
    if not devices:
        log("[部署] 未检测到已连接的 Android 设备（adb devices 为空）")
        return False
    pkg = deploy_cv10.get_pkg(apk)
    dev = device or devices[0]
    log(f"[部署] 设备 {dev}, 包名 {pkg}")
    if obb and Path(obb).is_file():
        obb = Path(obb)
        remote = f"/sdcard/Android/obb/{pkg}/{obb.name}"
        deploy_cv10.adb(["shell", "mkdir", "-p", f"/sdcard/Android/obb/{pkg}"], dev)
        deploy_cv10.adb(["push", str(obb), remote], dev)
    deploy_cv10.adb(["uninstall", pkg], dev, check=False)
    deploy_cv10.adb(["install", "-r", str(apk)], dev)
    for p in ("READ_EXTERNAL_STORAGE", "WRITE_EXTERNAL_STORAGE", "RECORD_AUDIO"):
        deploy_cv10.adb(["shell", "pm", "grant", pkg, f"android.permission.{p}"], dev, check=False)
    deploy_cv10.adb(["shell", "am", "force-stop", "org.cv10.pocketxr"], dev, check=False)
    log("[部署] 已安装并让出 display 8，请查看手机/眼镜画面")
    return True


# ------------------------------- GUI -------------------------------

def _hide_console() -> None:
    """Windows 下双击 exe 时隐藏黑色控制台窗口，只保留 GUI。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def gui_main() -> None:
    _hide_console()
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title(APP_TITLE)
    root.geometry("780x640")
    root.minsize(680, 560)

    v_input = tk.StringVar()
    v_outdir = tk.StringVar()
    v_obb = tk.StringVar()
    v_target = tk.StringVar(value="华为 VR 框架 (HVR SDK)")
    v_hvr_sdk = tk.StringVar()
    v_status = tk.StringVar(
        value="就绪（离线模式：已内嵌 Java / 运行时 / 华为 SDK，无需联网）：选择 APK 与目标框架后点击「一键转换」")
    v_deploy = tk.BooleanVar(value=False)
    logs: queue.Queue[str] = queue.Queue()

    def log(msg: str) -> None:
        logs.put(msg)

    def current_target() -> str:
        return TARGET_LABELS.get(v_target.get(), "hvr")

    def pick_input() -> None:
        p = filedialog.askopenfilename(title="选择 APK（Quest / OpenXR / 华为 VR）",
                                       filetypes=[("APK 文件", "*.apk"), ("所有文件", "*.*")])
        if p:
            v_input.set(p)
            base = Path(p).parent
            if not v_outdir.get().strip():
                v_outdir.set(str(base))
            # 自动探测同目录下 OBB
            for cand in base.rglob("*.obb"):
                v_obb.set(str(cand))
                break

    def pick_outdir() -> None:
        p = filedialog.askdirectory(title="选择输出目录（文件名自动 = 原名 + .openxr / .hvr）")
        if p:
            v_outdir.set(p)

    def pick_obb() -> None:
        p = filedialog.askopenfilename(title="选择 OBB 扩展包（可选）",
                                       filetypes=[("OBB 文件", "*.obb"), ("所有文件", "*.*")])
        if p:
            v_obb.set(p)

    def pick_hvr_sdk() -> None:
        p = filedialog.askopenfilename(title="选择华为 VR SDK 压缩包（可选，默认用内嵌 3.5.0.79）",
                                       filetypes=[("ZIP 文件", "*.zip"), ("所有文件", "*.*")])
        if p:
            v_hvr_sdk.set(p)

    def worker() -> None:
        try:
            inp = Path(v_input.get().strip())
            outdir = Path(v_outdir.get().strip()) if v_outdir.get().strip() else None
            target = current_target()
            hvr_sdk = v_hvr_sdk.get().strip()
            result = convert_one(
                inp, output_dir=outdir, target=target,
                hvr_sdk=Path(hvr_sdk) if (hvr_sdk and target == "hvr") else None,
                log=log,
            )
            if v_deploy.get():
                obb = Path(v_obb.get().strip()) if v_obb.get().strip() else None
                deploy_one(result, obb=obb, target=target, log=log)
            log("[成功] " + str(result))
            if target == "hvr":
                v_status.set("转换完成，已通过华为 VR 框架静态校验与完整性校验")
                messagebox.showinfo("转换完成",
                                    f"输出文件:\n{result}\n\n已完成华为 VR 框架适配：\n"
                                    f"· 华为 libxr_loader.so 替换 OpenXR loader\n"
                                    f"· 注入 LibUpdateClient / HvrInitProvider 加载 libvrsdk.so\n"
                                    f"· 补齐华为 VR 元数据、权限与启动入口\n\n"
                                    f"请在华为 VR 设备上实际测试兼容性。")
            elif target == "quest":
                v_status.set("转换完成，已通过 Quest 校验（已还原原始 OVRPlugin 与 manifest）")
                messagebox.showinfo("转换完成",
                                    f"输出文件:\n{result}\n\n已还原 Quest 原生运行时并重新签名。\n"
                                    f"请在 Quest 设备上实际测试兼容性。")
            else:
                v_status.set("转换完成，已通过 OpenXR 静态校验与完整性校验")
                messagebox.showinfo("转换完成",
                                    f"输出文件:\n{result}\n\n已补齐 OpenXR <queries> 并通过完整性校验。\n"
                                    f"请在目标头显上实际测试兼容性。")
        except Exception as exc:
            log("[错误] " + str(exc))
            log(traceback.format_exc())
            v_status.set("转换失败，请查看日志")
            messagebox.showerror("转换失败", str(exc))
        finally:
            btn_start.config(state=tk.NORMAL)

    def start() -> None:
        if not v_input.get().strip():
            messagebox.showwarning("提示", "请先选择输入 APK")
            return
        btn_start.config(state=tk.DISABLED)
        v_status.set("正在转换，请稍候（大游戏约需数分钟）...")
        threading.Thread(target=worker, daemon=True).start()

    def poll() -> None:
        try:
            while True:
                txt_log.insert(tk.END, logs.get_nowait() + "\n")
                txt_log.see(tk.END)
        except queue.Empty:
            pass
        root.after(120, poll)

    frame = ttk.Frame(root, padding=14)
    frame.pack(fill=tk.BOTH, expand=True)
    for col in range(3):
        frame.columnconfigure(col, weight=1 if col == 1 else 0)

    def row(label: str, var: tk.StringVar, browse, y: int) -> None:
        ttk.Label(frame, text=label).grid(row=y, column=0, sticky=tk.W, pady=5, padx=(0, 8))
        ttk.Entry(frame, textvariable=var).grid(row=y, column=1, sticky=tk.EW, pady=5)
        ttk.Button(frame, text="浏览...", command=browse, width=10).grid(row=y, column=2, padx=(8, 0), pady=5)

    ttk.Label(frame, text="目标框架").grid(row=3, column=0, sticky=tk.W, pady=5, padx=(0, 8))
    ttk.Combobox(frame, textvariable=v_target, state="readonly",
                 values=list(TARGET_LABELS.keys()), width=28).grid(row=3, column=1, sticky=tk.W, pady=5)
    row("输入 APK（自动识别 Quest/OpenXR/华为）", v_input, pick_input, 0)
    row("输出目录（原名 + .openxr/.hvr/.quest）", v_outdir, pick_outdir, 1)
    row("OBB 扩展包（部署时用）", v_obb, pick_obb, 2)
    row("华为 VR SDK zip（留空用内嵌 3.5.0.79）", v_hvr_sdk, pick_hvr_sdk, 4)
    ttk.Checkbutton(frame, text="转换后立即通过 adb 部署到已连接设备（按目标框架选择部署方式）",
                    variable=v_deploy).grid(row=5, column=0, columnspan=3, sticky=tk.W, pady=(4, 2))

    btn_start = ttk.Button(frame, text="一键转换", command=start)
    btn_start.grid(row=6, column=0, columnspan=3, pady=10, sticky=tk.EW)

    ttk.Label(frame, textvariable=v_status).grid(row=7, column=0, columnspan=3, sticky=tk.W, pady=(0, 6))
    txt_log = tk.Text(frame, height=14, wrap=tk.WORD)
    txt_log.grid(row=8, column=0, columnspan=3, sticky=tk.NSEW)
    scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=txt_log.yview)
    scroll.grid(row=8, column=3, sticky=tk.NS)
    txt_log.config(yscrollcommand=scroll.set)
    frame.rowconfigure(8, weight=1)

    poll()
    root.mainloop()


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Quest2OpenXR OneClick - Quest / OpenXR / 华为 VR 互转（自动识别源格式）")
    ap.add_argument("--input", "-i", help="输入 APK（Quest / OpenXR / 华为 VR，自动识别）")
    ap.add_argument("--output-dir", "-d", help="输出目录（文件名自动 = 原名 + 后缀；默认输入同目录）")
    ap.add_argument("--output", "-o", help="输出 APK 完整路径或目录（覆盖 --output-dir）")
    ap.add_argument("--target", "-t", choices=("quest", "openxr", "hvr", "cv10"), default="openxr",
                    help="目标格式：openxr=CV10/Monado（默认），hvr=华为 VR 框架，quest=Meta Quest（需内置备份回退）")
    ap.add_argument("--source", "-s", choices=("auto", "quest", "openxr", "hvr"), default="auto",
                    help="源格式，默认 auto 自动识别")
    ap.add_argument("--hvr-sdk", help="华为 VR SDK 压缩包 hvrsdk-openxr-*.zip（默认用内嵌资源）")
    ap.add_argument("--obb", help="OBB 路径（配合 --deploy）")
    ap.add_argument("--deploy", action="store_true", help="转换后通过 adb 部署到已连接设备")
    ap.add_argument("--gui", action="store_true", help="启动图形界面")
    args = ap.parse_args()

    try:
        if args.gui or (args.input is None and getattr(sys, "frozen", False)):
            gui_main()
            return
        if not args.input:
            ap.print_help()
            return
        result = convert_one(
            Path(args.input),
            output_apk=Path(args.output) if args.output else None,
            output_dir=Path(args.output_dir) if args.output_dir else None,
            target=args.target,
            source=args.source,
            hvr_sdk=Path(args.hvr_sdk) if args.hvr_sdk else None,
        )
        if args.deploy:
            deploy_one(result, obb=Path(args.obb) if args.obb else None,
                       target=xr_convert.normalize_target(args.target))
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
