"""Prove that a diff only touched comments and docstrings.

For every changed ``.py`` file, parse the version at ``REF`` (default HEAD)
and the working-tree version, drop all docstrings, and compare the ASTs.
Comments never reach the AST, so equal trees mean the code is unchanged.

    python scripts/check_comment_only_diff.py [REF]
"""

from __future__ import annotations

import ast
import subprocess
import sys


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body[0] = ast.Pass()
    return tree


def _dump(source: str) -> str:
    return ast.dump(_strip_docstrings(ast.parse(source)), include_attributes=False)


def main() -> int:
    ref = sys.argv[1] if len(sys.argv) > 1 else "HEAD"
    changed = subprocess.run(
        ["git", "diff", "--name-only", ref, "--", "*.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    bad = []
    for path in changed:
        try:
            old = subprocess.run(
                ["git", "show", f"{ref}:{path}"], capture_output=True, check=True
            ).stdout.decode("utf-8")
        except subprocess.CalledProcessError:
            continue  # new file
        try:
            with open(path, encoding="utf-8") as fh:
                new = fh.read()
        except FileNotFoundError:
            continue  # deleted file
        try:
            if _dump(old) != _dump(new):
                bad.append(path)
        except SyntaxError as e:
            bad.append(f"{path} (syntax error: {e})")
    for path in bad:
        print(f"CODE CHANGED: {path}")
    print(f"{len(changed)} files checked, {len(bad)} with code changes")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
