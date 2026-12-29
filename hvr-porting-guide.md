# Quest → 华为 VR 框架（HVR SDK OpenXR）改造说明

> 基于 [quest2openxr](https://github.com/niceqwer55555/quest2openxr) 与华为 VR SDK OpenXR 3.5.0.79
> （`hvrsdk-openxr-3.5.0.79.zip`）实现。overport 产物默认走 Khronos/Monado loader；
> 本文档说明如何把同一份 overport 产物切换到华为 VR 框架的 OpenXR 运行时链路上。

---

## 1. 为什么需要单独适配

| 环节 | overport 默认（CV10/Monado） | 华为 VR 框架（HVR SDK） |
|---|---|---|
| 兼容层 | `libOVRPlugin.so`（overport 兼容层）→ `DT_NEEDED libopenxr_loader.so` | 同一份兼容层，但需要指向 **`libxr_loader.so`** |
| OpenXR loader | Khronos/Monado loader（`libopenxr_loader*.so` 共 5 个），通过 runtime broker 找 `active` runtime | 华为自带 `libxr_loader.so`（SDK 内 `jni/<abi>/libxr_loader.so`），**内置默认 runtime manifest → `libvrsdk.so`** |
| 运行时 | `org.khronos.openxr.runtime_broker` / Monado out_of_process | 华为 VR 框架：系统组件 `com.huawei.hvrsdkserverapp` 中的 `libvrsdk.so` |
| 运行时库加载 | 由 loader 通过 broker provider 查询 | 由 `hvrbridge.jar` 的 `com.huawei.hvr.LibUpdateClient.runUpdate()` 从华为系统组件加载/更新 |
| Manifest | 补 `<queries>` 声明 broker | 需华为 VR 元数据/权限/启动入口（见 §3.2） |

SDK 关键事实（3.5.0.79 实测解析）：

- `libxr_loader.so`（arm64 1.43MB / armv7 0.92MB）为华为定制的 OpenXR loader，`strings` 可见内置
  `"library_path": "libvrsdk.so"` 默认 manifest 与 `android_runtime_manifest.json`；
- `libxr_loader.so` 不直接依赖 `hvrbridge`，仅 `dlopen("libvrsdk.so")`；因此必须有人在它之前
  让 `libvrsdk.so` 进入进程（`LibUpdateClient` 通过 `System.load` 绝对路径加载后，
  bionic 可按 soname 命中已加载库）；
- `hvrbridge.jar` 提供 `com.huawei.vrlab.HVRActivity`（Unity 官方接入方式：`UnityPlayerActivity`
  子类，在 `onCreate` 中调用 `new LibUpdateClient(this).runUpdate()`）、`HVRPlugin` 等；
- 华为 OpenXR 扩展见 `jni/openxr/openxr_hw.h`：`XR_HUAWEI_controller_interaction`、
  交互配置 `/interaction_profiles/huawei/controller`、`/interaction_profiles/huawei/6dof_controller`；
- Demo manifest 要求：
  - `<uses-permission android:name="com.huawei.vrhandle.permission.DEVICE_MANAGER"/>`
  - `<uses-permission android:name="com.huawei.android.permission.VR"/>`
  - `<meta-data android:name="com.huawei.android.vr.application.mode" android:value="vr_only"/>`
  - `<meta-data android:name="com.huawei.vr.application.freeDegree" android:value="6dof"/>`
  - Activity 的 `<intent-filter>`：`com.huawei.android.vr.action.MAIN` + `DEFAULT`

其中 `vr_only`、`com.huawei.android.vr.application.type=game`、`com.huawei.android.permission.VR`
已由 overport 的 `patch_vr_metadata` 写入；本工具补齐其余项并把 `freeDegree` 规范为 `6dof`。

---

## 2. 新增/修改的文件

| 文件 | 作用 |
|---|---|
| `hvr_patch.py` | **核心**：华为 VR 后处理（loader 二进制改写/替换、hvrbridge dex 注入、HvrInitProvider smali、manifest 补丁、完整性校验、对齐签名、`verify_hvr` 静态校验）；也可单独 CLI 使用 |
| `build_hvr_assets.py` | 从 `hvrsdk-openxr-*.zip` 生成 `assets/hvr/`（两个 ABI 的 `libxr_loader.so`、`hvrbridge.jar`、`hvrbridge.dex`、`hvr.json`），`d8` 来自 Android build-tools 34+ |
| `deploy_hvr.py` | 华为 VR 设备 adb 部署 + logcat 判据验证 |
| `tests/test_hvr_patch.py` | 单元测试（`python3 -m unittest discover -s tests`） |
| `convert_offline_hvr.bat` | Windows 拖放式华为 VR 转换入口（调用 `oneclick.py --target hvr`） |
| `assets/hvr/` | 打包好的华为 SDK 资源（随 EXE 内嵌，不入库） |
| `oneclick.py` | 新增 `--target {cv10,hvr}`、`--hvr-sdk`；GUI 新增「目标框架」下拉框与 SDK 选择 |
| `quest2openxr.py` | `convert --target hvr` / `verify --hvr` |
| `cv10_patch.py` | `tool()` 兼容 Windows `.exe` 与 Linux/macOS 命名（HVR 路径复用其 java/工具查找） |
| `build_oneclick.py` / `build_exe.py` | 内嵌 `assets/hvr` 与新模块 |

---

## 3. 转换流水线

```
Quest APK
   │  overport 3.3.0（不变）：libOVRPlugin.so → OpenXR 兼容层，注入 5 个 Khronos loader 与配置
   ▼
game.output.apk
   │  hvr_patch.patch_hvr()
   │   1) apktool d
   │   2) manifest 补丁（表见 §3.2）
   │   3) 写入 smali/com/huawei/hvr/HvrInitProvider.smali
   │   4) lib/<abi>/libOVRPlugin.so 二进制改写：libopenxr_loader.so → libxr_loader.so（2 处）
   │      删除 libopenxr_loader*.so（5 个），注入华为 libxr_loader.so
   │   5) apktool b
   │   6) 追加 classesN.dex（hvrbridge.dex）
   │   7) 完整性校验（非 manifest/arsc/dex/META-INF/lib 条目 CRC 不变）
   │   8) zipalign -f -p 4 → apksigner（debug.keystore）
   │   9) verify_hvr 静态校验
   ▼
game.hvr.apk
```

### 3.1 loader 二进制改写细节

overport 兼容层 `libOVRPlugin.so` 中 `libopenxr_loader.so` 恰好出现 2 次：

- `.dynstr` 中的 `DT_NEEDED` 条目（加载期依赖）；
- `.rodata` 中的 `dlopen` 字面量（运行期兜底重载）。

将 21 字节槽位 `"libopenxr_loader.so\0"` 原位写成 `"libxr_loader.so\0"` + 5 个 `\0`：
长度不变、不移动任何节区偏移，ELF 结构保持完整。改写后 `readelf -d` 显示
`NEEDED libxr_loader.so`，与华为 loader 的 `DT_SONAME libxr_loader.so` 一致，避免同库重复加载。
若产物已是 HVR 版本（幂等），则跳过。

### 3.2 Manifest 补丁表

| 项 | 处理 |
|---|---|
| `com.huawei.vrhandle.permission.DEVICE_MANAGER` | 缺失则新增 `uses-permission` |
| `com.huawei.android.permission.VR` | 已有则保留（overport 会加），缺失则新增 |
| `com.huawei.vr.application.freeDegree` | 统一改为 `6dof`（overport 默认 `3dof|6dof`） |
| `com.huawei.android.vr.application.mode` | 确保 `vr_only` |
| launcher Activity | 追加 `<intent-filter>`：`com.huawei.android.vr.action.MAIN` + `DEFAULT` |
| `<queries>` | 合并 `com.huawei.hvrsdkserverapp`、`com.huawei.vrhandle`（Android 11+ 包可见性，LibUpdateClient 需查询系统组件） |
| `<provider>` | 注册 `com.huawei.hvr.HvrInitProvider`，authority `<pkg>.hvrinit`，`exported=false` |

### 3.3 为什么用 ContentProvider 启动钩子

改造目标是不改应用自身代码（Unity/Unreal 的 `UnityPlayerActivity` 等），因此不改 Activity 父类为
`com.huawei.vrlab.HVRActivity`，而是利用 Android 生命周期：**ContentProvider.onCreate 早于
Application.onCreate 与任何 Activity**。注入的 `HvrInitProvider` 在 `onCreate` 中调用
`new LibUpdateClient(context).runUpdate()`（try/catch 包裹，失败不影响应用启动），并打
`HvrInit` 日志。这样无需 smali 篡改业务代码，且对加密/混淆 dex 也基本无侵入。

`hvrbridge.dex` 以 `classesN.dex`（现有最大编号 +1）追加，`HvrInitProvider` 位于主 dex，
跨 dex 引用在 Android 5.0+（Quest 包 minSdk 均 ≥ 24）由 PathClassLoader 统一解析。

### 3.4 完整性校验

允许变化：`AndroidManifest.xml`、`resources.arsc`、`classes*.dex`、`META-INF/*`、`lib/**`、
本工具标记目录 `assets/.q2xr/**`（链式互转时会被重写）。

apktool 回编译有两类必然的「非破坏性」差异，校验时已显式放行：
- 资源目录版本限定符规范化（`res/drawable-hdpi-v4/a.png` → `res/drawable-hdpi/a.png`），按规范化路径比对；
- `res/**/*.xml` 二进制 XML 被重新编码导致 CRC 变化。

其余条目（`assets/bin/Data/*`、`sharedassets*.resource` 等 Unity 资源，以及 `res` 下的 PNG 等二进制）
CRC 必须与输入一致，否则中止，避免 apktool 回编译破坏大资源。解码与回编译均带 `--no-crunch`，
保证 PNG 不被重新压缩（实测 ALVR 小包 `res/drawable/ic_back_pressed.png` 若不传会变 CRC）。

---

## 4. 使用方法

### 4.1 生成/更新华为资源包（首次或升级 SDK）

```bash
python build_hvr_assets.py --sdk hvrsdk-openxr-3.5.0.79.zip --d8 D:/Android/build-tools/34.0.0/d8.bat
```

已内置 3.5.0.79 资源（`assets/hvr/`），一般无需重复执行。运行时也可临时指定新版 SDK：

```bash
python oneclick.py --input game.apk --target hvr --hvr-sdk hvrsdk-openxr-3.6.x.zip
```
（指定外部 SDK 时若 jar 与内嵌不一致，需要本机有 `d8` 现场生成 `hvrbridge.dex`。）

### 4.2 一键转换

```bash
# 命令行
python oneclick.py --input game.apk --target hvr
# 产物：同目录 game.hvr.apk

# 图形界面
python oneclick.py --gui
# 「目标框架」选择「华为 VR 框架 (HVR SDK)」，点击「一键转换」

# 仅后处理（已有 overport 产物）
python hvr_patch.py --input game.output.apk --output game.hvr.apk
```

Windows exe 打包：`python build_oneclick.py`（会自动内嵌 `assets/hvr`）。

### 4.3 静态校验

```bash
python hvr_patch.py --check-only game.hvr.apk
python quest2openxr.py verify game.hvr.apk --hvr
```

校验项：华为 VR 元数据/权限/启动入口/provider/queries、各 ABI `libOVRPlugin.so` 已指向
`libxr_loader.so` 且无残留 Khronos loader、华为 `libxr_loader.so` 存在且 ELF 架构匹配、
dex 含 `LibUpdateClient` 与 `HvrInitProvider`、签名。

### 4.4 部署到华为 VR 设备

```bash
python deploy_hvr.py --apk game.hvr.apk --obb main.432.com.xxx.obb
```

自动检测 `com.huawei.hvrsdkserverapp` / `com.huawei.vrframework`、卸载重装、推 OBB、授权限、
启动并按 logcat 检查：

- `HvrInit`：`HvrInitProvider` 已调用 `LibUpdateClient`
- `LibUpdateCall`：`LibUpdateClient` 执行记录（`Run update 2.0 succeed` 等）
- `xrCreateInstance` / `XR_SESSION_STATE_FOCUSED`：OpenXR 会话建立

---

## 5. 已知限制（务必阅读）

1. **真机验证依赖华为 VR 框架**：本工具在无华为 VR 设备的构建机上完成的是静态校验 +
   结构/字节码级验证（详见 §6）。`libvrsdk.so` 由设备侧 `com.huawei.hvrsdkserverapp` 提供，
   不在 SDK 压缩包内，无法随 APK 分发；非华为 VR 设备/模拟器上转换产物不会获得运行时。
2. **`LibUpdateClient` 的加载行为随系统版本变化**：SDK 3.5.0.79 的 `hvrbridge.jar` 会先走
   `runUpdate2()`（通过 `VrFramework` 类/DexClassLoader），回退 `runUpdate()` 1.0 路径
   （解包 `hvrsdkserverapp` 的 classes.dex，调用 `LibUpdate.updateAndLoad`）。若新系统更改了
   组件包名或接口，可能需要更新 SDK 后重新执行 `build_hvr_assets.py`。
3. **华为 OpenXR 扩展未自动适配**：`openxr_hw.h` 的 `xrGetHelmetTypeHW`、`xrResetYawHW` 等
   为华为专属扩展，Quest 应用不会调用；若需要 6DoF 手柄交互，运行时会按
   `/interaction_profiles/huawei/...` 绑定，Quest 应用原有的 Oculus Touch 绑定路径在华为
   运行时上会返回 `XR_ERROR_PATH_UNSUPPORTED`（与 Monado 同理，属于预期兼容告警）。
4. **仅 64 位/32 位 ABI 匹配**：华为 SDK 同时提供 arm64-v8a 与 armeabi-v7a，APK 含哪些 ABI
   就替换哪些；若 APK 只有 x86（模拟器包）会报错。
5. **签名变化**：与 CV10 流程一致使用 `debug.keystore`，安装前需卸载原包。
6. **跨框架转换的 Java 层残留**：华为框架的 APK 常把 SDK 类（`HvrModeActivity` / `HVRPlugin` /
   `LibUpdateClient`）编进自己的 dex，OpenXR 框架的 APK 也可能只含原生代码。转换只改运行时链路、
   manifest 与注入的桥接类，不改应用自身 Java/原生逻辑；例如华为版 ALVR 的启动 Activity 仍是厂商
   定制的 `HuaweiVrLauncherActivity`，在非华为设备上是否可正常进入原生层需实测。
7. **overport 兼容层版本**：二进制改写假设兼容层引用字符串为 `libopenxr_loader.so`（3.3.0 实测
   2 处）。若未来 overport 更改 loader 名称，`patch_compat_loader_ref` 会直接报错而不是静默产出。

---

## 6. 构建机验证记录（无真机条件）

### 6.1 合成样本

用一个合成的 Quest 风格 APK（aapt2 构建、含 UnityPlayerActivity dex 与 `lib/arm64-v8a/libOVRPlugin.so`、
`libvrapi.so`）跑通完整链路：

- `overport patch` → 兼容层到位（`libOVRPlugin.so` 4144464 B，含 2 处 `libopenxr_loader.so`）；
- `hvr_patch.patch_hvr`：manifest 增补 6 项命中；`readelf -d` 为 `NEEDED libxr_loader.so`；
  5 个 Khronos loader 移除、华为 loader 注入；`classes2.dex` 追加，`dexdump` 可见
  `HvrInitProvider.onCreate` 字节码；`apksigner verify` / `zipalign -c` 通过；`verify_hvr` 全 `[OK]`。

### 6.2 真实 APK 互转测试（三方向）

测试样本：
- **OpenXR 框架**：ALVR 20.14.1 `alvr.client.stable`（arm64-v8a，原生 OpenXR，无 dex，
  `android:hasCode="false"`，含 `libopenxr_loader{,_pico_old,_yvr,_quest1}.so`）
- **华为 VR 框架**：ALVR 20.14.1 `com.lht.huaweivr.alvr`（armeabi-v7a，`NEEDED libxr_loader.so`，
  `classes.dex` 已内置 `hvrbridge` 的 `LibUpdateClient` / `HVRModeActivity`）
- **Quest 风格**：quest-tennis v0.1.0-preview.2（Godot OpenXR，arm64-v8a，`libOVRPlugin.so` 由 overport 替换）

| 方向 | 结果 | 产物 | 说明 |
|---|---|---|---|
| OpenXR → 华为 VR | ✅ | 14.4 MB | `hasCode` 自动置 true；`libopenxr_loader.so` 内容替换为华为 loader、移除 3 个 vendor loader；注入 provider + `classes2.dex`（应用无 dex 场景） |
| 华为 VR → OpenXR | ✅ | 24.7 MB | 还原 overport loader 链（5 个 so）+ `liboverport.config.so`；`libxr_loader.so` 保留为 overport loader（原应用 `NEEDED`）；manifest 移除华为项并补 `<queries>` |
| 华为 VR → 华为 VR | ✅ | 直通 | 原包自带 `hvrbridge`，`verify_hvr(require_injected=False)` 通过 |
| OpenXR → OpenXR | ✅ | 20.1 MB | 仅写状态标记 + 重签名 |
| 链式：OpenXR→华为→OpenXR | ✅ | 18.3 MB | 自动清理注入的 `HvrInitProvider` 与纯 hvrbridge smali 目录 |
| 链式：华为→OpenXR→华为 | ✅ | 19.0 MB | 识别应用已内置 `LibUpdateClient`，跳过重复 dex 注入 |
| 华为 VR → Quest | ✅ 预期报错 | — | 无 `assets/.q2xr/backup`，明确提示需由 Quest 包转换而来 |
| quest-tennis（Quest 风格）→ 华为 VR | ✅ | 85.3 MB | `libopenxr_loader.so` 替换为华为 loader；`classes4.dex` 追加；完整性校验通过 |

补充说明：
- `alvr.client.stable` 的 `libalvr_client_openxr.so` 通过 `dlopen("libopenxr_loader.so")` + Rust 字符串表
  引用 loader，故转华为时保持文件名不变、替换内容；`com.lht.huaweivr.alvr` 是 `DT_NEEDED libxr_loader.so`
  直接链接，故转 OpenXR 时同时保留同名（非华为内容的）`libxr_loader.so` 以满足动态链接。
- 真实包实测发现的两处 apktool 行为（资源目录 `-vNN` 重命名、PNG crunch 改 CRC）已在校验与参数中处理（见 §3.4）。

### 6.3 Windows exe（PyInstaller 64 位单文件）

在 Linux + Wine 9.0 + Windows Python 3.11 环境下用 `build_oneclick.py` 交叉打包成功：
`dist/Quest2OpenXR_OneClick.exe`（75.3 MB，内嵌 CLI jar、OpenXR 运行时、华为资源包、apktool/apksigner/
zipalign.exe/aapt.exe/adb.exe/debug.keystore），随附 `dist/tools/jdk17`（Temurin 17 Windows）。

用生成的 exe（Wine 下运行、全新缓存目录）实测三条链路全部通过：
`quest-tennis.apk → hvr`（85.3 MB）、`alvr openxr.apk → hvr`（14.4 MB）、`alvr hvr.apk → openxr`（24.7 MB），
静态校验全部 `[OK]`。同时验证了「无 version 索引缓存 + 内嵌运行时」时的离线兜底逻辑。

### 6.4 单元测试

`python3 -m unittest discover -s tests`：15 项通过（含资源目录规范化、PNG 篡改检测、
`hasCode=false` 处理、原生华为应用直通校验等）。

上机后请按 §4.4 的 logcat 判据确认；若 `HvrInit` 出现但 `xrCreateInstance` 失败，优先确认
`LibUpdateClient.runUpdate()` 是否返回 true / 日志中有无 `libvrsdk.so` 加载失败信息。
