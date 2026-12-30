#!/usr/bin/env python3
"""
华为 VR 框架（HVR SDK OpenXR 版）后处理补丁。

在 overport 补丁产物（libOVRPlugin.so 已替换为 OpenXR 兼容层）基础上，
把运行时链路由「Khronos/Monado loader + runtime broker」切换为华为 VR 框架：

  1. 二进制改写 libOVRPlugin.so 中的 loader 依赖：
        DT_NEEDED / dlopen  "libopenxr_loader.so"  ->  "libxr_loader.so"
     并移除 overport 注入的 libopenxr_loader*.so（Monado/meta/pico/yvr/generic）。
  2. 注入华为 SDK 的 libxr_loader.so（内置默认 runtime manifest -> libvrsdk.so）。
  3. 注入 hvrbridge.dex（com.huawei.hvr.LibUpdateClient），并在 manifest 注册
     com.huawei.hvr.HvrInitProvider：ContentProvider 先于 Application 创建，
     负责调用 LibUpdateClient.runUpdate()，从华为系统组件 com.huawei.hvrsdkserverapp
     加载/更新 libvrsdk.so（华为 VR 运行时）。
  4. 补齐华为 VR manifest 要求：vr_only 元数据、freeDegree=6dof、
     com.huawei.vrhandle.permission.DEVICE_MANAGER 权限、
     com.huawei.android.vr.action.MAIN 启动入口、hvr 相关 <queries>。
  5. 校验 Unity 资源未被破坏 -> zipalign -> apksigner -> HVR 特征校验。

用法：
    python hvr_patch.py --input game.output.apk --output game.hvr.apk
    python hvr_patch.py --input game.output.apk --sdk hvrsdk-openxr-3.5.0.79.zip
    python hvr_patch.py --check-only game.hvr.apk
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
from dataclasses import dataclass, field
from pathlib import Path

import cv10_patch

try:
    import build_hvr_assets
except Exception:  # pragma: no cover - 运行期允许缺失（仅使用内嵌资源时）
    build_hvr_assets = None  # type: ignore

ROOT = Path(__file__).resolve().parent

# overport 兼容层里 loader 的两个引用位置（DT_NEEDED 的 .dynstr + dlopen 的 .rodata 字面量）
LOADER_NEEDLE = b"libopenxr_loader.so\x00"
LOADER_TARGET = b"libxr_loader.so\x00"

HVR_PERMISSIONS = (
    "com.huawei.vrhandle.permission.DEVICE_MANAGER",
    "com.huawei.android.permission.VR",
)
HVR_META = {
    "com.huawei.android.vr.application.mode": "vr_only",
    "com.huawei.vr.application.freeDegree": "6dof",
}
HVR_QUERY_PACKAGES = (
    "com.huawei.hvrsdkserverapp",
    "com.huawei.vrhandle",
)
HVR_ACTION_MAIN = "com.huawei.android.vr.action.MAIN"
PROVIDER_CLASS = "com.huawei.hvr.HvrInitProvider"
PROVIDER_AUTHORITY_SUFFIX = ".hvrinit"

# 华为 OpenXR loader 的默认运行时库名（内置 manifest 中 "library_path" 的值）
HVR_RUNTIME_LIB = "libvrsdk.so"
# 华为 loader 特征串（内置 android_runtime_manifest.json）
HVR_LOADER_MARK = b"libvrsdk.so"
# overport 兼容层被改写后的 20 字节槽位（原 libopenxr_loader.so\0 的长度）
PATCHED_LOADER_SLOT = b"libxr_loader.so\x00\x00\x00\x00\x00"
RESTORED_LOADER_SLOT = b"libopenxr_loader.so\x00"
# 无 overport 配置文件时的最小占位（overport loader 仅需文件存在）
DEFAULT_OVRPORT_CONFIG = b'{"version":1,"patched":{"by":"1.2.3","with":"3.3.0","patches":[]}}'
TOOL_MARK_DIR = "assets/.q2xr/"

# 原生老华为 VR SDK（Unity 2017 + HVRCORE.dll / P/Invoke "vrunityplugin" 的 HVR_* 私有 ABI）
LEGACY_HVR_DLL = "HVRCORE.dll"
LEGACY_HVR_ACTIVITY = "com.huawei.vrlab.HVRActivity"
LEGACY_HVR_LIB = "libvrunityplugin.so"
LEGACY_HVR_SYMBOL = b"HVR_Android_GetHeadPose"
LEGACY_HVR_MARKERS = (
    "com.huawei.android.vr.application.mode",
    LEGACY_HVR_ACTIVITY,
    "com.huawei.vr.application.freeDegree",
)


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------- #
# 资源包（assets/hvr 或外部 SDK zip）
# --------------------------------------------------------------------------- #

@dataclass
class HvrBundle:
    version: str
    loaders: dict[str, bytes] = field(default_factory=dict)  # abi -> libxr_loader.so
    bridge_dex: bytes = b""
    bridge_jar: bytes = b""
    source: str = ""

    @property
    def abis(self) -> list[str]:
        return sorted(self.loaders)


def _bundle_dir() -> Path | None:
    """定位 assets/hvr：兼容 PyInstaller 单文件与源码运行。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = Path(meipass) / "assets" / "hvr"
        if (p / "hvr.json").is_file():
            return p
    for base in (Path(__file__).resolve().parent, getattr(sys, "_MEIPASS", None)):
        if not base:
            continue
        p = Path(base) / "assets" / "hvr"
        if (p / "hvr.json").is_file():
            return p
    return None


def load_bundled_bundle(log_fn=log) -> HvrBundle:
    base = _bundle_dir()
    if base is None:
        raise RuntimeError(
            "缺少内嵌华为 VR 资源包 assets/hvr（可用 --sdk 指定 hvrsdk-openxr-*.zip，"
            "或运行 build_hvr_assets.py 生成）"
        )
    import json

    meta = json.loads((base / "hvr.json").read_text(encoding="utf-8"))
    loaders: dict[str, bytes] = {}
    for abi, item in meta.get("abis", {}).items():
        loaders[abi] = (base / item["loader"]).read_bytes()
    bridge_dex = (base / meta["bridge"]["dex"]).read_bytes()
    bridge_jar = (base / meta["bridge"]["jar"]).read_bytes()
    return HvrBundle(
        version=str(meta.get("sdk_version", "unknown")),
        loaders=loaders,
        bridge_dex=bridge_dex,
        bridge_jar=bridge_jar,
        source=f"assets/hvr (SDK {meta.get('sdk_version')})",
    )


def load_sdk_bundle(sdk: Path, log_fn=log) -> HvrBundle:
    """从用户提供的 hvrsdk-openxr-*.zip 直接读取 loader 与 Java 桥，并尝试用 d8 现场转 dex。"""
    if build_hvr_assets is None:
        raise RuntimeError("缺少 build_hvr_assets.py，无法解析外部 SDK")
    loaders, jar_bytes = build_hvr_assets.read_sdk_blobs(Path(sdk))
    version = build_hvr_assets.parse_sdk_version(Path(sdk))

    bridge_dex = b""
    try:
        d8 = build_hvr_assets.find_d8(None)
        with tempfile.TemporaryDirectory(prefix="hvr_sdk_dex_") as td:
            jar_path = Path(td) / "hvrbridge.jar"
            jar_path.write_bytes(jar_bytes)
            out_dex = Path(td) / "hvrbridge.dex"
            try:
                java = cv10_patch.find_java()
            except Exception:
                java = None
            bridge_dex = build_hvr_assets.build_dex(d8, jar_path, out_dex, java=java)
    except Exception as exc:  # 没有 d8 时退回内嵌 dex（若 jar 一致）
        log_fn(f"[HVR] 无法用 d8 重新生成 hvrbridge.dex ({exc})，尝试内嵌资源")
        bundled = load_bundled_bundle(log_fn)
        if bundled.bridge_jar != jar_bytes:
            raise RuntimeError(
                "SDK 的 hvrbridge.jar 与内嵌资源不一致，且本机缺少 d8，无法生成 dex；"
                "请安装 Android build-tools 34+（提供 d8）后重试"
            ) from exc
        bridge_dex = bundled.bridge_dex
        log_fn("[HVR] 使用内嵌 hvrbridge.dex（与 SDK 内 jar 校验一致）")

    return HvrBundle(
        version=version,
        loaders=loaders,
        bridge_dex=bridge_dex,
        bridge_jar=jar_bytes,
        source=f"SDK {Path(sdk).name}",
    )


def load_bundle(sdk: Path | None = None, log_fn=log) -> HvrBundle:
    if sdk:
        return load_sdk_bundle(Path(sdk), log_fn=log_fn)
    return load_bundled_bundle(log_fn=log_fn)


# --------------------------------------------------------------------------- #
# 二进制改写
# --------------------------------------------------------------------------- #

def is_overport_compat(data: bytes) -> bool:
    """libOVRPlugin.so 是否为 overport 兼容层（含 OpenXR loader 引用或改写过槽位）。"""
    if b"libopenxr_loader.so" in data or PATCHED_LOADER_SLOT in data:
        return True
    return b"libxr_loader.so" in data and not is_hvr_loader(data)


def is_hvr_loader(data: bytes) -> bool:
    """字节是否为华为 OpenXR loader（libxr_loader.so，内置 libvrsdk.so manifest）。"""
    return HVR_LOADER_MARK in data


def is_legacy_hvr_app(apk: Path) -> bool:
    """判断是否为原生老华为 VR SDK 应用（HVRCORE.dll + HVR_* 私有 ABI，无 libxr_loader.so）。

    这类包由 Unity 2017 + 华为 HVR SDK 编译，运行时依赖华为眼镜系统提供的
    /libvrunityplugin.so（HVR_* 私有 ABI），不含 OpenXR loader，也不是本工具
    patch_hvr 产出的华为包。
    """
    apk = Path(apk)
    with zipfile.ZipFile(apk) as zf:
        names = zf.namelist()
        if any(n.endswith("/libxr_loader.so") for n in names):
            return False  # 带华为 OpenXR loader，属本工具或新 SDK 的华为包
        if any(n.endswith("/" + LEGACY_HVR_DLL) for n in names):
            return True
        manifest = zf.read("AndroidManifest.xml") if "AndroidManifest.xml" in names else b""
        if any(m.encode("utf-16-le") in manifest for m in LEGACY_HVR_MARKERS):
            return True
        for n in names:
            if n.endswith(".dex") or n.endswith(".dll"):
                if LEGACY_HVR_SYMBOL in zf.read(n):
                    return True
    return False


def legacy_hvr_abis(apk: Path) -> list[str]:
    """返回原生老华为应用 lib/ 下的 ABI 列表（保留顺序）。"""
    with zipfile.ZipFile(apk) as zf:
        names = zf.namelist()
    return sorted({n.split("/")[1] for n in names
                   if n.startswith("lib/") and len(n.split("/")) > 2 and n.endswith(".so")})


def _plugin_blobs() -> dict[str, dict[str, bytes]]:
    """从内嵌 assets/hvr/plugin 读取各 ABI 的华为 Unity XR Plugin 桥接库。"""
    meipass = getattr(sys, "_MEIPASS", None)
    roots: list[Path] = []
    if meipass:
        roots.append(Path(meipass) / "assets" / "hvr" / "plugin")
    roots.append(Path(__file__).resolve().parent / "assets" / "hvr" / "plugin")
    out: dict[str, dict[str, bytes]] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for abi_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            blobs = {p.name: p.read_bytes() for p in sorted(abi_dir.glob("*.so"))}
            if blobs:
                out.setdefault(abi_dir.name, {}).update(blobs)
    return out


def restore_compat_loader_ref(data: bytes) -> bytes:
    """把兼容层的 loader 引用从 libxr_loader.so 还原为 libopenxr_loader.so。"""
    if LOADER_NEEDLE in data:
        return data
    if PATCHED_LOADER_SLOT not in data:
        raise RuntimeError(
            "libOVRPlugin.so 中未找到可还原的 libxr_loader.so 槽位，无法还原为 OpenXR loader 引用"
        )
    return data.replace(PATCHED_LOADER_SLOT, RESTORED_LOADER_SLOT)


def patch_compat_loader_ref(data: bytes) -> bytes:
    """把 overport 兼容层里对 libopenxr_loader.so 的引用原位改成 libxr_loader.so。

    说明：把较短的字符串写入较长的槽位，剩余字节补 0，不改变任何节区偏移；
    返回替换后的 bytes。若已指向 libxr_loader.so 则原样返回。
    """
    if LOADER_NEEDLE not in data:
        if LOADER_TARGET in data:
            return data
        raise RuntimeError(
            "libOVRPlugin.so 既不含 libopenxr_loader.so 也不含 libxr_loader.so，"
            "不是 overport 兼容层或版本不匹配"
        )
    pad = b"\x00" * (len(LOADER_NEEDLE) - len(LOADER_TARGET))
    return data.replace(LOADER_NEEDLE, LOADER_TARGET + pad)


def _elf_machine(data: bytes) -> int | None:
    if len(data) < 20 or data[:4] != b"\x7fELF":
        return None
    endian = "little" if data[5] == 1 else "big"
    return int.from_bytes(data[18:20], endian)


def _expected_machine(abi: str) -> int | None:
    if abi == "arm64-v8a":
        return 183  # EM_AARCH64
    if abi == "armeabi-v7a":
        return 40  # EM_ARM
    return None


# --------------------------------------------------------------------------- #
# Manifest 文本改写（apktool 解码后的明文 AndroidManifest.xml）
# --------------------------------------------------------------------------- #

def _has_name(text: str, name: str) -> bool:
    return re.search(r'android:name="%s"' % re.escape(name), text) is not None


def ensure_permission(text: str, perm: str) -> tuple[str, bool]:
    if _has_name(text, perm):
        return text, False
    tag = f'<uses-permission android:name="{perm}" />'
    idx = text.find("<application")
    if idx < 0:
        raise RuntimeError("AndroidManifest.xml 中未找到 <application>")
    return text[:idx] + "    " + tag + "\n    " + text[idx:], True


def set_meta_data(text: str, name: str, value: str) -> tuple[str, bool]:
    """确保 <application> 下 meta-data name=value；返回值是否被修改。"""
    pat = re.compile(r'<meta-data\b[^>]*android:name="%s"[^>]*/>' % re.escape(name))
    m = pat.search(text)
    if m:
        tag = m.group(0)
        if re.search(r'android:value="%s"' % re.escape(value), tag):
            return text, False
        if 'android:value="' in tag:
            new_tag = re.sub(r'android:value="[^"]*"', f'android:value="{value}"', tag, count=1)
        else:
            new_tag = tag[:-2].rstrip() + f' android:value="{value}" />'
        return text[:m.start()] + new_tag + text[m.end():], True
    tag = f'<meta-data android:name="{name}" android:value="{value}" />'
    idx = text.find("</application>")
    if idx < 0:
        raise RuntimeError("AndroidManifest.xml 中未找到 </application>")
    return text[:idx] + "        " + tag + "\n    " + text[idx:], True


def ensure_queries_packages(text: str, packages: tuple[str, ...]) -> tuple[str, bool]:
    missing = [p for p in packages if not re.search(r'<package\b[^>]*android:name="%s"' % re.escape(p), text)]
    if not missing:
        return text, False
    frag = "\n".join(f'        <package android:name="{p}" />' for p in missing)

    m = re.search(r"<queries\b[^>]*>(.*?)</queries\s*>", text, re.S)
    if m:
        inner = m.group(1).rstrip()
        new_inner = inner + "\n" + frag + "\n    "
        return text[:m.start(1)] + new_inner + text[m.end(1):], True
    m = re.search(r"<queries\b[^>]*/>", text)
    if m:
        block = f"<queries>\n{frag}\n    </queries>"
        return text[:m.start()] + block + text[m.end():], True

    idx = text.rfind("</manifest>")
    if idx < 0:
        raise RuntimeError("AndroidManifest.xml 中未找到 </manifest>")
    block = f"    <queries>\n{frag}\n    </queries>\n"
    return text[:idx] + block + text[idx:], True


def ensure_hvr_intent_filter(text: str) -> tuple[str, bool]:
    """给 launcher activity 追加华为 VR 启动入口 intent-filter。"""
    if f'android:name="{HVR_ACTION_MAIN}"' in text:
        return text, False
    activities = list(re.finditer(r"<activity\b[^>]*>.*?</activity\s*>", text, re.S))
    chosen = next((m for m in activities if "android.intent.category.LAUNCHER" in m.group(0)), None)
    if chosen is None:
        # 原生 OpenXR 应用（如 Godot）可能只有 DEFAULT 或无 LAUNCHER 类别：取第一个 activity
        chosen = activities[0] if activities else None
    if chosen is None:
        raise RuntimeError("AndroidManifest.xml 中未找到 <activity>，无法添加华为 VR 启动入口")
    block = chosen.group(0)
    frag = (
        "\n            <intent-filter>\n"
        f'                <action android:name="{HVR_ACTION_MAIN}" />\n'
        '                <category android:name="android.intent.category.DEFAULT" />\n'
        "            </intent-filter>\n        "
    )
    end = chosen.start() + block.rfind("</activity")
    return text[:end].rstrip() + frag + text[end:], True


def ensure_provider(text: str, pkg: str) -> tuple[str, bool]:
    if _has_name(text, PROVIDER_CLASS):
        return text, False
    authority = f"{pkg}{PROVIDER_AUTHORITY_SUFFIX}"
    tag = (
        '<provider android:name="%s" android:authorities="%s" '
        'android:exported="false" android:enabled="true" />'
        % (PROVIDER_CLASS, authority)
    )
    idx = text.find("</application>")
    if idx < 0:
        raise RuntimeError("AndroidManifest.xml 中未找到 </application>")
    return text[:idx] + "        " + tag + "\n    " + text[idx:], True


def manifest_package(text: str) -> str:
    m = re.search(r'<manifest\b[^>]*package="([^"]+)"', text)
    if not m:
        raise RuntimeError("AndroidManifest.xml 中未找到 package 属性")
    return m.group(1)


def patch_manifest_text(text: str) -> tuple[str, list[str]]:
    """一次性应用全部华为 VR manifest 改动，返回 (新文本, 改动说明)。"""
    changes: list[str] = []
    pkg = manifest_package(text)

    # 移除 Android 14+ XR feature，避免旧系统安装时报"与操作系统不兼容"
    text, removed_feats = cv10_patch.strip_unsupported_xr_features(text)
    for feat in removed_feats:
        changes.append(f"移除旧系统不支持的 uses-feature {feat}")

    # 原生应用（如 ALVR 的 android:hasCode="false"）注入 provider 后必须允许加载 dex
    if re.search(r'android:hasCode="false"', text):
        text = re.sub(r'android:hasCode="false"', 'android:hasCode="true"', text, count=1)
        changes.append('application hasCode="true"（注入 provider 需加载 dex）')

    for perm in HVR_PERMISSIONS:
        text, ch = ensure_permission(text, perm)
        if ch:
            changes.append(f"uses-permission {perm}")
    for name, value in HVR_META.items():
        text, ch = set_meta_data(text, name, value)
        if ch:
            changes.append(f"meta-data {name}={value}")
    text, ch = ensure_queries_packages(text, HVR_QUERY_PACKAGES)
    if ch:
        changes.append("queries: " + ", ".join(HVR_QUERY_PACKAGES))
    text, ch = ensure_hvr_intent_filter(text)
    if ch:
        changes.append(f"intent-filter {HVR_ACTION_MAIN}")
    text, ch = ensure_provider(text, pkg)
    if ch:
        changes.append(f"provider {PROVIDER_CLASS} (authority {pkg}{PROVIDER_AUTHORITY_SUFFIX})")
    return text, changes


# --------------------------------------------------------------------------- #
# HvrInitProvider smali（先于 Application 创建时调用 LibUpdateClient.runUpdate）
# --------------------------------------------------------------------------- #

PROVIDER_SMALI = """\
.class public Lcom/huawei/hvr/HvrInitProvider;
.super Landroid/content/ContentProvider;

.method public constructor <init>()V
    .locals 0

    invoke-direct {p0}, Landroid/content/ContentProvider;-><init>()V

    return-void
.end method

.method public onCreate()Z
    .locals 4

    :try_start_0
    invoke-virtual {p0}, Landroid/content/ContentProvider;->getContext()Landroid/content/Context;

    move-result-object v0

    new-instance v1, Lcom/huawei/hvr/LibUpdateClient;

    invoke-direct {v1, v0}, Lcom/huawei/hvr/LibUpdateClient;-><init>(Landroid/content/Context;)V

    invoke-virtual {v1}, Lcom/huawei/hvr/LibUpdateClient;->runUpdate()Z

    move-result v2

    const-string v1, "HvrInit"

    new-instance v3, Ljava/lang/StringBuilder;

    invoke-direct {v3}, Ljava/lang/StringBuilder;-><init>()V

    const-string v0, "LibUpdateClient.runUpdate -> "

    invoke-virtual {v3, v0}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;

    invoke-virtual {v3, v2}, Ljava/lang/StringBuilder;->append(Z)Ljava/lang/StringBuilder;

    invoke-virtual {v3}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;

    move-result-object v0

    invoke-static {v1, v0}, Landroid/util/Log;->i(Ljava/lang/String;Ljava/lang/String;)I
    :try_end_0
    .catch Ljava/lang/Throwable; {:try_start_0 .. :try_end_0} :catch_0

    goto :goto_0

    :catch_0
    move-exception v0

    const-string v1, "HvrInit"

    const-string v2, "LibUpdateClient.runUpdate failed"

    invoke-static {v1, v2}, Landroid/util/Log;->w(Ljava/lang/String;Ljava/lang/String;)I

    :goto_0
    const/4 v0, 0x1

    return v0
.end method

.method public query(Landroid/net/Uri;[Ljava/lang/String;Ljava/lang/String;[Ljava/lang/String;Ljava/lang/String;)Landroid/database/Cursor;
    .locals 1

    const/4 v0, 0x0

    return-object v0
.end method

.method public getType(Landroid/net/Uri;)Ljava/lang/String;
    .locals 1

    const/4 v0, 0x0

    return-object v0
.end method

.method public insert(Landroid/net/Uri;Landroid/content/ContentValues;)Landroid/net/Uri;
    .locals 1

    const/4 v0, 0x0

    return-object v0
.end method

.method public delete(Landroid/net/Uri;Ljava/lang/String;[Ljava/lang/String;)I
    .locals 1

    const/4 v0, 0x0

    return v0
.end method

.method public update(Landroid/net/Uri;Landroid/content/ContentValues;Ljava/lang/String;[Ljava/lang/String;)I
    .locals 1

    const/4 v0, 0x0

    return v0
.end method
"""


def write_provider_smali(decoded: Path) -> Path:
    smali_dir = decoded / "smali"
    if not smali_dir.is_dir():
        smali_dir.mkdir(parents=True, exist_ok=True)
    target = smali_dir / "com" / "huawei" / "hvr" / "HvrInitProvider.smali"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(PROVIDER_SMALI, encoding="utf-8")
    return target


def app_has_hvr_bridge(decoded: Path) -> bool:
    """应用自身是否已内置华为 hvrbridge 类（LibUpdateClient，见华为版 Unity/ALVR 应用）。"""
    return any(decoded.glob("smali*/com/huawei/hvr/LibUpdateClient.smali")) or any(
        decoded.glob("smali*/com/huawei/hvr/LibUpdateClient.java"))


def strip_injected_hvr_smali(decoded: Path, log_fn=log) -> list[str]:
    """移除本工具注入到 smali 里的 HvrInitProvider 与纯 hvrbridge 的 smali 目录。"""
    removed: list[str] = []
    for p in sorted(decoded.glob("smali*/com/huawei/hvr/HvrInitProvider.smali")):
        p.unlink()
        removed.append(str(p.relative_to(decoded)))
    # 注入的 hvrbridge dex 解码后是一个只含 com/huawei 的 smali 目录，可整体移除
    for d in sorted([decoded / "smali", *decoded.glob("smali_classes*")]):
        if not d.is_dir():
            continue
        tops = [p.name for p in d.iterdir() if p.is_dir()]
        if tops != ["com"]:
            continue
        sub = d / "com"
        if [p.name for p in sub.iterdir() if p.is_dir()] != ["huawei"]:
            continue
        if not (d / "com" / "huawei" / "hvr" / "LibUpdateClient.smali").is_file():
            continue
        has_other = any(p.suffix == ".smali" for p in (d / "com").iterdir())
        if has_other:
            continue
        shutil.rmtree(d)
        removed.append(d.name + "/")
    if removed:
        log_fn(f"[HVR] 移除注入的华为桥接 smali: {', '.join(removed)}")
    return removed
    return target


# --------------------------------------------------------------------------- #
# APK 处理
# --------------------------------------------------------------------------- #

def _run(cmd: list[str], **kw) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(f"命令失败 (exit={proc.returncode}): {' '.join(cmd)}\n{out[-2500:]}")
    return out


def inject_bridge_dex(apk: Path, dex_bytes: bytes) -> str:
    """向已构建 APK 追加一个 classesN.dex（N 取现有最大编号 + 1）。"""
    with zipfile.ZipFile(apk) as zf:
        names = zf.namelist()
    highest = 0  # 未发现任何 classes*.dex 时记 0
    for n in names:
        m = re.match(r"^classes(\d*)\.dex$", n)
        if m:
            idx = int(m.group(1)) if m.group(1) else 1
            highest = max(highest, idx)
    new_idx = highest + 1
    new_name = f"classes{new_idx}.dex" if new_idx >= 2 else "classes.dex"
    if any(n == new_name for n in names):
        raise RuntimeError(f"目标 dex 名称冲突: {new_name}")
    with zipfile.ZipFile(apk, "a", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(new_name, dex_bytes)
    return new_name


def integrity_check_hvr(before: Path, after: Path, log_fn=log) -> tuple[bool, list[str]]:
    """确认除 manifest/arsc/dex/META-INF/lib 外，其余条目（资源等）内容未被破坏。"""
    return cv10_patch.compare_entries(
        before, after,
        ignore_prefixes=("lib/",),
        allow_new_prefixes=(TOOL_MARK_DIR,),
        log_fn=log_fn,
    )


def _patch_hvr_libs(decoded: Path, bundle: HvrBundle, log_fn=log) -> list[str]:
    """把 APK 的 OpenXR 运行时链路切换为华为 loader，返回已处理的 ABI 列表。

    兼容两类应用：
      * Quest/Unity(OVRPlugin) 经 overport 转换：libOVRPlugin.so 兼容层引用改名
        libopenxr_loader.so -> libxr_loader.so，移除所有 Khronos/Monado loader，
        注入华为 libxr_loader.so；
      * 原生 OpenXR 应用（Godot 等，直接 dlopen libopenxr_loader.so）：保持文件名
        不变，把 libopenxr_loader.so 的内容替换为华为 loader，并移除其它 vendor loader。
    """
    lib_root = decoded / "lib"
    if not lib_root.is_dir():
        raise RuntimeError("APK 缺少 lib/ 目录，无法替换 OpenXR 运行时")
    patched_abis: list[str] = []
    for abi_dir in sorted(p for p in lib_root.iterdir() if p.is_dir()):
        abi = abi_dir.name
        compat = abi_dir / "libOVRPlugin.so"
        compat_data = compat.read_bytes() if compat.is_file() else None
        compat_is_compat = compat_data is not None and is_overport_compat(compat_data)
        loader_files = sorted(abi_dir.glob("libopenxr_loader*.so"))
        xr_existing = (abi_dir / "libxr_loader.so").is_file()
        if not compat_is_compat and not loader_files and not xr_existing:
            log_fn(f"[HVR] 跳过 {abi}: 未发现 OpenXR / OVRPlugin 运行时库")
            continue
        if abi not in bundle.loaders:
            raise RuntimeError(
                f"华为 SDK 不含 {abi} 的 libxr_loader.so（SDK 仅提供 {', '.join(bundle.abis)}）；"
                "请确认 APK 的 ABI 与 SDK 匹配"
            )
        loader = bundle.loaders[abi]
        machine, expect = _elf_machine(loader), _expected_machine(abi)
        if machine is None or (expect is not None and machine != expect):
            raise RuntimeError(f"华为 libxr_loader.so 架构与 {abi} 不匹配 (e_machine={machine})")

        if compat_is_compat:
            new_data = patch_compat_loader_ref(compat_data)  # type: ignore[arg-type]
            if new_data != compat_data:
                compat.write_bytes(new_data)
                n = compat_data.count(LOADER_NEEDLE)  # type: ignore[union-attr]
                log_fn(f"[HVR] {abi}: libOVRPlugin.so 的 {n} 处 loader 引用改为 libxr_loader.so")
            removed = []
            for p in loader_files:
                p.unlink()
                removed.append(p.name)
            if removed:
                log_fn(f"[HVR] {abi}: 移除 {len(removed)} 个 Khronos/Monado loader: {', '.join(removed)}")
            (abi_dir / "libxr_loader.so").write_bytes(loader)
            log_fn(f"[HVR] {abi}: 已注入华为 libxr_loader.so ({len(loader) / 1024 / 1024:.2f} MB)")
        else:
            # 原生 OpenXR 路径
            for p in loader_files:
                if p.name != "libopenxr_loader.so":
                    p.unlink()
                    log_fn(f"[HVR] {abi}: 移除其它 vendor loader {p.name}")
            if (abi_dir / "libopenxr_loader.so").is_file():
                (abi_dir / "libopenxr_loader.so").write_bytes(loader)
                log_fn(f"[HVR] {abi}: libopenxr_loader.so 已替换为华为 loader "
                       f"({len(loader) / 1024 / 1024:.2f} MB)")
            if xr_existing:
                (abi_dir / "libxr_loader.so").write_bytes(loader)
                log_fn(f"[HVR] {abi}: 已更新华为 libxr_loader.so")
        patched_abis.append(abi)
    if not patched_abis:
        raise RuntimeError(
            "未找到可替换的 OpenXR 运行时库（libOVRPlugin.so 兼容层 / libopenxr_loader*.so / libxr_loader.so）"
        )
    return patched_abis


def patch_hvr(input_apk: Path, output_apk: Path, sdk: Path | None = None,
              log_fn=log, extras: dict[str, bytes] | None = None) -> Path:
    """把 Quest / OpenXR APK 转换为华为 VR 框架 APK。"""
    input_apk = Path(input_apk).resolve()
    output_apk = Path(output_apk).resolve()
    if not input_apk.is_file():
        raise RuntimeError(f"输入 APK 不存在: {input_apk}")

    bundle = load_bundle(sdk, log_fn=log_fn)
    log_fn(f"[HVR] 华为 VR SDK {bundle.version}（{bundle.source}），ABI: {', '.join(bundle.abis)}")

    java = cv10_patch.find_java()
    apktool = cv10_patch.tool("apktool.jar")
    zipalign = cv10_patch.tool("zipalign")
    apksigner = cv10_patch.tool("apksigner.jar")
    keystore = cv10_patch.tool("debug.keystore")

    with tempfile.TemporaryDirectory(prefix="hvr_patch_") as td:
        work = Path(td)
        decoded = work / "decoded"
        rebuilt = work / "rebuilt.apk"
        signed = work / "signed.apk"

        log_fn(f"[解包] apktool d {input_apk.name} ...")
        _run([java, "-Xmx2g", "-jar", str(apktool), "d", str(input_apk), "-o", str(decoded), "-f", "--no-crunch"])

        # 1) manifest
        manifest_path = decoded / "AndroidManifest.xml"
        if not manifest_path.is_file():
            raise RuntimeError("apktool 解码后缺少 AndroidManifest.xml")
        old_text = manifest_path.read_text(encoding="utf-8")
        new_text, changes = patch_manifest_text(old_text)
        manifest_path.write_text(new_text, encoding="utf-8")
        log_fn("[补丁] manifest: " + ("; ".join(changes) if changes else "无新增（已是华为 VR 配置）"))

        # 2) 注入 provider smali；应用未内置 hvrbridge 时再追加桥接 dex
        has_bridge = app_has_hvr_bridge(decoded)
        existing_provider = next(decoded.glob("smali*/com/huawei/hvr/HvrInitProvider.smali"), None)
        if existing_provider is not None:
            log_fn("[补丁] 已存在 HvrInitProvider.smali，跳过写入")
        else:
            provider_smali = write_provider_smali(decoded)
            log_fn(f"[补丁] 已写入 {provider_smali.relative_to(decoded)}")
        if has_bridge:
            log_fn("[HVR] 应用已内置华为 hvrbridge 类（LibUpdateClient），跳过 hvrbridge dex 注入")

        # 3) lib 替换：兼容层 loader 引用改名 / 原生 OpenXR loader 内容替换 / 注入华为 loader
        patched_abis = _patch_hvr_libs(decoded, bundle, log_fn=log_fn)

        # 4) 回编译
        log_fn("[回编译] apktool b ...")
        _run([java, "-Xmx2g", "-jar", str(apktool), "b", str(decoded), "-o", str(rebuilt), "--no-crunch"])

        # 5) 追加 hvrbridge dex（应用已内置桥接类时跳过，避免重复类定义）
        if not has_bridge:
            dex_name = inject_bridge_dex(rebuilt, bundle.bridge_dex)
            log_fn(f"[HVR] 已注入 hvrbridge dex -> {dex_name} ({len(bundle.bridge_dex)} B)")

        # 5.1) 附加文件（assets/.q2xr 状态与 Quest 回退备份）
        if extras:
            cv10_patch.add_zip_entries(rebuilt, extras)
            log_fn(f"[HVR] 已写入 {len(extras)} 个附加文件（{TOOL_MARK_DIR}*）")

        # 6) 完整性校验（除 manifest/arsc/dex/META-INF/lib 外保持原样）
        ok, _ = integrity_check_hvr(input_apk, rebuilt, log_fn)
        if not ok:
            raise RuntimeError("apktool 回编译破坏了应用资源，已中止；请检查上方差异")

        # 7) 对齐 + 签名
        log_fn("[对齐] zipalign -f -p 4 ...")
        _run([str(zipalign), "-f", "-p", "4", str(rebuilt), str(signed)])
        log_fn("[签名] apksigner (debug.keystore) ...")
        _run([java, "-jar", str(apksigner), "sign",
              "--ks", str(keystore), "--ks-key-alias", "androiddebugkey",
              "--ks-pass", "pass:android", "--key-pass", "pass:android",
              str(signed)])

        # 8) 校验最终产物
        ok, checks = verify_hvr(signed, log_fn=log_fn)
        if not ok:
            raise RuntimeError("华为 VR 产物校验未通过")

        output_apk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(signed, output_apk)
        log_fn(f"[完成] {output_apk} ({output_apk.stat().st_size / 1024 / 1024:.1f} MB)")
        return output_apk


# --------------------------------------------------------------------------- #
# 华为 VR -> OpenXR（还原 Khronos / overport loader 链路）
# --------------------------------------------------------------------------- #

def _runtime_loader_blobs() -> dict[str, dict[str, bytes]]:
    """从内嵌 assets/libraries-3.3.0.zip 读取各 ABI 的 overport OpenXR loader 文件。"""
    meipass = getattr(sys, "_MEIPASS", None)
    cands: list[Path] = []
    if meipass:
        cands.append(Path(meipass) / "assets" / "libraries-3.3.0.zip")
    cands.append(Path(__file__).resolve().parent / "assets" / "libraries-3.3.0.zip")
    zpath = next((c for c in cands if c.is_file()), None)
    if zpath is None:
        raise RuntimeError("缺少 assets/libraries-3.3.0.zip，无法还原 OpenXR loader（Khronos/Monado）")
    out: dict[str, dict[str, bytes]] = {}
    with zipfile.ZipFile(zpath) as zf:
        for n in zf.namelist():
            m = re.match(r"lib/([^/]+)/(libopenxr_loader(?:_[a-z0-9]+)?\.so)$", n)
            if m:
                out.setdefault(m.group(1), {})[m.group(2)] = zf.read(n)
    if not out:
        raise RuntimeError("assets/libraries-3.3.0.zip 中未找到 libopenxr_loader*.so")
    return out


def strip_hvr_manifest(text: str) -> tuple[str, list[str]]:
    """从 apktool 明文 manifest 中移除华为 VR 专属项（provider / 权限 / 元数据 / 入口 / queries）。"""
    changes: list[str] = []

    new_text, n = re.subn(
        r'\s*<provider\b[^>]*android:name="%s"[^>]*/>' % re.escape(PROVIDER_CLASS), "", text)
    if n:
        changes.append(f"移除 provider {PROVIDER_CLASS}")
    text = new_text

    def drop_filter(m: re.Match) -> str:
        block = m.group(0)
        return "" if HVR_ACTION_MAIN in block else block

    new_text, _ = re.subn(r'\s*<intent-filter\b[^>]*>.*?</intent-filter\s*>', drop_filter, text, flags=re.S)
    if new_text != text:
        changes.append(f"移除 intent-filter {HVR_ACTION_MAIN}")
    text = new_text

    for name in (*HVR_META.keys(), "com.huawei.android.vr.application.type"):
        new_text, n = re.subn(
            r'\s*<meta-data\b[^>]*android:name="%s"[^>]*/>' % re.escape(name), "", text)
        if n:
            changes.append(f"移除 meta-data {name}")
        text = new_text

    for perm in HVR_PERMISSIONS:
        new_text, n = re.subn(
            r'\s*<uses-permission\b[^>]*android:name="%s"[^>]*/>' % re.escape(perm), "", text)
        if n:
            changes.append(f"移除 uses-permission {perm}")
        text = new_text

    for pkgname in HVR_QUERY_PACKAGES:
        new_text, n = re.subn(
            r'\s*<package\b[^>]*android:name="%s"[^>]*/>' % re.escape(pkgname), "", text)
        if n:
            changes.append(f"移除 queries package {pkgname}")
        text = new_text
    return text, changes


def legacy_hvr_to_openxr(input_apk: Path, output_apk: Path, log_fn=log,
                         extras: dict[str, bytes] | None = None) -> Path:
    """把原生老华为 VR SDK 应用（HVRCORE.dll + HVR_* 私有 ABI）转为 OpenXR 框架包。

    与 hvr_to_openxr 的区别：这类包不含本工具注入的 libOVRPlugin.so 兼容层，
    也不含华为 libxr_loader.so，故不能走"还原兼容层 loader 引用"的路径。做法是：

      1. manifest：移除华为 vr_only / HVRActivity / 权限 / provider / queries，
         合并标准 OpenXR <queries>，移除旧系统不支持的 XR uses-feature；
      2. lib：按 ABI 注入 overport OpenXR loader 链（libopenxr_loader*.so +
         liboverport.config.so），并注入华为官方 Unity XR Plugin 桥接库
         （libPluginProxy.so 导出 128 个 HVR_*，libHuaweiXRPlugin.so 实现
         Unity XR display/input 子系统），移除残留华为 libxr_loader.so；
      3. Unity 资源完整性校验 -> zipalign -> apksigner -> OpenXR 校验。

    说明：libPluginProxy.so 内部 dlopen("/libvrunityplugin.so") 转发到华为眼镜
    系统库；本转换产出的是清单/loader 合规、可被 OpenXR 框架识别的 .openxr.apk，
    在 CV10/Monado 上仍需 HVR_* → OpenXR 原生兼容层与 32/64 位运行时支持才能出画面。
    """
    input_apk = Path(input_apk).resolve()
    output_apk = Path(output_apk).resolve()
    loaders = _runtime_loader_blobs()
    plugins = _plugin_blobs()
    java = cv10_patch.find_java()
    apktool = cv10_patch.tool("apktool.jar")
    zipalign = cv10_patch.tool("zipalign")
    apksigner = cv10_patch.tool("apksigner.jar")
    keystore = cv10_patch.tool("debug.keystore")

    with tempfile.TemporaryDirectory(prefix="legacy_hvr2oxr_") as td:
        work = Path(td)
        decoded = work / "decoded"
        rebuilt = work / "rebuilt.apk"
        signed = work / "signed.apk"

        log_fn(f"[解包] apktool d {input_apk.name} ...")
        _run([java, "-Xmx2g", "-jar", str(apktool), "d", str(input_apk), "-o", str(decoded), "-f", "--no-crunch"])

        mpath = decoded / "AndroidManifest.xml"
        if not mpath.is_file():
            raise RuntimeError("apktool 解码后缺少 AndroidManifest.xml")
        text = mpath.read_text(encoding="utf-8")
        text, changes = strip_hvr_manifest(text)
        text, removed = cv10_patch.strip_unsupported_xr_features(text)
        if removed:
            changes.append("移除不支持的 XR uses-feature: " + ", ".join(removed))
        text, qch = cv10_patch.merge_queries(text)
        if qch:
            changes.append("合并 OpenXR <queries>")
        mpath.write_text(text, encoding="utf-8")
        log_fn("[补丁] manifest: " + ("; ".join(changes) if changes else "无改动"))

        strip_injected_hvr_smali(decoded, log_fn=log_fn)

        lib_root = decoded / "lib"
        if not lib_root.is_dir():
            raise RuntimeError("原生华为 APK 缺少 lib/ 目录，无法注入 OpenXR loader")
        done_abis: list[str] = []
        for abi_dir in sorted(p for p in lib_root.iterdir() if p.is_dir()):
            abi = abi_dir.name
            abi_blobs = loaders.get(abi)
            if not abi_blobs:
                log_fn(f"[HVR] 跳过 {abi}: OpenXR 运行库不含该 ABI（如 x86）")
                continue
            for p in abi_dir.glob("libopenxr_loader*.so"):
                p.unlink()
            hvr_loader = abi_dir / "libxr_loader.so"
            if hvr_loader.is_file():
                hvr_loader.unlink()
            for name, blob in abi_blobs.items():
                (abi_dir / name).write_bytes(blob)
            cfg = abi_dir / "liboverport.config.so"
            if not cfg.is_file():
                cfg.write_bytes(DEFAULT_OVRPORT_CONFIG)
            injected = list(abi_blobs)
            # 注入华为官方 Unity XR Plugin 桥接库（提供 HVR_* 官方符号实现）
            for name, blob in plugins.get(abi, {}).items():
                (abi_dir / name).write_bytes(blob)
                injected.append(name)
            log_fn(f"[HVR] {abi}: 已注入 OpenXR loader + 华为 HVR_* 桥接（{len(injected)} 个 so）")
            done_abis.append(abi)
        if not done_abis:
            raise RuntimeError("APK 的 ABI 均不在 OpenXR 运行库中，无法注入 OpenXR loader")

        log_fn("[回编译] apktool b ...")
        _run([java, "-Xmx2g", "-jar", str(apktool), "b", str(decoded), "-o", str(rebuilt), "--no-crunch"])
        if extras:
            cv10_patch.add_zip_entries(rebuilt, extras)
            log_fn(f"[HVR] 已写入 {len(extras)} 个附加文件（{TOOL_MARK_DIR}*）")

        ok, _ = integrity_check_hvr(input_apk, rebuilt, log_fn)
        if not ok:
            raise RuntimeError("apktool 回编译破坏了应用资源，已中止；请检查上方差异")

        log_fn("[对齐] zipalign -f -p 4 ...")
        _run([str(zipalign), "-f", "-p", "4", str(rebuilt), str(signed)])
        log_fn("[签名] apksigner (debug.keystore) ...")
        _run([java, "-jar", str(apksigner), "sign",
              "--ks", str(keystore), "--ks-key-alias", "androiddebugkey",
              "--ks-pass", "pass:android", "--key-pass", "pass:android",
              str(signed)])

        if not cv10_patch.has_openxr_queries(signed):
            raise RuntimeError("校验失败：OpenXR <queries> 未进入最终 APK")
        output_apk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(signed, output_apk)
        log_fn(f"[完成] {output_apk} ({output_apk.stat().st_size / 1024 / 1024:.1f} MB)")
        return output_apk


def hvr_to_openxr(input_apk: Path, output_apk: Path, log_fn=log,
                  extras: dict[str, bytes] | None = None) -> Path:
    """把华为 VR 框架 APK 还原为 OpenXR（overport Khronos/Monado loader）APK。

    自动区分两类华为源包：
      - 原生老华为 VR SDK 应用（HVRCORE.dll + HVR_*）-> legacy_hvr_to_openxr；
      - 本工具 patch_hvr / 新 SDK 产出的华为 OpenXR 包（含 libxr_loader.so）-> 下方还原链。
    """
    input_apk = Path(input_apk).resolve()
    output_apk = Path(output_apk).resolve()
    if is_legacy_hvr_app(input_apk):
        log_fn("[识别] 原生老华为 VR SDK 应用（HVRCORE.dll / HVR_* 私有 ABI）")
        return legacy_hvr_to_openxr(input_apk, output_apk, log_fn=log_fn, extras=extras)
    loaders = _runtime_loader_blobs()
    java = cv10_patch.find_java()
    apktool = cv10_patch.tool("apktool.jar")
    zipalign = cv10_patch.tool("zipalign")
    apksigner = cv10_patch.tool("apksigner.jar")
    keystore = cv10_patch.tool("debug.keystore")

    with tempfile.TemporaryDirectory(prefix="hvr2oxr_") as td:
        work = Path(td)
        decoded = work / "decoded"
        rebuilt = work / "rebuilt.apk"
        signed = work / "signed.apk"

        log_fn(f"[解包] apktool d {input_apk.name} ...")
        _run([java, "-Xmx2g", "-jar", str(apktool), "d", str(input_apk), "-o", str(decoded), "-f", "--no-crunch"])

        # manifest：移除华为专属项并补齐 OpenXR <queries>
        mpath = decoded / "AndroidManifest.xml"
        if not mpath.is_file():
            raise RuntimeError("apktool 解码后缺少 AndroidManifest.xml")
        text = mpath.read_text(encoding="utf-8")
        text, changes = strip_hvr_manifest(text)
        text, qch = cv10_patch.merge_queries(text)
        if qch:
            changes.append("合并 OpenXR <queries>")
        mpath.write_text(text, encoding="utf-8")
        log_fn("[补丁] manifest: " + ("; ".join(changes) if changes else "无改动"))

        # 移除注入的 HvrInitProvider / hvrbridge smali（apktool 解码后以 smali 目录存在）
        strip_injected_hvr_smali(decoded, log_fn=log_fn)
        # 移除可能残留的注入 dex 文件（若输入为未解码的 dex 结构）
        for dex in sorted(decoded.glob("classes*.dex")):
            try:
                blob = dex.read_bytes()
            except OSError:
                continue
            if b"Lcom/huawei/hvr/LibUpdateClient;" in blob and b"Lcom/huawei/hvr/HvrInitProvider;" in blob:
                dex.unlink()
                log_fn(f"[HVR] 移除华为桥接 {dex.name}")

        # lib：删除华为 loader，注入 overport OpenXR loader 链，兼容层引用改回 libopenxr_loader.so
        lib_root = decoded / "lib"
        if not lib_root.is_dir():
            raise RuntimeError("华为 APK 缺少 lib/ 目录，无法还原 OpenXR runtime")
        done_abis: list[str] = []
        for abi_dir in sorted(p for p in lib_root.iterdir() if p.is_dir()):
            abi = abi_dir.name
            abi_blobs = loaders.get(abi)
            if not abi_blobs:
                log_fn(f"[HVR] 跳过 {abi}: OpenXR 运行库不含该 ABI")
                continue
            compat = abi_dir / "libOVRPlugin.so"
            compat_is = compat.is_file() and is_overport_compat(compat.read_bytes())
            had_xr_loader = (abi_dir / "libxr_loader.so").is_file()
            if compat_is:
                data = compat.read_bytes()
                new_data = restore_compat_loader_ref(data)
                if new_data != data:
                    compat.write_bytes(new_data)
                    log_fn(f"[HVR] {abi}: libOVRPlugin.so 引用已还原为 libopenxr_loader.so")
            for p in abi_dir.glob("libopenxr_loader*.so"):
                p.unlink()
            if (abi_dir / "libxr_loader.so").is_file():
                (abi_dir / "libxr_loader.so").unlink()
            for name, blob in abi_blobs.items():
                (abi_dir / name).write_bytes(blob)
            if (not compat_is) and had_xr_loader:
                # 原始华为应用按文件名引用 libxr_loader.so：同名放置 overport loader
                (abi_dir / "libxr_loader.so").write_bytes(abi_blobs["libopenxr_loader.so"])
            cfg = abi_dir / "liboverport.config.so"
            if not cfg.is_file():
                cfg.write_bytes(DEFAULT_OVRPORT_CONFIG)
            log_fn(f"[HVR] {abi}: 已还原 OpenXR loader 链（{len(abi_blobs)} 个 so）"
                   + ("（兼容层引用改回 libopenxr_loader.so）" if compat_is else ""))
            done_abis.append(abi)
        if not done_abis:
            raise RuntimeError("APK 的 ABI 均不在 OpenXR 运行库中，无法还原 OpenXR loader")

        log_fn("[回编译] apktool b ...")
        _run([java, "-Xmx2g", "-jar", str(apktool), "b", str(decoded), "-o", str(rebuilt), "--no-crunch"])
        if extras:
            cv10_patch.add_zip_entries(rebuilt, extras)
            log_fn(f"[HVR] 已写入 {len(extras)} 个附加文件（{TOOL_MARK_DIR}*）")

        ok, _ = integrity_check_hvr(input_apk, rebuilt, log_fn)
        if not ok:
            raise RuntimeError("apktool 回编译破坏了应用资源，已中止；请检查上方差异")

        log_fn("[对齐] zipalign -f -p 4 ...")
        _run([str(zipalign), "-f", "-p", "4", str(rebuilt), str(signed)])
        log_fn("[签名] apksigner (debug.keystore) ...")
        _run([java, "-jar", str(apksigner), "sign",
              "--ks", str(keystore), "--ks-key-alias", "androiddebugkey",
              "--ks-pass", "pass:android", "--key-pass", "pass:android",
              str(signed)])

        if not cv10_patch.has_openxr_queries(signed):
            raise RuntimeError("校验失败：OpenXR <queries> 未进入最终 APK")
        output_apk.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(signed, output_apk)
        log_fn(f"[完成] {output_apk} ({output_apk.stat().st_size / 1024 / 1024:.1f} MB)")
        return output_apk


# --------------------------------------------------------------------------- #
# 校验
# --------------------------------------------------------------------------- #

def verify_hvr(apk: Path, log_fn=log, require_injected: bool = True) -> tuple[bool, list[str]]:
    """静态校验 APK 是否满足华为 VR 框架运行条件。

    require_injected=True 时要求本工具注入的 HvrInitProvider / queries 齐全（转换产物）；
    False 时放宽为「原生华为应用可用」——应用自带 hvrbridge 且 manifest 含华为 VR 声明即可，
    用于 华为→华为 直通校验。
    """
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

    with zipfile.ZipFile(apk) as zf:
        manifest = zf.read("AndroidManifest.xml")
        keys = [
            ("com.huawei.android.vr.application.mode", "华为 VR 应用模式元数据"),
            ("com.huawei.vr.application.freeDegree", "华为 VR 自由度元数据"),
            ("com.huawei.vrhandle.permission.DEVICE_MANAGER", "华为 VR DEVICE_MANAGER 权限"),
            ("com.huawei.android.permission.VR", "华为 VR 权限"),
            (HVR_ACTION_MAIN, "华为 VR 启动入口 action"),
        ]
        if require_injected:
            keys += [
                (PROVIDER_CLASS, "HvrInitProvider 声明"),
                ("com.huawei.hvrsdkserverapp", "queries 声明 com.huawei.hvrsdkserverapp"),
            ]
        for key, label in keys:
            add(key.encode("utf-16-le") in manifest, f"Manifest: {label}")
        if not require_injected:
            dex_all = [n for n in names if re.match(r"^classes\d*\.dex$", n)]
            has_bridge_cls = any(b"Lcom/huawei/hvr/LibUpdateClient;" in zf.read(n) for n in dex_all)
            add(has_bridge_cls or (PROVIDER_CLASS.encode("utf-16-le") in manifest),
                "华为 SDK 桥接类 LibUpdateClient 已内置于应用（或已注入 HvrInitProvider）")

        libs = [n for n in names if n.startswith("lib/") and n.endswith(".so")]
        abis = sorted({n.split("/")[1] for n in libs if len(n.split("/")) > 2})
        add(bool(abis), f"包含原生库架构: {', '.join(abis) if abis else '无'}")
        for abi in abis:
            compat = f"lib/{abi}/libOVRPlugin.so"
            xr_loader = f"lib/{abi}/libxr_loader.so"
            oxr_loader = f"lib/{abi}/libopenxr_loader.so"
            if compat in names:
                cdata = zf.read(compat)
                if is_overport_compat(cdata):
                    add(b"libxr_loader.so" in cdata and b"libopenxr_loader.so" not in cdata,
                        f"{abi}: libOVRPlugin.so 已指向 libxr_loader.so")
            # 其它 vendor loader 不得残留（libopenxr_loader.so 本身在原生 XR 模式下承载华为 loader）
            leftovers = sorted(n for n in names if n.startswith(f"lib/{abi}/libopenxr_loader_"))
            add(not leftovers, f"{abi}: 无残留 Khronos/Monado vendor loader")
            expect = _expected_machine(abi)
            ok_loader = False
            loader_desc = ""
            for cand in (xr_loader, oxr_loader):
                if cand in names:
                    ldata = zf.read(cand)
                    machine = _elf_machine(ldata)
                    if is_hvr_loader(ldata) and machine is not None and (expect is None or machine == expect):
                        ok_loader = True
                        loader_desc = f"{cand.split('/')[-1]} ({len(ldata) / 1024 / 1024:.2f} MB)"
                        break
            add(ok_loader, f"{abi}: 华为 libxr_loader.so 存在且架构匹配"
                           + (f" [{loader_desc}]" if loader_desc else ""))

        dex_names = sorted(n for n in names if re.match(r"^classes\d*\.dex$", n))
        dex_blobs = [zf.read(n) for n in dex_names]
        add(any(b"Lcom/huawei/hvr/LibUpdateClient;" in d for d in dex_blobs),
            f"dex: 含 LibUpdateClient ({len(dex_names)} 个 dex)")
        if require_injected:
            add(any(b"Lcom/huawei/hvr/HvrInitProvider;" in d for d in dex_blobs),
                "dex: 已注入 HvrInitProvider")

    signed_v1 = "META-INF/MANIFEST.MF" in names
    with open(apk, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 65536))
        tail = f.read()
    signed_v2 = b"APK Sig Block 42" in tail
    add(signed_v1 or signed_v2, f"APK 已签名 (v1={signed_v1}, v2={signed_v2})")

    for line in checks:
        log_fn("  " + line)
    return ok, checks


def main() -> None:
    ap = argparse.ArgumentParser(description="华为 VR 框架（HVR SDK OpenXR）APK 后处理补丁")
    ap.add_argument("--input", "-i", help="overport 补丁后的 APK")
    ap.add_argument("--output", "-o", help="输出 APK，默认 <input 去后缀>.hvr.apk")
    ap.add_argument("--sdk", help="华为 VR SDK 压缩包/目录（默认使用内嵌 assets/hvr）")
    ap.add_argument("--check-only", action="store_true", help="仅校验一个 APK 是否满足华为 VR 条件")
    ap.add_argument("apk", nargs="?", help="--check-only 时的目标 APK")
    args = ap.parse_args()

    try:
        if args.check_only:
            target = Path(args.apk or args.input or "")
            if not target.is_file():
                raise RuntimeError(f"找不到待校验 APK: {target}")
            ok, _ = verify_hvr(target)
            sys.exit(0 if ok else 1)

        if not args.input:
            ap.print_help()
            sys.exit(1)
        src = Path(args.input)
        if not src.is_file():
            raise RuntimeError(f"找不到输入: {src}")
        if args.output:
            dst = Path(args.output)
        else:
            stem = src.stem
            if stem.endswith(".output"):
                stem = stem[: -len(".output")]
            dst = src.parent / f"{stem}.hvr.apk"
        patch_hvr(src, dst, sdk=Path(args.sdk) if args.sdk else None)
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
