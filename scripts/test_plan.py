# -*- coding: utf-8 -*-
"""Select the backend checks shared by local development and Actions."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CORE = (
    "src/qwenpaw/runtime/",
    "src/qwenpaw/security/",
    "src/qwenpaw/app/auth.py",
    "src/qwenpaw/app/approvals/",
    "src/qwenpaw/app/_app.py",
)
POLICY = {
    "scripts/test_plan.py",
    ".github/workflows/tests.yml",
    "scripts/run_tests.py",
    "Makefile",
}
BACKEND = {
    ".gitattributes",
    ".nvmrc",
    "setup.py",
    "pyproject.toml",
    "deploy/Dockerfile",
    "scripts/check-channels.sh",
    "scripts/check_channel_contracts.py",
    "scripts/check_plugin_sdk_artifacts.py",
}


def git(*args):
    """Return git output without shell parsing or filename quoting."""
    return subprocess.check_output(["git", *args]).decode()


def changed(base, local):
    """Treat renames as deletion and addition, including across tiers."""
    paths = set(
        git("diff", "--no-renames", "--name-only", "-z", base).split("\0"),
    )
    if local:
        paths.update(
            git("ls-files", "--others", "--exclude-standard", "-z").split(
                "\0",
            ),
        )
    return paths - {""}


def documentation(name):
    """Runtime templates and fixtures are inputs, even when written in Markdown."""
    path = Path(name)
    return path.suffix == ".md" and (
        len(path.parts) == 1
        or name.startswith(("docs/", "website/public/docs/"))
        or (
            name.startswith("tests/")
            and path.name in {"README.md", "README_zh.md"}
            and "fixtures" not in path.parts
        )
    )


def module_tests(path):
    """Find corresponding suites and feature-specific integration modules."""
    module = Path(path.parts[2]).stem
    keys = {module}
    if module in {"providers", "agents"}:
        keys.add(module[:-1])
    if module == "app" and len(path.parts) > 3:
        keys.add(Path(path.parts[3]).stem.rstrip("s"))
    pattern = re.compile(
        r"(?:^|_)(?:" + "|".join(map(re.escape, keys)) + r")(?:_|$)",
    )
    result = {"tests/integration/test_app_startup.py"}
    for root in ("tests/unit", "tests/contract"):
        suite = Path(root, module)
        if suite.is_dir():
            result.add(str(suite))
        else:
            result.update(
                str(p)
                for p in Path(root).glob("test_*.py")
                if pattern.search(p.stem)
            )
    for test in Path("tests/integration").glob("test_*.py"):
        if pattern.search(test.stem):
            result.add(str(test))
    if module == "browser":
        result.add("tests/integration/browser")
    if path.parts[2:4] == ("app", "channels"):
        result.update(["tests/unit/channels", "tests/contract/channels"])
    if path.parts[2:4] == ("app", "routers"):
        result.add("tests/unit/routers")
    return result


def select(paths):
    """Return the highest backend tier and the union of focused targets."""
    targets = set()
    level = 0
    for name in paths:
        path = Path(name)
        if documentation(name):
            continue
        if name in POLICY:
            targets.add("tests/unit/scripts/test_ci_plan.py")
            level = max(level, 1)
        elif name in BACKEND or name.startswith(CORE):
            level = 3
        elif name.startswith("src/qwenpaw/"):
            level = max(level, 2)
            targets.update(module_tests(path))
        elif (
            name.startswith(
                ("tests/unit/", "tests/contract/", "tests/integration/"),
            )
            and path.match("test_*.py")
            and path.is_file()
        ):
            level = max(level, 1 if name.startswith("tests/unit/") else 2)
            targets.add(name)
        elif name.startswith(("src/", "tests/")):
            level = 3
    if level == 3:
        # P0/P1 already cover the regular integration gate. Only explicit
        # edits need an additional pass for P2 cases from those files.
        return 3, sorted(
            p
            for p in targets & set(paths)
            if p.startswith("tests/integration/")
        )
    return level, sorted(
        p
        for p in targets
        if not any(str(parent) in targets for parent in Path(p).parents)
    )


def check_docs(paths, base):
    """Check whitespace and relative file references in changed documents."""
    subprocess.run(["git", "diff", "--check", base], check=True)
    for name in sorted(paths):
        path = Path(name)
        if not path.is_file():
            continue
        for link in re.findall(
            r"\]\(([^\s()#:?]+)(?:#[^)]*)?\)",
            path.read_text(encoding="utf-8"),
        ):
            if not link.startswith("/") and not (path.parent / link).exists():
                raise SystemExit(f"{name}: missing file {link}")


def changed_p2(targets):
    """A directly edited module may contain only P0/P1 cases."""
    if targets:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", *targets, "-m", "p2"],
            check=False,
        )
        if result.returncode != 5:
            result.check_returncode()


def main():
    """Print a plan, execute it locally, or report the tier to GitHub."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        help="exact base commit (default: merge base with origin/main)",
    )
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--ci", action="store_true")
    args = parser.parse_args()
    base = args.base
    if not base or base == "0" * 40:
        base = git("merge-base", "origin/main", "HEAD").strip()
    paths = changed(base, not args.base)
    level, targets = select(paths)
    if os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch" and args.ci:
        level = 4
    docs = all(map(documentation, paths))
    print(f"Backend L{level} against {base}", *targets, flush=True)
    if args.ci:
        with open(
            os.environ["GITHUB_OUTPUT"],
            "a",
            encoding="utf-8",
        ) as output:
            print(f"base={base}", file=output)
            print(f"docs={str(docs).lower()}", file=output)
            print(f"level={level}", file=output)
            print(f"targets={json.dumps(targets)}", file=output)
    if docs and paths and not args.plan:
        check_docs(paths, base)
    if args.ci or args.plan:
        return
    if level == 3:
        changed_p2(targets)
        targets = [
            "tests/unit",
            "tests/contract",
            "tests/integration",
            "-m",
            "not integration or p0 or p1",
        ]
    if targets:
        subprocess.run([sys.executable, "-m", "pytest", *targets], check=True)
    if any(p.startswith("console/") for p in paths):
        subprocess.run(["npm", "run", "test:run"], cwd="console", check=True)


if __name__ == "__main__":
    main()
