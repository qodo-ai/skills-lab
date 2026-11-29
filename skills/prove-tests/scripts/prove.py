#!/usr/bin/env python3
"""Prove that a change's tests test the change.

Runs each test file the change adds or modifies twice, in throwaway git
worktrees, never in the user's working tree:

  before  the code from the base of the change, with the change's test files
  after   the code with the change, uncommitted edits included

and classifies each file:

  proves          fails before, passes after: the tests catch the change
  proves (by error) fails before by crashing, not on an assertion: the old code broke,
                  but the test may not check the right result
  proves (weak)   fails before only because it can't import what the change adds
  doesn't prove   passes before and after: the tests would pass without the change
  broken          fails after: the tests don't pass with the change either
  can't run here  fails after during setup (imports, collection): an environment problem, not a verdict

Usage:
  prove.py [REPO] [--base REF] [--cmd "pytest -q {file}"] [--per-test] [--timeout 600] [--json]

--per-test (pytest) judges each test function on its own, so a file with one
test that proves the change doesn't hide another that doesn't.

Without --cmd it guesses the runner (pytest, vitest or jest). {file} is
replaced by each test file. Standard library and git only.
"""

from __future__ import annotations

import argparse
import json
import os
import ast
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TEST_FILE = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.py|[^/]+\.(test|spec)\.[jt]sx?)$")
SUPPORT_FILE = re.compile(r"(^|/)(conftest\.py|tests?/.*|__tests__/.*|fixtures?/.*|testdata/.*)$")
# The test can't run here at all: setup, not the test, is what failed.
ENV_ERROR = re.compile(r"ImportError while loading conftest|ERROR collecting|INTERNALERROR|"
                       r"No module named|command not found|ENOENT|Cannot find module '(?!\.)", re.I)
IMPORT_ERROR = re.compile(r"ModuleNotFoundError|ImportError|cannot import name|Cannot find module|"
                          r"Failed to resolve import|Failed to load url|does not provide an export named", re.I)


def git(root: Path, *args: str, check: bool = False) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if check and result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def default_base(root: Path) -> str:
    head = git(root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD").strip()
    return head or "origin/main"


def changed_paths(root: Path, merge_base: str) -> tuple[list[str], list[str], list[str]]:
    """(test files, other test support files, code files) changed since the merge-base, uncommitted included."""
    names = set(git(root, "diff", "--name-only", "--diff-filter=AMR", merge_base).split())
    names |= set(git(root, "ls-files", "--others", "--exclude-standard").split())
    tests = sorted(n for n in names if TEST_FILE.search(n))
    support = sorted(n for n in names if n not in tests and SUPPORT_FILE.search(n))
    code = sorted(n for n in names if n not in tests and n not in support)
    return tests, support, code


def guess_command(root: Path, tests: list[str]) -> str:
    if any(t.endswith(".py") for t in tests):
        return f"{sys.executable} -m pytest -q -p no:cacheprovider {{file}}"
    pkg = root / "package.json"
    if pkg.is_file():
        text = pkg.read_text(errors="replace")
        if "vitest" in text:
            return "npx vitest run {file}"
        if "jest" in text:
            return "npx jest {file}"
    raise SystemExit("Couldn't guess the test runner; pass --cmd, e.g. --cmd \"pytest -q {file}\"")


def make_worktree(root: Path, where: Path, ref: str, overlay: list[str]) -> None:
    """A detached worktree at ref, with files copied in from the user's working tree."""
    git(root, "worktree", "add", "--quiet", "--detach", str(where), ref, check=True)
    for rel in overlay:
        src, dst = root / rel, where / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    for deps in ("node_modules", ".venv", "venv"):
        if (root / deps).exists() and not (where / deps).exists():
            os.symlink(root / deps, where / deps)


def run(cmd: str, cwd: Path, rel: str, timeout: int) -> tuple[int, str]:
    try:
        result = subprocess.run(cmd.replace("{file}", shlex.quote(rel)), shell=True, cwd=cwd, capture_output=True,
                                text=True, timeout=timeout)
        return result.returncode, (result.stdout + result.stderr)[-4000:]
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"


def changed_test_functions(root: Path, merge_base: str, rel: str) -> set[str] | None:
    """Names of test functions in a file whose lines (decorators included) the change touched.
    None when the file is new, so every test in it counts."""
    if not git(root, "cat-file", "-t", f"{merge_base}:{rel}").strip():
        return None
    diff = git(root, "diff", "-U0", "--no-color", merge_base, "--", rel)
    lines = set()
    for m in re.finditer(r"^@@ .*?\+(\d+)(?:,(\d+))? @@", diff, re.M):
        start, count = int(m.group(1)), int(m.group(2) or 1)
        lines.update(range(start, start + max(count, 1)))
    try:
        tree = ast.parse((root / rel).read_text(errors="replace"))
    except SyntaxError:
        return None
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            first = min([d.lineno for d in node.decorator_list] + [node.lineno])
            if lines & set(range(first, (node.end_lineno or node.lineno) + 1)):
                names.add(node.name)
    return names


def test_name(node_id: str) -> str:
    """test_x from file::Class::test_x[param]."""
    return node_id.split("[", 1)[0].split("::")[-1]  # params can contain "::" (e.g. [::1]), so drop them first


def collect_pytest_ids(cmd: str, cwd: Path, rel: str, timeout: int) -> list[str]:
    """Test node ids in one file, collected with the new code (where they all import)."""
    code, out = run(cmd.replace("{file}", "--collect-only {file}"), cwd, rel, timeout)
    # Collection prints ids like file::Class::test[param]; keep the ones in this file.
    return [line.strip() for line in out.splitlines() if line.startswith(rel + "::")] if code == 0 else []


def classify(before: int, before_out: str, after: int, after_out: str = "") -> str:
    if after != 0:
        return "can't run here" if ENV_ERROR.search(after_out) else "broken"
    if before == 0:
        return "doesn't prove"
    if IMPORT_ERROR.search(before_out):
        return "proves (weak)"
    if re.search(r"AssertionError|\bassert\b|expect\(.*\)\.to|Expected|toBe|toEqual", before_out):
        return "proves"
    return "proves (by error)"


def tail(text: str, n: int = 12) -> str:
    return "\n".join(line for line in text.strip().splitlines()[-n:])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--base", help="git ref the change is compared against (default: origin's default branch)")
    parser.add_argument("--cmd", help='test command with {file}, e.g. "pytest -q {file}"')
    parser.add_argument("--timeout", type=int, default=600, help="seconds per test run")
    parser.add_argument("--per-test", action="store_true", help="pytest only: judge each test function separately")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    root = Path(git(Path(args.root), "rev-parse", "--show-toplevel").strip() or args.root).resolve()
    base = args.base or default_base(root)
    merge_base = git(root, "merge-base", base, "HEAD", check=True).strip()
    tests, support, code = changed_paths(root, merge_base)
    if not tests:
        print("The change adds or modifies no test files, so there is nothing to prove.")
        return 0
    if not code:
        print("The change touches only tests, so before and after run the same code. Nothing to prove against.")
        return 0
    cmd = args.cmd or guess_command(root, tests)

    results = []
    work = Path(tempfile.mkdtemp(prefix="prove-tests."))
    before_dir, after_dir = work / "before", work / "after"
    try:
        make_worktree(root, before_dir, merge_base, tests + support)
        make_worktree(root, after_dir, "HEAD", tests + support + code)
        targets = []
        for rel in tests:
            if args.per_test and "pytest" in cmd and rel.endswith(".py"):
                ids = collect_pytest_ids(cmd, after_dir, rel, args.timeout)
                touched = changed_test_functions(root, merge_base, rel)
                if touched is not None:
                    ids = [i for i in ids if test_name(i) in touched]
                targets += ids or [rel]
            else:
                targets.append(rel)
        for target in targets:
            b_code, b_out = run(cmd, before_dir, target, args.timeout)
            a_code, a_out = run(cmd, after_dir, target, args.timeout)
            results.append({"file": target, "verdict": classify(b_code, b_out, a_code, a_out),
                            "before_exit": b_code, "after_exit": a_code,
                            "before_tail": tail(b_out), "after_tail": tail(a_out)})
    finally:
        for wt in (before_dir, after_dir):
            git(root, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(work, ignore_errors=True)

    if args.json:
        json.dump({"base": base, "merge_base": merge_base, "command": cmd, "code_changed": code,
                   "results": results}, sys.stdout, indent=2)
        print()
        return 0
    print(f"# Do the tests prove the change?\n\n- Change: {len(code)} code file(s) since {base} (merge-base {merge_base[:8]})")
    print(f"- Command: `{cmd}`\n- Ran in throwaway worktrees; your working tree was not touched.\n")
    print("| test | verdict | before (old code) | after (new code) |\n|---|---|---|---|")
    for r in results:
        print(f"| {r['file']} | **{r['verdict']}** | exit {r['before_exit']} | exit {r['after_exit']} |")
    for r in results:
        if r["verdict"] == "doesn't prove":
            continue
        side = "after" if r["verdict"] in ("broken", "can't run here") else "before"
        why = {"after": "why it fails with the change", "before": "how the old code fails it (the evidence)"}[side]
        print(f"\n## {r['file']}: {r['verdict']}\n\nLast lines of the {side} run, {why}:\n```\n{r[side + '_tail']}\n```")
    return 0


if __name__ == "__main__":
    sys.exit(main())
