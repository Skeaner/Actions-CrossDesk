#!/usr/bin/env python3
"""Update recorded upstream CrossDesk / MiniRTC baseline commit IDs after a verified build.

Updates:
  - upstream-baseline.json
  - HANDOFF.md (Section 2 upstream baseline table)
  - README.md (Current verified upstream baseline table)

Usage:
    python3 scripts/update_baseline.py \
        --upstream-tag v1.7.13-3-20261220 \
        --crossdesk-ref 19af0b59560454d821bec5cf95f1e8579fe2ad31 \
        --minirtc-ref 0de9096e9fbd778568daeb377b4d8d62582817cc \
        --release-tag v1.7.13-3-20261220-amf-fix
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class BaselineUpdateError(RuntimeError):
    """Raised when baseline validation or file updates fail."""


def validate_sha40(value: str, label: str) -> str:
    cleaned = value.strip().lower()
    if not SHA40_RE.fullmatch(cleaned):
        raise BaselineUpdateError(f"Expected 40-char commit SHA for {label}, got: {value!r}")
    return cleaned


def read_text_preserve_eol(path: Path) -> tuple[str, str]:
    if not path.is_file():
        raise BaselineUpdateError(f"Target file not found: {path}")
    raw = path.read_bytes()
    eol = "\r\n" if b"\r\n" in raw else "\n"
    return raw.decode("utf-8").replace("\r\n", "\n"), eol


def write_text_preserve_eol(path: Path, text: str, eol: str) -> None:
    normalized = text.replace("\r\n", "\n")
    if eol == "\r\n":
        normalized = normalized.replace("\n", "\r\n")
    path.write_bytes(normalized.encode("utf-8"))


def replace_exact_once(text: str, pattern: str, replacement: str, *, path: Path, desc: str) -> str:
    matches = list(re.finditer(pattern, text, flags=re.MULTILINE))
    if len(matches) != 1:
        raise BaselineUpdateError(
            f"[{path}] Expected exactly 1 match for {desc}, found {len(matches)}."
        )
    m = matches[0]
    return text[: m.start()] + replacement + text[m.end() :]


def update_baseline_json(
    repo_root: Path,
    *,
    upstream_tag: str,
    crossdesk_ref: str,
    minirtc_ref: str,
    release_tag: str,
) -> Path:
    path = repo_root / "upstream-baseline.json"
    eol = "\n"
    if path.is_file():
        raw = path.read_bytes()
        eol = "\r\n" if b"\r\n" in raw else "\n"
    payload = {
        "upstream_tag": upstream_tag,
        "crossdesk_ref": crossdesk_ref,
        "minirtc_ref": minirtc_ref,
        "release_tag": release_tag,
    }
    rendered = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    write_text_preserve_eol(path, rendered, eol)
    print(f"[OK] Updated {path}")
    return path


def update_handoff_md(
    repo_root: Path,
    *,
    upstream_tag: str,
    crossdesk_ref: str,
    minirtc_ref: str,
) -> Path:
    path = repo_root / "HANDOFF.md"
    text, eol = read_text_preserve_eol(path)

    updated = replace_exact_once(
        text,
        r"^\| \*\*CrossDesk\*\* \| `kunkundi/crossdesk` \| .* \|$",
        f"| **CrossDesk** | `kunkundi/crossdesk` | `{crossdesk_ref}`（对应 `{upstream_tag}`） |",
        path=path,
        desc="HANDOFF CrossDesk baseline row",
    )
    updated = replace_exact_once(
        updated,
        r"^\| \*\*MiniRTC\*\* \| `kunkundi/minirtc` \| .* \|$",
        f"| **MiniRTC** | `kunkundi/minirtc` | `{minirtc_ref}`（子模块锁定） |",
        path=path,
        desc="HANDOFF MiniRTC baseline row",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Updated {path}")
    return path


def update_readme_md(
    repo_root: Path,
    *,
    upstream_tag: str,
    crossdesk_ref: str,
    minirtc_ref: str,
    release_tag: str,
) -> Path:
    path = repo_root / "README.md"
    text, eol = read_text_preserve_eol(path)

    updated = replace_exact_once(
        text,
        r"^\| \*\*上游 Release\*\* \| .* \|$",
        f"| **上游 Release** | `{upstream_tag}`（适配 Tag：`{release_tag}`） |",
        path=path,
        desc="README upstream release row",
    )
    updated = replace_exact_once(
        updated,
        r"^\| \*\*CrossDesk\*\* \| .* \|$",
        f"| **CrossDesk** | `{crossdesk_ref}` |",
        path=path,
        desc="README CrossDesk commit row",
    )
    updated = replace_exact_once(
        updated,
        r"^\| \*\*MiniRTC（子模块）\*\* \| .* \|$",
        f"| **MiniRTC（子模块）** | `{minirtc_ref}` |",
        path=path,
        desc="README MiniRTC commit row",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Updated {path}")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Record verified upstream CrossDesk/MiniRTC commit IDs into repository files."
    )
    parser.add_argument("--upstream-tag", required=True, help="Upstream CrossDesk release tag")
    parser.add_argument("--crossdesk-ref", required=True, help="40-char CrossDesk commit SHA")
    parser.add_argument("--minirtc-ref", required=True, help="40-char MiniRTC submodule commit SHA")
    parser.add_argument("--release-tag", required=True, help="Target repository release/git tag")
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory)",
    )
    args = parser.parse_args()

    try:
        upstream_tag = args.upstream_tag.strip()
        release_tag = args.release_tag.strip()
        if not upstream_tag or not release_tag:
            raise BaselineUpdateError("--upstream-tag and --release-tag must be non-empty.")
        crossdesk_ref = validate_sha40(args.crossdesk_ref, "crossdesk_ref")
        minirtc_ref = validate_sha40(args.minirtc_ref, "minirtc_ref")
        repo_root = Path(args.repo_root).resolve()

        update_baseline_json(
            repo_root,
            upstream_tag=upstream_tag,
            crossdesk_ref=crossdesk_ref,
            minirtc_ref=minirtc_ref,
            release_tag=release_tag,
        )
        update_handoff_md(
            repo_root,
            upstream_tag=upstream_tag,
            crossdesk_ref=crossdesk_ref,
            minirtc_ref=minirtc_ref,
        )
        update_readme_md(
            repo_root,
            upstream_tag=upstream_tag,
            crossdesk_ref=crossdesk_ref,
            minirtc_ref=minirtc_ref,
            release_tag=release_tag,
        )
    except BaselineUpdateError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print("[SUCCESS] Recorded verified upstream baseline into repository files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
