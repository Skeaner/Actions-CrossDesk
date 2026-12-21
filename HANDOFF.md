# Actions-CrossDesk 项目上下文与操作记录（新会话交接文档）

> **用途**：下次开启新会话维护或适配新版 CrossDesk / MiniRTC 时，直接附上本文件即可快速恢复完整项目背景、架构约束、全部 10 项补丁细节与历史踩坑经验。

---

## 1. 项目核心目标与用户约定

本仓库在不 Fork 上游的前提下，通过 GitHub Actions 自动拉取上游 [kunkundi/crossdesk](https://github.com/kunkundi/crossdesk) 及其媒体子模块 [kunkundi/minirtc](https://github.com/kunkundi/minirtc)，自动对 MiniRTC C++ 源码打补丁，按官方工具链编译并发布：

1. **核心修复目标**：
   - 修复 AMD 显卡使用原生 **AMD AMF H.265** 远程桌面时，桌面静止 1 秒后回退 WMF 导致的静态画面模糊及 500~850 kbps 低码率锁死问题；
   - 优化高分辨率下的码率上限并按「画面质量」档位精准控码率；
   - **全路径锁定被控端原生分辨率**，任何「画面质量」切换、冷启动、中继路径、高 RTT、IDR 超字节预算或弱网波动均不缩小桌面分辨率。
2. **构建与发布约束（已定稿，除非明确要求否则不要改动）**：
   - **不新增额外的码率配置工作流输入项**（保持 workflow inputs 简洁）；
   - **Windows x64**：同时构建安装版（`CrossDesk-windows-x64-amf-fix-setup.exe`）和免安装便携版（`CrossDesk-windows-x64-amf-fix-portable.zip`）；
   - **macOS**：仅构建 Apple Silicon `arm64` 的 `.pkg` 安装包（`CrossDesk-macos-arm64-amf-fix.pkg`），不构建 x64，不打包 `.app.zip`；
   - **自动追更与基线固化**：每 6 小时检测上游 `kunkundi/crossdesk` 正式桌面端 Release（`cron: "15 */6 * * *"`），自动解析上游 Release 对应的 CrossDesk commit 与该 Release 仓库内 `deps/submodules/minirtc` **实际锁定的子模块 commit**，并行构建双平台；双端构建全部成功后，在 `watch-upstream-release.yml` 的 `publish-release` 中自动运行 `scripts/update_baseline.py` 回写 `upstream-baseline.json` / `HANDOFF.md` / `README.md` 并提交到默认分支，在该已验证提交上打 `<upstream_tag>-amf-fix` Annotated Git Tag 并发布统一 GitHub Release（带 `SHA256SUMS.txt`）；
   - **免输入与单版本适配**：所有构建流运行均无需手动输入版本号或 commit ID（单平台手动触发也会自动解析最新上游 Release，但不修改默认分支基线/Tag）；`scripts/patch_minirtc.py` 不再维护全历史版本兼容分支，仅精准适配当前最新上游版本，历史适配版本由本仓库 Git Tag 永久固化。

---

## 2. 当前已验证的上游基线

| 组件 | 仓库 | 默认基线 / 版本 |
| :--- | :--- | :--- |
| **CrossDesk** | `kunkundi/crossdesk` | `0fb3dc99f1ac5d9f665a0e192d2375912cec385a`（对应 `v1.7.13-4-20261221`） |
| **MiniRTC** | `kunkundi/minirtc` | `c21198257bff6e130f572de8a326f3860ba0b75c`（子模块锁定） |
| **AMD AMF SDK** | `GPUOpen-LibrariesAndSDKs/AMF` | `ba07d1b3c7c7ee0d846125cffc1d6d78a020c45a`（`v1.4.35`） |
| **CUDA（Win）** | Xmake 官方包 | `12.6.3` |
| **Xmake** | `xmake-io/github-action-setup-xmake` | `3.1.1` |

> 上表中的 CrossDesk / MiniRTC commit 由 `watch-upstream-release.yml` 在双端构建通过后通过 `scripts/update_baseline.py` 自动回写提交并打 `<upstream_tag>-amf-fix` Tag；`scripts/patch_minirtc.py` 仅精准针对当前最新上游子模块版本（当前已适配至 `v1.7.13-4-20261221` / `CrossDesk 0fb3dc99` / `MiniRTC c2119825`），未命中任意锚点时强制 `sys.exit(1)`（Fail-Fast），绝不静默跳过。

---

## 3. 仓库文件清单与职责

| 文件路径 | 职责说明 |
| :--- | :--- |
| `.github/workflows/build-windows-x64.yml` | Windows x64 构建流（`windows-2022`、免输入自动解析最新上游 Release、AMF SDK v1.4.35、CUDA 12.6.3、NSIS `.exe` + Portable `.zip`、Artifacts + Release，同时支持 `workflow_dispatch` 与 `workflow_call`） |
| `.github/workflows/build-macos-arm64.yml` | macOS `arm64` 构建流（`macos-26`、免输入自动解析最新上游 Release、动态读取上游 `pkg_arm64.sh` 的 `MACOS_MIN_VERSION`、`.pkg` + `verify_app.sh` 校验、Artifacts + Release，同时支持 `workflow_dispatch` 与 `workflow_call`） |
| `.github/workflows/watch-upstream-release.yml` | 每 6 小时自动检测上游新 Release；无状态去重（检查本仓库 `<upstream_tag>-amf-fix` Release 是否已存在）；并行调用上述两个构建流（`publish_release: false`），双端成功后在 `publish-release` 中自动回写基线 commit、推送默认分支、打 `<upstream_tag>-amf-fix` Tag 并统一发布 Release |
| `upstream-baseline.json` | 最近一次双端构建验证通过的上游版本与 CrossDesk / MiniRTC 子模块 commit ID 记录（由 `watch-upstream-release.yml` 自动回写） |
| `scripts/check_upstream_release.py` | 过滤 `draft`、`prerelease`、`latest` 及 `ios-v*` / `android-v*` / `cli-v*` / `mcp-v*`，解析上游桌面端 Release commit 与 `deps/submodules/minirtc` 锁定子模块 commit（支持 `--resolve-only` 供单平台构建自动调用） |
| `scripts/update_baseline.py` | 双端构建成功后回写 `upstream-baseline.json`、`HANDOFF.md` 与 `README.md` 中的上游基线 commit ID |
| `scripts/patch_minirtc.py` | MiniRTC C++ 源码自动打补丁、锚点后置校验与 `git diff` 输出脚本（10 项补丁，仅精准适配当前最新上游版本） |
| `scripts/patch_crossdesk_macos.py` | CrossDesk macOS `ScreenCaptureKit` 空 `dirtyRects` 静态去重补丁脚本（仅 macOS 构建流执行） |
| `scripts/patch_crossdesk_lan_presence.py` | CrossDesk IP 直连（LAN）设备实时在线状态监测补丁脚本（Windows x64 与 macOS arm64 双端构建流均执行） |
| `README.md` | 面向使用者的项目说明、使用方法、产物说明与「画面质量」码率对照表 |
| `HANDOFF.md` | 本文件（新会话交接记录） |

---

## 4. `scripts/patch_minirtc.py` 全部 10 项补丁明细

### 补丁 1：`src/media/video/encode/wmf/windows_capture_encoder.cpp`
- **目的**：阻止桌面静止 1 秒后从零拷贝 AMD AMF 回退到 WMF。
- **修改**：在触发 `"No D3D11 NV12 capture texture for one second; restoring the default {} encoder"` 的条件中增加 `!using_amf_ && config_.video_content_type != <ScreenContent>`（自动兼容 `MiniRtcVideoContentType::ScreenContent` 与 `MiniRtcVideoContentTypeScreenContent`）。

### 补丁 2：`src/media/video/encode/wmf/wmf_video_encoder.cpp`
- **目的**：修复兜底 WMF `AMDh265Encoder` 静态画质差与初始低码率锁死。
- **修改**：
  - 通用匹配 Intel Quick Sync 的 `if (applied_tuning && quick_sync_desktop_) { ... }` 分支（不写死其内部数值，兼容上游将其从 `100/75:50` 改为 `70/50`），追加 `else if (applied_tuning && screen_content) { quality_vs_speed = 60; }` 并为 `*applied_tuning = true` 补充非空指针防护；
  - 在 `ConfigureBufferControl("before_types", false)` 后检测 `CODECAPI_AVEncCommonMeanBitRate` 是否可动态修改以及 `burst_control_.writes_enabled()` / `dynamic_state()`，若不可动态调节则为 `config_.init_bitrate` / `opening_bitrate_` 设置 `6 Mbps` 保底下限（受 `config_.max_bitrate` 约束）。

### 补丁 3：`src/media/video/encode/amf/amf_video_encoder.cpp`
- **目的**：兼顾 AMD AMF H.265 静态桌面锐利度、中/低画质码率硬上限约束与静止转滚动防首秒脉冲。
- **修改**：
  - `H.265 + ScreenContent` 下优先启用 `AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR`（失败自动回退 CBR）；
  - `AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE` 收紧至 **`1.05x bitrate`**（受 `config_.max_bitrate` 约束且保证 `>= bitrate`），在 `Configure` 与 `SetTargetBitrate` 实时同步；
  - 静态 `AMF_VIDEO_ENCODER_HEVC_VBV_BUFFER_SIZE` 收紧至约 **`200 ms`**（`std::clamp<int64_t>(bitrate / 5, 500'000, 10'000'000)`），并配合动态 **`AMF_VIDEO_ENCODER_HEVC_MAX_AU_SIZE`**（`std::clamp<int64_t>(bitrate / 5, 400'000, 10'000'000)`，在 `Configure` 与 `SetTargetBitrate` 同步更新，弥补静态 VBV 切画质后无法缩小的限制）；
  - 开启 `AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD = using_vbr_lat`，关闭 `AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ`；
  - 补齐 `PrefersAdmissionFrameRate() const override { return true; }`（自动检测 `media_codec.h` 是否存在该虚函数）并在 `SetInputFrameRate` 中施加 `≥30 fps` 下限，消除静止 1 fps 切回滚动时的首秒 60× 帧预算爆发；
  - 新增 `ApplyHevcScreenQp`：在 `Configure` 与每次 `SetTargetBitrate` 按当前码率像素密度 `ratio = bitrate / (pixels * 5.8)` 动态设置 `MAX_QP_I / MAX_QP_P`：
    - `ratio >= 0.75`（高画质）：`32 / 35`
    - `0.45 <= ratio < 0.75`（中画质）：`34 / 40`
    - `ratio < 0.45`（低画质）：`36 / 45`

### 补丁 4：`src/media/resolution_adapter/video_bitrate.cpp`
- **目的**：下调高分辨率 60fps 基准码率并禁止「画面质量」缩放分辨率。
- **修改**：
  - 60fps 基准档位改为：`720p = 4.8 / 6M`、`1080p = 9.6 / 12M`、`2K = 19.2 / 24M`、`4K = 38.4 / 48M`；
  - `MaxPixels` 直接 `(void)quality; return kMaxVideoPixels;`。

### 补丁 5：`src/media/resolution_adapter/resolution_adapter.cpp`
- **目的**：适配 CrossDesk `v1.7.13+` 移除「画面偏好」并强制 `Balanced` 的改动，彻底由「画面质量」控码率且全路径不降分辨。
- **修改**：
  - 注入 `ScreenQualityBitrateScale`：**`高 (High) = 1.00x`、`中 (Medium) = 0.55x`、`低 (Low) = 0.30x`**；
  - `MaxMediaBitrate`、`ScreenMotionBudget`、`GetBitrateLimits` 统一按 `ScreenQualityBitrateScale` 缩放；
  - `GetStartupResolution` 与 `GetResolution` 在 `ScreenContent` 下保留原生分辨率；
  - `GetNextLowerResolution` 在 `ScreenContent` 下直接 `return {-1, -1};`，阻止编码耗时与带宽波动触发的逐级降分辨率。

### 补丁 6：`src/transport/desktop_startup.h`
- **目的**：封堵冷启动 300 kbps / 中继 / 高 RTT 强压 `270p/360p/540p` 路径。
- **修改**：
  - `DesktopStartup::InitialPixelLimit` 固定返回 `0`（带 `(void)` 消除未使用参数警告）；
  - `DesktopStartup::StepDown(int current_limit)` 禁止写入 `pixel_limit`，仅递增 `retries` 并清除 `retry`。

### 补丁 7：`src/transport/ice_transport_controller.cpp`
- **目的**：禁用 `Balanced` 模式下的桌面自适应降分辨率路径（刷新前、HEVC 重试、冷启动与超限 IDR）。
- **修改**：`AdaptsDesktopResolution` 固定返回 `false`（带 `(void)config;`）。

### 补丁 8：`src/media/video/encode/encoder_input_timing.h`
- **目的**：防止 Windows AMF / WMF 在桌面静止数秒后因输入 PTS 跳变排空硬件 VBV 漏桶。
- **修改**：将 `EncoderSampleClock::Next()` 相邻帧 PTS 增量封顶为 `167 ms`（`167'000` µs），不影响输出 `EncodedFrame` 的真实采集时间戳。

### 补丁 9：`src/media/video/encode/video_toolbox/video_toolbox_encoder.mm`
- **目的**：彻底压制 Apple Silicon macOS VideoToolbox HEVC 滚屏码率冲高，同时消除起动瞬间 1–2 秒 QP 过冲模糊（刻意**不启用**会注入静止填充字节的严格 `ConstantBitRate`）。
- **修改**：
  - 自动补充 `#include <cmath>`（供 `std::log2` / `std::lround` 使用）；
  - 在 `ResetEncodeResolution` 中对 `hevc_ + low_latency` 桌面流从第 0 帧起全程启用 `kVTEncodeFrameOptionKey_BaseFrameQP`（并解除 `narrow` 极低码率门控，避免 `MinAllowedFrameQP` / `DataRateLimits` 被 Apple 低延迟固件忽略）；
  - 升级 `NextFrameQp` 为**解耦 `(encoded_qp, bytes)` R-Q 均衡估算 + 有界比例漏桶闭环**：
    - `FrameCallbackContext` 记录该帧实际使用的 `encoded_qp`（精确兼容上游 `raw_frame.IsDetailRepeat()` 的 `target - 2` 细节补帧）与真实 `captured_timestamp`，`HandleEncodedSampleBuffer` 通过单原子 `last_delta_feedback_` 无锁回传 `(completed_qp, completed_bytes)`（IDR 帧不污染 P 帧 R-Q 估算且对漏桶仅半权重计入）；
    - 按 `implied_qp = completed_qp + slope * log2(completed_bytes / budget)`（上行 `slope=5.0`、下行 `slope=6.0`）直接估算当前场景真实均衡 `base_qp_`，彻底消除异步在途帧重复累加与漏桶双积分风车效应（不再把起动首帧砸到 QP 47–51）；
    - 漏桶仅作为**无积分、有界比例惩罚**叠加到输出 QP（`bucket_ratio > 2.0` 时 `min(3.5, 1.5 * log2(bucket_ratio / 2.0))`，绝不累加进 `base_qp_`），且 `implied_qp` 天然抵消该惩罚，桶泄空后画质瞬时恢复，同时过冲/停止运动时按比例快速回落（不再受 `-1 QP / 3 帧` 与 `0.75` 死区拖慢 1–2 秒）；
    - 追踪平滑实际采集帧率 `active_fps_`（范围 `[min(30, max_fps_), max_fps_]`，快升慢降），在 macOS SCK 实际输出 30–40 fps 时充分利用全部目标码率（比锁死 60 fps 预算多 ~5 QP 清晰度），静态 QP 下限保持 `floor = 28..32`；
  - 引入单调编码时间轴 `encoder_pts_us_`，将相邻帧间隔封顶为 `167 ms` 并在非 `IsDetailRepeat()` 帧传入 `frame_duration` 给 `VTCompressionSessionEncodeFrame`（保留 `IsDetailRepeat()` 的 `1/15s` 时长提示）；
  - `SetInputFrameRate` 增加 `std::min(30, max_fps_)` 下限（对齐 NVENC）；
  - 移除 `limit_desktop_refresh_` 对 `MaintainResolution` 的过时门控，使其在 `v1.7.13+` 的 `Balanced` 模式下恢复生效。

### 补丁 11（独立脚本 `scripts/patch_crossdesk_macos.py`）：`crossdesk/apps/desktop/src/platform/macos/screen_capturer/screen_capturer_sck_impl.mm`
- **目的**：过滤 macOS `ScreenCaptureKit` 真正无画面变化时的空/`CGRectZero` 重复帧（与 Windows DXGI 1 fps 静态行为对齐）。
- **修改**：在 `didOutputSampleBuffer` 使用 `CGRectMakeWithDictionaryRepresentation` 解析 `SCStreamFrameInfoDirtyRects` 并检查 `!CGRectIsEmpty(rect)`（同时识别空数组与 `CGRectZero`），在无非空脏区且已收到首帧且非挂起恢复时在 `OnNewCVPixelBuffer` 直接跳过重复帧，交由既有的 `CheckCaptureHealth` 1 fps 保活定时器发送 `idle_image_`（诊断统计降级为 `LOG_DEBUG` 避免刷屏；若 `dirty_rects == nil` 保守放行）。实测若 Mac 上存在 ~34×46 px 级别的状态栏动画/录屏指示图标按 30 Hz 持续重绘，则静态帧率维持 ~30–40 fps 属真实脏区推送（静态码率仅 ~127 kbps）。

### 补丁 12（独立脚本 `scripts/patch_crossdesk_lan_presence.py`）：IP 直连（LAN）实时在线状态监测（Windows & macOS 双端）
- **目的**：修复上游 IP 直连近期连接卡片（`main_window.slint` 硬编码 `connection.lan ||`）与悬浮弹窗永久显示在线的问题，实现对 IP 直连设备与多设备墙（DeskHub）LAN 设备的实时在线监测，且完全兼容所有官方未改版被控端。
- **修改**：
  - 新增 `apps/desktop/src/network/lan/lan_presence_monitor.h` / `.cpp`（由 `apps/desktop/xmake/targets.lua` 通配规则 `network/lan/*.cpp` 自动编入 `target("gui")`，Pimpl 隔离避免 Windows 头文件宏污染）：
    - 独立 `asio::io_context` 单 IO 线程 + 2 线程非阻塞 DNS 解析池（20s 域名缓存合并同域名多端口解析，`.local` 支持 `lan::QueryLocalName` mDNS 回退，双栈 IPv4/IPv6 交替 250ms 错峰探测，单目标 2.5s 总超时，全局最大 6 并发）；
    - 采用 **TCP + TLS 1.3 握手验证自签名证书**（`depth=0`、自签名、SSL Server、`KU_DIGITAL_SIGNATURE`、`CN="CrossDesk LAN"` 或指纹匹配，不依赖 Roughtime 校时），验证后**在 HTTP/WebSocket Upgrade 之前立即断开**，被控端不创建 `lan::Session`、不写日志、不触发 `DeviceAuthLimiter` 密码限流，同时可过滤 FRP 死后端与非 CrossDesk 服务误报；
    - 已连接会话直接标在线；`在线 → 离线` 遇拒连/TLS 失败立即生效，纯超时在 `500ms` 后自动复核一次防抖；窗口最小化/隐藏或切至 ID 模式时自动停探（0 后台流量），恢复可见/切换模式/会话断开时立即触发一轮探测（常驻可见时每 15 秒一轮）；
  - 修改 `gui_runtime.h`、`lan_runtime.cpp`、`gui_application.cpp`：延迟初始化 `lan_presence_`（`unattended_host_` 后台服务不启动线程），在 `BeginShutdown()` 停止并在 `SyncMainWindow()` / `SyncGallery()` / `GalleryAction()` 接入实时状态，保持在线/已连接设备自动置顶排序；
  - 修改 `apps/desktop/src/gui/ui/main_window.slint`：移除卡片 `available` 与悬浮 `DetailPopup` 中的 `connection.lan ||` / `self.recent.lan ||` 硬编码，保留 `LAN` 标识并实时显示 `LAN · 在线`（绿点亮卡）与 `LAN · 离线`（灰点灰卡，仍支持手动点击重试）。

### 当前客户端「画面质量」实效对照表（60fps，30fps 自动减半，全程原生分辨率）

| 画面质量 | 倍率 | 720p 上限 | 1080p 上限 | 2K 上限 | 4K 上限 | AMF HEVC `MAX_QP_I / P` |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **高 (High)** | `1.00x` | `6.0 Mbps` | `12.0 Mbps` | `24.0 Mbps` | `48.0 Mbps` | `32 / 35` |
| **中 (Medium)** | `0.55x` | `3.3 Mbps` | `6.6 Mbps` | `13.2 Mbps` | `26.4 Mbps` | `34 / 40` |
| **低 (Low)** | `0.30x` | `1.8 Mbps` | `3.6 Mbps` | `7.2 Mbps` | `14.4 Mbps` | `36 / 45` |

---

## 5. 历史踩坑与防回归注意事项（维护必读）

1. **Windows MSVC `/WX`（警告视为错误）**：
   - `minirtc/xmake.lua` 开启了 `/WX`，任何注入的 C++ 代码都不能有未使用参数（必须加 `(void)param;`）、未使用局部变量或隐式窄化转换。
2. **Windows Runner 必须固定 `windows-2022`**：
   - `windows-latest` 升级至 MSVC 19.52+ 后编译 `dav1d 1.4.3` 会报 `error C7780: function-like macro '__has_include_next' is not defined`，须与上游一样锁定 `windows-2022`。
3. **PowerShell 调用 `pkg.ps1 -Portable` 的 `$LASTEXITCODE` 陷阱**：
   - 纯 PowerShell 脚本执行后 `$LASTEXITCODE` 可能为 `$null`，判断失败必须写 `if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0)`，绝不能写 `if ($LASTEXITCODE -ne 0)`（否则在 `$null` 时误触发 `exit 0` 跳过后续复制步骤）。
4. **macOS `Minimum macOS version mismatch: plist=13.0 binary=14.0`**：
   - 上游在 `v1.7.13` 将 `pkg_arm64.sh` 中的 `MACOS_MIN_VERSION` 从 `14.0` 降为 `13.0`；`build-macos-arm64.yml` 已改为动态从 `pkg_arm64.sh` 解析该值写入 `MACOSX_DEPLOYMENT_TARGET` 并纳入缓存 key，后续上游再调整版本号时无需手动改 workflow。
5. **CrossDesk `v1.7.13-1` 架构变动**：
   - 上游删除了客户端 UI 中的「画面偏好」选项并硬编码 `Balanced`（`kAutomaticVideoPreference`），且 MiniRTC 默认起播码率改为 `300 kbps`；未来升级若再出现降分辨率现象，优先排查 `desktop_startup.h`、`ice_transport_controller.cpp`（`UsesKeyframeSizeBudget`、`PrepareStartupKeyframe`）与 `resolution_adapter.cpp`（`GetNextLowerResolution`、`GetResolution`）。
6. **「静止→滚动」首秒码率冲高回落的三端关键知识点**：
   - `AMF_VIDEO_ENCODER_HEVC_VBV_BUFFER_SIZE` 在 AMF SDK 中是**静态属性**（`Init()` 后不可改），需在 `Configure()` 设小（~200 ms）并配合动态属性 `AMF_VIDEO_ENCODER_HEVC_MAX_AU_SIZE` 在 `SetTargetBitrate()` 同步收紧；
   - `AmfVideoEncoder` 上游漏写 `PrefersAdmissionFrameRate() = true`，会导致静止 1 fps 期间把 AMF 帧率改成 1 fps；
   - **macOS 端禁止强开 `kVTCompressionPropertyKey_ConstantBitRate`**（静态桌面会注入大量填充字节浪费带宽），且 Apple Silicon `EnableLowLatencyRateControl` 会忽略 `DataRateLimits` 与 `MinAllowedFrameQP`；必须使用 `kVTEncodeFrameOptionKey_BaseFrameQP` **解耦 `(encoded_qp, bytes)` R-Q 均衡闭环 + 有界比例漏桶惩罚**（`floor 28..32`，且别漏了 `#include <cmath>`）：切忌在 `bucket_ratio > 2.5` 时每帧对 `frame_qp_` 累加 `+jump` 或硬拉 `42/47`（会产生双积分风车效应和在途帧重复计数，把滚屏起动瞬间砸到 QP 51 并因 `-1 QP / 3 帧` 拖成 1–2 秒极度模糊）；同时解析 `SCStreamFrameInfoDirtyRects` 的 `CGRectIsEmpty` 过滤 `CGRectZero` 静止帧（注意如果实测 `dirty=293 sample=34x46`，说明是 macOS 本机有 17×23 pt Retina 小图标按 30 Hz 刷新而非采集器误报）；
   - **NVENC AV1** 的 QP 范围是 `0..255` 而非 `0..51`，扩展桌面 VBV / 帧率下限时切勿把 H.264/H.265 的 `maxQP=45/46` 套到 AV1。
7. **上游演进导致 `patch_minirtc.py` 报错时的标准排查流程**：
   - 拉取报错日志中显示的 `CROSSDESK_REF` 及其子模块 `MINIRTC_REF` 到临时目录，对照 `scripts/patch_minirtc.py` 对应函数的正则锚点检查上游源码改动；
   - 本仓库不再在脚本内背负多版本历史兼容，直接适配最新上游子模块并确认二次运行触发 Fail-Fast（退出码 `1`）；历史版本由仓库对应 `<upstream_tag>-amf-fix` Tag 固化留存。
