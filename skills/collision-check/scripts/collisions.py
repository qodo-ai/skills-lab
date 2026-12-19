#!/usr/bin/env python3
"""Find in-flight work that will collide with your change, and prove each collision.

For the change on the current branch (committed and uncommitted), it reports:

  base drift   commits that landed on the base branch since you branched and
               touch your files, and whether your change still merges into it
  open PRs     open pull requests that touch the same files, each test-merged
               against your change with `git merge-tree` (in memory: your
               working tree, index and branches are never touched)

Every collision is labelled with evidence:
  conflicts         the merge fails; the conflicting files are listed
  same files, clean the merge succeeds, but the same files change (read both
                    diffs for semantic overlap)

Usage:
  collisions.py [REPO] [--base REF] [--max-prs N] [--no-fetch] [--json]

Needs git 2.38+ (merge-tree --write-tree) and the gh CLI, signed in. It
fetches the base branch and the heads of overlapping PRs (refs only). Standard
library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from pathlib import Path


HOT_THRESHOLD = 5  # a file touched by this many open PRs counts as shared ground


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def out(root: Path, *args: str) -> str:
    return git(root, *args).stdout.strip()


def my_change(root: Path, base: str) -> tuple[str, str, list[str]]:
    """(merge-base, a commit holding your change including uncommitted edits, files changed)."""
    merge_base = out(root, "merge-base", base, "HEAD")
    if not merge_base:
        raise SystemExit(f"No common history between HEAD and {base}")
    # `git stash create` makes a commit of tracked uncommitted edits without touching anything.
    mine = out(root, "stash", "create") or out(root, "rev-parse", "HEAD")
    files = sorted(set(out(root, "diff", "--name-only", merge_base, mine).split()))
    return merge_base, mine, files


def test_merge(root: Path, ours: str, theirs: str) -> tuple[bool, list[str]]:
    """Merge in memory. (clean, conflicting files)."""
    result = git(root, "merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs)
    if result.returncode == 0:
        return True, []
    lines = result.stdout.splitlines()
    return False, [line for line in lines[1:] if line.strip()]  # first line is the tree id


def open_prs(root: Path, limit: int) -> list[dict]:
    result = subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--limit", str(limit), "--json",
         "number,title,author,headRefName,headRefOid,files,updatedAt,isDraft,url"],
        cwd=root, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(f"gh pr list failed: {result.stderr.strip()} (is gh signed in?)")
    return json.loads(result.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--base", help="base branch on origin (default: origin's default branch)")
    parser.add_argument("--max-prs", type=int, default=15, help="overlapping PRs to test-merge (default 15)")
    parser.add_argument("--no-fetch", action="store_true", help="use refs already fetched")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    root = Path(out(Path(args.root), "rev-parse", "--show-toplevel") or args.root).resolve()
    base_branch = args.base or out(root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD").removeprefix("origin/") or "main"
    base = f"origin/{base_branch}"
    if not args.no_fetch:
        git(root, "fetch", "--quiet", "origin", base_branch)
    branch = out(root, "branch", "--show-current")
    merge_base, mine, files = my_change(root, base)
    if not files:
        print(f"No changes on this branch against {base}: nothing can collide yet.")
        return 0
    mine_set = set(files)

    # Base drift: what landed since you branched.
    landed = out(root, "log", "--format=%h %ad %an: %s", "--date=short", f"{merge_base}..{base}", "--", *files)
    base_clean, base_conflicts = test_merge(root, mine, base)

    # Open PRs touching the same files.
    today = dt.datetime.now(dt.timezone.utc)
    overlaps = []
    head = out(root, "rev-parse", "HEAD")
    prs = open_prs(root, 200)
    for pr in prs:
        if pr["headRefName"] == branch or pr["headRefOid"] == head:
            continue  # this branch's own PR
        shared = sorted(mine_set & {f["path"] for f in pr.get("files", [])})
        if shared:
            age = (today - dt.datetime.fromisoformat(pr["updatedAt"].replace("Z", "+00:00"))).days
            overlaps.append({"number": pr["number"], "title": pr["title"], "author": pr["author"]["login"],
                             "url": pr["url"], "draft": pr["isDraft"], "updated_days_ago": age,
                             "shared_files": shared, "head": pr["headRefOid"]})
    overlaps.sort(key=lambda p: (-len(p["shared_files"]), p["updated_days_ago"]))
    # Files that many open PRs touch (shared config, lockfiles) collide by design; clean overlaps
    # on only those files are summarized instead of listed one by one.
    touch_count: dict[str, int] = {}
    for pr in prs:
        for f in pr.get("files", []):
            touch_count[f["path"]] = touch_count.get(f["path"], 0) + 1
    hot = {f for f in files if touch_count.get(f, 0) >= HOT_THRESHOLD}
    for pr in overlaps[: args.max_prs]:
        if not args.no_fetch:
            git(root, "fetch", "--quiet", "origin", f"refs/pull/{pr['number']}/head")
        if git(root, "cat-file", "-e", pr["head"]).returncode != 0:
            pr["verdict"], pr["conflicts"] = "not fetched", []
            continue
        clean, conflicts = test_merge(root, mine, pr["head"])
        pr["verdict"] = "same files, clean" if clean else "conflicts"
        pr["conflicts"] = conflicts
    for pr in overlaps[args.max_prs:]:
        pr["verdict"], pr["conflicts"] = "not tested", []

    result = {"repo": root.name, "branch": branch, "base": base, "merge_base": merge_base[:10],
              "your_files": files, "base_landed": landed.splitlines(),
              "base_merge": "clean" if base_clean else "conflicts", "base_conflicts": base_conflicts,
              "hot_files": sorted(hot), "open_pr_overlaps": overlaps}
    if args.json:
        json.dump(result, sys.stdout, indent=2)
        print()
        return 0

    print(f"# Collision check: {root.name} ({branch or 'detached'} vs {base})\n")
    print(f"- Your change: {len(files)} file(s) since {merge_base[:10]}, uncommitted edits included")
    print(f"\n## Base drift\n")
    if landed:
        print(f"{len(landed.splitlines())} commit(s) landed on {base} since you branched and touch your files:")
        for line in landed.splitlines()[:15]:
            print(f"- {line}")
    else:
        print(f"Nothing landed on {base} that touches your files.")
    print(f"\nTest merge into {base}: **{'clean' if base_clean else 'CONFLICTS'}**"
          + (f" in {', '.join(base_conflicts)}" if base_conflicts else ""))
    print(f"\n## Open PRs touching your files ({len(overlaps)})\n")
    if not overlaps:
        print("None.")
    else:
        quiet = [p for p in overlaps if p["verdict"] in ("same files, clean", "not tested")
                 and set(p["shared_files"]) <= hot]
        listed = [p for p in overlaps if p not in quiet]
        if hot:
            print(f"Shared ground (touched by {HOT_THRESHOLD}+ open PRs): {', '.join(sorted(hot))}. "
                  f"{len(quiet)} PR(s) overlap you only there and merge cleanly or weren't tested; they aren't listed.\n")
        print("| PR | author | updated | shared files | test merge |\n|---|---|---|---|---|")
        for pr in listed:
            verdict = pr["verdict"] + (f": {', '.join(pr['conflicts'][:3])}" if pr["conflicts"] else "")
            draft = " (draft)" if pr["draft"] else ""
            print(f"| #{pr['number']}{draft} {pr['title'][:50]} | {pr['author']} | {pr['updated_days_ago']}d ago "
                  f"| {len(pr['shared_files'])}: {', '.join(pr['shared_files'][:2])}{' …' if len(pr['shared_files']) > 2 else ''} "
                  f"| {verdict} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
