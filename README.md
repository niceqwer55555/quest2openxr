# quest2openxr — Quest / OpenXR / 华为 VR 三框架 APK 互转

把 Meta Quest、OpenXR（CV10/Monado 等）与华为 VR 框架（HVR SDK）的 Android VR 应用互相转换，
自动识别源格式并转换到目标格式：

| 源 \ 目标 | Quest | OpenXR | 华为 VR |
|---|---|---|---|
| **Quest**（Meta OVRPlugin） | 直通 | overport + `<queries>` | overport + 华为 loader/桥接 |
| **OpenXR**（Khronos/Monado loader） | 仅带内置备份的包可回退 | 补 `<queries>` + 重签 | 华为 loader 替换 + manifest 适配 |
| **华为 VR**（`libxr_loader.so`） | 仅带内置备份的包可回退 | 还原 overport loader 链 + `<queries>` | 直通 |
| **华为 VR 原生老 SDK**（`HVRCORE.dll` + `HVR_*`） | 仅带内置备份的包可回退 | 注入 OpenXR loader + 官方 `HVR_*` 桥接 + `<queries>` | 直通 |

- **OpenXR / CV10 / Monado**：基于 overport 补丁 + `<queries>` 修复（见 [quest-to-openxr-porting-guide.md](quest-to-openxr-porting-guide.md)）；
- **华为 VR 框架（HVR SDK OpenXR）**：把 OpenXR/overport 产物切换为华为 `libxr_loader.so` +
  `libvrsdk.so` 运行时链路，注入 `hvrbridge` / `LibUpdateClient` 启动钩子并补齐华为 VR manifest
  要求（见 [hvr-porting-guide.md](hvr-porting-guide.md)）；
- **华为 VR 原生老 SDK（Unity 2017 + `HVRCORE.dll` / `HVR_*` 私有 ABI）**：`detect_source()` 自动识别
  为 `hvr` 源；转 OpenXR 时移除华为 `vr_only`/`HVRActivity` 独占限制、合并 OpenXR `<queries>`、注入
  overport OpenXR loader 链及华为官方 Unity XR Plugin 桥接库（`libPluginProxy.so` 导出 128 个 `HVR_*`、
  `libHuaweiXRPlugin.so` 实现 Unity XR 子系统）。产出清单/loader 合规的 `.openxr.apk`；
  **注意**：`libPluginProxy.so` 运行时仍 `dlopen("/libvrunityplugin.so")` 依赖华为眼镜系统库，且老游戏多为
  32 位（`armeabi-v7a`）而 CV10/Monado 运行时仅 64 位，故在 CV10/Monado 上出画面仍需 `HVR_*` → OpenXR
  原生兼容层与 32 位运行时支持，本转换不保证在 CV10/Monado 上直接出画面。
- **回退 Quest**：转换 Quest 包时会写入 `assets/.q2xr/backup`（原始 manifest/arsc/OVRPlugin），
  可据此还原为 Quest 包；裸 OpenXR / 原生华为 APK 没有原始 OVRPlugin，无法生成 Quest 原生包（会给出明确提示）。

基于 [overport](https://github.com/ovrport/app) 的官方补丁器与 OpenXR 兼容层，
并按 [quest-to-openxr-porting-guide.md](quest-to-openxr-porting-guide.md) 补齐 CV10/Monado 所需的
OpenXR `<queries>`、完整性校验、对齐与重签名。

## 快速开始

### 方式一：单文件 exe（推荐，完全离线）

`dist/Quest2OpenXR_OneClick.exe` 是单文件绿色程序，**无需安装 Java/Python，也无需联网**，
内嵌了全部运行依赖：

| 内嵌组件 | 说明 |
|---|---|
| 精简 JRE 17（jlink 裁剪，约 44 MB） | 运行 overport CLI / apktool / apksigner / d8 |
| overport CLI 1.2.3 + OpenXR 运行时 3.3.0 | Quest → OpenXR/华为 补丁链 |
| 华为 VR SDK 3.5.0.79 资源包 | `libxr_loader.so`（双 ABI）/ `hvrbridge.dex` |
| 华为 Unity XR Plugin 桥接库 | `libPluginProxy.so`（导出 128 个 `HVR_*`）/ `libHuaweiXRPlugin.so`（双 ABI） |
| apktool / zipalign / apksigner / aapt / aapt2 / d8.jar / adb | 全部 Android 处理工具 |

1. 把 exe 拷到任意目录（U 盘、无网电脑均可），双击打开图形界面。
   **首次启动会自动把内嵌的 `assets/` 与 `tools/` 解压到 exe 所在目录**（就地可见、可复用），
   并用 `.q2xr_extracted` 标记跳过后续重复解压；exe 所在目录只读时自动回退到临时负载目录。
2. 选择输入 APK（Quest / OpenXR / 华为 VR 自动识别）、目标框架与「输出目录」，点「一键转换」。
3. 产物文件名 = 原始文件名 + 目标框架标识（`*.quest.apk` / `*.openxr.apk` / `*.hvr.apk`），
   输出到指定目录（未指定则为输入 APK 同目录）。

命令行模式：

```bash
Quest2OpenXR_OneClick.exe --input game.apk --output-dir D:/out                    # 默认目标 OpenXR
Quest2OpenXR_OneClick.exe --input game.apk --target hvr --output-dir D:/out       # 华为 VR 框架
Quest2OpenXR_OneClick.exe --input game.hvr.apk --target openxr --output-dir D:/out  # 华为 VR -> OpenXR
Quest2OpenXR_OneClick.exe --input game.apk --target hvr --hvr-sdk hvrsdk-openxr-3.5.0.79.zip
Quest2OpenXR_OneClick.exe --input game.apk --obb main.432.xxx.obb --deploy   # 连接设备后部署
```

### 方式二：源码运行 / 重新打包 exe

```bash
python oneclick.py --input game.apk                     # 默认目标 OpenXR
python oneclick.py --input game.apk --target hvr        # 华为 VR 框架
python oneclick.py --input game.hvr.apk --target openxr # 华为 VR -> OpenXR
python oneclick.py --input game.apk --target quest      # 回退 Quest（需包内带备份）
python oneclick.py --gui
python build_hvr_assets.py --sdk hvrsdk-openxr-3.5.0.79.zip --plugin-sdk hvr_sdk_for_unity_xr_plugin_main.zip  # 升级华为 SDK / HVR_* 桥接资源时执行
python build_oneclick.py        # 重新生成 dist/Quest2OpenXR_OneClick.exe（会内嵌 assets/hvr）
```

`convert_offline.bat`（CV10）与 `convert_offline_hvr.bat`（华为 VR）也可用：把 Quest APK 拖到脚本上即可（需 PATH 中有 Python）。

### GitHub Actions 自动编译发布

`.github/workflows/build-release.yml` 支持在 GitHub 页面手动触发（Actions → Build & Release → Run workflow）：
在 `windows-latest` 上用 JDK 17 的 `jlink` 现场裁剪 JRE、`pytest` 验证后编译单文件 exe，
再按**北京时间时间戳**创建 tag（如 `v20261230-184556`）与 Release，一并上传：
- `Quest2OpenXR_OneClick.exe`（单文件离线 exe）
- `Quest2OpenXR_OneClick_src_<tag>.zip`（使用的源代码 + 固定版本离线构建资产）

离线构建资产（`assets/overportcli-1.2.3-all.jar`、`assets/libraries-3.3.0.zip`、`assets/hvr/`、`tools/android/`）
已入库，因此工作流无需联网下载即可自包含编译；`ci/prepare_jre.py` 负责裁剪便携 JRE，
`ci/pack_source.py` 负责打包源码。

## 转换流程

1. **overport 3.3.0**：替换 `libOVRPlugin.so` 为 OpenXR 兼容层，注入 loader、配置与权限。
   使用纯 ASCII 临时目录，规避 Java CLI 在中文路径下输出 0 字节的问题。
2. **目标框架后处理**：
   - **CV10**（指南 §2）：补 `org.khronos.openxr.runtime_broker` 等声明，解决 Android 11 包可见性导致的
     `XR_ERROR_RUNTIME_UNAVAILABLE`。
   - **华为 VR**（[hvr-porting-guide.md](hvr-porting-guide.md)）：改写 `libOVRPlugin.so` 的 loader 依赖为
     `libxr_loader.so`，移除 Khronos/Monado loader 并注入华为 SDK 的 `libxr_loader.so`；追加
     `hvrbridge.dex` 并注册 `HvrInitProvider`（先于 Application 调用 `LibUpdateClient.runUpdate()`
     加载 `libvrsdk.so`）；补齐华为 VR 元数据/权限/启动入口与 `<queries>`。
3. **完整性校验**：确认 apktool 回编译未破坏应用资源（manifest/arsc/dex/META-INF/lib/`assets/.q2xr/` 之外内容一致；
   兼容 apktool 对 `res/*-vNN/` 目录的规范化重命名与二进制 XML 重编码；PNG 等二进制资源必须字节一致）。
4. **zipalign + apksigner**：使用 `debug.keystore` 签名（注意与原包签名不同，安装前需卸载旧包）。

## 设备部署

CV10 / Monado：

```bash
python deploy_cv10.py --apk game.openxr.apk --obb main.432.com.xxx.obb
```

会自动推送 OBB、卸载重装、授予权限、`am force-stop org.cv10.pocketxr` 让出 display 8，
并按 logcat 判据验证 `xrCreateInstance` / `XR_SESSION_STATE_FOCUSED` / `TMP_Settings` 空引用数。

华为 VR 框架：

```bash
python deploy_hvr.py --apk game.hvr.apk --obb main.432.com.xxx.obb
```

检测设备华为 VR 系统组件、安装、推 OBB、授权限，并按 logcat 验证 `HvrInit` / `LibUpdateCall` /
`xrCreateInstance` / `XR_SESSION_STATE_FOCUSED`。

详见 [quest-to-openxr-porting-guide.md](quest-to-openxr-porting-guide.md) 与
[hvr-porting-guide.md](hvr-porting-guide.md)。

## 验证情况（构建机，无真机）

- **离线（断网）验证**：在无网络环境（网络命名空间隔离）下实测——
  - 源码版：Quest → 华为 VR 全链路（overport 3.3.0 补丁 + 华为适配）成功；
  - 单文件 exe（全新缓存、不携带任何外部 tools/）：`ALVR OpenXR → 华为 VR`、
    `ALVR 华为 → OpenXR`、`Quest → 华为 VR`（overport 路径）全部成功，
    Java 使用 exe 内嵌精简 JRE（`_MEI...\tools\jre\bin\java.exe`）。
- 三框架互转矩阵（Quest / OpenXR / 华为 VR × 3 目标，共 9 组，含直通与 backup 回退）全部通过，
  产物文件名均带框架标识（`.quest.apk` / `.openxr.apk` / `.hvr.apk`）。
- 真实 APK：ALVR 20.14.1（OpenXR 框架包 arm64 / 华为 VR 框架包 armv7）与 quest-tennis。
- 单元测试：`python3 -m unittest discover -s tests` 15 项通过。
- 真机运行仍需在目标头显上实测（`libvrsdk.so` / Monado runtime 均由设备侧提供）。

## 兼容性与已知问题

- **安装报「安装包无效或不完整 / 与操作系统不兼容」**：overport 3.3.0 会给 Quest 包注入
  `android.software.xr.api.openxr`、`android.software.xr.api.spatial` 两个 Android 14+
  （Android XR）`uses-feature`（`required=true`），EMUI / HarmonyOS 等 Android 10~13 设备
  不具备这两个 feature，安装阶段会被 PackageManager 直接拒绝。本工具在 OpenXR 与华为 VR
  两条转换路径中已自动移除这两项声明；签名固定为 v1 + v2 + v3，兼容旧系统。
- **ABI 位宽**：转换只更换 loader 接线，不改应用编译位宽。Godot 4 等仅 arm64-v8a 的应用
  无法加载 32 位华为 `libvrsdk.so`，应优先使用 `.openxr.apk`；华为官方 VR 框架应用多为
  armeabi-v7a，转 OpenXR 后仍需设备提供 32 位运行时。
- **安装旧包**：产物使用 debug 签名，覆盖安装前需先卸载原包。

## 文件说明

| 文件 | 作用 |
|---|---|
| `oneclick.py` | 一键转换入口（GUI + CLI，自动识别 Quest / OpenXR / 华为 VR） |
| `xr_convert.py` | 三框架互转编排：源格式识别、方向矩阵、状态标记、回退 Quest、各目标静态校验 |
| `quest2openxr.py` | overport 补丁封装、下载、静态校验 |
| `cv10_patch.py` | CV10 `<queries>` 补齐、通用条目完整性校验、对齐签名 |
| `hvr_patch.py` | 华为 VR 框架后处理（华为 loader / hvrbridge / manifest / 校验）与 华为→OpenXR 还原 |
| `build_hvr_assets.py` | 由 `hvrsdk-openxr-*.zip`（可选 `--plugin-sdk`）生成 `assets/hvr` 资源包（需要 d8） |
| `deploy_cv10.py` | CV10 / Monado adb 一键部署与 logcat 判据验证 |
| `deploy_hvr.py` | 华为 VR adb 一键部署与 logcat 判据验证 |
| `convert_offline.bat` | 拖放式离线批处理入口（CV10） |
| `convert_offline_hvr.bat` | 拖放式离线批处理入口（华为 VR） |
| `runtime_paths.py` | 单文件 exe 就地解压（首次启动释放到 exe 所在目录）与统一资源根解析 |
| `build_oneclick.py` | PyInstaller 单文件打包脚本 |
| `ci/prepare_jre.py` | 用 JDK 17 jlink 裁剪便携 JRE（CI / 离线复现） |
| `ci/pack_source.py` | 打包源代码 + 离线构建资产随 Release 上传 |
| `.github/workflows/build-release.yml` | 按时间戳 tag 自动编译、发布 exe 与源码包 |
| `tests/` | 单元测试（`python3 -m unittest discover -s tests`） |
| `assets/hvr/` | 华为 VR SDK 3.5.0.79 + Unity XR Plugin 资源包（loader / hvrbridge dex / plugin 双 ABI / hvr.json） |
| `assets/` | 内嵌 overport CLI jar 与 OpenXR 运行时 zip（固定版本入库，供 CI 自包含编译） |
| `tools/jre/` | jlink 裁剪的便携精简 JRE 17（Windows，打包进 exe；不入库） |
| `tools/android/` | apktool/zipalign/apksigner/aapt/adb 等（固定版本入库，供 CI 自包含编译） |
| `offline_cache/` | 离线缓存镜像（不入库） |

仅用于转换你合法持有的 Quest 应用；请遵守相关法律法规与软件许可。
