#!/usr/bin/env python3
"""The release steps of a workload repo that are not an image build; release.yml calls them.

    release.py version                                 print version=1.2.3, empty: nothing to release
    release.py chart --version V --repository OCI_URL  package chart/ as V and push it
    release.py tag --version V                         tag HEAD vV and create the GitHub release

Runs in a clone with all tags. Publishing comes first and the tag last, so a run that stopped halfway
is simply run again: without the tag `version` gives the same version, and a push to the registry
replaces what is there. `tag` with an empty V creates the GitHub release a tagged HEAD still lacks.
A HEAD outside main's history, as in a rerun after a force push dropped it, is never released.
"""

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

from gate import MAIN, Stop, output
from workload_check import CHART, tool_env


def dropped_from_main() -> bool:
    main = f"origin/{MAIN}"
    if output("git", "rev-list", "-n1", "HEAD", f"^{main}"):
        print(f"HEAD is not in the history of {main}, nothing is released", file=sys.stderr)
        return True
    return False


def version() -> None:
    if dropped_from_main():
        print("version=")
        return
    env = tool_env("svu")
    current, upcoming = (output("svu", name, env=env).strip() for name in ("current", "next"))
    print(f"svu: current {current}, next {upcoming}", file=sys.stderr)
    print(f"version={'' if upcoming == current else upcoming.removeprefix('v')}")


def chart(number: str, repository: str) -> None:
    env = tool_env("helm")
    # A registry on this host speaks plain http, as docker assumes too.
    insecure = ["--plain-http"] if repository.startswith("oci://localhost:") else []
    with tempfile.TemporaryDirectory() as tmp:
        output("helm", "package", CHART, "--dependency-update", "--version", number,
               "--app-version", number, "-d", tmp, env=env)  # fmt: skip
        [package] = Path(tmp).iterdir()
        # helm finds the login of docker/login-action in docker's config.
        output("helm", "push", *insecure, str(package), repository, env=env)
    print(f"pushed {package.name} to {repository}")


def tag(number: str) -> None:
    if dropped_from_main():
        return
    if number:
        output("git", "tag", f"v{number}")
        output("git", "push", "origin", f"v{number}")
    for name in output("git", "tag", "--points-at", "HEAD", "v[0-9]*").split():
        if subprocess.run(["gh", "release", "view", name], capture_output=True).returncode != 0:
            output("gh", "release", "create", name, "--generate-notes", "--verify-tag")
        print(f"released {name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version")
    push = commands.add_parser("chart")
    push.add_argument("--version", required=True)
    push.add_argument("--repository", required=True)
    commands.add_parser("tag").add_argument("--version", required=True)
    args = parser.parse_args()
    try:
        if args.command == "version":
            version()
        elif args.command == "chart":
            chart(args.version, args.repository)
        else:
            tag(args.version)
    except Stop as stop:
        print(f"release: {stop}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
