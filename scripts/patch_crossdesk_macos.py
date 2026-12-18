#!/usr/bin/env python3
"""Patch CrossDesk macOS ScreenCaptureKit capturer to skip redundant empty-dirtyRects idle frames.

Usage:
    python3 scripts/patch_crossdesk_macos.py [crossdesk_dir]

By default, modifies `crossdesk`.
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
) -> str:
    matches = list(re.finditer(pattern, text, flags=re.MULTILINE))
    if len(matches) != 1:
        raise PatchError(
            f"[{path}] Expected exactly 1 match for {description}, found {len(matches)}."
        )
    updated, count = re.subn(pattern, lambda _: replacement, text, count=1, flags=re.MULTILINE)
    if count != 1 or updated == text:
        raise PatchError(f"[{path}] Replacement for {description} did not modify the file.")
    return updated


def assert_contains(text: str, needles: list[str], *, path: Path, description: str) -> None:
    missing = [needle for needle in needles if needle not in text]
    if missing:
        raise PatchError(
            f"[{path}] Post-patch verification failed for {description}; missing: {missing}"
        )


def patch_sck_capturer(crossdesk_dir: Path) -> Path:
    """Filter redundant SCFrameStatusComplete frames whose SCStreamFrameInfoDirtyRects is explicitly empty."""
    path = (
        crossdesk_dir
        / "apps/desktop/src/platform/macos/screen_capturer/screen_capturer_sck_impl.mm"
    )
    text, eol = read_text_preserve_eol(path)

    # 1. Add optional has_dirty_rects parameter to OnNewCVPixelBuffer declaration.
    decl_pattern = (
        r"(?P<indent>[ \t]*)void OnNewCVPixelBuffer\(SCStream\* source, CVPixelBufferRef pixelBuffer\);"
    )
    decl_match = re.search(decl_pattern, text)
    if not decl_match:
        raise PatchError(f"[{path}] Could not locate OnNewCVPixelBuffer declaration.")
    decl_indent = decl_match.group("indent")
    updated = replace_exact_once(
        text,
        decl_pattern,
        f"{decl_indent}void OnNewCVPixelBuffer(SCStream* source, CVPixelBufferRef pixelBuffer,\n"
        f"{decl_indent}                        bool has_dirty_rects = true);",
        description="add has_dirty_rects parameter to OnNewCVPixelBuffer declaration",
        path=path,
    )

    # 2. Update OnNewCVPixelBuffer definition and skip empty-dirtyRects idle duplicates
    #    once the first frame has been received (CheckCaptureHealth maintains 1 fps keepalive).
    def_pattern = (
        r"void ScreenCapturerSckImpl::OnNewCVPixelBuffer\(SCStream\* source,\n"
        r"[ \t]*CVPixelBufferRef pixelBuffer\) \{"
    )
    updated = replace_exact_once(
        updated,
        def_pattern,
        "void ScreenCapturerSckImpl::OnNewCVPixelBuffer(SCStream* source,\n"
        "                                              CVPixelBufferRef pixelBuffer,\n"
        "                                              bool has_dirty_rects) {",
        description="add has_dirty_rects parameter to OnNewCVPixelBuffer definition",
        path=path,
    )

    guard_pattern = (
        r"(?P<indent>[ \t]*)if \(!_on_data \|\| !capture_requested_ \|\| source != stream_ \|\| awaiting_recovery_filter_\) \{\n"
        r"[ \t]*return;\n"
        r"[ \t]*\}"
    )
    guard_match = re.search(guard_pattern, updated)
    if not guard_match:
        raise PatchError(f"[{path}] Could not locate OnNewCVPixelBuffer active-stream guard.")
    g_indent = guard_match.group("indent")
    guard_replacement = (
        f"{g_indent}if (!_on_data || !capture_requested_ || source != stream_ || awaiting_recovery_filter_) {{\n"
        f"{g_indent}  return;\n"
        f"{g_indent}}}\n"
        f"{g_indent}// ScreenCaptureKit keeps delivering SCFrameStatusComplete on static desktops\n"
        f"{g_indent}// with an explicitly empty dirtyRects array. Drop redundant zero-change frames\n"
        f"{g_indent}// and let CheckCaptureHealth publish the 1 fps idle keepalive instead.\n"
        f"{g_indent}if (!has_dirty_rects && received_frame_ && idle_image_ &&\n"
        f"{g_indent}    suspended_since_ == Clock::time_point{{}}) {{\n"
        f"{g_indent}  return;\n"
        f"{g_indent}}}"
    )
    updated = replace_exact_once(
        updated,
        guard_pattern,
        guard_replacement,
        description="skip redundant empty-dirtyRects static frames in OnNewCVPixelBuffer",
        path=path,
    )

    # 3. Inspect SCStreamFrameInfoDirtyRects in didOutputSampleBuffer (treat nil conservatively as dirty).
    call_pattern = (
        r"(?P<indent>[ \t]*)_capturer->OnNewCVPixelBuffer\(stream, CMSampleBufferGetImageBuffer\(sampleBuffer\)\);"
    )
    call_match = re.search(call_pattern, updated)
    if not call_match:
        raise PatchError(f"[{path}] Could not locate didOutputSampleBuffer OnNewCVPixelBuffer call.")
    c_indent = call_match.group("indent")
    call_replacement = (
        f"{c_indent}NSArray* dirty_rects = (__bridge NSArray*)CFDictionaryGetValue(\n"
        f"{c_indent}    attachment, (__bridge CFStringRef)SCStreamFrameInfoDirtyRects);\n"
        f"{c_indent}const bool has_dirty_rects = (dirty_rects == nil) || ([dirty_rects count] > 0);\n"
        f"{c_indent}_capturer->OnNewCVPixelBuffer(stream, CMSampleBufferGetImageBuffer(sampleBuffer),\n"
        f"{c_indent}                              has_dirty_rects);"
    )
    updated = replace_exact_once(
        updated,
        call_pattern,
        call_replacement,
        description="read SCStreamFrameInfoDirtyRects in didOutputSampleBuffer",
        path=path,
    )

    assert_contains(
        updated,
        [
            "SCStreamFrameInfoDirtyRects",
            "const bool has_dirty_rects = (dirty_rects == nil) || ([dirty_rects count] > 0);",
            "if (!has_dirty_rects && received_frame_ && idle_image_ &&",
        ],
        path=path,
        description="macOS ScreenCaptureKit empty-dirtyRects idle frame filter",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def print_git_diff(crossdesk_dir: Path) -> None:
    result = subprocess.run(
        [
            "git",
            "-c",
            "safe.directory=*",
            "-C",
            str(crossdesk_dir),
            "diff",
            "--",
            "apps/desktop/src/platform/macos/screen_capturer/screen_capturer_sck_impl.mm",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise PatchError(
            f"git diff failed in {crossdesk_dir} (exit {result.returncode}): {result.stderr.strip()}"
        )
    if not result.stdout.strip():
        raise PatchError(f"git diff in {crossdesk_dir} is empty; no changes were recorded.")
    print("\n============= CrossDesk macOS git diff =============\n")
    print(result.stdout)
    print("====================================================\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Patch CrossDesk macOS ScreenCaptureKit capturer to filter empty-dirtyRects idle frames."
    )
    parser.add_argument(
        "crossdesk_dir",
        nargs="?",
        default="crossdesk",
        help="Path to the CrossDesk checkout (default: crossdesk)",
    )
    args = parser.parse_args()

    crossdesk_dir = Path(args.crossdesk_dir).resolve()
    if not crossdesk_dir.is_dir():
        print(f"[ERROR] CrossDesk directory not found: {crossdesk_dir}", file=sys.stderr)
        return 1

    try:
        patch_sck_capturer(crossdesk_dir)
        print_git_diff(crossdesk_dir)
    except PatchError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print("[SUCCESS] CrossDesk macOS ScreenCaptureKit idle-frame patch applied and verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
