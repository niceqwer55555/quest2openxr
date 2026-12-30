#!/usr/bin/env python3
"""
Quest / OpenXR / 华为 VR 三格式互转编排。

支持方向矩阵（不可行方向会给出明确错误）：

    源 \\ 目标        quest                openxr                 hvr
    -------------------------------------------------------------------
    quest           直通                  overport + queries     overport + 华为适配
    openxr          backup 回退 ★         补 queries + 签名      华为 loader 替换
    hvr             backup 回退 ★         strip 华为层 + loader  直通

    ★ 仅当 APK 内带有本工具写入的 assets/.q2xr/backup（即由 Quest APK 转换而来）
      时可回退到 Quest；缺少原始 Meta OVRPlugin 二进制的裸 OpenXR/华为 APK 无法
      生成 Quest 原生运行包。

统一在产物里写入 assets/.q2xr/state.json 标记来源/目标，便于链式互转时识别。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import cv10_patch
import hvr_patch
import quest2openxr as ovr

MARKER_DIR = "assets/.q2xr"
STATE_NAME = f"{MARKER_DIR}/state.json"
BACKUP_DIR = f"{MARKER_DIR}/backup"

TARGETS = ("quest", "openxr", "hvr")
ALIASES = {
    "cv10": "openxr", "monado": "openxr", "openxr": "openxr",
    "quest": "quest", "oculus": "quest", "meta": "quest",
    "hvr": "hvr", "huawei": "hvr", "harmony": "hvr",
}
TARGET_LABELS = {"quest": "Quest (Meta Oculus 原生)", "openxr": "OpenXR (CV10/Monado)",
                 "hvr": "华为 VR 框架 (HVR SDK)"}
SUFFIXES = {"quest": ".quest.apk", "openxr": ".openxr.apk", "hvr": ".hvr.apk"}


def log(msg: str) -> None:
    print(msg, flush=True)


def normalize_target(value: str) -> str:
    t = (value or "").strip().lower()
    if t not in ALIASES:
        raise RuntimeError(f"未知目标/源格式: {value}（可选: quest, openxr, hvr）")
    return ALIASES[t]


# --------------------------------------------------------------------------- #
# 状态标记 / 备份
# --------------------------------------------------------------------------- #

def read_state(apk: Path) -> dict:
    try:
        with zipfile.ZipFile(apk) as zf:
            if STATE_NAME in zf.namelist():
                return json.loads(zf.read(STATE_NAME).decode("utf-8"))
    except Exception:
        pass
    return {}


def _state_extras(source: str, target: str, extra: dict | None = None) -> dict[str, bytes]:
    data = {"tool": "quest2openxr", "version": 1, "source": source, "target": target}
    if extra:
        data.update(extra)
    return {STATE_NAME: json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")}


def collect_backup(apk: Path) -> dict[str, bytes]:
    """复制输入 APK 里已有的 Quest 回退备份（链式互转时保留）。"""
    out: dict[str, bytes] = {}
    with zipfile.ZipFile(apk) as zf:
        for n in zf.namelist():
            if n.startswith(BACKUP_DIR + "/"):
                out[n] = zf.read(n)
    return out


def build_quest_backup(apk: Path, log_fn=log) -> dict[str, bytes]:
    """为 Quest 输入保存回退所需的原始文件（manifest / arsc / libOVRPlugin.so）。"""
    extras: dict[str, bytes] = {}
    with zipfile.ZipFile(apk) as zf:
        names = zf.namelist()
        meta = {"version": 1, "original_entries": names, "files": {}}
        for path in ("AndroidManifest.xml", "resources.arsc"):
            if path in names:
                extras[f"{BACKUP_DIR}/{path}"] = zf.read(path)
                meta["files"][path] = f"{BACKUP_DIR}/{path}"
        for n in names:
            if n.endswith("/libOVRPlugin.so"):
                abi = n.split("/")[1]
                extras[f"{BACKUP_DIR}/lib/{abi}/libOVRPlugin.so"] = zf.read(n)
                meta["files"][f"lib/{abi}/libOVRPlugin.so"] = f"{BACKUP_DIR}/lib/{abi}/libOVRPlugin.so"
    if "AndroidManifest.xml" not in meta["files"]:
        raise RuntimeError("Quest APK 缺少 AndroidManifest.xml，无法生成回退备份")
    extras[f"{BACKUP_DIR}/meta.json"] = json.dumps(meta, ensure_ascii=False).encode("utf-8")
    log_fn(f"[备份] 已记录 Quest 回退数据（{len(extras)} 个文件，含原始 manifest/OVRPlugin）")
    return extras


# --------------------------------------------------------------------------- #
# 源格式识别 / 校验
# --------------------------------------------------------------------------- #

def detect_source(apk: Path) -> str:
    """根据状态标记与运行时库特征判断 APK 格式：quest / openxr / hvr / unknown。"""
    apk = Path(apk)
    state = read_state(apk)
    if state.get("target") in TARGETS and state.get("tool") == "quest2openxr":
        return state["target"]
    with zipfile.ZipFile(apk) as zf:
        names = zf.namelist()
        manifest = zf.read("AndroidManifest.xml") if "AndroidManifest.xml" in names else b""

        def has_manifest(s: str) -> bool:
            return s.encode("utf-16-le") in manifest

        huawei_mark = (has_manifest("com.huawei.android.vr.application.mode")
                       or has_manifest(hvr_patch.PROVIDER_CLASS))
        has_xr_loader = any(n.endswith("/libxr_loader.so") for n in names)
        has_openxr_loader = any(n.endswith("/libopenxr_loader.so") for n in names)
        has_config = any(n.endswith("/liboverport.config.so") for n in names)
        ovr_libs = [n for n in names if n.endswith("/libOVRPlugin.so")]
        compat = any(hvr_patch.is_overport_compat(zf.read(n)) for n in ovr_libs)

        if has_xr_loader and huawei_mark:
            return "hvr"
        if compat or has_config:
            return "openxr"
        if has_openxr_loader:
            return "openxr"  # 原生 OpenXR 应用（Godot / Unity OpenXR 等）
        if ovr_libs:
            return "quest"
    # 原生老华为 VR SDK 应用：HVRCORE.dll + HVR_* 私有 ABI，无 libxr_loader.so
    if hvr_patch.is_legacy_hvr_app(apk):
        return "hvr"
    return "unknown"


def _has_signature(apk: Path) -> tuple[bool, bool]:
    with zipfile.ZipFile(apk) as zf:
        names = zf.namelist()
    v1 = "META-INF/MANIFEST.MF" in names
    with open(apk, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 65536))
        tail = f.read()
    v2 = b"APK Sig Block 42" in tail
    return v1, v2


def verify_quest(apk: Path, log_fn=log, require_ovrplugin: bool = True) -> tuple[bool, list[str]]:
    apk = Path(apk)
    checks: list[str] = []
    ok = True

    def add(cond: bool, text: str) -> None:
        nonlocal ok
        checks.append(("[OK] " if cond else "[FAIL] ") + text)
        if not cond:
            ok = False

    if not apk.is_file():
        return False, [f"[FAIL] 文件不存在: {apk}"]
    with zipfile.ZipFile(apk) as zf:
        add(zf.testzip() is None, "APK 压缩包结构完整")
        names = zf.namelist()
        manifest = zf.read("AndroidManifest.xml") if "AndroidManifest.xml" in names else b""
        ovr_libs = [n for n in names if n.endswith("/libOVRPlugin.so")]
        if not ovr_libs and not require_ovrplugin:
            add(True, "原始 Quest 包无 libOVRPlugin.so（按备份元数据跳过该项）")
        else:
            add(bool(ovr_libs), f"包含 Quest libOVRPlugin.so ({len(ovr_libs)} 个架构)")
        for n in ovr_libs:
            add(not hvr_patch.is_overport_compat(zf.read(n)),
                f"{n.split('/')[1]}: libOVRPlugin.so 为原始 Quest 版本（未指向 OpenXR/华为 loader）")
        leftovers = [n for n in names if n.endswith(("/liboverport.config.so", "/libxr_loader.so"))
                     or "/libopenxr_loader" in n]
        add(not leftovers, f"无 OpenXR/华为 运行时残留 (libopenxr_loader* / libxr_loader / overport config)")
        add("com.huawei.hvr.HvrInitProvider".encode("utf-16-le") not in manifest, "Manifest: 无华为 HvrInitProvider")
        add("com.oculus.intent.category.VR".encode("utf-16-le") in manifest
            or "com.oculus.supportedDevices".encode("utf-16-le") in manifest,
            "Manifest: Quest/Oculus VR 声明")
    v1, v2 = _has_signature(apk)
    add(v1 or v2, f"APK 已签名 (v1={v1}, v2={v2})")
    for line in checks:
        log_fn("  " + line)
    return ok, checks


def verify_openxr(apk: Path, log_fn=log) -> tuple[bool, list[str]]:
    apk = Path(apk)
    checks: list[str] = []
    ok = True

    def add(cond: bool, text: str) -> None:
        nonlocal ok
        checks.append(("[OK] " if cond else "[FAIL] ") + text)
        if not cond:
            ok = False

    if not apk.is_file():
        return False, [f"[FAIL] 文件不存在: {apk}"]
    with zipfile.ZipFile(apk) as zf:
        add(zf.testzip() is None, "APK 压缩包结构完整")
        names = zf.namelist()
        manifest = zf.read("AndroidManifest.xml") if "AndroidManifest.xml" in names else b""
        loaders = [n for n in names if "/libopenxr_loader" in n]
        compat = [n for n in names if n.endswith("/libOVRPlugin.so") and hvr_patch.is_overport_compat(zf.read(n))]
        add(bool(loaders) or bool(compat),
            f"OpenXR 运行时存在（loader {len(loaders)} 个 / 兼容层 {len(compat)} 个）")
        add("com.huawei.hvr.HvrInitProvider".encode("utf-16-le") not in manifest,
            "Manifest: 无华为 HvrInitProvider")
        huawei_left = [n for n in names
                       if n.endswith("/libxr_loader.so") and hvr_patch.is_hvr_loader(zf.read(n))]
        add(not huawei_left, "无残留华为 libxr_loader.so（原生 OpenXR 应用按名引用时保留的非华为 loader 除外）")
    add(cv10_patch.has_openxr_queries(apk), "Manifest: OpenXR <queries> (runtime_broker)")
    v1, v2 = _has_signature(apk)
    add(v1 or v2, f"APK 已签名 (v1={v1}, v2={v2})")
    for line in checks:
        log_fn("  " + line)
    return ok, checks


def verify_target(apk: Path, target: str, log_fn=log, require_injected: bool = True,
                  require_ovrplugin: bool = True) -> bool:
    target = normalize_target(target)
    if target == "hvr":
        ok, _ = hvr_patch.verify_hvr(apk, log_fn=log_fn, require_injected=require_injected)
        return ok
    if target == "quest":
        return verify_quest(apk, log_fn=log_fn, require_ovrplugin=require_ovrplugin)[0]
    return verify_openxr(apk, log_fn=log_fn)[0]


# --------------------------------------------------------------------------- #
# 回退到 Quest
# --------------------------------------------------------------------------- #

def _sign_with_align(apk: Path, log_fn=log) -> None:
    java = cv10_patch.find_java()
    zipalign = cv10_patch.tool("zipalign")
    apksigner = cv10_patch.tool("apksigner.jar")
    keystore = cv10_patch.tool("debug.keystore")
    aligned = apk.with_name(apk.stem + ".aligned.apk")
    log_fn("[对齐] zipalign -f -p 4 ...")
    cv10_patch.run([str(zipalign), "-f", "-p", "4", str(apk), str(aligned)])
    log_fn("[签名] apksigner (debug.keystore) ...")
    cv10_patch.run([java, "-jar", str(apksigner), "sign",
                    "--ks", str(keystore), "--ks-key-alias", "androiddebugkey",
                    "--ks-pass", "pass:android", "--key-pass", "pass:android",
                    str(aligned)])
    aligned.replace(apk)


def restore_quest(input_apk: Path, output_apk: Path, log_fn=log) -> tuple[Path, bool]:
    """利用转换时写入的 backup 把 OpenXR/华为 产物还原为 Quest APK。

    返回 (输出 APK, 原始包是否含 libOVRPlugin.so)。"""
    input_apk = Path(input_apk).resolve()
    output_apk = Path(output_apk).resolve()
    with zipfile.ZipFile(input_apk) as zf:
        names = zf.namelist()
        if f"{BACKUP_DIR}/meta.json" not in names:
            raise RuntimeError(
                "该 APK 缺少 Quest 原始备份（assets/.q2xr/backup），无法还原为 Quest。\n"
                "只有由本工具从 Quest APK 转换得到的 OpenXR / 华为包支持回退；"
                "裸 OpenXR 或原生华为 APK 缺少 Meta OVRPlugin 二进制，无法生成 Quest 原生包。"
            )
        meta = json.loads(zf.read(f"{BACKUP_DIR}/meta.json").decode("utf-8"))
        originals = set(meta.get("original_entries", []))
        files = meta.get("files", {})
        has_ovrplugin = any("libOVRPlugin.so" in k for k in files)
        log_fn(f"[回退] 原始条目 {len(originals)} 个，恢复 {len(files)} 个原始文件")

        tmp = output_apk.with_name(output_apk.stem + ".restore_tmp.apk")
        output_apk.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(tmp, "w") as zout:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                n = info.filename
                if n not in originals:
                    continue  # 丢弃工具新增的 loader/config/dex/backup
                if n in files and files[n] in names:
                    data = zf.read(files[n])
                else:
                    data = zf.read(n)
                zi = zipfile.ZipInfo(n, date_time=info.date_time)
                zi.compress_type = info.compress_type
                zi.external_attr = info.external_attr
                zi.create_system = info.create_system
                zout.writestr(zi, data)
    _sign_with_align(tmp, log_fn=log_fn)
    tmp.replace(output_apk)
    log_fn(f"[完成] {output_apk} ({output_apk.stat().st_size / 1024 / 1024:.1f} MB)")
    return output_apk, has_ovrplugin


# --------------------------------------------------------------------------- #
# 主转换入口
# --------------------------------------------------------------------------- #

def _overport_convert(input_apk: Path, stage: Path, cache: Path | None,
                      runtime: Path | None, java: str | None, log_fn=log) -> Path:
    runtime_zip = runtime or ovr.resource_path("libraries-3.3.0.zip")
    if runtime_zip is None or not Path(runtime_zip).is_file():
        raise RuntimeError("缺少内嵌 assets/libraries-3.3.0.zip（overport 运行时）")
    log_fn("[1/2] overport 3.3.0 OpenXR 补丁 ...")
    ovr.convert(
        input_apk=input_apk, output_dir=stage, version="3.3.0",
        cache=cache, java_exe=java, runtime_zip=Path(runtime_zip),
        offline=True, log=log_fn,
    )
    for name in ("game.output.apk", "game.openxr.apk"):
        p = stage / name
        if p.is_file():
            return p
    cands = sorted(stage.glob("*.apk"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not cands:
        raise RuntimeError("overport 未产生输出 APK")
    return cands[0]


def convert_to(input_apk: Path, output_apk: Path, target: str = "openxr",
               source: str = "auto", hvr_sdk: Path | None = None,
               cache: Path | None = None, runtime: Path | None = None,
               java: str | None = None, log_fn=log) -> Path:
    """自动识别源格式并转换为目标格式（quest / openxr / hvr）。"""
    input_apk = Path(input_apk).resolve()
    output_apk = Path(output_apk).resolve()
    if not input_apk.is_file() or input_apk.suffix.lower() != ".apk":
        raise RuntimeError(f"输入不是有效的 APK: {input_apk}")
    target = normalize_target(target)
    src = detect_source(input_apk) if (source or "auto").lower() == "auto" else normalize_target(source)
    if src == "unknown":
        raise RuntimeError("无法识别源 APK 的运行库类型（既非 Quest OVRPlugin，也非 OpenXR / 华为 VR）")
    has_ovrplugin = True
    log_fn(f"[识别] 源格式: {TARGET_LABELS.get(src, src)}  ->  目标: {TARGET_LABELS.get(target, target)}")

    stage = Path(tempfile.mkdtemp(prefix="q2xr_conv_"))
    try:
        if src == target:
            if target == "openxr":
                # 已为 OpenXR：补齐 <queries> 并重新签名
                extras = {**collect_backup(input_apk),
                          **_state_extras(src, target)}
                cv10_patch.patch_queries(input_apk, output_apk, log_fn=log_fn, extras=extras)
            else:
                output_apk.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(input_apk, output_apk)
                log_fn("[直通] 源与目标一致，无需转换")
        elif target == "openxr":
            if src == "quest":
                staged = stage / "game.apk"
                shutil.copy2(input_apk, staged)
                patched = _overport_convert(staged, stage, cache, runtime, java, log_fn)
                extras = {**build_quest_backup(input_apk, log_fn=log_fn),
                          **_state_extras("quest", "openxr")}
                log_fn("[2/2] OpenXR <queries> 补齐 + 完整性校验 + 签名 ...")
                cv10_patch.patch_queries(patched, output_apk, log_fn=log_fn, extras=extras)
            else:  # hvr -> openxr
                extras = {**collect_backup(input_apk),
                          **_state_extras("hvr", "openxr")}
                hvr_patch.hvr_to_openxr(input_apk, output_apk, log_fn=log_fn, extras=extras)
        elif target == "hvr":
            if src == "quest":
                staged = stage / "game.apk"
                shutil.copy2(input_apk, staged)
                patched = _overport_convert(staged, stage, cache, runtime, java, log_fn)
                extras = {**build_quest_backup(input_apk, log_fn=log_fn),
                          **_state_extras("quest", "hvr")}
                log_fn("[2/2] 华为 VR 框架适配（华为 loader / LibUpdateClient 桥 / manifest）...")
                hvr_patch.patch_hvr(patched, output_apk, sdk=hvr_sdk, log_fn=log_fn, extras=extras)
            else:  # openxr(原生或 overport) -> hvr
                extras = {**collect_backup(input_apk),
                          **_state_extras("openxr", "hvr")}
                output_apk.parent.mkdir(parents=True, exist_ok=True)
                hvr_patch.patch_hvr(input_apk, output_apk, sdk=hvr_sdk, log_fn=log_fn, extras=extras)
        elif target == "quest":
            # openxr / hvr -> quest
            _, has_ovrplugin = restore_quest(input_apk, output_apk, log_fn=log_fn)
        else:  # pragma: no cover
            raise RuntimeError(f"未支持的转换方向: {src} -> {target}")

        # 直通（源=目标且非 openxr 重签路径）输入输出字节一致，无需再做目标校验
        if (src != target or target == "openxr") and not verify_target(
                output_apk, target, log_fn=log_fn, require_injected=(src != target),
                require_ovrplugin=(target != "quest" or has_ovrplugin)):
            raise RuntimeError("产物校验未通过，请检查上方明细")
        log_fn(f"[成功] {output_apk} ({output_apk.stat().st_size / 1024 / 1024:.1f} MB)")
        return output_apk
    finally:
        shutil.rmtree(stage, ignore_errors=True)
