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
│   ├── check_upstream_release.py     # 上游 CrossDesk Release 筛选、去重与 MiniRTC 最新 commit 解析脚本
│   └── patch_minirtc.py              # MiniRTC C++ 源码自动补丁与锚点校验脚本
└── README.md                         # 项目说明文档
```

---

## 补丁说明（`scripts/patch_minirtc.py`）

构建过程中脚本会对 `crossdesk/deps/submodules/minirtc/src` 下 5 个核心位置执行精确锚点替换并打印 `git diff`（同时兼容新旧 MiniRTC 枚举命名与文件路径；若任意锚点未匹配或修改校验失败会立即以非零状态退出，避免静默跳过）：

1. **阻止桌面静止 1 秒后回退到 WMF 编码器**（`media/video/encode/wmf/windows_capture_encoder.cpp`）
   - 在 `ScreenContent` 或原生 AMD AMF 模式下跳过 1 秒无新 D3D11 NV12 采集纹理触发的 `RestoreDefault` 回退，保持零拷贝 `AMD AMF (H.265)` 编码器持续工作。
2. **修复兜底 WMF `AMDh265Encoder` 画质与低码率锁死**（`media/video/encode/wmf/wmf_video_encoder.cpp`）
   - 在 `ScreenContent` 模式下将 `CODECAPI_AVEncCommonQualityVsSpeed` 从默认 `0` 提升到 `60`（并保留 Intel Quick Sync 既有策略及空指针防护）。
   - 当检测到 MFT 不支持动态修改码率或缓冲（`IsModifiable != S_OK` / `writes_enabled=false` / `dynamic_capability` 不可用）时，为初始目标码率 `initial_bps` 设置 `6 Mbps` 保底下限（受 `max_bitrate` 约束），避免被锁死在 500~850 kbps。
3. **优化原生 AMD AMF HEVC 静态画质与峰值控制**（`media/video/encode/amf/amf_video_encoder.cpp`）
   - 在 `H.265 + ScreenContent` 模式下优先使用 `AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR`（失败自动回退 CBR），并将 `AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE` 动态峰值超调从 `1.5x` 收紧至 `1.2x`。
   - 按「画面偏好」动态设置最大 QP：画质优先 `MAX_QP_I=32 / MAX_QP_P=34`、均衡 `34 / 38`、流畅优先 `36 / 42`。
   - 关闭 `AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ` 与严格 `AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD`。
4. **下调高分辨率码率上限 & 锁定原生分辨率**（`media/resolution_adapter/video_bitrate.cpp` 或旧版 `api/screen_bitrate.h` + `media/resolution_adapter/resolution_adapter.cpp`）
   - 将 60fps 桌面基准码率上限从原版 `720p=10M / 1080p=20M / 2K=40M / 4K=64M` 调整为 **`720p=6M / 1080p=12M / 2K=24M / 4K=48M`**（推荐值 `4.8M / 9.6M / 19.2M / 38.4M`）。
   - 彻底取消「画面质量（高/中/低）」与「画面偏好（画质优先/均衡/流畅优先）」对桌面分辨率的自动缩放（含冷启动 720p 降分辨率），始终保持被控端原生分辨率，改为按倍率调节目标与上限码率。

---

## 使用方法

### 1. 自动检测上游新 Release（推荐）

工作流 **Watch Upstream CrossDesk Release**（`.github/workflows/watch-upstream-release.yml`）默认 **每 6 小时**（`cron: "15 */6 * * *"`）自动执行一次，也可在 **Actions → Watch Upstream CrossDesk Release → Run workflow** 中手动触发：

- 自动查询上游 `kunkundi/crossdesk` 正式桌面端 Release（自动过滤 `draft`、`prerelease`、滚动 `latest` 标签及 `ios-v*` / `android-v*` / `cli-v*` / `mcp-v*`）；
- 以本仓库是否存在 `<上游ReleaseTag>-amf-fix`（例如 `v1.7.11-20261215-amf-fix`）作为无状态去重依据：已发布时仅跑 5 秒轻量检测即跳过，不消耗 Windows 构建配额；
- 检测到新版本（或手动勾选 `force_build: true`）时，自动解析该上游 Release 对应的 **CrossDesk commit SHA** 以及 `kunkundi/minirtc` 默认分支的 **最新 commit SHA**，并行调用 `build-windows-x64.yml` 与 `build-macos-arm64.yml` 完成双平台构建，最后由 `publish-release` 统一汇总所有产物与 `SHA256SUMS.txt` 发布到同一个 GitHub Release（无需额外配置 PAT）。

### 2. 手动触发单平台构建

在 GitHub 仓库页面进入 **Actions → Build CrossDesk Windows x64** 或 **Build CrossDesk macOS arm64 → Run workflow**，可按需填写以下输入参数：

| 参数 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `crossdesk_ref` | string | `9d5711e147307f017d15ecea99cb42a3d1d8b8ec` | 上游 `kunkundi/crossdesk` 的 commit SHA、Tag 或分支 |
| `minirtc_ref` | string | `42714ba975bd7ae32c0d3996769f45a19f37150a` | 上游 `kunkundi/minirtc` 的 commit SHA、Tag 或分支 |
| `publish_release` | boolean | `true` | 是否自动创建/更新 GitHub Release 并上传附件 |
| `release_tag` | string | *(空)* | 自定义 Release Tag；留空时自动生成 `v<版本>-<日期>-amf-fix` |

> **提示**：工作流需写入 Release，仓库设置需确保 **Settings → Actions → General → Workflow permissions** 允许 `GITHUB_TOKEN` 具有读写权限（或依赖工作流内已声明的 `permissions: contents: write`）。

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
- **macOS arm64**：与上游官方保持一致，使用 `macos-26`、`MACOSX_DEPLOYMENT_TARGET=14.0`、`xmake 3.1.1`、`--USE_CUDA=false` 及官方 `pkg_arm64.sh` + `verify_app.sh` 校验流程。

---

## 客户端「画面质量 / 画面偏好」码率控制对照表（全程不降分辨率）

本构建已将 CrossDesk 客户端原有的「画面质量」与「画面偏好」改造为**原生分辨率下的码率 + QP + 帧率控制**，切换设置时不会缩小 2K/4K 分辨率：

- **画面质量倍率**：高 = `1.00x`、中 = `0.60x`、低 = `0.35x`
- **画面偏好倍率与策略**：
  - 画质优先 = `1.00x`（AMF `MAX_QP 32/34`，弱网降帧保清晰）
  - 均衡 = `0.75x`（AMF `MAX_QP 34/38`，最低保 30fps）
  - 流畅优先 = `0.55x`（AMF `MAX_QP 36/42`，死保目标帧率）

在 `60fps` 下各组合对应的码率上限如下（调为 `30fps` 时自动减半）：

| 画面质量 × 画面偏好 | 720p 上限 | 1080p 上限 | 2K 上限 | 4K 上限 |
| :--- | :---: | :---: | :---: | :---: |
| **高 + 画质优先** (`1.00x`) | `6.0 Mbps` | `12.0 Mbps` | `24.0 Mbps` | `48.0 Mbps` |
| **高 + 均衡** (`0.75x`) | `4.5 Mbps` | `9.0 Mbps` | `18.0 Mbps` | `36.0 Mbps` |
| **高 + 流畅优先** (`0.55x`) | `3.3 Mbps` | `6.6 Mbps` | `13.2 Mbps` | `26.4 Mbps` |
| **中 + 画质优先** (`0.60x`) | `3.6 Mbps` | `7.2 Mbps` | `14.4 Mbps` | `28.8 Mbps` |
| **中 + 均衡** (`0.45x`) | `2.7 Mbps` | `5.4 Mbps` | `10.8 Mbps` | `21.6 Mbps` |
| **中 + 流畅优先** (`0.33x`) | `2.0 Mbps` | `4.0 Mbps` | `7.9 Mbps` | `15.8 Mbps` |
| **低 + 画质优先** (`0.35x`) | `2.1 Mbps` | `4.2 Mbps` | `8.4 Mbps` | `16.8 Mbps` |
| **低 + 均衡** (`0.26x`) | `1.6 Mbps` | `3.2 Mbps` | `6.3 Mbps` | `12.6 Mbps` |
| **低 + 流畅优先** (`0.19x`) | `1.2 Mbps` | `2.3 Mbps` | `4.6 Mbps` | `9.2 Mbps` |

---

## 致谢与协议

- 上游主程序：[kunkundi/crossdesk](https://github.com/kunkundi/crossdesk)（GNU GPL v3）
- 上游媒体引擎：[kunkundi/minirtc](https://github.com/kunkundi/minirtc)（GNU LGPL v3）
- AMD AMF SDK：[GPUOpen-LibrariesAndSDKs/AMF](https://github.com/GPUOpen-LibrariesAndSDKs/AMF)（MIT）
