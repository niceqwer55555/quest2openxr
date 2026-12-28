# quest2openxr — Quest → CV10 OpenXR 一键转换

把 Meta Quest 的 Unity/Android 游戏转换为可在 CV10 + Monado(out_of_process) 等 OpenXR 设备上运行的 APK。

基于 [overport](https://github.com/ovrport/app) 的官方补丁器与 OpenXR 运行时，并按
[quest-to-openxr-porting-guide.md](quest-to-openxr-porting-guide.md) 补齐 CV10/Monado 所需的
OpenXR `<queries>`、完整性校验、对齐与重签名。

## 快速开始

### 方式一：单文件 exe（推荐，完全离线）

1. 下载/拷贝 `dist/` 整个目录（保持 `Quest2OpenXR_OneClick.exe` 与 `tools/jdk17`、`offline_cache` 同级）。
2. 双击 `Quest2OpenXR_OneClick.exe`，选择 Quest 游戏 APK 与「输出目录」，点「一键转换」。
3. 产物文件名 = 原始文件名 + `.openxr` 标识（如 `荒野生存_Strayed v0.18.0.5.432.openxr.apk`），输出到指定目录（未指定则为输入 APK 同目录）。

命令行模式：

```bash
Quest2OpenXR_OneClick.exe --input game.apk --output-dir D:/out
Quest2OpenXR_OneClick.exe --input game.apk --output D:/out/game.openxr.apk
Quest2OpenXR_OneClick.exe --input game.apk --obb main.432.xxx.obb --deploy   # 连接设备后部署
```

### 方式二：源码运行 / 重新打包 exe

```bash
python oneclick.py --input game.apk
python oneclick.py --gui
python build_oneclick.py        # 重新生成 dist/Quest2OpenXR_OneClick.exe
```

`convert_offline.bat` 也可用：把 Quest APK 拖到脚本上即可（需 PATH 中有 Python）。

## 转换流程

1. **overport 3.3.0**：替换 `libOVRPlugin.so` 为 OpenXR 兼容层，注入 loader、配置与权限。
   使用纯 ASCII 临时目录，规避 Java CLI 在中文路径下输出 0 字节的问题。
2. **CV10 `<queries>` 修复**（指南 §2）：补 `org.khronos.openxr.runtime_broker` 等声明，
   解决 Android 11 包可见性导致的 `XR_ERROR_RUNTIME_UNAVAILABLE`。
3. **完整性校验**（指南 §2.4）：确认 apktool 回编译未破坏 Unity 资源（除 manifest/arsc/dex 外 CRC 与压缩方式一致）。
4. **zipalign + apksigner**：使用 `debug.keystore` 签名（注意与原包签名不同，安装前需卸载旧包）。

## 设备部署（CV10 / Monado）

转换完成后，按指南 §3~§6：

```bash
python deploy_cv10.py --apk game.openxr.apk --obb main.432.com.xxx.obb
```

会自动推送 OBB、卸载重装、授予权限、`am force-stop org.cv10.pocketxr` 让出 display 8，
并按 logcat 判据验证 `xrCreateInstance` / `XR_SESSION_STATE_FOCUSED` / `TMP_Settings` 空引用数。

详见 [quest-to-openxr-porting-guide.md](quest-to-openxr-porting-guide.md)。

## 文件说明

| 文件 | 作用 |
|---|---|
| `oneclick.py` | 一键转换入口（GUI + CLI） |
| `quest2openxr.py` | overport 补丁封装、下载、静态校验 |
| `cv10_patch.py` | `<queries>` 补齐、完整性校验、对齐签名 |
| `deploy_cv10.py` | adb 一键部署与 logcat 判据验证 |
| `convert_offline.bat` | 拖放式离线批处理入口 |
| `build_oneclick.py` | PyInstaller 单文件打包脚本 |
| `assets/` | 内嵌 overport CLI jar 与 OpenXR 运行时 zip（不入库） |
| `tools/` | 便携 JDK 17 与 apktool/zipalign/apksigner/adb 等（不入库） |
| `offline_cache/` | 离线缓存镜像（不入库） |

仅用于转换你合法持有的 Quest 应用；请遵守相关法律法规与软件许可。
