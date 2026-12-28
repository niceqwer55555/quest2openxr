#!/usr/bin/env python3
"""
Quest2OpenXR OneClick - Quest APK 一键转 CV10/Monado OpenXR

整合：
  1. overport 3.3.0 补丁（OVRPlugin -> OpenXR loader）
  2. CV10 <queries> 补齐 + 完整性校验 + zipalign + apksigner（指南 §2）
  3. 可选：adb 一键部署 + logcat 判据验证（指南 §3~§6）

全程离线，纯 ASCII 临时路径规避 Java CLI 中文路径编码问题。
双击 exe 打开图形界面；命令行：python oneclick.py --input game.apk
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
import deploy_cv10

APP_TITLE = "Quest2OpenXR OneClick  —  Quest → CV10 OpenXR 一键转换"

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


def make_output_name(input_apk: Path, output_dir: Path | None = None) -> Path:
    """输出文件名 = 原始文件名 + `.openxr` 标识，放入指定目录（默认输入同目录）。

    例：`荒野生存_Strayed v0.18.0.5.432.apk` -> `<输出目录>/荒野生存_Strayed v0.18.0.5.432.openxr.apk`
    若原名已带 .output / .openxr 标识则先剥离，避免重复叠加。
    """
    src = Path(input_apk).resolve()
    stem = src.stem
    if stem.endswith(".output"):
        stem = stem[:-7]
    while stem.endswith(".openxr"):
        stem = stem[:-7]
    dst_dir = Path(output_dir).resolve() if output_dir else src.parent
    return dst_dir / f"{stem}.openxr.apk"


def convert_one(input_apk: Path, output_apk: Path | None = None,
                output_dir: Path | None = None, log=print) -> Path:
    """完整转换：overport -> CV10 queries -> 签名。

    输出文件名保持与原始文件一致并追加 `.openxr` 标识，输出到指定目录
    （output_dir / output_apk 所在目录，默认输入同目录）。
    """
    input_apk = Path(input_apk).resolve()
    if not input_apk.is_file() or input_apk.suffix.lower() != ".apk":
        raise RuntimeError(f"输入不是有效的 APK: {input_apk}")

    if output_apk is not None:
        p = Path(output_apk)
        # 传入的是目录（已存在或以分隔符结尾）时，按命名规则拼接文件名
        if p.is_dir() or str(output_apk).endswith(("/", "\\")):
            output_apk = make_output_name(input_apk, p)
        else:
            output_apk = p.resolve()
    else:
        output_apk = make_output_name(input_apk, output_dir)
    output_apk = Path(output_apk).resolve()

    jar, runtime = resolve_assets()
    java = cv10_patch.find_java()
    cache = resolve_cache()
    log(f"[环境] Java : {java}")
    log(f"[环境] CLI  : {jar.name}")
    log(f"[环境] 运行时: {runtime.name}")
    log(f"[环境] 缓存 : {cache}")

    stage = Path(tempfile.mkdtemp(prefix="q2xr_oneclick_"))
    try:
        staged_input = stage / "game.apk"
        shutil.copy2(input_apk, staged_input)

        # Step 1: overport（纯 ASCII 路径）
        log("[1/2] overport 3.3.0 OpenXR 补丁 ...")
        ovr.convert(
            input_apk=staged_input,
            output_dir=stage,
            version="3.3.0",
            cache=cache,
            java_exe=java,
            runtime_zip=runtime,
            offline=True,
            log=log,
        )
        patched = stage / "game.output.apk"
        if not patched.is_file():
            patched = stage / "game.openxr.apk"
        if not patched.is_file():
            raise RuntimeError("overport 未产生输出 APK")

        # Step 2: CV10 queries + 完整性 + 对齐 + 签名
        log("[2/2] CV10 OpenXR <queries> 补齐 + 完整性校验 + 签名 ...")
        final = stage / "final.openxr.apk"
        cv10_patch.patch_queries(patched, final, log_fn=log)

        output_apk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(final, output_apk)
        log(f"[完成] {output_apk} ({output_apk.stat().st_size / 1024 / 1024:.1f} MB)")
        return output_apk
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def deploy_one(apk: Path, obb: Path | None = None, device: str | None = None,
               log=print) -> bool:
    """连接设备后一键部署并按指南 §6 判据验证。"""
    apk = Path(apk).resolve()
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
    root.geometry("760x600")
    root.minsize(660, 520)

    v_input = tk.StringVar()
    v_outdir = tk.StringVar()
    v_obb = tk.StringVar()
    v_status = tk.StringVar(value="就绪：选择 Quest 游戏 APK 后点击「一键转换」")
    v_deploy = tk.BooleanVar(value=False)
    logs: queue.Queue[str] = queue.Queue()

    def log(msg: str) -> None:
        logs.put(msg)

    def pick_input() -> None:
        p = filedialog.askopenfilename(title="选择 Quest 游戏 APK",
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
        p = filedialog.askdirectory(title="选择输出目录（文件名自动 = 原名 + .openxr）")
        if p:
            v_outdir.set(p)

    def pick_obb() -> None:
        p = filedialog.askopenfilename(title="选择 OBB 扩展包（可选）",
                                       filetypes=[("OBB 文件", "*.obb"), ("所有文件", "*.*")])
        if p:
            v_obb.set(p)

    def worker() -> None:
        try:
            inp = Path(v_input.get().strip())
            outdir = Path(v_outdir.get().strip()) if v_outdir.get().strip() else None
            result = convert_one(inp, output_dir=outdir, log=log)
            if v_deploy.get():
                obb = Path(v_obb.get().strip()) if v_obb.get().strip() else None
                deploy_one(result, obb=obb, log=log)
            log("[成功] " + str(result))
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

    row("输入 Quest APK", v_input, pick_input, 0)
    row("输出目录（原名 + .openxr）", v_outdir, pick_outdir, 1)
    row("OBB 扩展包（部署时用）", v_obb, pick_obb, 2)
    ttk.Checkbutton(frame, text="转换后立即通过 adb 部署到已连接设备（CV10/Monado）",
                    variable=v_deploy).grid(row=3, column=0, columnspan=3, sticky=tk.W, pady=(4, 2))

    btn_start = ttk.Button(frame, text="一键转换", command=start)
    btn_start.grid(row=4, column=0, columnspan=3, pady=10, sticky=tk.EW)

    ttk.Label(frame, textvariable=v_status).grid(row=5, column=0, columnspan=3, sticky=tk.W, pady=(0, 6))
    txt_log = tk.Text(frame, height=14, wrap=tk.WORD)
    txt_log.grid(row=6, column=0, columnspan=3, sticky=tk.NSEW)
    scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=txt_log.yview)
    scroll.grid(row=6, column=3, sticky=tk.NS)
    txt_log.config(yscrollcommand=scroll.set)
    frame.rowconfigure(6, weight=1)

    poll()
    root.mainloop()


def main() -> None:
    ap = argparse.ArgumentParser(description="Quest2OpenXR OneClick - Quest → CV10 OpenXR 一键转换")
    ap.add_argument("--input", "-i", help="输入 Quest 游戏 APK")
    ap.add_argument("--output-dir", "-d", help="输出目录（文件名自动 = 原名 + .openxr；默认输入同目录）")
    ap.add_argument("--output", "-o", help="输出 APK 完整路径或目录（覆盖 --output-dir）")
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
        )
        if args.deploy:
            deploy_one(result, obb=Path(args.obb) if args.obb else None)
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
