#!/usr/bin/env python3
"""Apply AMD AMF / WMF H.265 static screen quality patches to MiniRTC.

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
    #     Preserve the upstream Quick Sync switch block verbatim so both scoped
    #     (MiniRtcVideoDegradationPreference::*) and C-style
    #     (MiniRtcVideoDegradationPreference*) enum names are supported.
    qvs_pattern = (
        r"(?P<indent>[ \t]*)ULONG quality_vs_speed = 0;\n"
        r"(?P<qsv_block>[ \t]*if \(applied_tuning && quick_sync_desktop_\) \{\n"
        r"[ \t]*switch \(config_\.video_degradation_preference\) \{\n"
        r"[ \t]*case MiniRtcVideoDegradationPreference(?:::)?MaintainResolution:\n"
        r"[ \t]*quality_vs_speed = 100;\n"
        r"[ \t]*break;\n"
        r"[ \t]*case MiniRtcVideoDegradationPreference(?:::)?Balanced:\n"
        r"[ \t]*quality_vs_speed = codec_ == VideoCodecType::H265 \? 75 : 50;\n"
        r"[ \t]*break;\n"
        r"[ \t]*case MiniRtcVideoDegradationPreference(?:::)?MaintainFrameRate:\n"
        r"[ \t]*break;\n"
        r"[ \t]*\}\n"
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

    # Confirm the expected WMF encoder speed log line still exists in this file.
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
    """Patch 3: Optimize native AMD AMF HEVC ScreenContent static image quality."""
    path = src_dir / "media/video/encode/amf/amf_video_encoder.cpp"
    text, eol = read_text_preserve_eol(path)
    screen_content_enum = detect_screen_content_enum(text, path)

    # 3a: Keep AMF HEVC peak bitrate synchronized with target bitrate under LATENCY_CONSTRAINED_VBR.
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
        f"{sb_indent}  const int peak_bitrate = EncoderPeakBitrate(bitrate, config_.max_bitrate);\n"
        f"{sb_indent}  if (hevc_screen_content && bitrate > config_.init_bitrate) {{\n"
        f"{sb_indent}    component_->SetProperty(AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE, amf_int64(peak_bitrate));\n"
        f"{sb_indent}  }}\n"
        f"{sb_indent}  if (component_->SetProperty(properties_.bitrate, amf_int64(bitrate)) != AMF_OK)\n"
        f"{sb_indent}    return -1;\n"
        f"{sb_indent}  if (hevc_screen_content && bitrate <= config_.init_bitrate) {{\n"
        f"{sb_indent}    component_->SetProperty(AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE, amf_int64(peak_bitrate));\n"
        f"{sb_indent}  }}\n"
        f"{sb_indent}  config_.init_bitrate = bitrate;\n"
        f"{sb_indent}  return 0;\n"
        f"{sb_indent}}}"
    )
    updated = replace_exact_once(
        text,
        set_bitrate_pattern,
        set_bitrate_replacement,
        description="keep AMF HEVC peak bitrate synchronized with target bitrate",
        path=path,
    )

    # 3b: Configure LATENCY_CONSTRAINED_VBR, MAX_QP_I/P (32/34), disable VBAQ & ENFORCE_HRD
    #     for HEVC in ScreenContent mode.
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
        f"{indent}bool rate_control_ok = false;\n"
        f"{indent}if (hevc_screen_content) {{\n"
        f"{indent}  rate_control_ok = SetProperty(\n"
        f"{indent}      component, properties_.rate_control,\n"
        f"{indent}      amf_int64(AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR));\n"
        f"{indent}  if (!rate_control_ok) {{\n"
        f"{indent}    rate_control_ok = SetProperty(component, properties_.rate_control, properties_.cbr);\n"
        f"{indent}  }}\n"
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
        f"{indent}  // Prevent static screen blurriness by capping HEVC QP and disabling VBAQ/strict HRD.\n"
        f"{indent}  const int peak_bitrate = EncoderPeakBitrate(bitrate, config_.max_bitrate);\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE, amf_int64(peak_bitrate));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_MAX_QP_I, amf_int64(32));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_MAX_QP_P, amf_int64(34));\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ, false);\n"
        f"{indent}  SetProperty(component, AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD, false);\n"
        f"{indent}}}"
    )
    updated = replace_exact_once(
        updated,
        configure_pattern,
        configure_replacement,
        description="optimize AMF HEVC ScreenContent rate control, MaxQP, VBAQ, and HRD",
        path=path,
    )

    assert_contains(
        updated,
        [
            f"config_.video_content_type == {screen_content_enum}",
            "AMF_VIDEO_ENCODER_HEVC_RATE_CONTROL_METHOD_LATENCY_CONSTRAINED_VBR",
            "AMF_VIDEO_ENCODER_HEVC_PEAK_BITRATE",
            "AMF_VIDEO_ENCODER_HEVC_MAX_QP_I, amf_int64(32)",
            "AMF_VIDEO_ENCODER_HEVC_MAX_QP_P, amf_int64(34)",
            "AMF_VIDEO_ENCODER_HEVC_ENABLE_VBAQ, false",
            "AMF_VIDEO_ENCODER_HEVC_ENFORCE_HRD, false",
        ],
        path=path,
        description="amf_video_encoder HEVC ScreenContent tuning",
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
        description="Patch MiniRTC C++ sources for AMD AMF H.265 static screen clarity."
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
        print_git_diff(minirtc_dir)
    except PatchError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print("[SUCCESS] All MiniRTC AMD AMF/WMF patches applied and verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
