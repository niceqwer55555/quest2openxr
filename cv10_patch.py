#!/usr/bin/env python3
"""
CV10 / Monado OpenXR 后处理补丁（参考 quest-to-openxr-porting-guide.md §2）

在 overport 补丁产物基础上，给 AndroidManifest.xml 补标准 OpenXR <queries>，
解决 Android 11 包可见性导致的 XR_ERROR_RUNTIME_UNAVAILABLE；随后做
zipalign 对齐、apksigner 签名，并校验 apktool 未破坏 Unity 资源。

用法：
    python cv10_patch.py --input game.output.apk --output game.openxr.apk
    python cv10_patch.py --input game.apk --check-only     # 仅检查 queries 与完整性

工具默认取自项目 tools/android/，可整包拷到另一台电脑离线使用。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _bundle_root() -> Path:
    """兼容 PyInstaller 单文件：优先内嵌资源，其次 exe 所在目录，最后源码目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return ROOT


BUNDLE = _bundle_root()
TOOLS = BUNDLE / "tools" / "android"
JAVA = BUNDLE / "tools" / "jdk17" / "bin" / "java.exe"

# 指南 §2.2 标准 <queries> 片段
QUERIES_FRAGMENT = """<queries>
    <package android:name="org.khronos.openxr.runtime_broker" />
    <package android:name="org.khronos.openxr.system_runtime_broker" />
    <provider android:authorities="org.khronos.openxr.runtime_broker;org.khronos.openxr.system_runtime_broker" />
    <intent>
        <action android:name="org.khronos.openxr.OpenXRRuntimeService" />
    </intent>
    <intent>
        <action android:name="org.khronos.openxr.OpenXRApiLayerService" />
    </intent>
</queries>"""

BROKER_MARK = "org.khronos.openxr.runtime_broker"

# Android 14+ (Android XR) 引入的 feature，华为 VR Glass / EMUI / HarmonyOS 等
# Android 10~13 设备不具备；若 overport 将其标为 required=true，安装阶段会直接
# 报 INSTALL_FAILED_MISSING_FEATURE（"该安装包与操作系统不兼容"）。
UNSUPPORTED_XR_FEATURES = (
    "android.software.xr.api.openxr",
    "android.software.xr.api.spatial",
)


def strip_unsupported_xr_features(manifest_text: str) -> tuple[str, list[str]]:
    """移除旧系统不支持的 Android XR required uses-feature 声明。"""
    removed: list[str] = []
    for feat in UNSUPPORTED_XR_FEATURES:
        pattern = re.compile(
            r'\s*<uses-feature\b[^>]*android:name="' + re.escape(feat) + r'"[^>]*/?>\s*',
            re.S,
        )
        manifest_text, n = pattern.subn("\n    ", manifest_text)
        if n:
            removed.append(feat)
    if removed:
        # 清理因删除产生的连续空行
        manifest_text = re.sub(r"\n[ \t]*\n+", "\n", manifest_text)
    return manifest_text, removed


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], **kw) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kw)
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(f"命令失败 (exit={proc.returncode}): {' '.join(cmd)}\n{out[-2500:]}")
    return out


def _candidate_roots() -> list[Path]:
    roots = [BUNDLE, ROOT]
    if getattr(sys, "frozen", False):
        roots.insert(0, Path(sys.executable).resolve().parent)
    # 去重保序
    seen: set[str] = set()
    out = []
    for r in roots:
        s = str(r)
        if s not in seen:
            seen.add(s)
            out.append(r)
    return out


def find_java() -> str:
    exe = "java.exe" if os.name == "nt" else "java"
    # 优先使用随附的便携运行时：exe 内嵌 tools/jre（精简 JRE 17）> tools/jdk17 > 系统 Java
    for sub in ("jre", "jdk17"):
        for r in _candidate_roots():
            c = r / "tools" / sub / "bin" / exe
            if c.is_file():
                return str(c)
    j = os.environ.get("JAVA_HOME")
    if j:
        c = Path(j) / "bin" / exe
        if c.is_file():
            return str(c)
    found = shutil.which("java")
    if found:
        return found
    raise RuntimeError("未找到 Java 17，请保留随附的 tools/jre 或 tools/jdk17 目录")


def tool(name: str) -> Path:
    """查找 tools/android 下的工具，按当前平台优先选择原生命名（Windows 用 .exe，其它用无扩展名）。"""
    stem = name[:-4] if name.lower().endswith(".exe") else name
    native = [stem + ".exe", stem] if os.name == "nt" else [stem, stem + ".exe"]
    variants: list[str] = []
    for v in (*native, name):
        if v not in variants:
            variants.append(v)
    for r in _candidate_roots():
        for v in variants:
            p = r / "tools" / "android" / v
            if p.is_file():
                return p
    for v in variants:
        found = shutil.which(v)
        if found:
            return Path(found)
    raise RuntimeError(f"缺少工具: tools/android/{name}")


def has_openxr_queries(apk: Path) -> bool:
    """按 UTF-16LE 在二进制 AndroidManifest.xml 中查找 OpenXR broker 声明。"""
    with zipfile.ZipFile(apk) as zf:
        manifest = zf.read("AndroidManifest.xml")
    return BROKER_MARK.encode("utf-16-le") in manifest


TOOL_MARK_DIR = "assets/.q2xr/"


def add_zip_entries(apk: Path, entries: dict[str, bytes] | None) -> None:
    """向已构建的 APK 追加/覆盖指定条目（保持其它条目与压缩方式）。"""
    if not entries:
        return
    tmp = apk.with_name(apk.name + ".tmp")
    with zipfile.ZipFile(apk) as zin, zipfile.ZipFile(tmp, "w") as zout:
        for info in zin.infolist():
            if info.filename in entries:
                continue
            zout.writestr(info, zin.read(info.filename))
        for name, data in entries.items():
            zi = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(zi, data)
    tmp.replace(apk)


_RES_VERSION_QUAL = re.compile(r"-v\d+$")


def normalize_entry_name(name: str) -> str:
    """把 apktool 规范化后的资源路径还原为可比较形式（去掉目录的 -vNN 版本限定符）。

    apktool 回编译时会把 res/drawable-hdpi-v4/foo.png 输出为 res/drawable-hdpi/foo.png，
    二者是同一资源，完整性校验时应视为同一条目。
    """
    if name.startswith("res/"):
        parts = name.split("/")
        if len(parts) >= 3:
            parts[1] = _RES_VERSION_QUAL.sub("", parts[1])
            return "/".join(parts)
    return name


def _skip_entry(name: str) -> bool:
    return (name.startswith("META-INF/")
            or name in ("AndroidManifest.xml", "resources.arsc")
            or re.match(r"^classes\d*\.dex$", name) is not None)


def compare_entries(before: Path, after: Path, ignore_prefixes: tuple[str, ...] = (),
                    allow_new_prefixes: tuple[str, ...] = ("assets/.q2xr/",),
                    log_fn=log) -> tuple[bool, list[str]]:
    """比较回编译前后 APK 的条目数据，确认除预期改动外内容未被破坏。

    - manifest / resources.arsc / classes*.dex / META-INF 不参与比较；
    - ignore_prefixes 内的路径（如 lib/）整体忽略；
    - res/ 下经 apktool 重编码的二进制 XML 允许 CRC 变化，路径允许 -vNN 限定符规范化；
    - 其余条目（assets、res 下的图片等）CRC 必须一致。
    """
    issues: list[str] = []

    def entries(p: Path) -> dict[str, tuple[int, int]]:
        with zipfile.ZipFile(p) as zf:
            out: dict[str, tuple[int, int]] = {}
            for i in zf.infolist():
                if i.is_dir():
                    continue
                n = i.filename
                if _skip_entry(n) or n.startswith(ignore_prefixes):
                    continue
                if n.startswith(allow_new_prefixes):
                    continue  # 工具自身写入的标记/备份（链式互转时会被重写）
                out[normalize_entry_name(n)] = (i.compress_type, i.CRC)
            return out

    def allowed_new(name: str) -> bool:
        return name.startswith(allow_new_prefixes)

    a, b = entries(before), entries(after)
    only_before = sorted(set(a) - set(b))
    only_after = sorted(n for n in set(b) - set(a) if not allowed_new(n))
    if only_before:
        issues.append(f"丢失条目: {only_before[:10]}")
    if only_after:
        issues.append(f"新增条目: {only_after[:10]}")

    changed: list[str] = []
    compress_changed: list[str] = []
    for n in a:
        if n not in b:
            continue
        if a[n][1] != b[n][1]:
            if n.startswith("res/") and n.lower().endswith(".xml"):
                continue  # apktool 重新编码的二进制 XML，CRC 必然变化
            changed.append(n)
        elif a[n][0] != b[n][0]:
            compress_changed.append(n)
    if changed:
        issues.append(f"非预期变化的条目 (CRC): {changed[:10]}")
        for n in changed[:5]:
            log_fn(f"    {n}: before={a[n]} after={b[n]}")
    if compress_changed:
        log_fn(f"[完整性] 提示: {len(compress_changed)} 个条目压缩方式变化（内容 CRC 一致）: "
               f"{compress_changed[:5]}")

    ok = not issues
    log_fn(f"[完整性] {'通过' if ok else '未通过'} — 原 {len(a)} 条目 / 新 {len(b)} 条目"
           + (f"，忽略前缀 {list(ignore_prefixes)}" if ignore_prefixes else ""))
    for s in issues:
        log_fn("  [FAIL] " + s)
    return ok, issues


def integrity_check(before: Path, after: Path, log_fn=log) -> tuple[bool, list[str]]:
    """指南 §2.4：除 manifest/arsc/dex/META-INF 外，条目的内容必须一致。"""
    return compare_entries(before, after, log_fn=log_fn)


def merge_queries(manifest_text: str) -> tuple[str, bool]:
    """在明文 AndroidManifest.xml 中合并标准 <queries>，保留原有子节点。"""
    if BROKER_MARK in manifest_text:
        return manifest_text, False

    block = QUERIES_FRAGMENT
    m = re.search(r"<queries\b[^>]*>(.*?)</queries\s*>", manifest_text, re.S)
    if m:
        inner = m.group(1)
        # 追加缺失的子节点（保留原有 queries 内容）
        additions = re.sub(r"^<queries>|</queries>$", "", block, flags=re.S).strip()
        new_text = manifest_text[:m.start(1)] + inner.rstrip() + "\n    " + additions + "\n" + manifest_text[m.end(1):]
        return new_text, True

    m = re.search(r"<queries\b[^>]*/>", manifest_text)
    if m:
        return manifest_text[:m.start()] + block + manifest_text[m.end():], True

    # 没有 <queries>：插到 </manifest> 前（与 <application> 同级）
    idx = manifest_text.rfind("</manifest>")
    if idx < 0:
        raise RuntimeError("AndroidManifest.xml 中未找到 </manifest>")
    return manifest_text[:idx] + "    " + block + "\n" + manifest_text[idx:], True


def patch_queries(input_apk: Path, output_apk: Path, log_fn=log,
                  extras: dict[str, bytes] | None = None) -> Path:
    input_apk = Path(input_apk)
    output_apk = Path(output_apk)
    java = find_java()
    apktool = tool("apktool.jar")
    zipalign = tool("zipalign.exe")
    apksigner = tool("apksigner.jar")
    keystore = tool("debug.keystore")
    aapt = tool("aapt.exe")

    with tempfile.TemporaryDirectory(prefix="cv10_patch_") as td:
        work = Path(td)
        decoded = work / "decoded"
        rebuilt = work / "rebuilt-unsigned.apk"
        aligned = work / "aligned.apk"

        log_fn(f"[解包] apktool d {input_apk.name} ...")
        run([java, "-Xmx2g", "-jar", str(apktool), "d", str(input_apk), "-o", str(decoded), "-f", "--no-crunch"])

        manifest_path = decoded / "AndroidManifest.xml"
        text = manifest_path.read_text(encoding="utf-8")
        text, removed = strip_unsupported_xr_features(text)
        if removed:
            log_fn("[补丁] 已移除旧系统不支持的 Android XR uses-feature: " + ", ".join(removed))
        new_text, q_changed = merge_queries(text)
        changed = q_changed or bool(removed)
        if not changed and not extras:
            log_fn("[跳过] manifest 已含 OpenXR <queries>")
            output_apk.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(input_apk, output_apk)
            return output_apk
        if changed:
            manifest_path.write_text(new_text, encoding="utf-8")
            if q_changed:
                log_fn("[补丁] 已合并标准 OpenXR <queries>")
        else:
            log_fn("[信息] manifest 已含 OpenXR <queries>，仅写入附加文件并重新签名")

        log_fn("[回编译] apktool b ...")
        run([java, "-Xmx2g", "-jar", str(apktool), "b", str(decoded), "-o", str(rebuilt), "--no-crunch"])

        if extras:
            add_zip_entries(rebuilt, extras)
            log_fn(f"[附加] 已写入 {len(extras)} 个文件（{TOOL_MARK_DIR}*）")

        if not integrity_check(input_apk, rebuilt, log_fn)[0]:
            raise RuntimeError("apktool 回编译破坏了 Unity 资源，已中止；请检查上方差异")

        log_fn("[对齐] zipalign -f -p 4 ...")
        run([str(zipalign), "-f", "-p", "4", str(rebuilt), str(aligned)])

        log_fn("[签名] apksigner (debug.keystore) ...")
        run([java, "-jar", str(apksigner), "sign",
             "--ks", str(keystore), "--ks-key-alias", "androiddebugkey",
             "--ks-pass", "pass:android", "--key-pass", "pass:android",
             str(aligned)])

        if not has_openxr_queries(aligned):
            raise RuntimeError("校验失败：<queries> 未进入最终 APK")

        ok, checks = integrity_check(input_apk, aligned, log_fn)
        if not ok:
            raise RuntimeError("最终产物完整性校验未通过")

        output_apk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(aligned, output_apk)
        log_fn(f"[完成] {output_apk} ({output_apk.stat().st_size / 1024 / 1024:.1f} MB)")
        return output_apk


def verify(input_apk: Path, log_fn=log) -> bool:
    ok = has_openxr_queries(input_apk)
    log_fn(f"[校验] OpenXR <queries> (runtime_broker): {'OK' if ok else 'FAIL'}")
    with zipfile.ZipFile(input_apk) as zf:
        names = zf.namelist()
        signed = "META-INF/MANIFEST.MF" in names
        log_fn(f"[校验] v1 签名: {'OK' if signed else 'FAIL'}")
    return ok and signed


def main() -> None:
    ap = argparse.ArgumentParser(description="CV10/Monado OpenXR <queries> 后处理补丁")
    ap.add_argument("--input", "-i", required=True, help="overport 补丁后的 APK")
    ap.add_argument("--output", "-o", help="输出 APK，默认 <input 去后缀>.openxr.apk")
    ap.add_argument("--check-only", action="store_true", help="仅检查 queries 与签名")
    args = ap.parse_args()

    src = Path(args.input)
    if not src.is_file():
        print(f"[错误] 找不到输入: {src}", file=sys.stderr)
        sys.exit(1)
    try:
        if args.check_only:
            sys.exit(0 if verify(src) else 1)
        if args.output:
            dst = Path(args.output)
        else:
            stem = src.stem[:-7] if src.stem.endswith(".output") else src.stem
            dst = src.parent / f"{stem}.openxr.apk"
        patch_queries(src, dst)
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
