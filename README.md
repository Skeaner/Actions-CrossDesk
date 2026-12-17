# Actions-CrossDesk (Windows x64 AMD AMF H.265 Fix)

本仓库提供一套无需 Fork 上游项目的 GitHub Actions 自动化构建方案：自动拉取上游 [kunkundi/crossdesk](https://github.com/kunkundi/crossdesk) 及其子模块 [kunkundi/minirtc](https://github.com/kunkundi/minirtc) 指定基线源码，应用针对 **AMD AMF H.265 静态画面模糊 / WMF 回退低码率锁死** 的补丁，按照官方 Windows x64 Release 配置完成编译，同时生成 **安装版（`.exe`）** 和 **免安装便携版（`.zip`）**，并自动发布到 GitHub Releases 与 Actions Artifacts。

---

## 目录结构

```text
.
├── .github/workflows/
│   ├── build-windows-x64.yml         # Windows x64 自动构建、双包打包与 Release 发布（支持手动 & workflow_call）
│   └── watch-upstream-release.yml    # 每 6 小时自动检测上游新 Release 并触发构建（同时支持手动执行）
├── scripts/
│   ├── check_upstream_release.py     # 上游 CrossDesk Release 筛选、去重与 MiniRTC 最新 commit 解析脚本
│   └── patch_minirtc.py              # MiniRTC C++ 源码自动补丁与锚点校验脚本
└── README.md                         # 项目说明文档
```

---

## 补丁说明（`scripts/patch_minirtc.py`）

构建过程中脚本会对 `crossdesk/deps/submodules/minirtc/src` 下 3 个文件执行精确锚点替换并打印 `git diff`（若任意锚点未匹配或修改校验失败会立即以非零状态退出，避免静默跳过）：

1. **阻止桌面静止 1 秒后回退到 WMF 编码器**（`media/video/encode/wmf/windows_capture_encoder.cpp`）
   - 在 `ScreenContent` 或原生 AMD AMF 模式下跳过 1 秒无新 D3D11 NV12 采集纹理触发的 `RestoreDefault` 回退，保持零拷贝 `AMD AMF (H.265)` 编码器持续工作。
2. **修复兜底 WMF `AMDh265Encoder` 画质与低码率锁死**（`media/video/encode/wmf/wmf_video_encoder.cpp`）
   - 在 `ScreenContent` 模式下将 `CODECAPI_AVEncCommonQualityVsSpeed` 从默认 `0` 提升到 `60`（并保留 Intel Quick Sync 既有策略及空指针防护）。
   - 当检测到 MFT 不支持动态修改码率或缓冲（`IsModifiable != S_OK` / `writes_enabled=false` / `dynamic_capability` 不可用）时，为初始目标码率 `initial_bps` 设置 `6 Mbps` 保底下限（受 `max_bitrate` 约束），避免被锁死在 500~850 kbps。
3. **优化原生 AMD AMF HEVC 静态画质参数**（`media/video/encode/amf/amf_video_encoder.cpp`）
   - 在 `H.265 + ScreenContent` 模式下优先使用 `AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR`（失败自动回退 CBR），并在 `SetTargetBitrate` 中同步动态更新 `AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE`。
   - 显式限制 `AMF_VIDEO_ENCODER_HEVC_MAX_QP_I = 32`、`AMF_VIDEO_ENCODER_HEVC_MAX_QP_P = 34`。
   - 关闭 `AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ` 与严格 `AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD`。

---

## 使用方法

### 1. 自动检测上游新 Release（推荐）

工作流 **Watch Upstream CrossDesk Release**（`.github/workflows/watch-upstream-release.yml`）默认 **每 6 小时**（`cron: "15 */6 * * *"`）自动执行一次，也可在 **Actions → Watch Upstream CrossDesk Release → Run workflow** 中手动触发：

- 自动查询上游 `kunkundi/crossdesk` 正式桌面端 Release（自动过滤 `draft`、`prerelease`、滚动 `latest` 标签及 `ios-v*` / `android-v*` / `cli-v*` / `mcp-v*`）；
- 以本仓库是否存在 `<上游ReleaseTag>-amf-fix`（例如 `v1.7.11-20261215-amf-fix`）作为无状态去重依据：已发布时仅跑 5 秒轻量检测即跳过，不消耗 Windows 构建配额；
- 检测到新版本（或手动勾选 `force_build: true`）时，自动解析该上游 Release 对应的 **CrossDesk commit SHA** 以及 `kunkundi/minirtc` 默认分支的 **最新 commit SHA**，并通过 `workflow_call` 调用 `build-windows-x64.yml` 完成双包构建与 GitHub Release 发布（无需额外配置 PAT）。

### 2. 手动触发自定义构建

在 GitHub 仓库页面进入 **Actions → Build CrossDesk Windows x64 (AMD AMF H.265 Fix) → Run workflow**，可按需填写以下输入参数：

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
- **`SHA256SUMS.txt`**：上述两个文件的 SHA-256 校验值。

### 4. 构建环境说明

- Runner 与上游官方 Windows 构建一致，固定为 `windows-2022`（VS 2022 / MSVC 19.4x），避免 `windows-latest`（MSVC 19.52+）编译 `dav1d 1.4.3` 时触发 `C7780` 预处理器错误。
- 工具链与依赖与官方 `kunkundi/crossdesk` 保持一致：`xmake 3.1.1`、AMD AMF SDK `v1.4.35`（`--AMD_AMF_SDK_DIR`）、CUDA `12.6.3`（`--USE_CUDA=true`）以及官方 `pkg.ps1` / NSIS 打包脚本。

---

## 高分辨率（2K / 4K）码率偏高说明与调整建议

当前方案为了保证 AMD AMF H.265 静态桌面清晰度，在 2K/4K 高分辨率下码率可能会明显偏高，主要原因有三点：

1. **上游高分辨率预设码率较高**（`minirtc/src/api/screen_bitrate.h`）：
   - `1080p @ 60fps`：推荐 `17 Mbps` / 上限 `20 Mbps`
   - `2K (2560x1440) @ 60fps`：推荐 `34 Mbps` / 上限 `40 Mbps`
   - `4K (3840x2160) @ 60fps`：推荐 `50 Mbps` / 上限 `64 Mbps`
2. **AMF 补丁中 `MAX_QP_I=32 / MAX_QP_P=34` + `ENFORCE_HRD=false`**：在 `LATENCY_CONSTRAINED_VBR` 下关闭 HRD 后，QP 上限优先于目标码率，高分辨率动态滚动时会为压低 P 帧 QP 而冲高码率。
3. **峰值码率超调**：`EncoderPeakBitrate()` 允许峰值码率达到目标码率的 `1.5x`。

若后续希望在带宽受限环境下降低高分辨率码率，可按需采取以下方式：
- **不改代码直接调节**：在 CrossDesk 客户端中适当降低目标帧率（如 `60fps → 30fps`，码率大致减半），或将画面质量从「高（最高 4K）」调为「中（最高 1080p）」。
- **微调补丁后重新编译**：编辑 `scripts/patch_minirtc.py` 中 `patch_amf_video_encoder` 的参数：
  - 适当放宽动态帧 QP 上限（例如保持 `AMF_VIDEO_ENCODER_HEVC_MAX_QP_I = 34`，将 `AMF_VIDEO_ENCODER_HEVC_MAX_QP_P` 提高到 `38~40`），可在保证静态文字清晰的同时明显降低动态码率；
  - 若需要硬性控码，可将 `AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD` 设为 `true`，或在 `Configure` / `SetTargetBitrate` 中对 `bitrate` 和 `peak_bitrate` 设置自定义上限（例如 `16000000` bps）。

---

## 致谢与协议

- 上游主程序：[kunkundi/crossdesk](https://github.com/kunkundi/crossdesk)（GNU GPL v3）
- 上游媒体引擎：[kunkundi/minirtc](https://github.com/kunkundi/minirtc)（GNU LGPL v3）
- AMD AMF SDK：[GPUOpen-LibrariesAndSDKs/AMF](https://github.com/GPUOpen-LibrariesAndSDKs/AMF)（MIT）
