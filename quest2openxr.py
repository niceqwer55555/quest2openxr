#!/usr/bin/env python3
"""
Quest2OpenXR - Quest Android 应用一键转换为 OpenXR 应用

基于 overport (https://github.com/ovrport/app) 的官方补丁器与 OpenXR 运行时库，
封装为带断点续传下载、版本管理、产物校验的命令行/图形界面工具。

用法示例：
    python quest2openxr.py convert --input game.apk
    python quest2openxr.py convert --input game.apk --version experimental --output ./out
    python quest2openxr.py convert --input game.apk --runtime-zip ./libraries.zip
    python quest2openxr.py verify game.openxr.apk
    python quest2openxr.py versions
    python quest2openxr.py patches
    python quest2openxr.py gui        # 或直接双击 Quest2OpenXR.exe

Windows 打包：
    build.bat  (调用 build_exe.py，生成单文件 Quest2OpenXR.exe)

仅用于转换你合法持有的 Quest 应用；请遵守相关法律法规与软件许可。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable

try:
    import requests
except ImportError:
    requests = None

CLI_VERSION = "1.2.3"
CLI_JAR_NAME = f"overportcli-{CLI_VERSION}-all.jar"
# 内嵌运行时版本（assets/libraries-3.3.0.zip）
RUNTIME_VERSION = "3.3.0"
CLI_ZIP_URL = f"https://github.com/ovrport/app/releases/download/{CLI_VERSION}/cli-jar.zip"
RELEASE_INDEX_URL = "https://ovrp.crx.moe/api/v1/releases/index"

CHUNK_SIZE = 256 * 1024
MAX_WORKERS = 8
RETRY_LIMIT = 12
HTTP_TIMEOUT = (10, 30)
CACHE_TTL = 6 * 3600

LogFn = Callable[[str], None]


def default_log(msg: str) -> None:
    print(msg, flush=True)


def resource_path(name: str) -> Path | None:
    """兼容 PyInstaller 单文件模式的内嵌资源路径。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        p = Path(base) / "assets" / name
        if p.is_file():
            return p
    local = Path(__file__).resolve().parent / "assets" / name
    return local if local.is_file() else None


def default_cache_dir() -> Path:
    env = os.environ.get("QUEST2OPENXR_CACHE")
    if env:
        return Path(env).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "Quest2OpenXR"
    return Path.home() / ".cache" / "quest2openxr"


def http_session() -> "requests.Session":
    if requests is None:
        raise RuntimeError("缺少依赖 requests，请先执行: pip install requests")
    s = requests.Session()
    s.headers.update({"User-Agent": "Quest2OpenXR/1.0"})
    return s


def remote_size(session: "requests.Session", url: str) -> int | None:
    """探测远端文件字节数与是否支持 Range。"""
    try:
        r = session.head(url, allow_redirects=True, timeout=HTTP_TIMEOUT)
        accept_range = "bytes" in r.headers.get("Accept-Ranges", "").lower()
        length = r.headers.get("Content-Length")
        if r.status_code in (200, 206) and accept_range and length and length.isdigit():
            return int(length)
    except Exception:
        pass
    try:
        r = session.get(url, headers={"Range": "bytes=0-0"}, timeout=HTTP_TIMEOUT, stream=True)
        cr = r.headers.get("Content-Range", "")
        m = re.search(r"/\s*(\d+)\s*$", cr)
        r.close()
        if r.status_code == 206 and m:
            return int(m.group(1))
    except Exception:
        pass
    return None


def download_file(url: str, dest: Path, log: LogFn = default_log,
                  workers: int = MAX_WORKERS, chunk_size: int = CHUNK_SIZE) -> Path:
    """分段并发下载，带超时重试与分块缓存；官方服务器慢且易断时仍可完成。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with http_session() as session:
        total = remote_size(session, url)

    if dest.is_file() and (total is None or dest.stat().st_size == total):
        log(f"[缓存] 复用已下载文件: {dest.name}")
        return dest

    if total is None:
        log("[下载] 服务器不支持分段，使用流式下载...")
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        with http_session() as session, session.get(url, stream=True, timeout=HTTP_TIMEOUT) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for block in r.iter_content(chunk_size=chunk_size):
                    if block:
                        f.write(block)
        tmp.replace(dest)
        return dest

    chunks = (total + chunk_size - 1) // chunk_size
    parts_dir = Path(str(dest) + ".parts")
    parts_dir.mkdir(parents=True, exist_ok=True)
    log(f"[下载] {dest.name}  {total / 1024 / 1024:.1f} MB / {chunks} 段 / {workers} 线程")

    def fetch(idx: int) -> int:
        part = parts_dir / f"{idx:04d}"
        start = idx * chunk_size
        end = min(start + chunk_size - 1, total - 1)
        expected = end - start + 1
        if part.is_file() and part.stat().st_size == expected:
            return idx
        for attempt in range(RETRY_LIMIT):
            try:
                with http_session() as s:
                    r = s.get(url, headers={"Range": f"bytes={start}-{end}"}, timeout=HTTP_TIMEOUT)
                    if r.status_code == 206 and len(r.content) == expected:
                        part.write_bytes(r.content)
                        return idx
                    log(f"[重试] 第 {idx} 段: HTTP {r.status_code}, 长度 {len(r.content)}")
            except Exception as exc:
                log(f"[重试] 第 {idx} 段: {type(exc).__name__}")
            time.sleep(min(1 + attempt, 5))
        raise RuntimeError(f"第 {idx} 段下载失败，请检查网络后重试（已缓存的段会保留）")

    done = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fetch, i) for i in range(chunks)]
        for fut in concurrent.futures.as_completed(futures):
            fut.result()
            done += 1
            if done % 10 == 0 or done == chunks:
                log(f"[下载] 进度 {done}/{chunks} 段 ({done * 100 // chunks}%)")

    tmp = dest.with_suffix(dest.suffix + ".tmp")
    with open(tmp, "wb") as out:
        for i in range(chunks):
            with open(parts_dir / f"{i:04d}", "rb") as part:
                out.write(part.read())
    if tmp.stat().st_size != total:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("下载文件长度校验失败")
    tmp.replace(dest)
    shutil.rmtree(parts_dir, ignore_errors=True)
    return dest


def _bundled_java() -> Path | None:
    """查找随附的便携 Java：exe 内嵌 tools/jre（精简 JRE 17）> tools/jdk17。"""
    exe = "java.exe" if sys.platform == "win32" else "java"
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    if getattr(sys, "frozen", False):
        roots.append(Path(sys.executable).resolve().parent)
    roots.append(Path(__file__).resolve().parent)
    for sub in ("jre", "jdk17"):
        for r in roots:
            c = r / "tools" / sub / "bin" / exe
            if c.is_file():
                return c
    return None


def find_java(explicit: str | None = None) -> str:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        found = shutil.which(explicit)
        if found:
            return found
        raise RuntimeError(f"找不到 Java: {explicit}")
    bundled = _bundled_java()
    if bundled is not None:
        return str(bundled)
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        candidate = Path(java_home) / "bin" / ("java.exe" if sys.platform == "win32" else "java")
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("java")
    if found:
        return found
    raise RuntimeError("未找到 java，请安装 JDK/JRE 17+ 或使用 --java 指定 java 路径")


def ensure_cli_jar(cache: Path, java: str, log: LogFn = default_log,
                   offline: bool = False) -> Path:
    """获取官方 CLI fat-jar（优先使用内嵌资源，其次缓存，最后在线下载）。"""
    bundled = resource_path(CLI_JAR_NAME)
    if bundled:
        return bundled
    target = cache / "cli" / CLI_JAR_NAME
    if target.is_file() and target.stat().st_size > 1_000_000:
        return target
    if offline:
        raise RuntimeError("离线模式且本地没有 CLI jar（应随附 assets/overportcli-*-all.jar）")
    log(f"[准备] 下载 overport CLI {CLI_VERSION} ...")
    zip_path = download_file(CLI_ZIP_URL, cache / "cli" / "cli-jar.zip", log=log)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.endswith(CLI_JAR_NAME)]
        if not names:
            raise RuntimeError("cli-jar.zip 中未找到 overport CLI jar")
        with zf.open(names[0]) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
    return target


def fetch_releases(cache: Path, log: LogFn = default_log,
                   offline: bool = False, refresh: bool = False) -> list[dict]:
    index_file = cache / "releases.json"
    if offline and not refresh and not index_file.is_file() and resource_path(f"libraries-{RUNTIME_VERSION}.zip") is None:
        raise RuntimeError("离线模式且没有版本索引缓存")
    if not refresh and index_file.is_file() and time.time() - index_file.stat().st_mtime < CACHE_TTL:
        data = json.loads(index_file.read_text(encoding="utf-8"))
    else:
        try:
            if offline:
                raise RuntimeError("offline")
            log("[准备] 获取 overport 运行时版本列表 ...")
            with http_session() as s:
                r = s.get(RELEASE_INDEX_URL, timeout=HTTP_TIMEOUT)
                r.raise_for_status()
                data = r.json()
            cache.mkdir(parents=True, exist_ok=True)
            index_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            # 联网失败/离线：优先本地索引，其次使用内嵌运行时版本
            if index_file.is_file():
                log("[离线] 无法获取版本列表，使用本地缓存的版本索引")
                data = json.loads(index_file.read_text(encoding="utf-8"))
            elif resource_path(f"libraries-{RUNTIME_VERSION}.zip") is not None:
                log(f"[离线] 使用内嵌运行时版本 {RUNTIME_VERSION}")
                data = {"releases": [{"version": RUNTIME_VERSION, "app_required": CLI_VERSION,
                                      "download_url": ""}]}
            else:
                raise
    releases = data.get("releases", [])
    if not releases:
        raise RuntimeError("版本列表为空")
    return releases


def select_release(releases: list[dict], requested: str) -> dict:
    """版本选择规则与官方 app 一致：latest 为最新非实验版。"""
    if requested in ("latest", "experimental"):
        for item in releases:
            if bool(item.get("is_experimental")) == (requested == "experimental"):
                return item
        raise RuntimeError(f"没有找到 {requested} 版本")
    for item in releases:
        if item.get("version") == requested:
            return item
    raise RuntimeError(f"未知版本: {requested}")


def write_installed_index(cache: Path, releases: list[dict]) -> None:
    """同步 installed.json，供官方 CLI 的 VersionManager 识别本地已安装运行时。"""
    installed = []
    for item in releases:
        folder = cache / "libraries" / item.get("version", "")
        if folder.is_dir() and (folder / "lib").is_dir():
            installed.append(item)
    (cache / "installed.json").write_text(
        json.dumps({"releases": installed}, ensure_ascii=False), encoding="utf-8"
    )


def ensure_runtime(cache: Path, release: dict, log: LogFn = default_log,
                   local_zip: Path | None = None, offline: bool = False) -> Path:
    version = release["version"]
    target = cache / "libraries" / version
    marker = target / "lib" / "arm64-v8a" / "libOVRPlugin.so"
    if marker.is_file():
        log(f"[准备] 复用运行时 {version}")
        return target

    if local_zip:
        zip_path = local_zip
        if not zip_path.is_file():
            raise RuntimeError(f"本地运行时 zip 不存在: {local_zip}")
        log(f"[准备] 使用本地运行时: {zip_path}")
    elif (embedded := resource_path(f"libraries-{version}.zip")) is not None:
        zip_path = embedded
        log(f"[准备] 使用 EXE 内嵌运行时: {version}")
    else:
        if offline:
            raise RuntimeError(f"离线模式且本地没有运行时 {version}，可用 --runtime-zip 指定")
        url = release.get("download_url")
        if not url:
            raise RuntimeError(f"版本 {version} 缺少下载地址")
        zip_path = download_file(url, cache / "zips" / f"{version}.zip", log=log)

    staging = cache / "libraries" / (version + ".tmp")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            bad = zf.testzip()
            if bad:
                raise RuntimeError(f"运行时压缩包损坏: {bad}")
            zf.extractall(staging)
        if not (staging / "lib" / "arm64-v8a" / "libOVRPlugin.so").is_file():
            raise RuntimeError("运行时结构异常：缺少 lib/arm64-v8a/libOVRPlugin.so")
        staging.rename(target)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    log(f"[准备] 运行时就绪: {version}")
    return target


def run_cli(java: str, jar: Path, args: list[str], log: LogFn = default_log) -> str:
    cmd = [java, "-jar", str(jar)] + args
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    raw = (proc.stdout or "") + "\n" + (proc.stderr or "")
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    for line in lines:
        # 过滤 CLI 的旋转进度动画，保留有效状态行
        if any(k in line for k in ("overport cli utility", "Using overport version",
                                   "Decompiled app:", "Output file:", "Patching successful.",
                                   "Exception", "Error", "Caused by", "Available patches:", "- patch_")):
            log("[CLI] " + line)
    if proc.returncode != 0 or "Patching successful." not in raw:
        tail = "\n".join(lines[-15:])
        raise RuntimeError(f"overport 补丁执行失败 (exit={proc.returncode}):\n{tail}")
    return "\n".join(lines)


def convert(input_apk: Path, output_dir: Path | None = None, version: str = "latest",
            patches: str | None = None, cache: Path | None = None, java_exe: str | None = None,
            runtime_zip: Path | None = None, offline: bool = False,
            log: LogFn = default_log) -> tuple[Path, list[str]]:
    """完整转换流程：准备工具与运行时 -> 打补丁 -> 校验产物。"""
    if not input_apk.is_file() or input_apk.suffix.lower() != ".apk":
        raise RuntimeError(f"输入不是有效的 APK 文件: {input_apk}")
    if os.environ.get("QUEST2OPENXR_OFFLINE", "").strip() not in ("", "0", "false", "False"):
        offline = True
    cache = cache or default_cache_dir()
    out_dir = output_dir or input_apk.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    java = find_java(java_exe)
    jar = ensure_cli_jar(cache, java, log=log, offline=offline)
    releases = fetch_releases(cache, log=log, offline=offline)
    release = select_release(releases, version)
    ensure_runtime(cache, release, log=log, local_zip=runtime_zip, offline=offline)
    write_installed_index(cache, releases)

    cmd_args = [
        "patch",
        f"--input={input_apk.resolve()}",
        f"--output={out_dir.resolve()}",
        f"--workspace={cache.resolve()}",
        f"--version={release['version']}",
    ]
    if patches:
        cmd_args.append(f"--patches={patches}")
    log(f"[转换] 开始打补丁: {input_apk.name} -> overport {release['version']}")
    run_cli(java, jar, cmd_args, log=log)

    expected = out_dir / (input_apk.stem + ".output.apk")
    if not expected.is_file():
        # 兼容不同版本 CLI 的命名格式
        candidates = sorted(out_dir.glob("*.output.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            raise RuntimeError("补丁成功但未找到输出 APK")
        expected = candidates[0]
        friendly = out_dir / f"{input_apk.stem}.openxr.apk"
        shutil.copy2(expected, friendly)
        expected = friendly
    log(f"[完成] 输出文件: {expected}")
    ok, checks = verify_apk(expected)
    for line in checks:
        log("  " + line)
    if not ok:
        raise RuntimeError("产物校验未通过，请检查上方明细")
    return expected, checks


def verify_apk(path: Path) -> tuple[bool, list[str]]:
    """静态校验：APK 完整性、OpenXR Manifest、OpenXR 运行时库与签名。"""
    checks: list[str] = []
    ok = True

    def add(cond: bool, text: str) -> None:
        nonlocal ok
        checks.append(("[OK] " if cond else "[FAIL] ") + text)
        if not cond:
            ok = False

    if not path.is_file():
        return False, [f"[FAIL] 文件不存在: {path}"]
    with zipfile.ZipFile(path) as zf:
        add(zf.testzip() is None, "APK 压缩包结构完整")
        names = zf.namelist()

        manifest = zf.read("AndroidManifest.xml") if "AndroidManifest.xml" in names else b""
        # AXML 字符串池以 UTF-16LE 存储，按 UTF-16LE 搜索避免误判
        for key, label in [
            ("android.software.xr.api.openxr", "OpenXR feature 声明"),
            ("org.khronos.openxr.permission.OPENXR", "OpenXR 权限"),
            ("org.khronos.openxr.intent.category.IMMERSIVE_HMD", "OpenXR 头显启动入口"),
            ("libopenxr.google.so", "libopenxr.google.so 声明"),
            ("XR_ACTIVITY_START_MODE_FULL_SPACE_UNMANAGED", "XR 活动启动模式"),
        ]:
            add(key.encode("utf-16-le") in manifest, f"Manifest: {label}")

        libs = [n for n in names if n.startswith("lib/") and n.endswith(".so")]
        ovr = [n for n in libs if n.endswith("/libOVRPlugin.so")]
        loaders = [n for n in libs if "/libopenxr_loader" in n]
        configs = [n for n in libs if n.endswith("/liboverport.config.so")]
        if ovr:
            add(all(zf.getinfo(n).file_size > 100_000 for n in ovr),
                f"OVRPlugin 兼容层已替换 ({len(ovr)} 个架构)")
        else:
            # 原生 OpenXR 应用（Godot / Unity OpenXR）：无 OVRPlugin，直接使用 OpenXR loader
            add(bool(loaders), "原生 OpenXR 应用（无 OVRPlugin，直接使用 OpenXR loader）")
        add(bool(loaders), f"OpenXR loader 已注入 ({len(loaders)} 个)")
        add(bool(configs), "overport 配置已生成")

        signed_v1 = "META-INF/MANIFEST.MF" in names
        # APK Signing Block v2 位于中央目录之前
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 65536))
            tail = f.read()
        signed_v2 = b"APK Sig Block 42" in tail
        add(signed_v1 or signed_v2, f"APK 已签名 (v1={signed_v1}, v2={signed_v2})")
    return ok, checks


# ------------------------------ Tkinter GUI ------------------------------

def gui_main() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("Quest2OpenXR - Quest 应用转 OpenXR 一键工具")
    root.geometry("780x560")
    root.minsize(680, 480)

    v_input = tk.StringVar()
    v_output = tk.StringVar()
    v_version = tk.StringVar(value="latest")
    v_patches = tk.StringVar()
    v_runtime = tk.StringVar()
    v_cache = tk.StringVar(value=str(default_cache_dir()))
    v_status = tk.StringVar(value="就绪：选择 Quest 游戏 APK 后点击开始转换")
    logs: queue.Queue[str] = queue.Queue()

    def log(msg: str) -> None:
        logs.put(msg)

    def pick_input() -> None:
        p = filedialog.askopenfilename(title="选择 Quest 游戏 APK", filetypes=[("APK 文件", "*.apk"), ("所有文件", "*.*")])
        if p:
            v_input.set(p)
            if not v_output.get():
                v_output.set(str(Path(p).parent / "openxr_output"))

    def pick_output() -> None:
        p = filedialog.askdirectory(title="选择输出目录")
        if p:
            v_output.set(p)

    def pick_runtime() -> None:
        p = filedialog.askopenfilename(title="选择本地运行时 libraries.zip", filetypes=[("ZIP 文件", "*.zip")])
        if p:
            v_runtime.set(p)

    def worker() -> None:
        try:
            input_apk = Path(v_input.get().strip())
            out_dir = Path(v_output.get().strip()) if v_output.get().strip() else None
            patches = v_patches.get().strip() or None
            runtime_zip = Path(v_runtime.get().strip()) if v_runtime.get().strip() else None
            result, _ = convert(
                input_apk=input_apk,
                output_dir=out_dir,
                version=v_version.get(),
                patches=patches,
                cache=Path(v_cache.get().strip() or str(default_cache_dir())),
                runtime_zip=runtime_zip,
                log=log,
            )
            log("[成功] " + str(result))
            v_status.set("转换完成，产物已通过 OpenXR 静态校验")
            messagebox.showinfo("转换完成", f"输出文件:\n{result}\n\n已通过 OpenXR 静态校验。\n请在目标头显上实际测试兼容性。")
        except Exception as exc:
            log("[错误] " + str(exc))
            v_status.set("转换失败，请查看日志")
            messagebox.showerror("转换失败", str(exc))
        finally:
            btn_start.config(state=tk.NORMAL)

    def start() -> None:
        if not v_input.get().strip():
            messagebox.showwarning("提示", "请先选择输入 APK")
            return
        btn_start.config(state=tk.DISABLED)
        v_status.set("正在转换，请稍候...")
        threading.Thread(target=worker, daemon=True).start()

    def poll() -> None:
        try:
            while True:
                text = logs.get_nowait()
                txt_log.insert(tk.END, text + "\n")
                txt_log.see(tk.END)
        except queue.Empty:
            pass
        root.after(120, poll)

    frame = ttk.Frame(root, padding=14)
    frame.pack(fill=tk.BOTH, expand=True)
    for col in range(3):
        frame.columnconfigure(col, weight=1 if col == 1 else 0)

    def row(label: str, var: tk.StringVar, browse: Callable[[], None] | None = None, y: int = 0) -> None:
        ttk.Label(frame, text=label).grid(row=y, column=0, sticky=tk.W, pady=5, padx=(0, 8))
        ttk.Entry(frame, textvariable=var).grid(row=y, column=1, sticky=tk.EW, pady=5)
        if browse:
            ttk.Button(frame, text="浏览...", command=browse, width=10).grid(row=y, column=2, padx=(8, 0), pady=5)

    row("输入 Quest APK", v_input, pick_input, 0)
    row("输出目录", v_output, pick_output, 1)
    ttk.Label(frame, text="运行时版本").grid(row=2, column=0, sticky=tk.W, pady=5, padx=(0, 8))
    ttk.Combobox(frame, textvariable=v_version, values=["latest", "experimental"], width=18).grid(
        row=2, column=1, sticky=tk.W, pady=5)
    ttk.Label(frame, text="可选：指定补丁（分号分隔，留空=全部推荐）").grid(
        row=3, column=0, columnspan=2, sticky=tk.W, pady=(8, 2))
    ttk.Entry(frame, textvariable=v_patches).grid(row=4, column=0, columnspan=3, sticky=tk.EW)
    row("可选：本地 libraries.zip（离线用）", v_runtime, pick_runtime, 5)
    row("缓存目录", v_cache, None, 6)

    btn_start = ttk.Button(frame, text="开始转换", command=start)
    btn_start.grid(row=7, column=0, columnspan=3, pady=12, sticky=tk.EW)

    ttk.Label(frame, textvariable=v_status).grid(row=8, column=0, columnspan=3, sticky=tk.W, pady=(0, 6))
    txt_log = tk.Text(frame, height=12, wrap=tk.WORD)
    txt_log.grid(row=9, column=0, columnspan=3, sticky=tk.NSEW)
    scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=txt_log.yview)
    scroll.grid(row=9, column=3, sticky=tk.NS)
    txt_log.config(yscrollcommand=scroll.set)
    frame.rowconfigure(9, weight=1)

    poll()
    root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="quest2openxr",
        description="将 Quest Android 应用转换为 OpenXR 应用（基于 overport）",
    )
    sub = parser.add_subparsers(dest="command")

    p_conv = sub.add_parser("convert", help="执行转换（默认子命令）")
    p_conv.add_argument("--input", "-i", required=True, help="输入 APK 路径（Quest / OpenXR / 华为）")
    p_conv.add_argument("--output", "-o", help="输出 APK 或目录，默认与输入 APK 同目录")
    p_conv.add_argument("--version", "-v", default="latest", help="运行时版本：latest / experimental / 具体版本号")
    p_conv.add_argument("--patches", help="指定补丁列表（分号分隔），留空使用全部推荐补丁")
    p_conv.add_argument("--runtime-zip", help="使用本地 libraries.zip，避免联网下载")
    p_conv.add_argument("--cache-dir", help="缓存目录，默认 ~/.cache/quest2openxr")
    p_conv.add_argument("--java", help="java 可执行文件路径")
    p_conv.add_argument("--offline", action="store_true", help="仅使用本地缓存")
    p_conv.add_argument("--source", choices=("auto", "quest", "openxr", "hvr"), default="auto",
                        help="源格式，默认自动识别")
    p_conv.add_argument("--target", choices=("quest", "openxr", "hvr", "cv10"), default="openxr",
                        help="目标格式：openxr（默认）/ hvr / quest")
    p_conv.add_argument("--hvr-sdk", help="华为 VR SDK 压缩包（--target hvr 时可选，默认用内嵌资源）")

    p_verify = sub.add_parser("verify", help="静态校验 APK 是否满足目标格式要求")
    p_verify.add_argument("apk", help="待校验 APK 路径")
    p_verify.add_argument("--hvr", action="store_true", help="按华为 VR 框架要求校验")
    p_verify.add_argument("--quest", action="store_true", help="按 Quest 原生要求校验")

    sub.add_parser("versions", help="列出可用的官方运行时版本")
    sub.add_parser("patches", help="列出所有可用补丁")
    sub.add_parser("gui", help="启动图形界面")
    sub.add_parser("build-info", help="显示工具与缓存环境信息")

    args = parser.parse_args()
    cmd = args.command or "help"
    try:
        if cmd == "convert":
            import xr_convert
            import oneclick  # 延迟导入，复用输出命名与缓存解析
            src = Path(args.input)
            target = xr_convert.normalize_target(args.target)
            dst = None
            if args.output:
                p = Path(args.output)
                if p.is_dir() or p.suffix.lower() != ".apk":
                    dst = oneclick.make_output_name(src, p, xr_convert.SUFFIXES[target])
                else:
                    dst = p
            else:
                dst = oneclick.make_output_name(src, None, xr_convert.SUFFIXES[target])
            xr_convert.convert_to(
                input_apk=src, output_apk=dst, target=target, source=args.source,
                hvr_sdk=Path(args.hvr_sdk) if args.hvr_sdk else None,
                cache=Path(args.cache_dir) if args.cache_dir else oneclick.resolve_cache(),
                runtime=Path(args.runtime_zip) if args.runtime_zip else None,
                java=args.java,
            )
        elif cmd == "verify":
            if args.hvr:
                import hvr_patch
                ok, checks = hvr_patch.verify_hvr(Path(args.apk))
                for line in checks:
                    print(line)
            elif args.quest:
                import xr_convert
                ok, checks = xr_convert.verify_quest(Path(args.apk))
                for line in checks:
                    print(line)
            else:
                ok, checks = verify_apk(Path(args.apk))
                for line in checks:
                    print(line)
            sys.exit(0 if ok else 1)
        elif cmd == "versions":
            for item in fetch_releases(default_cache_dir()):
                tag = " [experimental]" if item.get("is_experimental") else ""
                print(f"{item['version']}{tag}  (requires app {item.get('app_required')})")
        elif cmd == "patches":
            cache = default_cache_dir()
            run_cli(find_java(), ensure_cli_jar(cache, find_java()), ["patches"])
        elif cmd == "gui":
            gui_main()
        elif cmd == "build-info":
            print(f"CLI version: {CLI_VERSION}")
            print(f"Cache dir: {default_cache_dir()}")
            print(f"Bundled jar: {resource_path(CLI_JAR_NAME) or 'none'}")
            print(f"Java: {find_java()}")
        else:
            parser.print_help()
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
