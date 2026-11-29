#!/usr/bin/env python3
"""Find code in a change that claims more than it proves.

Scans only the lines a change adds (Python and JavaScript/TypeScript) and
reports candidates, each with file:line and the claim it makes:

  type-claim      a cast or assertion that tells the type checker to trust it
  ignored-check   a pragma that silences a type checker or linter
  swallowed       an error caught and dropped
  silent-default  a fallback that turns missing data into a normal-looking value
  unchecked-mock  a test double with no spec, or a mocked module
  skipped-test    a test switched off
  no-assertion    a test that checks nothing
  placeholder     unfinished code (TODO, NotImplementedError, "for now")
  narration       a comment that repeats the next line of code
  removed-tests   test functions the change deletes (deleting a test claims it's redundant)

Scoped pragmas that name the error (`# type: ignore[attr-defined]`,
`# noqa: E501`, `eslint-disable-next-line rule`) state what they silence and
aren't reported; bare ones are. A candidate is not a defect: the model decides whether evidence nearby backs
each claim (a check, a parse at the boundary, a test, a comment saying why
it's safe).

Usage:
  scan.py [REPO] [--base REF] [--json]

Without --base it scans uncommitted changes, or the last commit if there are
none. Standard library only. Reads git and files; changes nothing.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

PY = {".py"}
JS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
TEST_FILE = re.compile(r"(^|/)(test_[^/]+\.py|[^/]+_test\.py|[^/]+\.(test|spec)\.[jt]sx?|tests?/[^/]+\.py)$")

# (category, language set, pattern, claim). Applied to each added line.
LINE_RULES = [
    ("type-claim", JS, r"\bas\s+(unknown|any)\s+as\b", "asserts a type through unknown/any, discarding what the checker knew"),
    ("type-claim", JS, r"(?<![\w.])as\s+(?!const\b)[A-Za-z_{\[(]", "asserts a type instead of checking it"),
    ("type-claim", JS, r"[\w\])]![.\[]", "asserts a value is never null or undefined"),
    ("type-claim", JS, r":\s*any\b|<any>|\bas any\b", "gives up on the type with any"),
    ("type-claim", PY, r"\bcast\(", "asserts a type with cast() instead of checking it"),
    ("type-claim", PY, r"(:|->)\s*Any\b", "gives up on the type with Any"),
    ("ignored-check", JS, r"@ts-(ignore|nocheck)\b|@ts-expect-error\s*(\*/)?\s*$", "silences the type checker without saying why"),
    ("ignored-check", JS, r"eslint-disable(?!-next-line\s+\S|-line\s+\S)\s*(\*/)?\s*$", "turns off every lint rule here"),
    ("ignored-check", PY, r"#\s*type:\s*ignore(?!\[)", "silences every type error on the line"),
    ("ignored-check", PY, r"#\s*noqa(?!:)", "silences every lint rule on the line"),
    ("swallowed", JS, r"catch\s*(\([^)]*\))?\s*\{\s*\}", "catches an error and drops it"),
    ("swallowed", JS, r"\.catch\(\s*\(\s*\w*\s*\)\s*=>\s*(\{\s*\}|undefined|null)\s*\)", "drops a rejected promise"),
    ("silent-default", JS, r"^\s*(return\b|(const|let|var)?\s*[\w.]+\s*[:=](?!=)).*(\?\?|\|\|)\s*(''|\"\"|\[\]|\{\})\s*[;,]?\s*$",
     "stores or returns an empty value in place of missing data, so it looks normal downstream"),
    ("silent-default", PY, r"^\s*(return\b|[\w.\[\]'\"]+\s*=(?!=)).*(\bor\s+(''|\"\"|\[\]|\{\})|\.get\([^,()]+,\s*(''|\"\"|\[\]|\{\})\))\s*$",
     "stores or returns an empty value in place of missing data, so it looks normal downstream"),
    ("unchecked-mock", JS, r"\b(jest|vi)\.(mock|doMock|unstable_mockModule)\(", "replaces a whole module, so the test can't see its real contract"),
    ("unchecked-mock", PY, r"\b(Magic|Async)?Mock\(\s*\)", "a double with no spec accepts calls the real object would reject"),
    ("unchecked-mock", PY, r"\bpatch(\.object)?\((?![^)]*\b(autospec|spec|spec_set)\s*=)", "a patch without autospec accepts any call signature"),
    ("skipped-test", JS, r"\b(it|test|describe)\.(skip|todo)\(|\bx(it|describe)\(", "switches a test off"),
    ("skipped-test", JS, r"\b(it|test|describe)\.only\(", "runs only this test, silently skipping the rest"),
    ("skipped-test", PY, r"@(pytest\.mark\.(skip|xfail)|unittest\.skip)", "switches a test off"),
    ("placeholder", PY | JS, r"\b(TODO|FIXME|XXX|HACK)\b|\bfor now\b|\btemporar(y|ily)\b|\bplaceholder\b", "marks unfinished work"),
    ("placeholder", PY, r"raise NotImplementedError", "ships a function that isn't implemented"),
    ("placeholder", JS, r"throw new Error\(\s*['\"](not implemented|todo)", "ships a function that isn't implemented"),
]
COMMENT = {".py": re.compile(r"^\s*#\s?(.*)$")}
COMMENT_JS = re.compile(r"^\s*//\s?(.*)$")


REMOVED_TESTS: dict[str, int] = {}  # test file -> test functions the change deletes


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True).stdout


def added_lines(root: Path, base: str | None) -> tuple[dict[str, set[int]], str]:
    """file -> line numbers added by the change, and a description of what was compared."""
    if base:
        merge_base = git(root, "merge-base", base, "HEAD").strip() or base
        diff = git(root, "diff", "-U0", "--no-color", merge_base)  # committed + uncommitted, against the merge-base
        what = f"changes since {base} (merge-base {merge_base[:8]}), including uncommitted"
    else:
        diff = git(root, "diff", "-U0", "--no-color", "HEAD")
        what = "uncommitted changes"
        if not diff.strip():
            diff = git(root, "diff", "-U0", "--no-color", "HEAD~1", "HEAD")
            what = "the last commit"
    added: dict[str, set[int]] = {}
    current = old_file = None
    REMOVED_TESTS.clear()
    for line in diff.splitlines():
        if line.startswith("--- "):
            old_file = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("-") and old_file and TEST_FILE.search(old_file) and \
                re.match(r"-\s*(async\s+)?def test\w*\(|-\s*(it|test)\(\s*['\"`]", line):
            REMOVED_TESTS[old_file] = REMOVED_TESTS.get(old_file, 0) + 1
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@") and current:
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            start, count = int(m.group(1)), int(m.group(2) or 1)
            added.setdefault(current, set()).update(range(start, start + count))
    return added, what


STOP_WORDS = {"the", "and", "for", "from", "with", "into", "this", "that", "then", "than", "its", "our", "are",
              "was", "were", "will", "all", "any", "out", "set", "get", "new", "now", "use", "using"}


def words(text: str) -> list[str]:
    split = re.sub(r"([a-z])([A-Z])", r"\1 \2", text).replace("_", " ")
    return [w.lower() for w in re.findall(r"[A-Za-z]{3,}", split) if w.lower() not in STOP_WORDS]


def narration(lines: list[str], index: int, comment_re: re.Pattern) -> bool:
    """A short comment block whose words nearly all appear in the code line right after it.
    Judged once, on the block's last line, with the whole block's text."""
    if not comment_re.match(lines[index]) or index + 1 >= len(lines) or comment_re.match(lines[index + 1]):
        return False
    first = index
    while first > 0 and comment_re.match(lines[first - 1]):
        first -= 1
    text = " ".join(comment_re.match(lines[i]).group(1) for i in range(first, index + 1))
    if re.search(r"\b(because|since|so that|otherwise|to avoid|in order|unless|must|never|why|note|workaround|keep|"
                 r"aren't|isn't|don't|doesn't|won't|can't)\b", text, re.I):
        return False  # a comment that gives a reason or a constraint isn't narration
    said = words(text)
    nxt = lines[index + 1]
    if not said or len(said) > 10 or not nxt.strip():
        return False
    code = set(words(nxt))
    overlap = sum(w in code or w.rstrip("s") in code for w in said) / len(said)
    return len(said) >= 2 and overlap >= (0.5 if len(said) <= 4 else 0.7)


def python_ast_findings(path: Path, rel: str, added: set[int], text: str) -> list[dict]:
    """Findings that need the syntax tree: swallowed exceptions, tests without assertions."""
    out = []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return out
    is_test = bool(TEST_FILE.search(rel))
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.lineno in added:
            body = node.body
            quiet = all(isinstance(b, ast.Pass) or (isinstance(b, ast.Expr) and isinstance(b.value, ast.Constant))
                        or isinstance(b, ast.Continue) or (isinstance(b, ast.Return) and b.value is None) for b in body)
            if quiet:
                caught = ast.unparse(node.type) if node.type else "everything"
                out.append(finding("swallowed", rel, node.lineno, f"catches {caught} and drops it", text))
        if is_test and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test") \
                and node.lineno in added:
            src = ast.unparse(node)
            if not re.search(r"\bassert\b|\.assert\w*\(|raises\(|\bexpect\(|self\.fail\(", src):
                out.append(finding("no-assertion", rel, node.lineno, f"test {node.name} asserts nothing", text))
    return out


def full_call(lines: list[str], index: int, name: str) -> str:
    """The text of a call that may span several lines, from `name(` to its closing parenthesis."""
    text = "\n".join(lines[index:index + 15])
    start = text.find(name)
    depth, end = 0, len(text)
    for i in range(text.find("(", start), len(text)):
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        if depth == 0:
            end = i + 1
            break
    return text[start:end]


def positional_args(call: str) -> int:
    """Top-level positional arguments in a call's text."""
    inner = call[call.find("(") + 1:-1]
    depth, parts, cur = 0, [], ""
    for ch in inner:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return sum(1 for p in parts if p.strip() and not re.match(r"\s*\w+\s*=[^=]", p))


def typing_cast(text: str) -> bool:
    """Whether `cast` in this file is typing.cast (a claim), not a SQL cast such as sqlalchemy.cast."""
    if re.search(r"from\s+sqlalchemy[\w.]*\s+import\s+[^\n]*\bcast\b", text):
        return bool(re.search(r"\btyping\.cast\(", text))
    return bool(re.search(r"from\s+typing(_extensions)?\s+import\s+[^\n]*\bcast\b|\btyping\.cast\(", text))


def finding(category: str, rel: str, line: int, claim: str, text: str) -> dict:
    source = text.splitlines()[line - 1].strip() if 0 < line <= len(text.splitlines()) else ""
    return {"category": category, "file": rel, "line": line, "claim": claim, "code": source[:160]}


def js_test_findings(rel: str, added: set[int], text: str) -> list[dict]:
    """JS/TS tests added by the change whose body has no expect/assert."""
    out = []
    if not TEST_FILE.search(rel):
        return out
    lines = text.splitlines()
    for i, line in enumerate(lines, 1):
        m = re.match(r"\s*(it|test)\(\s*(['\"`])(.+?)\2", line)
        if not m or i not in added:
            continue
        depth, body = 0, []
        for j in range(i - 1, min(len(lines), i + 200)):
            depth += lines[j].count("{") - lines[j].count("}")
            body.append(lines[j])
            if depth <= 0 and j > i - 1:
                break
        if not re.search(r"\bexpect\(|\bassert[\w.]*\(|\.should\b|toMatch|rejects|resolves", "\n".join(body)):
            out.append(finding("no-assertion", rel, i, f"test \"{m.group(3)[:60]}\" asserts nothing", text))
    return out


def scan(root: Path, added: dict[str, set[int]]) -> list[dict]:
    results: list[dict] = []
    for rel, numbers in sorted(added.items()):
        path = root / rel
        suffix = path.suffix
        if suffix not in PY | JS or not path.is_file():
            continue
        text = path.read_text(errors="replace")
        lines = text.splitlines()
        comment_re = COMMENT.get(suffix, COMMENT_JS)
        is_test = bool(TEST_FILE.search(rel))
        for number in sorted(numbers):
            if number > len(lines):
                continue
            line = lines[number - 1]
            matched: set[str] = set()
            for category, langs, pattern, claim in LINE_RULES:
                if suffix not in langs or category in matched:
                    continue
                if category == "unchecked-mock" and "patch" in pattern and re.search(r"\bpatch(\.object)?\(", line):
                    call = full_call(lines, number - 1, "patch")
                    if re.search(r"\b(autospec|spec|spec_set|new|new_callable)\s*=", call) or positional_args(call) >= 2 + call.startswith("patch.object"):
                        continue
                if category == "type-claim" and "cast" in pattern and not typing_cast(text):
                    continue
                if category in ("unchecked-mock", "skipped-test") and not is_test:
                    continue
                if category == "type-claim" and re.match(r"\s*(import|export)\b.*\bas\b", line):
                    continue
                if category == "type-claim" and re.match(r"\s*(//|#|\*)", line):
                    continue
                if re.search(pattern, line):
                    results.append(finding(category, rel, number, claim, text))
                    matched.add(category)
            if narration(lines, number - 1, comment_re):
                results.append(finding("narration", rel, number, "comment repeats the next line instead of saying why", text))
        if suffix in PY:
            results += python_ast_findings(path, rel, numbers, text)
        else:
            results += js_test_findings(rel, numbers, text)
    order = ["swallowed", "type-claim", "ignored-check", "silent-default", "unchecked-mock", "no-assertion",
             "skipped-test", "placeholder", "narration"]
    unique = {(r["file"], r["line"], r["category"]): r for r in results}
    return sorted(unique.values(), key=lambda r: (order.index(r["category"]), r["file"], r["line"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--base", help="git ref the change is compared against, such as origin/main")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    root = Path(git(Path(args.root), "rev-parse", "--show-toplevel").strip() or args.root).resolve()

    added, what = added_lines(root, args.base)
    results = scan(root, added)
    if args.json:
        json.dump({"compared": what, "files": len(added), "findings": results, "removed_tests": REMOVED_TESTS},
                  sys.stdout, indent=2)
        print()
        return 0
    print(f"# Evidence check: {root.name}\n\n- Scanned: lines added by {what}, in {len(added)} file(s)")
    print(f"- Candidates: {len(results)}. Each needs a judgment: is there evidence nearby that backs the claim?\n")
    current = None
    grouped_mocks: dict[str, list[int]] = {}
    for r in results:
        if r["category"] != current:
            current = r["category"]
            print(f"\n## {current}\n")
        if current == "unchecked-mock":
            grouped_mocks.setdefault(r["file"], []).append(r["line"])
            nxt = results[results.index(r) + 1] if results.index(r) + 1 < len(results) else None
            if nxt and nxt["category"] == current and nxt["file"] == r["file"]:
                continue
            group = [x for x in results if x["category"] == current and x["file"] == r["file"]]
            print(f"- {r['file']}: {len(group)} double(s) with no spec, or modules mocked whole. "
                  "They accept calls the real code would reject.")
            for x in group[:8]:
                print(f"  - :{x['line']} `{x['code']}`")
            if len(group) > 8:
                print(f"  - … {len(group) - 8} more (--json lists all)")
            continue
        print(f"- {r['file']}:{r['line']}: {r['claim']}\n  `{r['code']}`")
    if not results:
        print("No candidates in the added lines.")
    if REMOVED_TESTS:
        total = sum(REMOVED_TESTS.values())
        print(f"\n## removed-tests\n\nThe change deletes {total} test function(s). Each deletion claims the test is "
              "redundant or wrong; check what still covers that behavior.")
        for path, count in sorted(REMOVED_TESTS.items(), key=lambda kv: -kv[1])[:15]:
            print(f"- {path}: {count}")
        if len(REMOVED_TESTS) > 15:
            print(f"- … {len(REMOVED_TESTS) - 15} more files (--json lists all)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
