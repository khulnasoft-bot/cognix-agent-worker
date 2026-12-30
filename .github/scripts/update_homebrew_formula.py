#!/usr/bin/env python3
"""Update the cognix-agent-worker Homebrew formula for a release.

`brew bump` only understands a single top-level `url`/`sha256` stanza, while
the formula publishes platform-specific archives inside `on_macos`/`on_linux`
blocks. This script updates the version and every platform checksum and opens
a pull request against nrelab/homebrew-cognix.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

FORMULA_REPO = "nrelab/homebrew-cognix"
FORMULA_BRANCH = "main"
FORMULA_PATH = "Formula/cognix-agent-worker.rb"
ASSET_PLATFORMS = (
    "darwin-arm64",
    "darwin-amd64",
    "linux-arm64",
    "linux-amd64",
)
TAG_RE = re.compile(r"^v\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$")
VERSION_RE = re.compile(r'(?m)^(  version )"[^"]+"$')
CHECKSUM_RE = re.compile(
    r'(?P<prefix>url\s+"[^"]*/v#\{version\}/cognix-agent-worker-'
    r'(?P<platform>[^"/]+)\.tar\.gz"\s*\n\s*sha256\s+")'
    r'(?P<old>[0-9a-f]{64})(?P<suffix>")'
)
API_ROOT = "https://api.github.com"
USER_AGENT = "cognix-agent-worker-release-bot"


def log(message: str) -> None:
    print(message, flush=True)


def download_sha256(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    with urllib.request.urlopen(request, timeout=120) as response:
        while chunk := response.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def github(
    method: str,
    path: str,
    token: str,
    *,
    data: dict | None = None,
    expected: tuple[int, ...] = (200,),
) -> object | None:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        f"{API_ROOT}{path}", data=body, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            status = response.status
            payload = response.read()
    except urllib.error.HTTPError as error:
        if error.code in expected:
            status = error.code
            payload = error.read()
        else:
            detail = error.read().decode(errors="replace")
            raise SystemExit(f"GitHub API {method} {path} failed ({error.code}): {detail}") from error

    if status not in expected:
        raise SystemExit(f"Unexpected GitHub API status for {method} {path}: {status}")
    if status == 404 or not payload:
        return None
    return json.loads(payload)


def decode_content(file_info: dict) -> str:
    return base64.b64decode(file_info["content"]).decode()


def update_formula(content: str, version: str, checksums: dict[str, str]) -> str:
    updated, version_count = VERSION_RE.subn(f'  version "{version}"', content, count=1)
    if version_count != 1:
        raise SystemExit("Could not find the formula version stanza")

    seen: set[str] = set()

    def replace_checksum(match: re.Match[str]) -> str:
        platform = match.group("platform")
        if platform not in checksums:
            raise SystemExit(f"Unexpected formula platform artifact: {platform}")
        if platform in seen:
            raise SystemExit(f"Duplicate formula platform artifact: {platform}")
        seen.add(platform)
        return f"{match.group('prefix')}{checksums[platform]}{match.group('suffix')}"

    updated, checksum_count = CHECKSUM_RE.subn(replace_checksum, updated)
    missing = sorted(set(checksums) - seen)
    if missing:
        raise SystemExit(
            "Formula does not contain url/sha256 blocks for: " + ", ".join(missing)
        )
    if checksum_count != len(checksums):
        raise SystemExit(
            f"Updated {checksum_count} checksum blocks, expected {len(checksums)}"
        )
    return updated


def main() -> int:
    release_tag = os.environ.get("RELEASE_TAG", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    source_repo = os.environ.get("GITHUB_REPOSITORY", "nrelab/cognix-agent-worker")
    dry_run = "--dry-run" in sys.argv[1:]

    if not TAG_RE.fullmatch(release_tag):
        raise SystemExit(f"Unexpected release tag: {release_tag!r}")
    if not token and not dry_run:
        raise SystemExit("GH_TOKEN is required")
    version = release_tag[1:]

    checksums: dict[str, str] = {}
    for platform in ASSET_PLATFORMS:
        asset = f"cognix-agent-worker-{platform}.tar.gz"
        url = f"https://github.com/{source_repo}/releases/download/{release_tag}/{asset}"
        log(f"Downloading {asset}...")
        checksums[platform] = download_sha256(url)
        log(f"  sha256 {checksums[platform]}")

    content_path = f"/repos/{FORMULA_REPO}/contents/{FORMULA_PATH}?ref={FORMULA_BRANCH}"
    main_file = github("GET", content_path, token)
    assert isinstance(main_file, dict)
    original = decode_content(main_file)
    updated = update_formula(original, version, checksums)

    if updated == original:
        log(f"Formula is already updated to {version}.")
        return 0

    if dry_run:
        sys.stdout.writelines(
            difflib.unified_diff(
                original.splitlines(keepends=True),
                updated.splitlines(keepends=True),
                fromfile=f"a/{FORMULA_PATH}",
                tofile=f"b/{FORMULA_PATH}",
            )
        )
        return 0

    main_ref = github("GET", f"/repos/{FORMULA_REPO}/git/ref/heads/{FORMULA_BRANCH}", token)
    assert isinstance(main_ref, dict)
    main_commit = main_ref["object"]["sha"]

    branch = f"bump-cognix-agent-worker-{version}"
    quoted_branch = urllib.parse.quote(branch, safe="")
    branch_ref = github(
        "GET",
        f"/repos/{FORMULA_REPO}/git/ref/heads/{quoted_branch}",
        token,
        expected=(200, 404),
    )

    if branch_ref is None:
        github(
            "POST",
            f"/repos/{FORMULA_REPO}/git/refs",
            token,
            data={"ref": f"refs/heads/{branch}", "sha": main_commit},
            expected=(201,),
        )
        branch_original = original
        file_sha = main_file["sha"]
    else:
        branch_file = github(
            "GET",
            f"/repos/{FORMULA_REPO}/contents/{FORMULA_PATH}?ref={quoted_branch}",
            token,
        )
        assert isinstance(branch_file, dict)
        branch_original = decode_content(branch_file)
        file_sha = branch_file["sha"]

    branch_content = update_formula(branch_original, version, checksums)
    if branch_content != branch_original:
        github(
            "PUT",
            f"/repos/{FORMULA_REPO}/contents/{FORMULA_PATH}",
            token,
            data={
                "message": f"cognix-agent-worker {version}",
                "content": base64.b64encode(branch_content.encode()).decode(),
                "sha": file_sha,
                "branch": branch,
            },
            expected=(200, 201),
        )

    query = urllib.parse.urlencode(
        {"state": "open", "head": f"{FORMULA_REPO.split('/', 1)[0]}:{branch}"}
    )
    pulls = github("GET", f"/repos/{FORMULA_REPO}/pulls?{query}", token)
    assert isinstance(pulls, list)
    if pulls:
        log(f"Pull request already open: {pulls[0]['html_url']}")
        return 0

    pull = github(
        "POST",
        f"/repos/{FORMULA_REPO}/pulls",
        token,
        data={
            "title": f"cognix-agent-worker {version}",
            "head": branch,
            "base": FORMULA_BRANCH,
            "body": (
                f"Automated formula update for `{release_tag}`.\n\n"
                f"- Release: https://github.com/{source_repo}/releases/tag/{release_tag}\n"
                f"- Docker image: `khulnasoft/cognix-agent-worker:{release_tag}`\n"
            ),
        },
        expected=(201,),
    )
    assert isinstance(pull, dict)
    log(f"Opened pull request: {pull['html_url']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
