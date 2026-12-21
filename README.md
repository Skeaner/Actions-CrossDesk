# Actions-CrossDesk (Windows x64 & macOS arm64 Auto Build)

本仓库提供一套无需 Fork 上游项目的 GitHub Actions 自动化构建方案：自动拉取上游 [kunkundi/crossdesk](https://github.com/kunkundi/crossdesk) 及其子模块 [kunkundi/minirtc](https://github.com/kunkundi/minirtc) 指定基线源码，应用针对 **AMD AMF H.265 静态画面模糊 / WMF 回退低码率锁死** 与 **高分辨率码率优化（不降原生分辨率）** 的补丁，按照官方配置同时构建 **Windows x64（安装版 `.exe` + 便携版 `.zip`）** 与 **macOS Apple Silicon `arm64`（安装包 `.pkg`）**，并自动发布到 GitHub Releases 与 Actions Artifacts。

---

## 目录结构

```text
.
├── .github/workflows/
│   ├── build-windows-x64.yml         # Windows x64 自动构建、双包打包与 Release 发布（支持手动 & workflow_call）
│   ├── build-macos-arm64.yml         # macOS Apple Silicon (arm64) .pkg 构建与发布（支持手动 & workflow_call）
│   └── watch-upstream-release.yml    # 每 6 小时自动检测上游新 Release，并行构建双平台并统一发布
├── scripts/
│   ├── check_upstream_release.py     # 上游 CrossDesk Release 与子模块 MiniRTC commit 自动解析与去重脚本
│   ├── update_baseline.py            # 双端构建通过后回写上游基线 commit ID 的脚本
│   ├── patch_crossdesk_macos.py      # CrossDesk macOS ScreenCaptureKit 静态空脏区去重补丁脚本
│   ├── patch_crossdesk_lan_presence.py # CrossDesk IP 直连（LAN）设备实时在线监测补丁脚本（双端通用）
│   └── patch_minirtc.py              # MiniRTC C++ 源码自动补丁与锚点校验脚本（精准适配当前最新上游版本）
├── upstream-baseline.json            # 最近一次双端构建验证通过的上游版本与 commit ID 记录（自动维护）
├── HANDOFF.md                        # 项目架构、补丁明细与历史踩坑交接记录（便于新会话快速恢复上下文）
└── README.md                         # 项目说明文档
```

---

## 补丁说明（`scripts/patch_minirtc.py`）

构建过程中脚本会对 `crossdesk/deps/submodules/minirtc/src` 下 9 个核心文件执行精确锚点替换并打印 `git diff`（仅精准适配当前最新上游子模块版本，历史适配版本由本仓库 Git Tag 固化；若任意锚点未匹配或修改校验失败会立即以非零状态退出，避免静默跳过）：

1. **阻止桌面静止 1 秒后回退到 WMF 编码器**（`media/video/encode/wmf/windows_capture_encoder.cpp`）
   - 在 `ScreenContent` 或原生 AMD AMF 模式下跳过 1 秒无新 D3D11 NV12 采集纹理触发的 `RestoreDefault` 回退，保持零拷贝 `AMD AMF (H.265)` 编码器持续工作。
2. **修复兜底 WMF `AMDh265Encoder` 画质与低码率锁死**（`media/video/encode/wmf/wmf_video_encoder.cpp`）
   - 在 `ScreenContent` 模式下将 `CODECAPI_AVEncCommonQualityVsSpeed` 从默认 `0` 提升到 `60`（兼容保留 Intel Quick Sync 既有分支及空指针防护）。
   - 当检测到 MFT 不支持动态修改码率或缓冲（`IsModifiable != S_OK` / `writes_enabled=false` / `dynamic_capability` 不可用）时，为初始目标码率 `initial_bps` 设置 `6 Mbps` 保底下限（受 `max_bitrate` 约束），避免被锁死在 500~850 kbps。
3. **优化原生 AMD AMF HEVC 静态画质、码率硬上限与防静止首秒突发**（`media/video/encode/amf/amf_video_encoder.cpp`）
   - 在 `H.265 + ScreenContent` 模式下优先使用 `LATENCY_CONSTRAINED_VBR`（失败自动回退 CBR），将动态 `PEAK_BITRATE` 收紧至 `1.05x`（受 `max_bitrate` 约束），静态 `VBV_BUFFER_SIZE` 收紧至约 `200 ms`（`bitrate / 5`），增加动态单帧上限 `AMF_VIDEO_ENCODER_HEVC_MAX_AU_SIZE`（`Configure` 与 `SetTargetBitrate` 同步更新），开启 `ENFORCE_HRD`（仅在 VBR_LAT 下）并关闭 `ENABLE_VBAQ`。
   - 补齐 `PrefersAdmissionFrameRate() = true` 并在 `SetInputFrameRate` 施加 `≥30 fps` 桌面下限，防止静止 1 fps 把 AMF 编码帧率压至 1 fps 引发滚动首秒爆码率。
   - 新增 `ApplyHevcScreenQp`：在初始化及每次动态调码率（`SetTargetBitrate`）时按实际码率像素密度自动切换 `MAX_QP_I / MAX_QP_P`（高密度 `32/35`、中密度 `34/40`、低密度 `36/45`），既保持高画质静态锐利，又防止中/低画质下固定 QP 顶穿目标码率。
4. **下调高分辨率码率上限 & 禁止画面质量降分辨率**（`media/resolution_adapter/video_bitrate.cpp`）
   - 将 60fps 桌面基准码率上限调整为 **`720p=6M / 1080p=12M / 2K=24M / 4K=48M`**（推荐值 `4.8M / 9.6M / 19.2M / 38.4M`），并锁定 `MaxPixels` 始终返回完整原生分辨率。
5. **纯「画面质量」控码率 & 封堵逐级降分辨率**（`media/resolution_adapter/resolution_adapter.cpp`）
   - 适配 CrossDesk `v1.7.13+` 移除「画面偏好」并强制 `Balanced` 的改动：由「画面质量」直接按 **`高 1.00x / 中 0.55x / 低 0.30x`** 缩放 `MaxMediaBitrate`、`ScreenMotionBudget` 与 `GetBitrateLimits`。
   - 锁定 `GetStartupResolution`、`GetResolution` 保持原生分辨率，并让 `GetNextLowerResolution` 在 `ScreenContent` 下直接返回 `{-1, -1}`，阻止编码耗时或带宽波动触发逐级降分辨。
6. **封堵冷启动低分辨率封顶**（`transport/desktop_startup.h`）
   - 禁用 `DesktopStartup::InitialPixelLimit` 与 `DesktopStartup::StepDown` 在 300 kbps 冷启动、中继路径或高 RTT 下强行压至 `270p/360p/540p` 的逻辑。
7. **禁用 Balanced 桌面自适应降分辨率**（`transport/ice_transport_controller.cpp`）
   - 将 `AdaptsDesktopResolution` 固定返回 `false`，避免刷新、冷启动或超限 IDR 路径缩小桌面原生分辨率。
8. **封顶 Windows AMF / WMF 静止 PTS 跳变**（`media/video/encode/encoder_input_timing.h`）
   - 将 `EncoderSampleClock::Next()` 相邻帧 PTS 跳变上限封顶为 `167 ms`（输出帧保留原始 `CapturedTimestamp()`），防止桌面静置数秒后排空硬件 VBV 桶导致滚动首秒突发冲高。
9. **抑制 macOS VideoToolbox 滚屏码率冲高并消除起动模糊**（`media/video/encode/video_toolbox/video_toolbox_encoder.mm`）
    - 对 Apple Silicon HEVC 桌面流从第 0 帧起全程启用 `kVTEncodeFrameOptionKey_BaseFrameQP` 解耦 R-Q 闭环（不开启会注入静止填充字节的严格 `ConstantBitRate`）：为每帧记录实际编码 QP 并在回调中无锁回传 `(completed_qp, completed_bytes)`，直接按 HEVC 量化规律估算均衡 `base_qp_`（消除在途异步帧重复计数与 IDR 干扰），漏桶仅施加有界比例泄压惩罚（最高 `+3.5 QP`，绝不把起动瞬间砸到 QP 47–51），配合动态活跃帧率跟踪与快速比例回落，兼顾防滚屏爆码率与起动即清晰（静态 `floor = 28~32`）。
    - 引入独立单调编码时间轴，将传给 `VTCompressionSessionEncodeFrame` 的静止 PTS 间隔封顶为 `167 ms` 并显式传入帧时长，同时在 `FrameCallbackContext` 中保留真实 `captured_timestamp` 写回输出帧。
    - 为 `SetInputFrameRate` 增加 `≥30 fps` 下限（对齐 NVENC），并在 `v1.7.13-1` 的 `Balanced` 模式下恢复 `limit_desktop_refresh_`。

### CrossDesk macOS 采集端补丁（`scripts/patch_crossdesk_macos.py`）

- **过滤 `ScreenCaptureKit` 静止空脏区帧**（`apps/desktop/src/platform/macos/screen_capturer/screen_capturer_sck_impl.mm`）：在 `didOutputSampleBuffer` 使用 `CGRectMakeWithDictionaryRepresentation` 解析 `SCStreamFrameInfoDirtyRects` 并逐项检查 `!CGRectIsEmpty(rect)`（同时识别空数组与 `CGRectZero`），在静止无脏区且已完成首帧接收时跳过冗余重复帧，交由 CrossDesk 既有的 `CheckCaptureHealth` 1 fps 保活定时器维持静止画面（若系统省略 `dirtyRects` 键即 `nil` 时保守放行；`LOG_DEBUG` 下每 10 秒输出一次脏区统计）。

### CrossDesk IP 直连实时在线监测补丁（`scripts/patch_crossdesk_lan_presence.py`）

- **IP 直连（LAN）设备实时在线状态监测**（Windows x64 & macOS arm64 双端生效）：
  - 新增独立异步探测模块 `apps/desktop/src/network/lan/lan_presence_monitor.h/.cpp`：在主窗口可见且处于「IP 直连」或打开「多设备墙」时，每 **15 秒** 对列表中的 LAN 设备执行 **TCP + TLS 1.3 自签名证书握手探活**（验证 `CrossDesk LAN` 证书后在 WebSocket 升级前立即断开，不创建被控端会话、不触发密码限流、兼容全部官方未改版被控端，且可避免 FRP 死后端误报）；同域名多端口共享 20s 非阻塞 DNS 缓存，支持双栈 IPv4/IPv6 与 `.local` mDNS 回退；窗口最小化/隐藏或切回 ID 模式时自动停止探测（零后台流量）。
  - 修改 `gui_runtime.h` / `lan_runtime.cpp` / `gui_application.cpp` / `main_window.slint`：移除 IP 直连卡片与悬浮详情窗的永久在线硬编码，保留 `LAN` 标识并实时区分 **`LAN · 在线`**（绿点亮卡）与 **`LAN · 离线`**（灰点灰卡，仍允许点击重试），在线设备自动置顶排序。

---

## 使用方法

### 当前已验证上游基线（双端构建通过后自动更新）

| 组件 | 已验证版本 / Commit SHA |
| :--- | :--- |
| **上游 Release** | `v1.7.13-4-20261221`（适配 Tag：`v1.7.13-4-20261221-amf-fix`） |
| **CrossDesk** | `0fb3dc99f1ac5d9f665a0e192d2375912cec385a` |
| **MiniRTC（子模块）** | `c21198257bff6e130f572de8a326f3860ba0b75c` |

### 1. 自动检测上游新 Release、构建并自动回写基线与 Tag（推荐）

工作流 **Watch Upstream CrossDesk Release**（`.github/workflows/watch-upstream-release.yml`）默认 **每 6 小时**（`cron: "15 */6 * * *"`）自动执行一次，也可在 **Actions → Watch Upstream CrossDesk Release → Run workflow** 中直接手动触发（**无需输入任何版本号**）：

- 自动查询上游 `kunkundi/crossdesk` 最新正式桌面端 Release（自动过滤 `draft`、`prerelease`、滚动 `latest` 标签及 `ios-v*` / `android-v*` / `cli-v*` / `mcp-v*`）；
- 以本仓库是否存在 `<上游ReleaseTag>-amf-fix`（例如 `v1.7.13-3-20261220-amf-fix`）作为无状态去重依据：已发布时仅跑 5 秒轻量检测即跳过；
- 检测到新版本（或手动勾选 `force_build: true`）时，自动解析该上游 Release 对应的 **CrossDesk commit SHA** 以及该版本仓库内 `deps/submodules/minirtc` **实际锁定的子模块 commit SHA**，并行调用 `build-windows-x64.yml` 与 `build-macos-arm64.yml` 完成双平台构建；
- **双端全部构建并校验成功后**，`publish-release` 自动运行 `scripts/update_baseline.py` 将已验证的 commit ID 回写到 `upstream-baseline.json`、`HANDOFF.md` 与 `README.md` 并提交到默认分支，随后在该提交上创建 `<上游ReleaseTag>-amf-fix` Tag（标记已适配该版本），最后统一发布双端产物与 `SHA256SUMS.txt` 到同一个 GitHub Release（无需额外配置 PAT）。

### 2. 手动触发单平台构建

在 GitHub 仓库页面进入 **Actions → Build CrossDesk Windows x64** 或 **Build CrossDesk macOS arm64 → Run workflow**，**无需填写任何版本号或 commit ID**，工作流会自动拉取上游最新正式桌面端 Release 及其锁定的 MiniRTC 子模块 commit 进行单端构建（仅提供可选 `publish_release` 开关；单平台手动构建不会修改默认分支基线或打适配 Tag）。

> **提示**：工作流需写入仓库提交、Tag 与 Release，仓库设置需确保 **Settings → Actions → General → Workflow permissions** 允许 `GITHUB_TOKEN` 具有读写权限，且默认分支未阻止 `github-actions[bot]` 推送。

### 3. 下载产物

构建完成后可在 **Releases** 页面或本次 Workflow 的 **Artifacts** 中下载：

- **`CrossDesk-windows-x64-amf-fix-setup.exe`**：Windows x64 安装版（包含系统服务、开机自启无人值守支持、Amyuni 虚拟显示驱动与 VB-CABLE 虚拟声卡驱动）。
- **`CrossDesk-windows-x64-amf-fix-portable.zip`**：Windows x64 免安装便携版（解压即用，配置和数据保存在程序同级目录）。
- **`CrossDesk-macos-arm64-amf-fix.pkg`**：macOS Apple Silicon (`arm64`, macOS 13+) 安装包（内置虚拟麦克风驱动，采用 ad-hoc 签名未公证）。
- **`SHA256SUMS.txt`**：上述全部文件的 SHA-256 校验值。

> **macOS 安装提示（无 Apple Developer ID 证书公证）**：
> - 下载 `.pkg` 后若双击被 Gatekeeper 拦截，可右键点击 `.pkg` →「打开」，或在终端执行：
>   ```bash
>   sudo installer -pkg CrossDesk-macos-arm64-amf-fix.pkg -target /
>   sudo xattr -rd com.apple.quarantine /Applications/CrossDesk.app
>   ```
> - 由于 ad-hoc 签名每次重新编译的签名哈希不同，升级版本后如“屏幕录制”或“辅助功能”权限失效，请在「系统设置 → 隐私与安全性」中删掉旧条目并重新授权。

### 4. 构建环境说明

- **Windows x64**：固定使用 `windows-2022`（VS 2022 / MSVC 19.4x，避免 `windows-latest` 的 MSVC 19.52+ 编译 `dav1d 1.4.3` 触发 `C7780`），搭配 `xmake 3.1.1`、AMD AMF SDK `v1.4.35`（`--AMD_AMF_SDK_DIR`）、CUDA `12.6.3`（`--USE_CUDA=true`）及官方 `pkg.ps1` / NSIS 打包脚本。
- **macOS arm64**：与上游官方保持一致，使用 `macos-26`、`xmake 3.1.1`、`--USE_CUDA=false`、动态读取上游 `pkg_arm64.sh` 中的 `MACOS_MIN_VERSION` 作为 `MACOSX_DEPLOYMENT_TARGET`（`v1.7.13+` 为 `13.0`），并执行官方 `pkg_arm64.sh` + `verify_app.sh` 校验流程。

---

## 客户端「画面质量」码率控制对照表（全程锁定原生分辨率）

CrossDesk `v1.7.13-1` 起已移除「画面偏好」选项，仅保留「画面质量（高 / 中 / 低）」。本构建已将「画面质量」改造为**原生分辨率下的纯码率 + 动态 QP 档位控制**，冷启动、中继、高 RTT 及弱网波动均不会缩小被控端原生分辨率：

在 `60fps` 下各档位对应的码率上限与 AMD AMF HEVC 动态 `MAX_QP_I / P` 如下（调为 `30fps` 时码率自动减半）：

| 画面质量 | 码率倍率 | 720p 上限 | 1080p 上限 | 2K 上限 | 4K 上限 | AMF HEVC `MAX_QP_I / P` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **高 (High)** | `1.00x` | `6.0 Mbps` | `12.0 Mbps` | `24.0 Mbps` | `48.0 Mbps` | `32 / 35` |
| **中 (Medium)** | `0.55x` | `3.3 Mbps` | `6.6 Mbps` | `13.2 Mbps` | `26.4 Mbps` | `34 / 40` |
| **低 (Low)** | `0.30x` | `1.8 Mbps` | `3.6 Mbps` | `7.2 Mbps` | `14.4 Mbps` | `36 / 45` |

---

## 致谢与协议

- 上游主程序：[kunkundi/crossdesk](https://github.com/kunkundi/crossdesk)（GNU GPL v3）
- 上游媒体引擎：[kunkundi/minirtc](https://github.com/kunkundi/minirtc)（GNU LGPL v3）
- AMD AMF SDK：[GPUOpen-LibrariesAndSDKs/AMF](https://github.com/GPUOpen-LibrariesAndSDKs/AMF)（MIT）
