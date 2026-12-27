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
    for r in _candidate_roots():
        c = r / "tools" / "jdk17" / "bin" / ("java.exe" if os.name == "nt" else "java")
        if c.is_file():
            return str(c)
    j = os.environ.get("JAVA_HOME")
    if j:
        c = Path(j) / "bin" / ("java.exe" if os.name == "nt" else "java")
        if c.is_file():
            return str(c)
    found = shutil.which("java")
    if found:
        return found
    raise RuntimeError("未找到 Java 17，可将便携 JDK 放在 tools/jdk17/")


def tool(name: str) -> Path:
    for r in _candidate_roots():
        p = r / "tools" / "android" / name
        if p.is_file():
            return p
    found = shutil.which(name)
    if found:
        return Path(found)
    raise RuntimeError(f"缺少工具: tools/android/{name}")


def has_openxr_queries(apk: Path) -> bool:
    """按 UTF-16LE 在二进制 AndroidManifest.xml 中查找 OpenXR broker 声明。"""
    with zipfile.ZipFile(apk) as zf:
        manifest = zf.read("AndroidManifest.xml")
    return BROKER_MARK.encode("utf-16-le") in manifest


def integrity_check(before: Path, after: Path, log_fn=log) -> tuple[bool, list[str]]:
    """指南 §2.4：除 manifest/arsc/dex/META-INF 外，条目的压缩方式与 CRC 必须一致。"""
    allowed = {"AndroidManifest.xml", "resources.arsc"}
    issues: list[str] = []

    def entries(p: Path) -> dict[str, tuple[int, int]]:
        with zipfile.ZipFile(p) as zf:
            return {i.filename: (i.compress_type, i.CRC)
                    for i in zf.infolist()
                    if not i.filename.startswith("META-INF/")
                    and not re.match(r"^classes\d*\.dex$", i.filename)}

    a, b = entries(before), entries(after)
    only_before = sorted(set(a) - set(b))
    only_after = sorted(set(b) - set(a))
    if only_before:
        issues.append(f"丢失条目: {only_before[:10]}")
    if only_after:
        issues.append(f"新增条目: {only_after[:10]}")
    changed = [n for n in a if n in b and a[n] != b[n] and n not in allowed]
    if changed:
        issues.append(f"非预期变化的条目 (压缩方式/CRC): {changed[:10]}")
        for n in changed[:5]:
            log_fn(f"    {n}: before={a[n]} after={b[n]}")

    ok = not issues
    log_fn(f"[完整性] {'通过' if ok else '未通过'} — 原 {len(a)} 条目 / 新 {len(b)} 条目，"
           f"变化仅限 {sorted(allowed | {'classes*.dex'})}")
    for s in issues:
        log_fn("  [FAIL] " + s)
    return ok, issues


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


def patch_queries(input_apk: Path, output_apk: Path, log_fn=log) -> Path:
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
        run([java, "-Xmx2g", "-jar", str(apktool), "d", str(input_apk), "-o", str(decoded), "-f"])

        manifest_path = decoded / "AndroidManifest.xml"
        text = manifest_path.read_text(encoding="utf-8")
        new_text, changed = merge_queries(text)
        if not changed:
            log_fn("[跳过] manifest 已含 OpenXR <queries>")
            shutil.copy2(input_apk, output_apk)
            return output_apk
        manifest_path.write_text(new_text, encoding="utf-8")
        log_fn("[补丁] 已合并标准 OpenXR <queries>")

        log_fn("[回编译] apktool b ...")
        run([java, "-Xmx2g", "-jar", str(apktool), "b", str(decoded), "-o", str(rebuilt)])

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
