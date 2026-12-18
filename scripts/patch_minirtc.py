#!/usr/bin/env python3
"""Apply AMD AMF / WMF H.265 quality and native-resolution bitrate patches to MiniRTC.

Usage:
    python scripts/patch_minirtc.py [minirtc_dir]

By default, modifies `crossdesk/deps/submodules/minirtc`.
Exits with status 1 if any required anchor pattern fails to match or
post-patch verification fails.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys


class PatchError(RuntimeError):
    """Raised when a required source anchor cannot be matched safely."""


def read_text_preserve_eol(path: Path) -> tuple[str, str]:
    if not path.is_file():
        raise PatchError(f"Target file not found: {path}")
    raw = path.read_bytes()
    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8").replace("\r\n", "\n")
    return text, eol


def write_text_preserve_eol(path: Path, text: str, eol: str) -> None:
    normalized = text.replace("\r\n", "\n")
    if eol == "\r\n":
        normalized = normalized.replace("\n", "\r\n")
    path.write_bytes(normalized.encode("utf-8"))


def replace_exact_once(
    text: str,
    pattern: str,
    replacement: str,
    *,
    description: str,
    path: Path,
    flags: int = 0,
) -> str:
    matches = list(re.finditer(pattern, text, flags))
    if len(matches) != 1:
        raise PatchError(
            f"[{path}] Patch '{description}' expected exactly 1 match, "
            f"found {len(matches)}."
        )
    match = matches[0]
    return text[: match.start()] + replacement + text[match.end() :]


def assert_contains(text: str, needles: list[str], *, path: Path, description: str) -> None:
    missing = [needle for needle in needles if needle not in text]
    if missing:
        raise PatchError(
            f"[{path}] Post-patch verification failed for '{description}'; "
            f"missing markers: {missing}"
        )


def detect_screen_content_enum(text: str, path: Path) -> str:
    """Detect whether MiniRTC uses C-style or C++ scoped ScreenContent enum naming."""
    if "MiniRtcVideoContentTypeScreenContent" in text:
        return "MiniRtcVideoContentTypeScreenContent"
    if "MiniRtcVideoContentType::ScreenContent" in text:
        return "MiniRtcVideoContentType::ScreenContent"
    raise PatchError(
        f"[{path}] Could not detect ScreenContent enum identifier "
        "(expected MiniRtcVideoContentTypeScreenContent or MiniRtcVideoContentType::ScreenContent)."
    )


def degradation_pref_prefix(screen_content_enum: str) -> str:
    if screen_content_enum == "MiniRtcVideoContentTypeScreenContent":
        return "MiniRtcVideoDegradationPreference"
    return "MiniRtcVideoDegradationPreference::"


def patch_windows_capture_encoder(src_dir: Path) -> Path:
    """Patch 1: Prevent 1s static-desktop fallback from AMD AMF to WMF."""
    path = src_dir / "media/video/encode/wmf/windows_capture_encoder.cpp"
    text, eol = read_text_preserve_eol(path)
    screen_content_enum = detect_screen_content_enum(text, path)

    pattern = (
        r"(?P<indent>[ \t]*)if \(using_capture_adapter_ &&\n"
        r"[ \t]*Clock::now\(\) - last_texture_ >= std::chrono::seconds\(1\)\) \{\n"
        r'[ \t]*LOG_INFO\("No D3D11 NV12 capture texture for one second; '
        r'restoring the default \{\} encoder",\n'
        r"[ \t]*VideoCodecMime\(codec_\)\);\n"
        r"[ \t]*observed_device_\.Reset\(\);\n"
        r"[ \t]*RestoreDefault\(w, h\);\n"
        r"[ \t]*\}"
    )

    match = re.search(pattern, text)
    if not match:
        raise PatchError(
            f"[{path}] Could not locate 1-second D3D11 NV12 fallback block "
            f'("No D3D11 NV12 capture texture for one second; restoring the default {{}} encoder").'
        )
    indent = match.group("indent")
    replacement = (
        f"{indent}// Keep zero-copy AMD AMF / ScreenContent capture-adapter encoders active\n"
        f"{indent}// during static desktop periods instead of falling back to WMF after 1s.\n"
        f"{indent}if (using_capture_adapter_ && !using_amf_ &&\n"
        f"{indent}    config_.video_content_type != {screen_content_enum} &&\n"
        f"{indent}    Clock::now() - last_texture_ >= std::chrono::seconds(1)) {{\n"
        f'{indent}  LOG_INFO("No D3D11 NV12 capture texture for one second; restoring the default {{}} encoder",\n'
        f"{indent}           VideoCodecMime(codec_));\n"
        f"{indent}  observed_device_.Reset();\n"
        f"{indent}  RestoreDefault(w, h);\n"
        f"{indent}}}"
    )

    updated = replace_exact_once(
        text,
        pattern,
        replacement,
        description="disable 1s capture-adapter timeout fallback for AMF/ScreenContent",
        path=path,
    )
    assert_contains(
        updated,
        [
            "using_capture_adapter_ && !using_amf_",
            f"config_.video_content_type != {screen_content_enum}",
        ],
        path=path,
        description="windows_capture_encoder fallback guard",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path} (enum={screen_content_enum})")
    return path


def patch_wmf_video_encoder(src_dir: Path) -> Path:
    """Patch 2: Fix fallback WMF AMDh265Encoder quality_vs_speed and initial_bps floor."""
    path = src_dir / "media/video/encode/wmf/wmf_video_encoder.cpp"
    text, eol = read_text_preserve_eol(path)

    # 2a: Raise CODECAPI_AVEncCommonQualityVsSpeed to 60 in ScreenContent mode
    #     and guard applied_tuning before dereferencing.
    #     Match the Quick Sync block generically so upstream tuning changes
    #     (e.g. 100/75 -> 70/50) or enum naming changes do not break patching.
    qvs_pattern = (
        r"(?P<indent>[ \t]*)ULONG quality_vs_speed = 0;\n"
        r"(?P<qsv_block>[ \t]*if \(applied_tuning && quick_sync_desktop_\) \{\n"
        r"(?:.*?\n)*?"
        r"[ \t]*\})\n"
        r"[ \t]*const auto set_quality_vs_speed = \[&\] \{\n"
        r"[ \t]*const HRESULT result = SetUint\(api_\.Get\(\), CODECAPI_AVEncCommonQualityVsSpeed,\n"
        r"[ \t]*quality_vs_speed\);\n"
        r"[ \t]*if \(quality_vs_speed > 0 && result == S_OK\) \*applied_tuning = true;\n"
        r"[ \t]*return result;\n"
        r"[ \t]*\};"
    )
    qvs_match = re.search(qvs_pattern, text)
    if not qvs_match:
        raise PatchError(
            f"[{path}] Could not locate CODECAPI_AVEncCommonQualityVsSpeed configuration block."
        )
    indent = qvs_match.group("indent")
    qsv_block = qvs_match.group("qsv_block")
    qvs_replacement = (
        f"{indent}ULONG quality_vs_speed = 0;\n"
        f"{qsv_block} else if (applied_tuning && screen_content) {{\n"
        f"{indent}  // Avoid speed=0 ultra-fast quantization on fallback WMF ScreenContent encoders (e.g. AMDh265Encoder).\n"
        f"{indent}  quality_vs_speed = 60;\n"
        f"{indent}}}\n"
        f"{indent}const auto set_quality_vs_speed = [&] {{\n"
        f"{indent}  const HRESULT result = SetUint(api_.Get(), CODECAPI_AVEncCommonQualityVsSpeed,\n"
        f"{indent}                                 quality_vs_speed);\n"
        f"{indent}  if (applied_tuning && quality_vs_speed > 0 && result == S_OK) *applied_tuning = true;\n"
        f"{indent}  return result;\n"
        f"{indent}}};"
    )
    updated = replace_exact_once(
        text,
        qvs_pattern,
        qvs_replacement,
        description="raise WMF ScreenContent quality_vs_speed to 60",
        path=path,
    )

    if 'LOG_INFO("WMF encoder speed: requested={} readback={} set_status=0x{:08x}"' not in updated:
        raise PatchError(
            f"[{path}] Expected 'WMF encoder speed: requested=...' log anchor not found."
        )

    # 2b: Enforce >= 6 Mbps initial target bitrate floor when dynamic bitrate/buffer
    #     updates are unavailable (writes_enabled=false / dynamic_capability unavailable).
    bitrate_anchor_pattern = (
        r'(?P<indent>[ \t]*)ConfigureBufferControl\("before_types", false\);\n\n'
        r"[ \t]*ComPtr<IMFMediaType> output, input;"
    )
    bitrate_match = re.search(bitrate_anchor_pattern, updated)
    if not bitrate_match:
        raise PatchError(
            f"[{path}] Could not locate ConfigureBufferControl(\"before_types\", false) anchor."
        )
    indent2 = bitrate_match.group("indent")
    bitrate_replacement = (
        f'{indent2}ConfigureBufferControl("before_types", false);\n\n'
        f"{indent2}// When a WMF ScreenContent encoder (such as AMDh265Encoder) does not support\n"
        f"{indent2}// dynamic rate/buffer updates, prevent initial_bps from locking at 500-850 kbps.\n"
        f"{indent2}const bool mean_bitrate_modifiable =\n"
        f"{indent2}    api_->IsModifiable(&CODECAPI_AVEncCommonMeanBitRate) == S_OK;\n"
        f"{indent2}const bool dynamic_control_unavailable =\n"
        f"{indent2}    !mean_bitrate_modifiable ||\n"
        f"{indent2}    (!quick_sync_desktop_ &&\n"
        f"{indent2}     (!burst_control_.writes_enabled() ||\n"
        f"{indent2}      burst_control_.dynamic_state() == WmfEncoderBurstControl::DynamicState::Disabled ||\n"
        f"{indent2}      burst_control_.dynamic_state() == WmfEncoderBurstControl::DynamicState::Unavailable));\n"
        f"{indent2}if (screen_content && dynamic_control_unavailable) {{\n"
        f"{indent2}  constexpr int kMinStaticInitialBitrateBps = 6000000;\n"
        f"{indent2}  const int floor_bps = config_.max_bitrate > 0\n"
        f"{indent2}                            ? std::min(config_.max_bitrate, kMinStaticInitialBitrateBps)\n"
        f"{indent2}                            : kMinStaticInitialBitrateBps;\n"
        f"{indent2}  if (config_.init_bitrate < floor_bps) {{\n"
        f'{indent2}    LOG_INFO("WMF encoder raising initial_bps floor: {{}} -> {{}} (max_bitrate={{}}, "\n'
        f'{indent2}             "mean_bitrate_modifiable={{}}, writes_enabled={{}}, dynamic_capability={{}})",\n'
        f"{indent2}             config_.init_bitrate, floor_bps, config_.max_bitrate,\n"
        f"{indent2}             mean_bitrate_modifiable, burst_control_.writes_enabled(),\n"
        f"{indent2}             burst_control_.dynamic_state_name());\n"
        f"{indent2}    config_.init_bitrate = floor_bps;\n"
        f"{indent2}    opening_bitrate_ = floor_bps;\n"
        f"{indent2}  }}\n"
        f"{indent2}}}\n\n"
        f"{indent2}ComPtr<IMFMediaType> output, input;"
    )
    updated = replace_exact_once(
        updated,
        bitrate_anchor_pattern,
        bitrate_replacement,
        description="enforce 6 Mbps initial_bps floor when dynamic bitrate/writes unavailable",
        path=path,
    )

    assert_contains(
        updated,
        [
            "else if (applied_tuning && screen_content)",
            "quality_vs_speed = 60;",
            "kMinStaticInitialBitrateBps = 6000000;",
            "opening_bitrate_ = floor_bps;",
        ],
        path=path,
        description="wmf_video_encoder quality and bitrate floor",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def patch_amf_video_encoder(src_dir: Path) -> Path:
    """Patch 3: Enforce AMF HEVC bitrate cap via VBV/HRD + adaptive QP while keeping static screens sharp."""
    path = src_dir / "media/video/encode/amf/amf_video_encoder.cpp"
    text, eol = read_text_preserve_eol(path)
    screen_content_enum = detect_screen_content_enum(text, path)

    # 3a: Keep AMF HEVC peak bitrate (1.2x cap) and density-based MAX_QP_I/P
    #     synchronized on live SetTargetBitrate updates (High/Medium/Low quality switches).
    set_bitrate_pattern = (
        r"(?P<indent>[ \t]*)int SetTargetBitrate\(int bitrate\) override \{\n"
        r"[ \t]*if \(bitrate <= 0\) return -1;\n"
        r"[ \t]*std::lock_guard lock\(mutex_\);\n"
        r"[ \t]*bitrate = ClampEncoderTargetBitrate\(bitrate, config_\.max_bitrate\);\n"
        r"[ \t]*if \(!component_ \|\| component_->SetProperty\(properties_\.bitrate, amf_int64\(bitrate\)\) != AMF_OK\)\n"
        r"[ \t]*return -1;\n"
        r"[ \t]*config_\.init_bitrate = bitrate;\n"
        r"[ \t]*return 0;\n"
        r"[ \t]*\}"
    )
    sb_match = re.search(set_bitrate_pattern, text)
    if not sb_match:
        raise PatchError(
            f"[{path}] Could not locate AmfVideoEncoder::SetTargetBitrate method."
        )
    sb_indent = sb_match.group("indent")
    set_bitrate_replacement = (
        f"{sb_indent}int SetTargetBitrate(int bitrate) override {{\n"
        f"{sb_indent}  if (bitrate <= 0) return -1;\n"
        f"{sb_indent}  std::lock_guard lock(mutex_);\n"
        f"{sb_indent}  bitrate = ClampEncoderTargetBitrate(bitrate, config_.max_bitrate);\n"
        f"{sb_indent}  if (!component_) return -1;\n"
        f"{sb_indent}  const bool hevc_screen_content =\n"
        f"{sb_indent}      codec_ == VideoCodecType::H265 &&\n"
        f"{sb_indent}      config_.video_content_type == {screen_content_enum};\n"
        f"{sb_indent}  const int64_t raw_peak = static_cast<int64_t>(bitrate) * 120 / 100;\n"
        f"{sb_indent}  const int peak_bitrate = static_cast<int>(\n"
        f"{sb_indent}      config_.max_bitrate > 0\n"
        f"{sb_indent}          ? std::max<int64_t>(bitrate, std::min<int64_t>(raw_peak, static_cast<int64_t>(config_.max_bitrate)))\n"
        f"{sb_indent}          : raw_peak);\n"
        f"{sb_indent}  if (hevc_screen_content && bitrate > config_.init_bitrate) {{\n"
        f"{sb_indent}    component_->SetProperty(AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE, amf_int64(peak_bitrate));\n"
        f"{sb_indent}  }}\n"
        f"{sb_indent}  if (component_->SetProperty(properties_.bitrate, amf_int64(bitrate)) != AMF_OK)\n"
        f"{sb_indent}    return -1;\n"
        f"{sb_indent}  if (hevc_screen_content) {{\n"
        f"{sb_indent}    if (bitrate <= config_.init_bitrate) {{\n"
        f"{sb_indent}      component_->SetProperty(AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE, amf_int64(peak_bitrate));\n"
        f"{sb_indent}    }}\n"
        f"{sb_indent}    if (size_.first > 0 && size_.second > 0) {{\n"
        f"{sb_indent}      ApplyHevcScreenQp(component_, bitrate, size_.first, size_.second);\n"
        f"{sb_indent}    }}\n"
        f"{sb_indent}  }}\n"
        f"{sb_indent}  config_.init_bitrate = bitrate;\n"
        f"{sb_indent}  return 0;\n"
        f"{sb_indent}}}"
    )
    updated = replace_exact_once(
        text,
        set_bitrate_pattern,
        set_bitrate_replacement,
        description="keep AMF HEVC peak bitrate and dynamic QP synchronized on SetTargetBitrate",
        path=path,
    )

    # 3b: Inject ApplyHevcScreenQp helper right before Configure().
    configure_sig_pattern = r"(?P<indent>[ \t]*)bool Configure\(int width, int height, bool fit_initial_size = false\) \{"
    cs_match = re.search(configure_sig_pattern, updated)
    if not cs_match:
        raise PatchError(
            f"[{path}] Could not locate AmfVideoEncoder::Configure signature."
        )
    cs_indent = cs_match.group("indent")
    qp_helper_replacement = (
        f"{cs_indent}void ApplyHevcScreenQp(amf::AMFComponent* component, int bitrate, int width, int height) const {{\n"
        f"{cs_indent}  const int64_t pixels = std::max<int64_t>(1, static_cast<int64_t>(width) * height);\n"
        f"{cs_indent}  // 5.8 bps/pixel at 60 fps matches 1080p~12M, 2K~21.4M, 4K~48M full-tier targets.\n"
        f"{cs_indent}  const double full_tier_bps = static_cast<double>(pixels) * 5.8;\n"
        f"{cs_indent}  const double ratio = full_tier_bps > 0.0 ? static_cast<double>(bitrate) / full_tier_bps : 1.0;\n"
        f"{cs_indent}  amf_int64 max_qp_i = 32;\n"
        f"{cs_indent}  amf_int64 max_qp_p = 35;\n"
        f"{cs_indent}  if (ratio < 0.45) {{\n"
        f"{cs_indent}    max_qp_i = 36;\n"
        f"{cs_indent}    max_qp_p = 45;\n"
        f"{cs_indent}  }} else if (ratio < 0.75) {{\n"
        f"{cs_indent}    max_qp_i = 34;\n"
        f"{cs_indent}    max_qp_p = 40;\n"
        f"{cs_indent}  }}\n"
        f"{cs_indent}  component->SetProperty(AMF_VIDEO_ENCODER_HEVC_MAX_QP_I, max_qp_i);\n"
        f"{cs_indent}  component->SetProperty(AMF_VIDEO_ENCODER_HEVC_MAX_QP_P, max_qp_p);\n"
        f"{cs_indent}}}\n"
        f"\n"
        f"{cs_indent}bool Configure(int width, int height, bool fit_initial_size = false) {{"
    )
    updated = replace_exact_once(
        updated,
        configure_sig_pattern,
        qp_helper_replacement,
        description="add ApplyHevcScreenQp bitrate-density QP helper",
        path=path,
    )

    # 3c: Configure LATENCY_CONSTRAINED_VBR, 1.2x peak cap, 1s VBV buffer + ENFORCE_HRD,
    #     bitrate-density MaxQP, and disable VBAQ for HEVC ScreenContent.
    configure_pattern = (
        r"(?P<indent>[ \t]*)if \(!SetProperty\(component, properties_\.profile, properties_\.profile_value\) \|\|\n"
        r"[ \t]*!SetProperty\(component, properties_\.rate_control, properties_\.cbr\) \|\|\n"
        r"[ \t]*!SetProperty\(component, properties_\.bitrate, amf_int64\(bitrate\)\) \|\|\n"
        r"[ \t]*!SetProperty\(component, properties_\.frame_rate, AMFConstructRate\(fps, 1\)\) \|\|\n"
        r"[ \t]*!SetProperty\(component, properties_\.frame_size, AMFConstructSize\(width, height\)\) \|\|\n"
        r"[ \t]*!SetProperty\(component, properties_\.gop, amf_int64\(gop\)\)\)\n"
        r"[ \t]*return false;\n"
        r"[ \t]*if \(config_\.video_content_type == " + re.escape(screen_content_enum) + r"\)\n"
        r"[ \t]*SetProperty\(component, properties_\.filler_data, false\);"
    )
    cfg_match = re.search(configure_pattern, updated)
    if not cfg_match:
        raise PatchError(
            f"[{path}] Could not locate AmfVideoEncoder::Configure rate-control & ScreenContent block."
        )
    indent = cfg_match.group("indent")
    configure_replacement = (
        f"{indent}const bool hevc_screen_content =\n"
        f"{indent}    codec_ == VideoCodecType::H265 &&\n"
        f"{indent}    config_.video_content_type == {screen_content_enum};\n"
        f"{indent}bool using_vbr_lat = false;\n"
        f"{indent}bool rate_control_ok = false;\n"
        f"{indent}if (hevc_screen_content) {{\n"
        f"{indent}  using_vbr_lat = SetProperty(\n"
        f"{indent}      component, properties_.rate_control,\n"
        f"{indent}      amf_int64(AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR));\n"
        f"{indent}  rate_control_ok = using_vbr_lat ||\n"
        f"{indent}      SetProperty(component, properties_.rate_control, properties_.cbr);\n"
        f"{indent}}} else {{\n"
        f"{indent}  rate_control_ok = SetProperty(component, properties_.rate_control, properties_.cbr);\n"
        f"{indent}}}\n"
        f"{indent}if (!SetProperty(component, properties_.profile, properties_.profile_value) ||\n"
        f"{indent}    !rate_control_ok ||\n"
        f"{indent}    !SetProperty(component, properties_.bitrate, amf_int64(bitrate)) ||\n"
        f"{indent}    !SetProperty(component, properties_.frame_rate, AMFConstructRate(fps, 1)) ||\n"
        f"{indent}    !SetProperty(component, properties_.frame_size, AMFConstructSize(width, height)) ||\n"
        f"{indent}    !SetProperty(component, properties_.gop, amf_int64(gop)))\n"
        f"{indent}  return false;\n"
        f"{indent}if (config_.video_content_type == {screen_content_enum})\n"
        f"{indent}  SetProperty(component, properties_.filler_data, false);\n"
        f"{indent}if (hevc_screen_content) {{\n"
        f"{indent}  // Enforce bitrate ceiling via 1s VBV + HRD in VBR_LAT while keeping static desktop sharp.\n"
        f"{indent}  const int64_t raw_peak = static_cast<int64_t>(bitrate) * 120 / 100;\n"
        f"{indent}  const int peak_bitrate = static_cast<int>(\n"
        f"{indent}      config_.max_bitrate > 0\n"
        f"{indent}          ? std::max<int64_t>(bitrate, std::min<int64_t>(raw_peak, static_cast<int64_t>(config_.max_bitrate)))\n"
        f"{indent}          : raw_peak);\n"
        f"{indent}  const int64_t vbv_bits = std::clamp<int64_t>(bitrate, 2'000'000, 48'000'000);\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE, amf_int64(peak_bitrate));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_VBV_BUFFER_SIZE, amf_int64(vbv_bits));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ, false);\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD, using_vbr_lat);\n"
        f"{indent}  ApplyHevcScreenQp(component, bitrate, width, height);\n"
        f"{indent}}}"
    )
    updated = replace_exact_once(
        updated,
        configure_pattern,
        configure_replacement,
        description="optimize AMF HEVC ScreenContent rate control, VBV/HRD cap, dynamic MaxQP, and VBAQ",
        path=path,
    )

    assert_contains(
        updated,
        [
            f"config_.video_content_type == {screen_content_enum}",
            "AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR",
            "AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE",
            "AMF_VIDEO_ENCODER_HEVC_VBV_BUFFER_SIZE",
            "AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ, false",
            "AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD, using_vbr_lat",
            "ApplyHevcScreenQp(component, bitrate, width, height);",
        ],
        path=path,
        description="amf_video_encoder HEVC ScreenContent tuning",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path} (enum={screen_content_enum})")
    return path


def patch_video_bitrate_tiers(src_dir: Path) -> Path:
    """Patch 4: Set 720p/1080p/2K/4K bitrate caps to 6/12/24/48 Mbps and preserve native resolution across quality levels."""
    new_path = src_dir / "media/resolution_adapter/video_bitrate.cpp"
    legacy_path = src_dir / "api/screen_bitrate.h"
    if new_path.is_file():
        path = new_path
        is_legacy = False
    elif legacy_path.is_file():
        path = legacy_path
        is_legacy = True
    else:
        raise PatchError(
            f"Could not locate bitrate tier source file (checked {new_path} and {legacy_path})."
        )

    text, eol = read_text_preserve_eol(path)

    # 4a: Update 720p / 1080p / 2K / 4K @ 60fps tiers to 4.8/6, 9.6/12, 19.2/24, 38.4/48 Mbps.
    tiers_pattern = (
        r"(?P<indent>[ \t]*)\{1280, 720, 8000, 10000\},[ \t]*\{1920, 1080, 17000, 20000\},\n"
        r"[ \t]*\{2560, 1440, 34000, 40000\},[ \t]*\{3840, 2160, 50000, 64000\},"
    )
    tiers_match = re.search(tiers_pattern, text)
    if not tiers_match:
        raise PatchError(
            f"[{path}] Could not locate 720p/1080p/2K/4K screen bitrate tier entries."
        )
    indent = tiers_match.group("indent")
    tiers_replacement = (
        f"{indent}{{1280, 720, 4800, 6000}},    {{1920, 1080, 9600, 12000}},\n"
        f"{indent}{{2560, 1440, 19200, 24000}}, {{3840, 2160, 38400, 48000}},"
    )
    updated = replace_exact_once(
        text,
        tiers_pattern,
        tiers_replacement,
        description="adjust 720p/1080p/2K/4K bitrate tiers to 6/12/24/48 Mbps ceilings",
        path=path,
    )

    # 4b: Keep full native resolution across High / Medium / Low quality settings.
    if not is_legacy:
        max_pixels_pattern = (
            r"int MaxPixels\(MiniRtcVideoQuality quality\) \{\n"
            r"[ \t]*switch \(quality\) \{\n"
            r"[ \t]*case MiniRtcVideoQualityHigh: return kMaxVideoPixels;\n"
            r"[ \t]*case MiniRtcVideoQualityMedium: return 1920 \* 1080;\n"
            r"[ \t]*default: return 1280 \* 720;\n"
            r"[ \t]*\}\n"
            r"\}"
        )
        max_pixels_replacement = (
            "int MaxPixels(MiniRtcVideoQuality quality) {\n"
            "  // Preserve native resolution across High/Medium/Low quality levels;\n"
            "  // quality adjusts target/max bitrate scaling in ResolutionAdapter instead.\n"
            "  (void)quality;\n"
            "  return kMaxVideoPixels;\n"
            "}"
        )
        expected_return = "return kMaxVideoPixels;"
    else:
        max_pixels_pattern = (
            r"inline int ScreenQualityMaxPixels\(MiniRtcVideoQuality quality\) \{\n"
            r"[ \t]*switch \(quality\) \{\n"
            r"[ \t]*case MiniRtcVideoQualityHigh: return 3840 \* 2160;\n"
            r"[ \t]*case MiniRtcVideoQualityMedium: return 1920 \* 1080;\n"
            r"[ \t]*default: return 1280 \* 720;\n"
            r"[ \t]*\}\n"
            r"\}"
        )
        max_pixels_replacement = (
            "inline int ScreenQualityMaxPixels(MiniRtcVideoQuality quality) {\n"
            "  // Preserve native resolution across High/Medium/Low quality levels;\n"
            "  // quality adjusts target/max bitrate scaling in ResolutionAdapter instead.\n"
            "  (void)quality;\n"
            "  return 3840 * 2160;\n"
            "}"
        )
        expected_return = "return 3840 * 2160;"

    updated = replace_exact_once(
        updated,
        max_pixels_pattern,
        max_pixels_replacement,
        description="preserve native resolution across High/Medium/Low quality presets",
        path=path,
    )

    assert_contains(
        updated,
        [
            "{1280, 720, 4800, 6000}",
            "{1920, 1080, 9600, 12000}",
            "{2560, 1440, 19200, 24000}",
            "{3840, 2160, 38400, 48000}",
            expected_return,
        ],
        path=path,
        description="screen bitrate tiers and MaxPixels native resolution lock",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def patch_resolution_adapter(src_dir: Path) -> Path:
    """Patch 5: Keep native ScreenContent resolution across all paths and scale bitrate purely by Video Quality."""
    path = src_dir / "media/resolution_adapter/resolution_adapter.cpp"
    text, eol = read_text_preserve_eol(path)
    screen_content_enum = detect_screen_content_enum(text, path)
    pref_prefix = degradation_pref_prefix(screen_content_enum)
    uses_video_bitrate_ns = "video_bitrate::ScreenRates" in text

    # 5a: Inject ScreenQualityBitrateScale helper in anonymous namespace.
    #     CrossDesk v1.7.13-1 retired the Video Preference UI and forces Balanced,
    #     so Video Quality (High 1.00x / Medium 0.55x / Low 0.30x) directly drives bitrate.
    helper_anchor_pattern = r"libyuv::FilterMode ScaleFilterForContent\(MiniRtcVideoContentType content_type\) \{"
    helper_replacement = (
        "double ScreenQualityBitrateScale(MiniRtcVideoQuality quality) {\n"
        "  switch (quality) {\n"
        "    case MiniRtcVideoQualityHigh: return 1.00;\n"
        "    case MiniRtcVideoQualityMedium: return 0.55;\n"
        "    default: return 0.30;\n"
        "  }\n"
        "}\n"
        "\n"
        "libyuv::FilterMode ScaleFilterForContent(MiniRtcVideoContentType content_type) {"
    )
    updated = replace_exact_once(
        text,
        helper_anchor_pattern,
        helper_replacement,
        description="add ScreenQualityBitrateScale helper",
        path=path,
    )

    # 5b: Scale MaxMediaBitrate by video quality for ScreenContent (no hidden Balanced discount).
    if uses_video_bitrate_ns:
        max_media_pattern = (
            r"int ResolutionAdapter::MaxMediaBitrate\(int width, int height\) const \{\n"
            r"[ \t]*if \(video_content_type_ != " + re.escape(screen_content_enum) + r"\)\n"
            r"[ \t]*return std::numeric_limits<int>::max\(\);[^\n]*\n"
            r"[ \t]*const int pixels = video_bitrate::EffectivePixels\(video_quality_, width, height\);\n"
            r"[ \t]*return video_bitrate::ScreenRates\(pixels, video_frame_rate_\)\.maximum_bps;\n"
            r"\}"
        )
        max_media_replacement = (
            "int ResolutionAdapter::MaxMediaBitrate(int width, int height) const {\n"
            f"  if (video_content_type_ != {screen_content_enum})\n"
            "    return std::numeric_limits<int>::max();  // Camera uses its transport allocation.\n"
            "  const int pixels = video_bitrate::EffectivePixels(video_quality_, width, height);\n"
            "  const double rate_scale = ScreenQualityBitrateScale(video_quality_);\n"
            "  const int scaled = static_cast<int>(std::lround(\n"
            "      video_bitrate::ScreenRates(pixels, video_frame_rate_).maximum_bps * rate_scale));\n"
            "  return std::max(500'000, scaled);\n"
            "}"
        )
    else:
        max_media_pattern = (
            r"int ResolutionAdapter::MaxMediaBitrate\(int width, int height\) const \{\n"
            r"[ \t]*if \(video_content_type_ != " + re.escape(screen_content_enum) + r"\)\n"
            r"[ \t]*return std::numeric_limits<int>::max\(\);[^\n]*\n"
            r"[ \t]*int pixels = GetMaxPixelsForQuality\(\);\n"
            r"[ \t]*if \(width > 0 && height > 0\)\n"
            r"[ \t]*pixels = static_cast<int>\(std::min<int64_t>\(pixels, int64_t\(width\) \* height\)\);\n"
            r"[ \t]*return ScreenBitratesForPixels\(pixels, video_frame_rate_\)\.maximum_bps;\n"
            r"\}"
        )
        max_media_replacement = (
            "int ResolutionAdapter::MaxMediaBitrate(int width, int height) const {\n"
            f"  if (video_content_type_ != {screen_content_enum})\n"
            "    return std::numeric_limits<int>::max();  // Camera uses its transport allocation.\n"
            "  int pixels = GetMaxPixelsForQuality();\n"
            "  if (width > 0 && height > 0)\n"
            "    pixels = static_cast<int>(std::min<int64_t>(pixels, int64_t(width) * height));\n"
            "  const double rate_scale = ScreenQualityBitrateScale(video_quality_);\n"
            "  const int scaled = static_cast<int>(std::lround(\n"
            "      ScreenBitratesForPixels(pixels, video_frame_rate_).maximum_bps * rate_scale));\n"
            "  return std::max(500'000, scaled);\n"
            "}"
        )
    updated = replace_exact_once(
        updated,
        max_media_pattern,
        max_media_replacement,
        description="scale MaxMediaBitrate by video quality",
        path=path,
    )

    # 5c: Scale ScreenMotionBudget proportionally so frame-rate adaptation stays aligned with quality caps.
    screen_scale_call = "video_bitrate::ScreenScale(fps)" if uses_video_bitrate_ns else "ScreenBitrateScale(fps)"
    motion_budget_pattern = (
        r"int ResolutionAdapter::ScreenMotionBudget\(double recommended_kbps_60, int pixels,\n"
        r"[ \t]*int fps\) const \{\n"
        r"[ \t]*if \(IsHighDetailBalancedHevc\(\)\) \{\n"
        r"[ \t]*const double motion = std::sqrt\(std::max\(60, fps\) / 60\.0\);\n"
        r"[ \t]*return static_cast<int>\(pixels \* 0\.025 \* std::min\(fps, 30\) \* motion\);\n"
        r"[ \t]*\}\n"
        r"[ \t]*const double weight =\n"
        r"[ \t]*video_degradation_preference_ == " + re.escape(pref_prefix) + r"Balanced\n"
        r"[ \t]*\? 0\.8 : 1\.0;\n"
        r"[ \t]*return static_cast<int>\(std::lround\(\n?"
        r"[ \t]*recommended_kbps_60 \* " + re.escape(screen_scale_call) + r" \* weight\)\);\n"
        r"\}"
    )
    motion_budget_replacement = (
        "int ResolutionAdapter::ScreenMotionBudget(double recommended_kbps_60, int pixels,\n"
        "                                          int fps) const {\n"
        "  const double rate_scale = ScreenQualityBitrateScale(video_quality_);\n"
        "  if (IsHighDetailBalancedHevc()) {\n"
        "    const double motion = std::sqrt(std::max(60, fps) / 60.0);\n"
        "    return static_cast<int>(\n"
        "        std::lround(pixels * 0.025 * std::min(fps, 30) * motion * rate_scale));\n"
        "  }\n"
        "  return static_cast<int>(std::lround(\n"
        f"      recommended_kbps_60 * {screen_scale_call} * rate_scale));\n"
        "}"
    )
    updated = replace_exact_once(
        updated,
        motion_budget_pattern,
        motion_budget_replacement,
        description="scale ScreenMotionBudget by video quality",
        path=path,
    )

    # 5d: Scale maximum bitrate in GetBitrateLimits for ScreenContent.
    limits_max_pattern = (
        r"(?P<indent>[ \t]*)required = ScreenMotionBudget\(tier\.recommended_kbps_60, pixels, fps\);\n"
        r"[ \t]*maximum = static_cast<int>\(std::lround\(tier\.maximum_kbps_60 \* scale\)\);"
    )
    lm_match = re.search(limits_max_pattern, updated)
    if not lm_match:
        raise PatchError(
            f"[{path}] Could not locate ScreenContent maximum bitrate calculation in GetBitrateLimits."
        )
    lm_indent = lm_match.group("indent")
    limits_max_replacement = (
        f"{lm_indent}required = ScreenMotionBudget(tier.recommended_kbps_60, pixels, fps);\n"
        f"{lm_indent}maximum = static_cast<int>(std::lround(\n"
        f"{lm_indent}    tier.maximum_kbps_60 * scale * ScreenQualityBitrateScale(video_quality_)));"
    )
    updated = replace_exact_once(
        updated,
        limits_max_pattern,
        limits_max_replacement,
        description="scale GetBitrateLimits maximum bitrate by video quality",
        path=path,
    )

    # 5e: Do not force 720p cold-start downscale for ScreenContent in GetStartupResolution.
    startup_pattern = (
        r"(?P<indent>[ \t]*)const int max_pixels = static_cast<int>\(std::min<int64_t>\(\n"
        r"[ \t]*source_pixels, std::min\(1280 \* 720, GetMaxPixelsForQuality\(\)\)\)\);"
    )
    st_match = re.search(startup_pattern, updated)
    if not st_match:
        raise PatchError(
            f"[{path}] Could not locate 720p startup resolution cap in GetStartupResolution."
        )
    st_indent = st_match.group("indent")
    startup_replacement = (
        f"{st_indent}const int startup_cap =\n"
        f"{st_indent}    video_content_type_ == {screen_content_enum}\n"
        f"{st_indent}        ? GetMaxPixelsForQuality()\n"
        f"{st_indent}        : std::min(1280 * 720, GetMaxPixelsForQuality());\n"
        f"{st_indent}const int max_pixels = static_cast<int>(std::min<int64_t>(\n"
        f"{st_indent}    source_pixels, startup_cap));"
    )
    updated = replace_exact_once(
        updated,
        startup_pattern,
        startup_replacement,
        description="disable 720p startup resolution downscale for ScreenContent",
        path=path,
    )

    # 5f: Keep native resolution across all degradation preferences for ScreenContent in GetResolution.
    get_res_pattern = (
        r"(?P<indent>[ \t]*)int64_t estimated_pixels = max_pixels;\n"
        r"[ \t]*if \(video_degradation_preference_ != " + re.escape(pref_prefix) + r"MaintainResolution\) \{\n"
        r"[ \t]*if \(video_content_type_ == " + re.escape(screen_content_enum) + r"\) \{\n"
        r"(?:.*?\n)*?"
        r"[ \t]*\} else \{\n"
        r"(?P<camera_branch>[ \t]*estimated_pixels = [\s\S]*?;)\n"
        r"[ \t]*\}\n"
        r"[ \t]*estimated_pixels = std::clamp<int64_t>\(estimated_pixels, min_pixels, max_pixels\);\n"
        r"[ \t]*\}"
    )
    gr_match = re.search(get_res_pattern, updated)
    if not gr_match:
        raise PatchError(
            f"[{path}] Could not locate ScreenContent pixel downscale block in GetResolution."
        )
    gr_indent = gr_match.group("indent")
    camera_branch = gr_match.group("camera_branch")
    get_res_replacement = (
        f"{gr_indent}int64_t estimated_pixels = max_pixels;\n"
        f"{gr_indent}// Preserve native desktop resolution across all degradation preferences;\n"
        f"{gr_indent}// video quality controls bitrate scaling and QP instead of downscaling pixels.\n"
        f"{gr_indent}if (video_content_type_ != {screen_content_enum} &&\n"
        f"{gr_indent}    video_degradation_preference_ != {pref_prefix}MaintainResolution) {{\n"
        f"{camera_branch}\n"
        f"{gr_indent}  estimated_pixels = std::clamp<int64_t>(estimated_pixels, min_pixels, max_pixels);\n"
        f"{gr_indent}}}"
    )
    updated = replace_exact_once(
        updated,
        get_res_pattern,
        get_res_replacement,
        description="preserve native ScreenContent resolution in GetResolution",
        path=path,
    )

    # 5g: Block encode-time & bandwidth step-down resolution downgrades in GetNextLowerResolution.
    next_lower_pattern = (
        r"std::pair<int, int> ResolutionAdapter::GetNextLowerResolution\(int current_w,\n"
        r"[ \t]*int current_h,\n"
        r"[ \t]*int source_w,\n"
        r"[ \t]*int source_h\) \{\n"
        r"[ \t]*auto limits = GetBitrateLimits\(\);"
    )
    next_lower_replacement = (
        "std::pair<int, int> ResolutionAdapter::GetNextLowerResolution(int current_w,\n"
        "                                                              int current_h,\n"
        "                                                              int source_w,\n"
        "                                                              int source_h) {\n"
        f"  if (video_content_type_ == {screen_content_enum}) {{\n"
        "    return {-1, -1};\n"
        "  }\n"
        "  auto limits = GetBitrateLimits();"
    )
    updated = replace_exact_once(
        updated,
        next_lower_pattern,
        next_lower_replacement,
        description="disable ScreenContent step-down resolution downgrade in GetNextLowerResolution",
        path=path,
    )

    assert_contains(
        updated,
        [
            "ScreenQualityBitrateScale(MiniRtcVideoQuality quality)",
            "Preserve native desktop resolution across all degradation preferences",
            f"if (video_content_type_ == {screen_content_enum}) {{\n    return {{-1, -1}};",
        ],
        path=path,
        description="resolution_adapter native resolution lock and bitrate scaling",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path} (enum={screen_content_enum})")
    return path


def patch_desktop_startup(src_dir: Path) -> Path | None:
    """Patch 6: Disable v1.7.13 DesktopStartup initial pixel caps (270p/360p/540p)."""
    path = src_dir / "transport/desktop_startup.h"
    if not path.is_file():
        print(f"[INFO] Skipping {path} (not present in this older MiniRTC revision)")
        return None

    text, eol = read_text_preserve_eol(path)
    pattern = (
        r"(?P<indent>[ \t]*)static Limit InitialLimit\(bool relay, int64_t bps, int64_t rtt_ms\) \{\n"
        r"(?:.*?\n)*?"
        r"[ \t]*return \{\};\n"
        r"[ \t]*\}"
    )
    match = re.search(pattern, text)
    if not match:
        raise PatchError(
            f"[{path}] Could not locate DesktopStartup::InitialLimit method."
        )
    indent = match.group("indent")
    replacement = (
        f"{indent}static Limit InitialLimit(bool relay, int64_t bps, int64_t rtt_ms) {{\n"
        f"{indent}  // Preserve native desktop resolution on startup even at 300 kbps / relay / high RTT.\n"
        f"{indent}  (void)relay;\n"
        f"{indent}  (void)bps;\n"
        f"{indent}  (void)rtt_ms;\n"
        f"{indent}  return {{}};\n"
        f"{indent}}}"
    )
    updated = replace_exact_once(
        text,
        pattern,
        replacement,
        description="disable DesktopStartup::InitialLimit pixel cap",
        path=path,
    )

    stepdown_pattern = (
        r"(?P<indent>[ \t]*)void StepDown\(Limit current\) \{\n"
        r"(?:.*?\n)*?"
        r"[ \t]*retry = false;\n"
        r"[ \t]*\}"
    )
    sd_match = re.search(stepdown_pattern, updated)
    if not sd_match:
        raise PatchError(
            f"[{path}] Could not locate DesktopStartup::StepDown method."
        )
    sd_indent = sd_match.group("indent")
    stepdown_replacement = (
        f"{sd_indent}void StepDown(Limit current) {{\n"
        f"{sd_indent}  // Preserve native desktop resolution across startup retries.\n"
        f"{sd_indent}  (void)current;\n"
        f"{sd_indent}  ++retries;\n"
        f"{sd_indent}  retry = false;\n"
        f"{sd_indent}}}"
    )
    updated = replace_exact_once(
        updated,
        stepdown_pattern,
        stepdown_replacement,
        description="disable DesktopStartup::StepDown pixel downscale",
        path=path,
    )
    assert_contains(
        updated,
        [
            "Preserve native desktop resolution on startup",
            "Preserve native desktop resolution across startup retries",
            "(void)relay;",
            "(void)current;",
        ],
        path=path,
        description="desktop_startup native resolution lock",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def patch_ice_transport_controller(src_dir: Path) -> Path:
    """Patch 7: Disable keyframe byte-budget resolution downscaling in Balanced mode."""
    path = src_dir / "transport/ice_transport_controller.cpp"
    text, eol = read_text_preserve_eol(path)
    screen_content_enum = detect_screen_content_enum(text, path)
    pref_prefix = degradation_pref_prefix(screen_content_enum)

    pattern = (
        r"bool UsesKeyframeSizeBudget\(const MediaCodecConfig& config\) \{\n"
        r"[ \t]*return config\.video_content_type == " + re.escape(screen_content_enum) + r" &&\n"
        r"[ \t]*config\.video_degradation_preference !=\n"
        r"[ \t]*" + re.escape(pref_prefix) + r"MaintainResolution;\n"
        r"\}"
    )
    replacement = (
        "bool UsesKeyframeSizeBudget(const MediaCodecConfig& config) {\n"
        "  // Never shrink desktop resolution when a native 2K/4K IDR exceeds a small byte budget.\n"
        "  (void)config;\n"
        "  return false;\n"
        "}"
    )
    updated = replace_exact_once(
        text,
        pattern,
        replacement,
        description="disable keyframe size-budget resolution downscaling",
        path=path,
    )
    assert_contains(
        updated,
        ["Never shrink desktop resolution when a native 2K/4K IDR exceeds a small byte budget", "return false;"],
        path=path,
        description="ice_transport_controller UsesKeyframeSizeBudget disable",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path} (enum={screen_content_enum})")
    return path


def print_git_diff(minirtc_dir: Path) -> None:
    result = subprocess.run(
        ["git", "-c", "safe.directory=*", "-C", str(minirtc_dir), "diff"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise PatchError(
            f"git diff failed in {minirtc_dir} (exit {result.returncode}): {result.stderr.strip()}"
        )
    if not result.stdout.strip():
        raise PatchError(f"git diff in {minirtc_dir} is empty; no changes were recorded.")
    print("\n================ MiniRTC git diff ================\n")
    print(result.stdout)
    print("==================================================\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Patch MiniRTC C++ sources for AMD AMF H.265 static screen clarity and native-resolution bitrate control."
    )
    parser.add_argument(
        "minirtc_dir",
        nargs="?",
        default="crossdesk/deps/submodules/minirtc",
        help="Path to the MiniRTC checkout (default: crossdesk/deps/submodules/minirtc)",
    )
    args = parser.parse_args()

    minirtc_dir = Path(args.minirtc_dir).resolve()
    src_dir = minirtc_dir / "src"
    if not src_dir.is_dir():
        print(f"[ERROR] MiniRTC src directory not found: {src_dir}", file=sys.stderr)
        return 1

    try:
        patch_windows_capture_encoder(src_dir)
        patch_wmf_video_encoder(src_dir)
        patch_amf_video_encoder(src_dir)
        patch_video_bitrate_tiers(src_dir)
        patch_resolution_adapter(src_dir)
        patch_desktop_startup(src_dir)
        patch_ice_transport_controller(src_dir)
        print_git_diff(minirtc_dir)
    except PatchError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print("[SUCCESS] All MiniRTC AMD AMF/WMF & native-resolution bitrate patches applied and verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
