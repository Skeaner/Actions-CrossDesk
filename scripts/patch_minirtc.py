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
    """Patch 3: Enforce AMF HEVC bitrate cap via 200ms VBV + dynamic MAX_AU_SIZE + adaptive QP + admission FPS."""
    path = src_dir / "media/video/encode/amf/amf_video_encoder.cpp"
    text, eol = read_text_preserve_eol(path)
    screen_content_enum = detect_screen_content_enum(text, path)

    media_codec_h = src_dir / "media/media_codec.h"
    has_prefers_admission_fps = (
        media_codec_h.is_file()
        and "PrefersAdmissionFrameRate" in media_codec_h.read_text(encoding="utf-8", errors="replace")
    )

    # 3a: Keep AMF HEVC peak bitrate (1.05x cap), dynamic MAX_AU_SIZE (200ms),
    #     and density-based MAX_QP_I/P synchronized on live SetTargetBitrate updates.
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
        f"{sb_indent}  const int64_t raw_peak = static_cast<int64_t>(bitrate) * 105 / 100;\n"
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
        f"{sb_indent}    const int64_t max_au_bits = std::clamp<int64_t>(bitrate / 5, 400'000, 10'000'000);\n"
        f"{sb_indent}    component_->SetProperty(AMF_VIDEO_ENCODER_HEVC_MAX_AU_SIZE, amf_int64(max_au_bits));\n"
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
        description="keep AMF HEVC peak bitrate, MAX_AU_SIZE, and dynamic QP synchronized on SetTargetBitrate",
        path=path,
    )

    # 3a2: Prevent static 1 fps idle measurement from dropping AMF's rate-control FPS
    #      (which gave each frame 1 full second of bits when scrolling resumed).
    input_fps_pattern = (
        r"(?P<indent>[ \t]*)int SetInputFrameRate\(int fps\) override \{\n"
        r"[ \t]*if \(fps <= 0 \|\| fps > 240\) return -1;\n"
        r"[ \t]*std::lock_guard lock\(mutex_\);\n"
        r"[ \t]*return ChangeFrameRate\(fps\);\n"
        r"[ \t]*\}\n\n"
        r"[ \t]*bool SupportsInputFrameRateUpdates\(\) const override \{ return true; \}"
    )
    ifps_match = re.search(input_fps_pattern, updated)
    if not ifps_match:
        raise PatchError(
            f"[{path}] Could not locate AmfVideoEncoder::SetInputFrameRate / SupportsInputFrameRateUpdates."
        )
    ifps_indent = ifps_match.group("indent")
    prefers_line = (
        f"\n{ifps_indent}bool PrefersAdmissionFrameRate() const override {{ return true; }}"
        if has_prefers_admission_fps
        else ""
    )
    input_fps_replacement = (
        f"{ifps_indent}int SetInputFrameRate(int fps) override {{\n"
        f"{ifps_indent}  if (fps <= 0 || fps > 240) return -1;\n"
        f"{ifps_indent}  std::lock_guard lock(mutex_);\n"
        f"{ifps_indent}  if (config_.video_content_type == {screen_content_enum}) {{\n"
        f"{ifps_indent}    fps = std::max(std::min(30, config_.max_frame_rate), fps);\n"
        f"{ifps_indent}  }}\n"
        f"{ifps_indent}  return ChangeFrameRate(fps);\n"
        f"{ifps_indent}}}\n\n"
        f"{ifps_indent}bool SupportsInputFrameRateUpdates() const override {{ return true; }}"
        f"{prefers_line}"
    )
    updated = replace_exact_once(
        updated,
        input_fps_pattern,
        input_fps_replacement,
        description="enable PrefersAdmissionFrameRate and 30fps ScreenContent floor on AMF",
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

    # 3c: Configure LATENCY_CONSTRAINED_VBR, 1.05x peak cap, ~200ms static VBV + dynamic MAX_AU_SIZE
    #     + ENFORCE_HRD, bitrate-density MaxQP, and disable VBAQ for HEVC ScreenContent.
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
        f"{indent}  // Tight ~200ms VBV + dynamic MAX_AU_SIZE + HRD curbs idle-to-scroll bursts while keeping static text sharp.\n"
        f"{indent}  const int64_t raw_peak = static_cast<int64_t>(bitrate) * 105 / 100;\n"
        f"{indent}  const int peak_bitrate = static_cast<int>(\n"
        f"{indent}      config_.max_bitrate > 0\n"
        f"{indent}          ? std::max<int64_t>(bitrate, std::min<int64_t>(raw_peak, static_cast<int64_t>(config_.max_bitrate)))\n"
        f"{indent}          : raw_peak);\n"
        f"{indent}  const int64_t vbv_bits = std::clamp<int64_t>(bitrate / 5, 500'000, 10'000'000);\n"
        f"{indent}  const int64_t max_au_bits = std::clamp<int64_t>(bitrate / 5, 400'000, 10'000'000);\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE, amf_int64(peak_bitrate));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_VBV_BUFFER_SIZE, amf_int64(vbv_bits));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_MAX_AU_SIZE, amf_int64(max_au_bits));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ, false);\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD, using_vbr_lat);\n"
        f"{indent}  ApplyHevcScreenQp(component, bitrate, width, height);\n"
        f"{indent}}}"
    )
    updated = replace_exact_once(
        updated,
        configure_pattern,
        configure_replacement,
        description="optimize AMF HEVC ScreenContent rate control, 200ms VBV, MAX_AU_SIZE, HRD, dynamic MaxQP, and VBAQ",
        path=path,
    )

    expected_amf = [
        f"config_.video_content_type == {screen_content_enum}",
        "AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR",
        "AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE",
        "AMF_VIDEO_ENCODER_HEVC_VBV_BUFFER_SIZE",
        "AMF_VIDEO_ENCODER_HEVC_MAX_AU_SIZE",
        "AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ, false",
        "AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD, using_vbr_lat",
        "ApplyHevcScreenQp(component, bitrate, width, height);",
    ]
    if has_prefers_admission_fps:
        expected_amf.append("bool PrefersAdmissionFrameRate() const override { return true; }")
    assert_contains(
        updated,
        expected_amf,
        path=path,
        description="amf_video_encoder HEVC ScreenContent tuning",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path} (enum={screen_content_enum}, prefers_admission_fps={has_prefers_admission_fps})")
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


def patch_encoder_sample_clock(src_dir: Path) -> Path | None:
    """Patch 8: Clamp multi-second idle PTS gaps in EncoderSampleClock (AMD AMF & WMF) to 167 ms."""
    path = src_dir / "media/video/encode/encoder_input_timing.h"
    if not path.is_file():
        print(f"[INFO] Skipping {path} (not present in this MiniRTC revision)")
        return None

    text, eol = read_text_preserve_eol(path)
    if "class EncoderSampleClock" not in text:
        print(f"[INFO] Skipping {path} (EncoderSampleClock not present)")
        return None

    pattern = (
        r"(?P<indent>[ \t]*)time_100ns_ \+=\n"
        r"[ \t]*has_capture == last_had_capture_ && source_us > \*last_source_us_\n"
        r"[ \t]*\? \(source_us - \*last_source_us_\) \* 10\n"
        r"[ \t]*: last_duration_100ns_;"
    )
    match = re.search(pattern, text)
    if not match:
        raise PatchError(
            f"[{path}] Could not locate EncoderSampleClock::Next time_100ns_ advance block."
        )
    indent = match.group("indent")
    replacement = (
        f"{indent}// Clamp multi-second static-desktop PTS gaps to 167 ms so AMF/WMF\n"
        f"{indent}// hardware rate controllers do not drain their VBV bucket and burst on scroll.\n"
        f"{indent}const int64_t delta_100ns =\n"
        f"{indent}    has_capture == last_had_capture_ && source_us > *last_source_us_\n"
        f"{indent}        ? std::min<int64_t>(source_us - *last_source_us_, 167'000) * 10\n"
        f"{indent}        : last_duration_100ns_;\n"
        f"{indent}time_100ns_ += std::max<int64_t>(10'000, delta_100ns);"
    )
    updated = replace_exact_once(
        text,
        pattern,
        replacement,
        description="clamp idle PTS gap in EncoderSampleClock::Next to 167 ms",
        path=path,
    )
    assert_contains(
        updated,
        ["167'000", "time_100ns_ += std::max<int64_t>(10'000, delta_100ns);"],
        path=path,
        description="encoder_input_timing idle PTS gap clamp",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def patch_nvidia_video_encoder(src_dir: Path) -> Path | None:
    """Patch 9: Extend 167ms VBV + PrefersAdmissionFrameRate + 30fps floor to NVENC AV1 ScreenContent."""
    path = src_dir / "media/video/encode/nvcodec/nvidia_video_encoder.cpp"
    if not path.is_file():
        print(f"[INFO] Skipping {path} (not present in this MiniRTC revision)")
        return None

    text, eol = read_text_preserve_eol(path)
    if "ConfigureDesktopBuffer" not in text or "UsesDesktopFrameBudget" not in text:
        print(f"[INFO] Skipping {path} (ConfigureDesktopBuffer not present in this older MiniRTC revision)")
        return None

    screen_content_enum = detect_screen_content_enum(text, path)

    # 9a: Apply ConfigureDesktopBuffer (167ms VBV) to all ScreenContent codecs (including AV1) in InitBackend,
    #     while keeping H.264/H.265 0..51 maxQP strictly gated by UsesDesktopFrameBudget().
    init_buf_pattern = (
        r"(?P<indent>[ \t]*)if \(UsesDesktopFrameBudget\(\)\) \{\n"
        r"(?P<body>(?:[ \t]*//.*\n)*"
        r"[ \t]*encodeConfig\.rcParams\.maxQP\.qpIntra = codec_ == VideoCodecType::H264 \? 44 : 45;\n"
        r"[ \t]*encodeConfig\.rcParams\.maxQP\.qpInterP = max_delta_qp_;\n"
        r"[ \t]*ConfigureDesktopBuffer\(encodeConfig\.rcParams\);\n)"
        r"[ \t]*\}"
    )
    ib_match = re.search(init_buf_pattern, text)
    if not ib_match:
        raise PatchError(
            f"[{path}] Could not locate InitBackend UsesDesktopFrameBudget / ConfigureDesktopBuffer block."
        )
    indent = ib_match.group("indent")
    init_buf_replacement = (
        f"{indent}if (UsesDesktopFrameBudget()) {{\n"
        f"{ib_match.group('body')}"
        f"{indent}}} else if (desktop) {{\n"
        f"{indent}  // Also bound NVENC AV1 desktop VBV (~167 ms) without touching AV1's 0..255 QP range.\n"
        f"{indent}  ConfigureDesktopBuffer(encodeConfig.rcParams);\n"
        f"{indent}}}"
    )
    updated = replace_exact_once(
        text,
        init_buf_pattern,
        init_buf_replacement,
        description="apply 167ms desktop VBV buffer to NVENC AV1 ScreenContent in InitBackend",
        path=path,
    )

    # 9b: Apply ConfigureDesktopBuffer to all ScreenContent codecs in ReconfigureRate.
    reconfig_pattern = (
        r"(?P<indent>[ \t]*)if \(UsesDesktopFrameBudget\(\)\) \{\n"
        r"[ \t]*encode_config\.rcParams\.maxQP\.qpInterP = max_delta_qp;\n"
        r"[ \t]*ConfigureDesktopBuffer\(encode_config\.rcParams\);\n"
        r"[ \t]*\}"
    )
    rc_match = re.search(reconfig_pattern, updated)
    if not rc_match:
        raise PatchError(
            f"[{path}] Could not locate ReconfigureRate UsesDesktopFrameBudget block."
        )
    rc_indent = rc_match.group("indent")
    reconfig_replacement = (
        f"{rc_indent}if (UsesDesktopFrameBudget()) {{\n"
        f"{rc_indent}  encode_config.rcParams.maxQP.qpInterP = max_delta_qp;\n"
        f"{rc_indent}  ConfigureDesktopBuffer(encode_config.rcParams);\n"
        f"{rc_indent}}} else if (initial_config_.video_content_type == {screen_content_enum}) {{\n"
        f"{rc_indent}  ConfigureDesktopBuffer(encode_config.rcParams);\n"
        f"{rc_indent}}}"
    )
    updated = replace_exact_once(
        updated,
        reconfig_pattern,
        reconfig_replacement,
        description="apply 167ms desktop VBV buffer to NVENC AV1 ScreenContent in ReconfigureRate",
        path=path,
    )

    # 9c: Extend SupportsInputFrameRateUpdates / PrefersAdmissionFrameRate / SetInputFrameRate
    #     to all ScreenContent codecs (so NVENC AV1 also avoids idle 1 fps burst).
    fps_methods_pattern = (
        r"bool NvidiaVideoEncoder::SupportsInputFrameRateUpdates\(\) const \{\n"
        r"[ \t]*return fallback_ \? fallback_->SupportsInputFrameRateUpdates\(\) : UsesDesktopFrameBudget\(\);\n"
        r"\}\n\n"
        r"bool NvidiaVideoEncoder::PrefersAdmissionFrameRate\(\) const \{\n"
        r"[ \t]*return fallback_ \? fallback_->PrefersAdmissionFrameRate\(\) : UsesDesktopFrameBudget\(\);\n"
        r"\}\n\n"
        r"int NvidiaVideoEncoder::SetInputFrameRate\(int fps\) \{\n"
        r"[ \t]*if \(fallback_\) return fallback_->SetInputFrameRate\(fps\);\n"
        r"[ \t]*if \(!encoder_ \|\| !UsesDesktopFrameBudget\(\) \|\| fps <= 0\) return -1;"
    )
    fps_methods_replacement = (
        "bool NvidiaVideoEncoder::SupportsInputFrameRateUpdates() const {\n"
        f"  return fallback_ ? fallback_->SupportsInputFrameRateUpdates()\n"
        f"                   : initial_config_.video_content_type == {screen_content_enum};\n"
        "}\n\n"
        "bool NvidiaVideoEncoder::PrefersAdmissionFrameRate() const {\n"
        f"  return fallback_ ? fallback_->PrefersAdmissionFrameRate()\n"
        f"                   : initial_config_.video_content_type == {screen_content_enum};\n"
        "}\n\n"
        "int NvidiaVideoEncoder::SetInputFrameRate(int fps) {\n"
        "  if (fallback_) return fallback_->SetInputFrameRate(fps);\n"
        f"  if (!encoder_ || initial_config_.video_content_type != {screen_content_enum} || fps <= 0) return -1;"
    )
    updated = replace_exact_once(
        updated,
        fps_methods_pattern,
        fps_methods_replacement,
        description="enable PrefersAdmissionFrameRate and 30fps floor for all NVENC ScreenContent codecs including AV1",
        path=path,
    )

    assert_contains(
        updated,
        [
            "Also bound NVENC AV1 desktop VBV (~167 ms)",
            f"initial_config_.video_content_type != {screen_content_enum}",
        ],
        path=path,
        description="nvidia_video_encoder AV1 desktop VBV and admission FPS",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path} (enum={screen_content_enum})")
    return path


def patch_videotoolbox_encoder(src_dir: Path) -> Path:
    """Patch 10: Enable full-time BaseFrameQP closed-loop control, clamp idle PTS gaps (<=167 ms), and floor SetInputFrameRate (>=30) on macOS."""
    path = src_dir / "media/video/encode/video_toolbox/video_toolbox_encoder.mm"
    text, eol = read_text_preserve_eol(path)
    fps_field = "expected_fps_" if "expected_fps_" in text else "max_fps_"
    has_base_frame_qp = (
        "FrameQPOption(" in text
        and "int VideoToolboxEncoder::Impl::NextFrameQp(bool keyframe)" in text
    )

    # 10a: Add <cmath> (for std::log2 / std::lround in decoupled BaseFrameQP) and
    #      captured_timestamp (+ encoded_qp when BaseFrameQP is present) to FrameCallbackContext.
    updated = text
    if has_base_frame_qp and "#include <cmath>" not in updated:
        updated = replace_exact_once(
            updated,
            r"#include <atomic>",
            "#include <atomic>\n#include <cmath>",
            description="include <cmath> for VideoToolbox BaseFrameQP R-Q control",
            path=path,
        )

    ctx_pattern = (
        r"(?P<indent>[ \t]*)struct FrameCallbackContext \{\n"
        r"[ \t]*function<int\(const EncodedFrame&\)> callback;\n"
        r"[ \t]*uint64_t generation = 0;\n"
        r"[ \t]*\};"
    )
    ctx_match = re.search(ctx_pattern, updated)
    if not ctx_match:
        raise PatchError(f"[{path}] Could not locate FrameCallbackContext struct.")
    ctx_indent = ctx_match.group("indent")
    ctx_qp_field = f"\n{ctx_indent}  int encoded_qp = 0;" if has_base_frame_qp else ""
    ctx_replacement = (
        f"{ctx_indent}struct FrameCallbackContext {{\n"
        f"{ctx_indent}  function<int(const EncodedFrame&)> callback;\n"
        f"{ctx_indent}  uint64_t generation = 0;\n"
        f"{ctx_indent}  int64_t captured_timestamp = 0;"
        f"{ctx_qp_field}\n"
        f"{ctx_indent}}};"
    )
    updated = replace_exact_once(
        updated,
        ctx_pattern,
        ctx_replacement,
        description="add captured_timestamp and encoded_qp to VideoToolbox FrameCallbackContext",
        path=path,
    )

    # 10b: Update RegisterFrameCallback declaration and add encoder PTS / BaseFrameQP members.
    reg_decl_pattern = (
        r"(?P<indent>[ \t]*)void\* RegisterFrameCallback\(\n"
        r"[ \t]*function<int\(const EncodedFrame&\)> callback\);"
    )
    rd_match = re.search(reg_decl_pattern, updated)
    if not rd_match:
        raise PatchError(f"[{path}] Could not locate RegisterFrameCallback declaration.")
    rd_indent = rd_match.group("indent")
    if has_base_frame_qp:
        reg_decl_replacement = (
            f"{rd_indent}void* RegisterFrameCallback(\n"
            f"{rd_indent}    function<int(const EncodedFrame&)> callback,\n"
            f"{rd_indent}    int64_t captured_timestamp,\n"
            f"{rd_indent}    int encoded_qp = 0);"
        )
    else:
        reg_decl_replacement = (
            f"{rd_indent}void* RegisterFrameCallback(\n"
            f"{rd_indent}    function<int(const EncodedFrame&)> callback,\n"
            f"{rd_indent}    int64_t captured_timestamp);"
        )
    updated = replace_exact_once(
        updated,
        reg_decl_pattern,
        reg_decl_replacement,
        description="update RegisterFrameCallback declaration to preserve captured_timestamp and encoded_qp",
        path=path,
    )

    seq_member_pattern = r"(?P<indent>[ \t]*)int seq_ = 0;"
    sm_match = re.search(seq_member_pattern, updated)
    if not sm_match:
        raise PatchError(f"[{path}] Could not locate seq_ member in VideoToolboxEncoder::Impl.")
    sm_indent = sm_match.group("indent")
    window_members = (
        f"\n{sm_indent}std::atomic<uint64_t> window_encoded_bytes_{{0}};\n"
        f"{sm_indent}std::atomic<uint64_t> last_delta_feedback_{{0}};\n"
        f"{sm_indent}double bucket_bytes_ = 0.0;\n"
        f"{sm_indent}int64_t last_bucket_ms_ = 0;\n"
        f"{sm_indent}double active_fps_ = 0.0;\n"
        f"{sm_indent}double base_qp_ = 0.0;"
        if has_base_frame_qp
        else ""
    )
    seq_member_replacement = (
        f"{sm_indent}int seq_ = 0;\n"
        f"{sm_indent}int64_t last_capture_us_ = -1;\n"
        f"{sm_indent}int64_t encoder_pts_us_ = 0;"
        f"{window_members}"
    )
    updated = replace_exact_once(
        updated,
        seq_member_pattern,
        seq_member_replacement,
        description="add clamped encoder PTS and BaseFrameQP state fields to VideoToolboxEncoder::Impl",
        path=path,
    )

    # 10c: Restore limit_desktop_refresh_ in v1.7.13-1 Balanced mode (when present).
    if "limit_desktop_refresh_ =" in updated:
        ldr_pattern = (
            r"(?P<indent>[ \t]*)limit_desktop_refresh_ = hevc_ && config\.UseDesktopRealtimeRateControl\(\) &&\n"
            r"[ \t]*config\.video_degradation_preference ==\n"
            r"[ \t]*(?:MiniRtcVideoDegradationPreference::|MiniRtcVideoDegradationPreference)MaintainResolution;"
        )
        ldr_match = re.search(ldr_pattern, updated)
        if not ldr_match:
            raise PatchError(f"[{path}] Could not locate limit_desktop_refresh_ initialization.")
        ldr_indent = ldr_match.group("indent")
        ldr_replacement = (
            f"{ldr_indent}// Keep HEVC desktop refresh rate protection active in v1.7.13+ Balanced mode.\n"
            f"{ldr_indent}limit_desktop_refresh_ = hevc_ && config.UseDesktopRealtimeRateControl();"
        )
        updated = replace_exact_once(
            updated,
            ldr_pattern,
            ldr_replacement,
            description="restore limit_desktop_refresh_ on Balanced desktop mode",
            path=path,
        )

    # 10d: Reset encoder PTS timeline inside ResetCodecState().
    reset_pattern = (
        r"(?P<head>void VideoToolboxEncoder::Impl::ResetCodecState\(\) \{\n"
        r"(?:[ \t]*//.*\n)*"
        r"[ \t]*seq_ = 0;)"
    )
    reset_match = re.search(reset_pattern, updated)
    if not reset_match:
        raise PatchError(f"[{path}] Could not locate VideoToolboxEncoder::Impl::ResetCodecState.")
    window_reset = (
        "\n  window_encoded_bytes_.store(0, std::memory_order_relaxed);\n"
        "  last_delta_feedback_.store(0, std::memory_order_relaxed);\n"
        "  bucket_bytes_ = 0.0;\n"
        "  last_bucket_ms_ = 0;\n"
        "  active_fps_ = 0.0;\n"
        "  base_qp_ = 0.0;"
        if has_base_frame_qp
        else ""
    )
    reset_replacement = (
        f"{reset_match.group('head')}\n"
        "  last_capture_us_ = -1;\n"
        "  encoder_pts_us_ = 0;"
        f"{window_reset}"
    )
    updated = replace_exact_once(
        updated,
        reset_pattern,
        reset_replacement,
        description="reset VideoToolbox clamped PTS and BaseFrameQP state in ResetCodecState",
        path=path,
    )

    # 10d2: Enable Apple Silicon HEVC BaseFrameQP closed-loop control from frame 0 (no low-bitrate gate),
    #       using decoupled (encoded_qp, bytes) R-Q estimation + bounded proportional leaky-bucket drain
    #       so scroll start neither spikes bitrate nor winds up into QP 47-51 blur.
    if has_base_frame_qp:
        reset_res_pattern = (
            r"(?P<indent>[ \t]*)ResetCodecState\(\);\n"
            r"[ \t]*resolution_snapshot_\.store\("
        )
        rr_match = re.search(reset_res_pattern, updated)
        if not rr_match:
            raise PatchError(f"[{path}] Could not locate ResetCodecState() call in ResetEncodeResolution.")
        rr_indent = rr_match.group("indent")
        reset_res_replacement = (
            f"{rr_indent}ResetCodecState();\n"
            f"{rr_indent}if (limit_desktop_refresh_ && low_latency_active_) {{\n"
            f"{rr_indent}  frame_qp_option_ = FrameQPOption(session_);\n"
            f"{rr_indent}  if (frame_qp_option_) {{\n"
            f'{rr_indent}    LOG_INFO("VideoToolbox HEVC BaseFrameQP decoupled R-Q closed-loop enabled ({{}}x{{}}, bitrate_bps={{}})",\n'
            f"{rr_indent}             width_, height_, average_bitrate_);\n"
            f"{rr_indent}  }}\n"
            f"{rr_indent}}}\n"
            f"{rr_indent}resolution_snapshot_.store("
        )
        updated = replace_exact_once(
            updated,
            reset_res_pattern,
            reset_res_replacement,
            description="enable BaseFrameQP closed-loop from frame 0 in ResetEncodeResolution",
            path=path,
        )

        next_qp_pattern = (
            r"int VideoToolboxEncoder::Impl::NextFrameQp\(bool keyframe\) \{\n"
            r"[\s\S]*?"
            r"[ \t]*return frame_qp_;\n"
            r"\}"
        )
        next_qp_replacement = (
            "int VideoToolboxEncoder::Impl::NextFrameQp(bool keyframe) {\n"
            "  (void)last_delta_bytes_.exchange(0, std::memory_order_relaxed);\n"
            "  const uint64_t recent_bytes =\n"
            "      window_encoded_bytes_.exchange(0, std::memory_order_relaxed);\n"
            "  const uint64_t delta_feedback =\n"
            "      last_delta_feedback_.exchange(0, std::memory_order_relaxed);\n"
            "  const auto now = clock_->CurrentTimeMs();\n"
            "  const int64_t dt_ms =\n"
            "      last_frame_qp_ms_ > 0 ? std::max<int64_t>(0, now - last_frame_qp_ms_) : 0;\n"
            "  const bool sparse = last_frame_qp_ms_ > 0 && dt_ms >= 500;\n"
            "  last_frame_qp_ms_ = now;\n"
            "  // Track smoothed active capture fps (bounded to [min(30, max_fps_), max_fps_]):\n"
            "  // fast upward rise curbs bursts on 35->60 fps jumps, while gentle downward decay\n"
            "  // avoids starving per-frame quality when macOS SCK delivers 30-40 fps.\n"
            "  const int ceiling_fps = std::max(1, max_fps_);\n"
            "  const int min_active_fps = std::min(30, ceiling_fps);\n"
            "  const int default_fps = std::clamp(expected_fps_, min_active_fps, ceiling_fps);\n"
            "  if (active_fps_ <= 0.0 || sparse) {\n"
            "    active_fps_ = static_cast<double>(default_fps);\n"
            "  } else if (dt_ms > 0 && dt_ms < 200) {\n"
            "    const double inst_fps = std::clamp(\n"
            "        1000.0 / static_cast<double>(dt_ms),\n"
            "        static_cast<double>(min_active_fps),\n"
            "        static_cast<double>(ceiling_fps));\n"
            "    const double alpha = inst_fps > active_fps_ ? 0.50 : 0.25;\n"
            "    active_fps_ = active_fps_ * (1.0 - alpha) + inst_fps * alpha;\n"
            "  }\n"
            "  const double fps = std::clamp(\n"
            "      active_fps_, static_cast<double>(min_active_fps),\n"
            "      static_cast<double>(ceiling_fps));\n"
            "  const double budget_d =\n"
            "      std::max(1.0, static_cast<double>(average_bitrate_) / (8.0 * fps));\n"
            "  // Update per-frame leaky bucket using real elapsed time.\n"
            "  const int64_t elapsed_ms =\n"
            "      last_bucket_ms_ > 0 ? std::clamp<int64_t>(now - last_bucket_ms_, 0, 500) : 0;\n"
            "  last_bucket_ms_ = now;\n"
            "  if (average_bitrate_ > 0 && elapsed_ms > 0) {\n"
            "    const double leak_bytes =\n"
            "        static_cast<double>(average_bitrate_) * static_cast<double>(elapsed_ms) / 8000.0;\n"
            "    bucket_bytes_ = std::max(0.0, bucket_bytes_ - leak_bytes);\n"
            "  }\n"
            "  bucket_bytes_ =\n"
            "      std::min(bucket_bytes_ + static_cast<double>(recent_bytes), budget_d * 8.0);\n"
            "  const double bucket_ratio = bucket_bytes_ / budget_d;\n"
            "  const auto pixels = std::max<int64_t>(1, int64_t(width_) * height_);\n"
            "  // Keep static desktop QP floor at 28..32 (crisp Retina text without a massive\n"
            "  // first-frame motion burst when scrolling starts).\n"
            "  const int floor = std::clamp(34 - int(2LL * average_bitrate_ / pixels), 28, 32);\n"
            "  if (base_qp_ <= 0.0) {\n"
            "    base_qp_ = static_cast<double>(std::clamp(std::max(floor, RefreshQp()), floor, 46));\n"
            "  } else {\n"
            "    base_qp_ = std::clamp(base_qp_, static_cast<double>(floor), 48.0);\n"
            "  }\n"
            "  if (keyframe) {\n"
            "    int key_qp = std::clamp(\n"
            "        std::max(static_cast<int>(std::lround(base_qp_)), RefreshQp()),\n"
            "        floor, 48);\n"
            "    if (bucket_ratio > 2.0) {\n"
            "      const int pen = std::min(\n"
            "          3, static_cast<int>(std::lround(1.5 * std::log2(bucket_ratio / 2.0))));\n"
            "      key_qp = std::min(50, key_qp + pen);\n"
            "    }\n"
            "    frame_qp_ = key_qp;\n"
            "    small_frames_ = 0;\n"
            "    return frame_qp_;\n"
            "  }\n"
            "  // Estimate unbiased equilibrium base_qp_ from the exact (encoded_qp, bytes)\n"
            "  // pair of the completed delta frame: prevents in-flight async double-counting\n"
            "  // and automatically cancels out the temporary proportional bucket_penalty.\n"
            "  if (delta_feedback != 0) {\n"
            "    const int completed_qp = static_cast<int>((delta_feedback >> 48) & 0xFFU);\n"
            "    const uint64_t completed_bytes = delta_feedback & 0x0000FFFFFFFFFFFFULL;\n"
            "    if (completed_qp > 0 && completed_bytes > 0) {\n"
            "      const double completed_ratio = static_cast<double>(completed_bytes) / budget_d;\n"
            "      const double slope = completed_ratio >= 1.0 ? 5.0 : 6.0;\n"
            "      const double implied_qp = std::clamp(\n"
            "          static_cast<double>(completed_qp) +\n"
            "              slope * std::log2(std::max(0.05, completed_ratio)),\n"
            "          static_cast<double>(floor), 48.0);\n"
            "      if (implied_qp > base_qp_) {\n"
            "        base_qp_ = base_qp_ + 0.80 * (implied_qp - base_qp_);\n"
            "      } else if (implied_qp < base_qp_) {\n"
            "        const double step_cap =\n"
            "            sparse ? 4.0\n"
            "                   : (bucket_ratio < 2.5 ? 2.5\n"
            "                                         : (bucket_ratio < 4.5 ? 1.25 : 0.5));\n"
            "        const double delta = std::min(step_cap, 0.45 * (base_qp_ - implied_qp));\n"
            "        base_qp_ = std::max(static_cast<double>(floor), base_qp_ - delta);\n"
            "      }\n"
            "    }\n"
            "  } else if (sparse && bucket_ratio < 1.0) {\n"
            "    base_qp_ = std::max(static_cast<double>(floor), base_qp_ - 2.0);\n"
            "  }\n"
            "  // Add a bounded, non-integrating proportional bucket penalty so VBV bursts\n"
            "  // drain smoothly without winding up base_qp_ into QP 47-51 initial blur.\n"
            "  double bucket_penalty = 0.0;\n"
            "  if (bucket_ratio > 2.0) {\n"
            "    bucket_penalty = std::min(3.5, 1.5 * std::log2(bucket_ratio / 2.0));\n"
            "  }\n"
            "  frame_qp_ = std::clamp(\n"
            "      static_cast<int>(std::lround(base_qp_ + bucket_penalty)), floor, 51);\n"
            "  small_frames_ = 0;\n"
            "  return frame_qp_;\n"
            "}"
        )
        updated = replace_exact_once(
            updated,
            next_qp_pattern,
            next_qp_replacement,
            description="upgrade NextFrameQp with decoupled (encoded_qp, bytes) R-Q estimation and bounded proportional bucket drain",
            path=path,
        )

        narrow_pattern = (
            r"(?P<indent>[ \t]*)const bool narrow = limit_desktop_refresh_ && low_latency_active_ &&\n"
            r"[ \t]*average_bitrate_ > 0 && 8LL \* average_bitrate_ < 5LL \* width_ \* height_;"
        )
        n_match = re.search(narrow_pattern, updated)
        if not n_match:
            raise PatchError(f"[{path}] Could not locate VideoToolbox narrow BaseFrameQP gate.")
        n_indent = n_match.group("indent")
        narrow_replacement = (
            f"{n_indent}// Keep BaseFrameQP closed-loop active across all desktop bitrates on Apple Silicon HEVC.\n"
            f"{n_indent}const bool narrow = limit_desktop_refresh_ && low_latency_active_ && average_bitrate_ > 0;"
        )
        updated = replace_exact_once(
            updated,
            narrow_pattern,
            narrow_replacement,
            description="keep BaseFrameQP closed-loop enabled across all desktop bitrates",
            path=path,
        )

    # 10e: Clamp idle PTS gaps to 167 ms and pass explicit duration to VTCompressionSessionEncodeFrame,
    #      while keeping real CapturedTimestamp() in FrameCallbackContext (no CBR static filler bloat).
    pts_pattern = r"(?P<indent>[ \t]*)CMTime pts = CMTimeMake\(raw_frame\.CapturedTimestamp\(\), 1000000\);"
    pts_match = re.search(pts_pattern, updated)
    if not pts_match:
        raise PatchError(f"[{path}] Could not locate VideoToolbox CMTime pts construction.")
    pts_indent = pts_match.group("indent")
    pts_replacement = (
        f"{pts_indent}const int64_t capture_us = raw_frame.CapturedTimestamp();\n"
        f"{pts_indent}const int64_t nominal_us = 1000000 / std::clamp({fps_field}, 1, 240);\n"
        f"{pts_indent}int64_t delta_us = nominal_us;\n"
        f"{pts_indent}if (last_capture_us_ >= 0 && capture_us > last_capture_us_) {{\n"
        f"{pts_indent}  // Clamp multi-second static-desktop gaps to 167 ms so VideoToolbox's leaky bucket\n"
        f"{pts_indent}  // does not drain completely and spike when scrolling resumes.\n"
        f"{pts_indent}  delta_us = std::clamp<int64_t>(capture_us - last_capture_us_, 1000, 167000);\n"
        f"{pts_indent}}}\n"
        f"{pts_indent}encoder_pts_us_ = last_capture_us_ < 0 ? capture_us : encoder_pts_us_ + delta_us;\n"
        f"{pts_indent}last_capture_us_ = capture_us;\n"
        f"{pts_indent}CMTime pts = CMTimeMake(encoder_pts_us_, 1000000);\n"
        f"{pts_indent}CMTime frame_duration = CMTimeMake(delta_us, 1000000);"
    )
    updated = replace_exact_once(
        updated,
        pts_pattern,
        pts_replacement,
        description="clamp idle PTS gaps to 167 ms in VideoToolboxEncoder::Impl::Encode",
        path=path,
    )

    reg_call_pattern = (
        r"(?P<indent>[ \t]*)void\* frame_callback =\n"
        r"[ \t]*RegisterFrameCallback\(std::move\(on_encoded_image\)\);"
    )
    rcall_match = re.search(reg_call_pattern, updated)
    if not rcall_match:
        raise PatchError(f"[{path}] Could not locate RegisterFrameCallback call site.")
    rcall_indent = rcall_match.group("indent")
    if has_base_frame_qp:
        reg_call_replacement = (
            f"{rcall_indent}void* frame_callback =\n"
            f"{rcall_indent}    RegisterFrameCallback(std::move(on_encoded_image), capture_us,\n"
            f"{rcall_indent}                          frame_qp_option_ ? frame_qp_ : 0);"
        )
    else:
        reg_call_replacement = (
            f"{rcall_indent}void* frame_callback =\n"
            f"{rcall_indent}    RegisterFrameCallback(std::move(on_encoded_image), capture_us);"
        )
    updated = replace_exact_once(
        updated,
        reg_call_pattern,
        reg_call_replacement,
        description="pass real capture_us and encoded_qp into RegisterFrameCallback",
        path=path,
    )

    encode_call_pattern = (
        r"(?P<indent>[ \t]*)OSStatus status = VTCompressionSessionEncodeFrame\(\n"
        r"[ \t]*session_, pixel_buffer, pts, kCMTimeInvalid, frame_options,\n"
        r"[ \t]*frame_callback, nullptr\);"
    )
    ec_match = re.search(encode_call_pattern, updated)
    if not ec_match:
        raise PatchError(f"[{path}] Could not locate VTCompressionSessionEncodeFrame call.")
    ec_indent = ec_match.group("indent")
    encode_call_replacement = (
        f"{ec_indent}OSStatus status = VTCompressionSessionEncodeFrame(\n"
        f"{ec_indent}    session_, pixel_buffer, pts, frame_duration, frame_options,\n"
        f"{ec_indent}    frame_callback, nullptr);"
    )
    updated = replace_exact_once(
        updated,
        encode_call_pattern,
        encode_call_replacement,
        description="pass explicit clamped frame_duration to VTCompressionSessionEncodeFrame",
        path=path,
    )

    reg_def_pattern = (
        r"void\* VideoToolboxEncoder::Impl::RegisterFrameCallback\(\n"
        r"[ \t]*function<int\(const EncodedFrame&\)> callback\) \{\n"
        r"[ \t]*if \(!callback\) \{\n"
        r"[ \t]*return nullptr;\n"
        r"[ \t]*\}\n\n"
        r"[ \t]*FrameCallbackContext context\{std::move\(callback\),\n"
        r"[ \t]*session_generation_\.load\(\)\};"
    )
    if has_base_frame_qp:
        reg_def_replacement = (
            "void* VideoToolboxEncoder::Impl::RegisterFrameCallback(\n"
            "    function<int(const EncodedFrame&)> callback,\n"
            "    int64_t captured_timestamp,\n"
            "    int encoded_qp) {\n"
            "  if (!callback) {\n"
            "    return nullptr;\n"
            "  }\n\n"
            "  FrameCallbackContext context{std::move(callback),\n"
            "                               session_generation_.load(),\n"
            "                               captured_timestamp,\n"
            "                               encoded_qp};"
        )
    else:
        reg_def_replacement = (
            "void* VideoToolboxEncoder::Impl::RegisterFrameCallback(\n"
            "    function<int(const EncodedFrame&)> callback,\n"
            "    int64_t captured_timestamp) {\n"
            "  if (!callback) {\n"
            "    return nullptr;\n"
            "  }\n\n"
            "  FrameCallbackContext context{std::move(callback),\n"
            "                               session_generation_.load(),\n"
            "                               captured_timestamp};"
        )
    updated = replace_exact_once(
        updated,
        reg_def_pattern,
        reg_def_replacement,
        description="store captured_timestamp and encoded_qp in RegisterFrameCallback definition",
        path=path,
    )

    # 10f: Floor SetInputFrameRate at min(30, max_fps_) (when present, i.e. 42714ba+).
    if "int VideoToolboxEncoder::Impl::SetInputFrameRate(int frame_rate)" in updated:
        vt_fps_pattern = (
            r"int VideoToolboxEncoder::Impl::SetInputFrameRate\(int frame_rate\) \{\n"
            r"[ \t]*lock_guard<mutex> guard\(lock_\);\n"
            r"[ \t]*return SetExpectedFrameRateLocked\(std::min\(frame_rate, max_fps_\)\);\n"
            r"\}"
        )
        vt_fps_replacement = (
            "int VideoToolboxEncoder::Impl::SetInputFrameRate(int frame_rate) {\n"
            "  lock_guard<mutex> guard(lock_);\n"
            "  // Keep ExpectedFrameRate >= 30 fps (matching NVENC) so transient admission dips\n"
            "  // never inflate per-frame VideoToolbox bit budgets when motion resumes.\n"
            "  const int clamped_fps =\n"
            "      std::min(max_fps_, std::max(std::min(30, max_fps_), frame_rate));\n"
            "  return SetExpectedFrameRateLocked(clamped_fps);\n"
            "}"
        )
        updated = replace_exact_once(
            updated,
            vt_fps_pattern,
            vt_fps_replacement,
            description="enforce 30fps minimum floor on VideoToolbox SetInputFrameRate",
            path=path,
        )

    # 10g: Restore exact real captured_timestamp onto EncodedFrame in HandleEncodedSampleBuffer.
    ts_restore_pattern = (
        r"(?P<indent>[ \t]*)frame\.SetCapturedTimestamp\(CMSampleBufferGetOutputPresentationTimeStamp\(sampleBuffer\)\.value\);"
    )
    ts_match = re.search(ts_restore_pattern, updated)
    if not ts_match:
        raise PatchError(f"[{path}] Could not locate HandleEncodedSampleBuffer SetCapturedTimestamp.")
    ts_indent = ts_match.group("indent")
    ts_restore_replacement = f"{ts_indent}frame.SetCapturedTimestamp(context.captured_timestamp);"
    updated = replace_exact_once(
        updated,
        ts_restore_pattern,
        ts_restore_replacement,
        description="restore real captured_timestamp in HandleEncodedSampleBuffer",
        path=path,
    )

    # 10h: Record leaky-bucket bytes (half-weighted for keyframes) and exact lock-free
    #      (encoded_qp, bytes) delta feedback for decoupled NextFrameQp control.
    if has_base_frame_qp:
        cb_bytes_pattern = (
            r"(?P<indent>[ \t]*)if \(context\.callback &&\n"
            r"[ \t]*context\.generation == session_generation_\.load\(\)\) \{"
        )
        cb_match = re.search(cb_bytes_pattern, updated)
        if not cb_match:
            raise PatchError(f"[{path}] Could not locate HandleEncodedSampleBuffer callback guard.")
        cb_indent = cb_match.group("indent")
        cb_bytes_replacement = (
            f"{cb_indent}if (context.callback &&\n"
            f"{cb_indent}    context.generation == session_generation_.load()) {{\n"
            f"{cb_indent}  const uint64_t bucket_add =\n"
            f"{cb_indent}      isKeyframe ? static_cast<uint64_t>(frame.Size()) / 2U\n"
            f"{cb_indent}                 : static_cast<uint64_t>(frame.Size());\n"
            f"{cb_indent}  window_encoded_bytes_.fetch_add(bucket_add, std::memory_order_relaxed);\n"
            f"{cb_indent}  if (!isKeyframe && context.encoded_qp > 0) {{\n"
            f"{cb_indent}    const uint64_t packed =\n"
            f"{cb_indent}        (static_cast<uint64_t>(context.encoded_qp & 0xFF) << 48) |\n"
            f"{cb_indent}        (static_cast<uint64_t>(frame.Size()) & 0x0000FFFFFFFFFFFFULL);\n"
            f"{cb_indent}    last_delta_feedback_.store(packed, std::memory_order_relaxed);\n"
            f"{cb_indent}  }}"
        )
        updated = replace_exact_once(
            updated,
            cb_bytes_pattern,
            cb_bytes_replacement,
            description="record leaky-bucket bytes and lock-free (encoded_qp, bytes) delta feedback",
            path=path,
        )

    expected_vt = [
        "int64_t captured_timestamp = 0;",
        "delta_us = std::clamp<int64_t>(capture_us - last_capture_us_, 1000, 167000);",
        "frame.SetCapturedTimestamp(context.captured_timestamp);",
    ]
    if has_base_frame_qp:
        expected_vt.extend(
            [
                "#include <cmath>",
                "int encoded_qp = 0;",
                "VideoToolbox HEVC BaseFrameQP decoupled R-Q closed-loop enabled",
                "last_delta_feedback_.store(packed, std::memory_order_relaxed);",
                "bucket_penalty = std::min(3.5, 1.5 * std::log2(bucket_ratio / 2.0));",
                "const int floor = std::clamp(34 - int(2LL * average_bitrate_ / pixels), 28, 32);",
            ]
        )
    assert_contains(
        updated,
        expected_vt,
        path=path,
        description="video_toolbox_encoder BaseFrameQP closed-loop, idle PTS clamp, and real timestamp restoration",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path} (fps_field={fps_field}, base_frame_qp={has_base_frame_qp})")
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
        patch_encoder_sample_clock(src_dir)
        patch_nvidia_video_encoder(src_dir)
        patch_videotoolbox_encoder(src_dir)
        print_git_diff(minirtc_dir)
    except PatchError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print("[SUCCESS] All MiniRTC AMD AMF/WMF & native-resolution bitrate patches applied and verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
