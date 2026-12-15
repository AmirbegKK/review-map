"""Resolve the same comparison for the MCP tools and the standalone viewer."""

import argparse
import json
import os
import subprocess


def git(*args: str) -> str:
    output = subprocess.check_output(["git", "--no-replace-objects", *args])
    return os.fsdecode(output).removesuffix("\n")


def commit(ref: str) -> str:
    return git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


def default_branch() -> str:
    refs = set(
        git("for-each-ref", "--format=%(refname)", "refs/remotes/origin", "refs/heads").splitlines()
    )
    if "refs/remotes/origin/HEAD" in refs:
        return "refs/remotes/origin/HEAD"
    candidates = []
    for name in ("main", "master"):
        for prefix in ("refs/remotes/origin/", "refs/heads/"):
            if prefix + name in refs:
                candidates.append(prefix + name)
                break
    if len(candidates) != 1:
        raise SystemExit("Cannot identify the default branch. Ask for a base and use --branch REF.")
    return candidates[0]


def paths(base: str, target: str | None = None) -> list[str]:
    refs = [base, target] if target else [base]
    names = git(
        "diff",
        "--no-ext-diff",
        "--no-renames",
        "--ignore-submodules=none",
        "--name-only",
        "-z",
        *refs,
        "--",
    )
    if not target:
        names += git("ls-files", "--others", "--exclude-standard", "-z")
    return sorted(set(names.split("\0")) - {""})


def comparison(args: argparse.Namespace) -> tuple[str, str | None, list[str]]:
    if args.base is not None:
        base = commit(args.base)
        target = commit(args.target) if args.target is not None else None
        return base, target, paths(base, target)

    head = commit("HEAD")
    if args.branch is None:
        local = paths(head)
        if local or args.worktree:
            return head, None, local

    base = git("merge-base", commit(args.branch or default_branch()), head)
    target = None if args.worktree else head
    return base, target, paths(base, target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--branch", nargs="?", const="", metavar="REF", help="from merge base")
    source.add_argument("--base", help="exact starting commit")
    parser.add_argument("--worktree", action="store_true", help="include local edits")
    parser.add_argument("--target", help="exact ending commit for --base; default: worktree")
    args = parser.parse_args()
    if args.target is not None and (args.base is None or args.worktree):
        parser.error("--target requires --base and excludes --worktree")

    root = git("rev-parse", "--show-toplevel")
    os.chdir(root)
    base, target, changed = comparison(args)
    if not changed:
        raise SystemExit("No changes in this comparison.")
    if len(changed) > 300:
        raise SystemExit("Over 300 changed paths. Choose a smaller range.")
    result = {"repo": root, "base": base, "paths": changed}
    if target:
        result["target"] = target
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"Cannot resolve comparison: git {exc.cmd[2]} failed.") from exc
