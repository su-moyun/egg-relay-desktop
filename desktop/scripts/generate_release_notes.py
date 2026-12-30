"""Generate readable Chinese GitHub Release notes for Egg Relay Desktop.

Priority order:
1. Extract the matching version section (``## v<version>`` or ``## <version>``)
   from ``desktop/CHANGELOG.md`` as the primary release summary.
2. Collect non-merge git commits from the previous ``v*`` tag to ``HEAD``
   (stripping conventional-commit / bracket prefixes) as commit details, and as
   an automatic fallback when ``CHANGELOG.md`` does not yet have an entry for
   the release version.
3. Append GitHub's ``**Full Changelog**: https://github.com/<repo>/compare/...``
   comparison link when a previous tag is found.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable

DEFAULT_REPO = "su-moyun/egg-relay-desktop"
DEFAULT_CHANGELOG = "desktop/CHANGELOG.md"

_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_VERSION_TOKEN_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*(?:-[0-9A-Za-z.-]+)?)(?:$|\s|[-—–(\[（:])")
_COMMIT_PREFIX_RE = re.compile(
    r"^(?:\[[^\]]+\]\s*|(?:feat|fix|chore|docs|refactor|perf|test|build|ci|style|revert)(?:\([^)]*\))?!?:\s*)+",
    re.IGNORECASE,
)


def normalize_version(raw: str) -> str:
    """Strip whitespace and a leading ``v``/``V`` from a version string."""
    text = str(raw or "").strip()
    if text[:1] in ("v", "V") and len(text) > 1 and text[1].isdigit():
        return text[1:]
    return text


def _version_sort_key(raw: str) -> tuple[tuple[int, ...], int, str]:
    ver = normalize_version(raw)
    match = re.match(r"^(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?", ver)
    if not match:
        return ((0,), 0, ver.lower())
    nums = tuple(int(part) for part in match.group(1).split("."))
    while len(nums) > 1 and nums[-1] == 0:
        nums = nums[:-1]
    pre = (match.group(2) or "").strip().lower()
    return (nums, 0 if pre else 1, pre)


def extract_changelog_section(changelog_text: str, version: str) -> str:
    """Return the body under ``## v<version>`` / ``## <version>``, or ``""``."""
    target = normalize_version(version)
    if not target or not changelog_text:
        return ""

    normalized_text = changelog_text.replace("\r\n", "\n").replace("\r", "\n")
    capturing = False
    collected: list[str] = []

    for line in normalized_text.split("\n"):
        heading = _HEADING_RE.match(line)
        if heading:
            if capturing:
                break
            token_match = _VERSION_TOKEN_RE.match(heading.group(1).strip())
            if token_match and normalize_version(token_match.group(1)) == target:
                capturing = True
            continue
        if capturing:
            collected.append(line)

    return "\n".join(collected).strip()


def clean_commit_subject(subject: str) -> str:
    """Strip merge noise and leading conventional-commit / bracket tags."""
    text = str(subject or "").strip()
    if not text or text.lower().startswith("merge "):
        return ""
    cleaned = _COMMIT_PREFIX_RE.sub("", text).strip()
    return cleaned or text


def clean_commit_messages(messages: Iterable[str], *, max_commits: int = 30) -> list[str]:
    """Clean, deduplicate, and bound commit subjects while preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in messages:
        cleaned = clean_commit_subject(raw)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
        if len(result) >= max_commits:
            break
    return result


def _run_git(args: list[str], *, repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def find_previous_tag(version: str, *, repo_root: Path | str = ".") -> str:
    """Find the most recent ``v*`` tag reachable from HEAD excluding ``version``."""
    root = Path(repo_root)
    target = normalize_version(version)
    target_key = _version_sort_key(target) if target else None

    output = _run_git(["tag", "--merged", "HEAD", "--list", "v*"], repo_root=root)
    if not output:
        output = _run_git(["tag", "--list", "v*"], repo_root=root)
    if not output:
        return ""

    candidates = [
        line.strip()
        for line in output.splitlines()
        if line.strip() and normalize_version(line.strip()) != target
    ]
    if not candidates:
        return ""

    candidates.sort(key=_version_sort_key, reverse=True)
    if target_key is not None:
        older = [tag for tag in candidates if _version_sort_key(tag) < target_key]
        if older:
            return older[0]
    return candidates[0]


def collect_git_commits(
    prev_tag: str | None = None,
    *,
    repo_root: Path | str = ".",
    max_commits: int = 30,
) -> list[str]:
    """Collect cleaned non-merge commit subjects from ``prev_tag..HEAD``."""
    root = Path(repo_root)
    rev_range = f"{prev_tag}..HEAD" if prev_tag else "HEAD"
    output = _run_git(
        ["log", "--no-merges", f"-n{max(1, int(max_commits) * 2)}", "--pretty=format:%s", rev_range],
        repo_root=root,
    )
    if not output:
        return []
    return clean_commit_messages(output.splitlines(), max_commits=max_commits)


def build_release_notes(
    version: str,
    *,
    changelog_path: Path | str | None = None,
    changelog_text: str | None = None,
    repo: str = DEFAULT_REPO,
    repo_root: Path | str | None = None,
    prev_tag: str | None = None,
    commits: Iterable[str] | None = None,
    max_commits: int = 30,
) -> str:
    """Build Markdown release notes combining CHANGELOG entries and git commits."""
    ver = normalize_version(version)
    tag = f"v{ver}" if ver else str(version or "").strip()
    repo_slug = str(repo or DEFAULT_REPO).strip().strip("/") or DEFAULT_REPO

    text = changelog_text
    if text is None and changelog_path is not None:
        path = Path(changelog_path)
        if path.is_file():
            text = path.read_text(encoding="utf-8")
        else:
            text = ""

    section = extract_changelog_section(text or "", ver)

    if prev_tag is None:
        if repo_root is not None or commits is None:
            resolved_prev_tag = find_previous_tag(ver, repo_root=repo_root or Path("."))
        else:
            resolved_prev_tag = ""
    else:
        resolved_prev_tag = str(prev_tag).strip()

    if commits is None:
        resolved_commits = collect_git_commits(
            resolved_prev_tag or None,
            repo_root=repo_root or Path("."),
            max_commits=max_commits,
        )
    else:
        resolved_commits = clean_commit_messages(commits, max_commits=max_commits)

    blocks: list[str] = []
    if section:
        if section.lstrip().startswith("### "):
            blocks.append(section)
        else:
            blocks.append(f"### 本次更新说明\n\n{section}")
        if resolved_commits:
            commit_lines = "\n".join(f"- {item}" for item in resolved_commits)
            blocks.append(f"### 提交记录\n\n{commit_lines}")
    elif resolved_commits:
        commit_lines = "\n".join(f"- {item}" for item in resolved_commits)
        blocks.append(f"### 本次更新说明（自动整理自提交记录）\n\n{commit_lines}")
    else:
        blocks.append("### 本次更新说明\n\n- 常规维护与稳定性优化。")

    if resolved_prev_tag and tag:
        blocks.append(
            f"**Full Changelog**: https://github.com/{repo_slug}/compare/{resolved_prev_tag}...{tag}"
        )

    return "\n\n".join(blocks).strip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate GitHub Release notes from CHANGELOG.md and git history."
    )
    parser.add_argument("--version", required=True, help="Release version (e.g. 0.11.45.14 or v0.11.45.14)")
    parser.add_argument("--changelog", default=DEFAULT_CHANGELOG, help="Path to CHANGELOG.md")
    parser.add_argument("--out", default="", help="Output Markdown file path (stdout if omitted)")
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repository slug (owner/name)")
    parser.add_argument("--repo-root", default=".", help="Git repository root directory")
    parser.add_argument("--max-commits", type=int, default=30, help="Maximum commit entries to include")
    args = parser.parse_args(argv)

    notes = build_release_notes(
        args.version,
        changelog_path=args.changelog,
        repo=args.repo,
        repo_root=args.repo_root,
        max_commits=args.max_commits,
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(notes, encoding="utf-8")
    else:
        sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
