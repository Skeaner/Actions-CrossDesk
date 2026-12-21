#!/usr/bin/env python3
"""Check upstream kunkundi/crossdesk releases and resolve build refs.

Detects the newest published desktop release on kunkundi/crossdesk (ignoring
drafts, prereleases, the rolling `latest` tag, and non-desktop tags such as
`ios-v*`, `android-v*`, `cli-v*`, and `mcp-v*`), resolves its CrossDesk commit SHA
and the exact MiniRTC submodule commit SHA pinned at `deps/submodules/minirtc`,
and optionally checks whether `<upstream_tag>-amf-fix` already exists as a
Release in the current repository.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


DESKTOP_RELEASE_TAG_RE = re.compile(
    r"^v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z._-]+)?$"
)
SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
MINIRTC_SUBMODULE_PATH = "deps/submodules/minirtc"


class CheckError(RuntimeError):
    """Raised when GitHub API queries or response validation fail."""


def github_api_get(
    url: str,
    *,
    token: str | None = None,
    allow_404: bool = False,
) -> tuple[int, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Actions-CrossDesk-Upstream-Watcher",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = Request(url, headers=headers, method="GET")
    try:
        with urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body else None
    except HTTPError as exc:
        if allow_404 and exc.code == 404:
            return 404, None
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise CheckError(f"GitHub API GET {url} failed with HTTP {exc.code}: {detail}") from exc
    except URLError as exc:
        raise CheckError(f"GitHub API GET {url} network error: {exc.reason}") from exc


def select_latest_desktop_release(releases: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the newest non-draft, non-prerelease desktop release dict."""
    candidates: list[dict[str, Any]] = []
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        tag = str(release.get("tag_name") or "").strip()
        if not tag or tag == "latest":
            continue
        if not DESKTOP_RELEASE_TAG_RE.fullmatch(tag):
            continue
        candidates.append(release)

    if not candidates:
        raise CheckError(
            "No published desktop release matching ^vX.Y.Z... was found in upstream releases."
        )

    candidates.sort(
        key=lambda item: str(item.get("published_at") or item.get("created_at") or ""),
        reverse=True,
    )
    return candidates[0]


def validate_sha40(sha: str, label: str) -> str:
    cleaned = sha.strip().lower()
    if not SHA40_RE.fullmatch(cleaned):
        raise CheckError(f"Expected 40-char commit SHA for {label}, got: {sha!r}")
    return cleaned


def resolve_commit_sha(repo: str, ref: str, *, token: str | None) -> str:
    encoded_ref = quote(ref, safe="")
    _, payload = github_api_get(
        f"https://api.github.com/repos/{repo}/commits/{encoded_ref}",
        token=token,
    )
    if not isinstance(payload, dict) or "sha" not in payload:
        raise CheckError(f"Unexpected commit response for {repo}@{ref}")
    return validate_sha40(str(payload["sha"]), f"{repo}@{ref}")


def resolve_submodule_sha(
    repo: str,
    ref: str,
    submodule_path: str,
    *,
    token: str | None,
) -> str:
    encoded_ref = quote(ref, safe="")
    encoded_path = quote(submodule_path, safe="/")
    _, payload = github_api_get(
        f"https://api.github.com/repos/{repo}/contents/{encoded_path}?ref={encoded_ref}",
        token=token,
    )
    if not isinstance(payload, dict) or payload.get("type") != "submodule" or "sha" not in payload:
        raise CheckError(
            f"Expected submodule entry at {repo}@{ref}:{submodule_path}, got: {payload!r}"
        )
    return validate_sha40(str(payload["sha"]), f"{repo}@{ref}:{submodule_path}")


def release_exists(repo: str, tag: str, *, token: str | None) -> bool:
    encoded_tag = quote(tag, safe="")
    status, _ = github_api_get(
        f"https://api.github.com/repos/{repo}/releases/tags/{encoded_tag}",
        token=token,
        allow_404=True,
    )
    return status == 200


def write_github_outputs(outputs: dict[str, str], output_file: str | None) -> None:
    if not output_file:
        return
    with Path(output_file).open("a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            if "\n" in value or "\r" in value:
                raise CheckError(f"Output value for {key} contains newline characters.")
            handle.write(f"{key}={value}\n")


def evaluate_upstream(
    *,
    upstream_crossdesk_repo: str,
    target_repo: str,
    tag_suffix: str,
    force_build: bool,
    resolve_only: bool,
    token: str | None,
) -> dict[str, str]:
    _, releases = github_api_get(
        f"https://api.github.com/repos/{upstream_crossdesk_repo}/releases?per_page=30",
        token=token,
    )
    if not isinstance(releases, list):
        raise CheckError(f"Unexpected releases list response from {upstream_crossdesk_repo}")

    latest_release = select_latest_desktop_release(releases)
    upstream_tag = str(latest_release["tag_name"]).strip()
    crossdesk_sha = resolve_commit_sha(upstream_crossdesk_repo, upstream_tag, token=token)
    target_release_tag = f"{upstream_tag}{tag_suffix}"

    if resolve_only:
        already_published = False
        should_build = True
    else:
        already_published = release_exists(target_repo, target_release_tag, token=token)
        should_build = force_build or not already_published

    minirtc_sha = ""
    if should_build:
        minirtc_sha = resolve_submodule_sha(
            upstream_crossdesk_repo,
            crossdesk_sha,
            MINIRTC_SUBMODULE_PATH,
            token=token,
        )

    return {
        "should_build": "true" if should_build else "false",
        "already_published": "true" if already_published else "false",
        "upstream_tag": upstream_tag,
        "release_tag": target_release_tag,
        "crossdesk_ref": crossdesk_sha,
        "minirtc_ref": minirtc_sha,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check upstream CrossDesk releases and resolve build parameters."
    )
    parser.add_argument(
        "--upstream-crossdesk",
        default="kunkundi/crossdesk",
        help="Upstream CrossDesk GitHub repo (default: kunkundi/crossdesk)",
    )
    parser.add_argument(
        "--target-repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="Current repository in owner/name format (default: $GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--tag-suffix",
        default="-amf-fix",
        help="Suffix appended to upstream tag for release deduplication (default: -amf-fix)",
    )
    parser.add_argument(
        "--force-build",
        action="store_true",
        help="Trigger build even if the target release tag already exists",
    )
    parser.add_argument(
        "--resolve-only",
        action="store_true",
        help="Resolve latest upstream CrossDesk release and pinned MiniRTC submodule SHA without release deduplication",
    )
    args = parser.parse_args()

    if not args.resolve_only and not args.target_repo:
        print("[ERROR] --target-repo or GITHUB_REPOSITORY is required.", file=sys.stderr)
        return 1

    token = os.environ.get("GITHUB_TOKEN") or None
    try:
        result = evaluate_upstream(
            upstream_crossdesk_repo=args.upstream_crossdesk,
            target_repo=args.target_repo,
            tag_suffix=args.tag_suffix,
            force_build=args.force_build,
            resolve_only=args.resolve_only,
            token=token,
        )
        write_github_outputs(result, os.environ.get("GITHUB_OUTPUT"))
    except CheckError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print(f"Upstream desktop release : {result['upstream_tag']}")
    print(f"CrossDesk commit SHA     : {result['crossdesk_ref']}")
    print(f"Target release tag       : {result['release_tag']}")
    if not args.resolve_only:
        print(f"Already published        : {result['already_published']}")
    if result["should_build"] == "true":
        print(f"MiniRTC submodule SHA    : {result['minirtc_ref']}")
        if args.resolve_only:
            print("[ACTION] Resolved latest upstream CrossDesk release and pinned MiniRTC submodule.")
        else:
            print("[ACTION] New upstream release detected (or force_build=true) -> trigger build.")
    else:
        print("[SKIP] Target release tag already exists in this repository; nothing to build.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
