#!/usr/bin/env python3
"""The checks of a workload repo and their path selection; the pre-push hook and CI both call this.

    workload_check.py run --event E [--base B] --head H       run the selected checks
    workload_check.py select --event E [--base B] --head H    print the selection as key=value
    workload_check.py pre-push REMOTE                         the hook; git's push lines on stdin

Runs in a clone of the workload repo, on a clean checkout of the commit H. Standard library only;
git, mise and (pre-push) gh must be installed, everything else comes through mise. README.md
("Check command") describes the checks, the events and the path selection.
"""

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from gate import MAIN, Push, Stop, is_commit, no_commit, output, pushes_to_check

PINS = tomllib.loads((Path(__file__).resolve().parent.parent / "mise.toml").read_text())
CHART_TOOLS = ("helm", "kubeconform", "github:helm-unittest/helm-unittest", "yq")
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "workload-base"

COMMIT_SUBJECT = r"(feat|fix): #[0-9]+ [^ ].*"
UNCHECKED_AUTHORS = {"renovate[bot]"}  # its bumps carry no ticket
# GitHub starts no run for a push whose last commit has one of these in its message.
SKIP_MARKER = re.compile(
    r"\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]|^skip-checks:[ \t]*true[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
CI = ".github/workflows/ci.yml"
CHART = "chart"
VALUES = [f"-f={CHART}/ci/global-stub.yaml", f"-f={CHART}/ci/example-values.yaml"]
SCHEMAS = (
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/"
    + PINS["env"]["CRDS_CATALOG_REF"]
    + "/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
)

# GitHub's names of the events; a push is the release run on main, which repeats no tests.
EVENTS = ("pull_request", "push", "workflow_dispatch")


@dataclass(frozen=True)
class Selection:
    checks: list[str]
    container: str  # "test-container" (the mise task), "image" (plain build) or "" (none)
    dockerfile: str  # "" for a repo without an own image


# --- tools ---------------------------------------------------------------------------------------


@cache
def clean_env() -> dict[str, str]:
    """The environment without what git sets for a hook and without the user's global mise tools:
    a tool missing in the repo's mise.toml is missing here as it is in CI. mise's shims leave PATH:
    mise would insert the repo's tools at their place, behind a Homebrew that comes before them."""
    env = dict(os.environ)
    for name in output("git", "rev-parse", "--local-env-vars").split():
        env.pop(name, None)
    env["MISE_GLOBAL_CONFIG_FILE"] = str(CACHE / "no-global-mise.toml")
    share = Path(env.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    shims = Path(env.get("MISE_DATA_DIR") or share / "mise") / "shims"
    entries = env["PATH"].split(os.pathsep)
    env["PATH"] = os.pathsep.join(entry for entry in entries if Path(entry) != shims)
    return env


@cache
def tool_env(*tools: str) -> dict[str, str]:
    """An environment with these tools of mise.toml first on PATH, installed when missing, and
    helm without the user's repositories (it would refresh the index of each)."""
    env = clean_env()
    specs = [f"{tool}@{PINS['tools'][tool]}" for tool in tools]
    for spec in specs:
        try:
            output("mise", "where", spec, cwd="/", env=env)
        except Stop:
            say(f"installing {spec}")
            output("mise", "install", spec, cwd="/", env=env)
    paths = output("mise", "bin-paths", *specs, cwd="/", env=env).split("\n")
    return {
        **env,
        "PATH": os.pathsep.join([*filter(None, paths), env["PATH"]]),
        "HELM_REPOSITORY_CONFIG": str(CACHE / "helm" / "repositories.yaml"),
        "HELM_REPOSITORY_CACHE": str(CACHE / "helm" / "repository"),
    }


def task_env(tree: Path) -> dict[str, str]:
    return {**clean_env(), "MISE_TRUSTED_CONFIG_PATHS": str(tree)}


def say(text: str) -> None:
    print(f"workload-check: {text}", flush=True)


def step(check: str, *args: str, tree: Path, env: dict[str, str]) -> None:
    """Run one command of a check with its output shown."""
    if subprocess.run(args, cwd=tree, env=env, stdin=subprocess.DEVNULL).returncode != 0:
        raise Stop(f"{check} failed: {' '.join(args)}")


@contextlib.contextmanager
def checkout(head: str) -> Iterator[Path]:
    """A clean checkout of the commit, on the disk of the caches so that tools can hardlink."""
    repo = output("git", "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    commit = output("git", "rev-parse", "--verify", f"{head}^{{commit}}").strip()
    parent = CACHE / "checkouts"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, ignore_cleanup_errors=True) as tmp:
        tree = Path(tmp) / "repo"
        env = clean_env()
        output("git", "clone", "-q", "--shared", "--no-checkout", repo, str(tree), env=env)
        output("git", "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", commit,
               cwd=str(tree), env=env)  # fmt: skip
        yield tree


# --- path selection ------------------------------------------------------------------------------


def select(
    tree: Path, event: str, base: str | None, head: str, *, test_chart_changes: bool = False
) -> Selection:
    """What an event runs for the changed paths. `test_chart_changes`: the own tests read chart/
    too, so a change there does not leave them out."""
    container, dockerfile = container_check(tree)
    if event == "workflow_dispatch":
        return Selection(["chart", *own_test(tree)], container, dockerfile)
    docs = [path_pattern(glob) for glob in docs_globs(tree)]
    relevant = [
        path for path in changed_paths(base, head) if not any(d.fullmatch(path) for d in docs)
    ]
    checks, app_changed = [], any(not path.startswith(f"{CHART}/") for path in relevant)
    if relevant:
        checks = ["commit-format", "chart"]
        if event != "push" and (app_changed or test_chart_changes):
            checks += own_test(tree)
    return Selection(checks, container if app_changed and event != "push" else "", dockerfile)


def changed_paths(base: str | None, head: str) -> list[str]:
    if base is None:
        names = output("git", "ls-tree", "-r", "-z", "--name-only", "--full-tree", head)
    else:
        names = output("git", "diff", "-z", "--name-only", "--no-renames", f"{base}...{head}")
    return [name for name in names.split("\0") if name]


def docs_globs(tree: Path) -> list[str]:
    """The paths that start no run: paths-ignore of ci.yml, GitHub's filter and ours in one."""
    triggers = json.loads(
        output("yq", "-o=json", "explode(.) | .on", CI, cwd=str(tree), env=tool_env(*CHART_TOOLS))
    )
    lists = [
        (triggers.get(event) or {}).get("paths-ignore") or []
        for event in ("pull_request", "push")
        if event in triggers
    ]
    if any(globs != lists[0] for globs in lists):
        raise Stop(f"{CI}: paths-ignore differs between pull_request and push")
    return lists[0] if lists else []


def path_pattern(glob: str) -> re.Pattern[str]:
    """The part of GitHub's filter patterns that repos use: `*` within a directory and `**`."""
    if re.search(r"[!?+\[\]]", glob):
        raise Stop(f"{CI}: paths-ignore {glob!r}: only * and ** are supported")
    parts = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    pieces = re.split(r"(\*\*/|\*\*|\*)", glob)
    return re.compile("".join(parts.get(p, re.escape(p)) for p in pieces), re.DOTALL)


def own_test(tree: Path) -> list[str]:
    return ["test"] if "test" in tasks(tree) else []


@cache
def tasks(tree: Path) -> set[str]:
    """Names of the mise tasks the repo defines."""
    listed = output(
        "mise", "tasks", "ls", "--no-global", "--json", cwd=str(tree), env=task_env(tree)
    )
    return {
        task["name"] for task in json.loads(listed) if Path(task["source"]).is_relative_to(tree)
    }


def container_check(tree: Path) -> tuple[str, str]:
    """The container check of the repo and its Dockerfile: the one at the root, otherwise the only
    one in a subdirectory, which is then the build context."""
    files = output(
        "git", "ls-files", "-z", "Dockerfile", "*/Dockerfile", cwd=str(tree), env=clean_env()
    )
    found = [name for name in files.split("\0") if name]
    dockerfile = "Dockerfile" if "Dockerfile" in found else "".join(found[:1])
    if len(found) > 1 and dockerfile != "Dockerfile":
        raise Stop(f"several Dockerfiles and none at the root: {', '.join(found)}")
    if "test-container" in tasks(tree):
        return "test-container", dockerfile
    return "image" if dockerfile else "", dockerfile


# --- checks --------------------------------------------------------------------------------------


def run(tree: Path, checks: list[str], base: str | None, head: str) -> None:
    """The checks in order of cost; the first failing one ends the run."""
    for check in checks:
        say(f"run {check}")
        if check == "commit-format":
            check_commit_format(base, head)
        elif check == "chart":
            check_chart(tree)
        else:
            step("test", "mise", "run", "test", tree=tree, env=task_env(tree))


def check_commit_format(base: str | None, head: str) -> None:
    commits = [head] if base is None else [head, f"^{base}"]
    log = output("git", "log", "-z", "--format=%h%n%an%n%P%n%s%n%B", *commits)
    bad, skipping = [], []
    for commit in log.split("\0")[:-1]:
        sha, author, parents, subject, message = commit.split("\n", 4)
        exempt = author in UNCHECKED_AUTHORS or " " in parents  # several parents: a merge
        if not exempt and not re.fullmatch(COMMIT_SUBJECT, subject):
            bad.append(f"{sha} {subject}")
        if marker := SKIP_MARKER.search(message):
            skipping.append(f"{sha} {subject}: {marker[0]}")
    problems = []
    if bad:
        problems += ["expected 'feat|fix: #<ticket> <text>':", *bad]
    if skipping:
        problems += ["a marker in the message would keep CI from running:", *skipping]
    if problems:
        raise Stop("commit-format failed, " + "\n".join(problems))


def check_chart(tree: Path) -> None:
    env = tool_env(*CHART_TOOLS)
    step("chart", "helm", "dependency", "build", CHART, tree=tree, env=env)
    step("chart", "helm", "lint", CHART, *VALUES, tree=tree, env=env)
    if (tree / CHART / "tests").is_dir():
        step("chart", "untt", CHART, tree=tree, env=env)
        # helm-unittest writes a missing snapshot instead of failing.
        changed = output(
            "git", "status", "--porcelain", "--", f"{CHART}/tests", cwd=str(tree), env=env
        )
        if changed:
            raise Stop(f"chart failed, snapshots changed or not committed:\n{changed}")
    # The chart is named after the release (README.md, "Template").
    release = output("yq", ".name", f"{CHART}/Chart.yaml", cwd=str(tree), env=env).strip()
    render = tree.parent / "render.yaml"
    render.write_text(output("helm", "template", release, CHART, *VALUES, cwd=str(tree), env=env))
    schemas = CACHE / "schemas"
    schemas.mkdir(parents=True, exist_ok=True)
    step(
        "chart", "kubeconform", "-strict", "-summary", "-cache", str(schemas),
        "-kubernetes-version", PINS["env"]["KUBERNETES_SCHEMA_VERSION"],
        "-schema-location", "default", "-schema-location", SCHEMAS, str(render),
        tree=tree, env=env,
    )  # fmt: skip


# --- entry points --------------------------------------------------------------------------------


def pre_push(remote: str, *, test_chart_changes: bool) -> None:
    for push in pushes_to_check(sys.stdin, remote):
        with checkout(push.head) as tree:
            selection = select(
                tree, "pull_request", push.base, push.head, test_chart_changes=test_chart_changes
            )
            if push.branch == MAIN and selection.container:
                refuse_unless_unreleased(push, remote, selection.container)
            report(selection)
            run(tree, selection.checks, push.base, push.head)


def refuse_unless_unreleased(push: Push, remote: str, container: str) -> None:
    """Container checks run in CI only, so their files reach main through a PR; the first push of
    a new repo, before any release, is let through."""
    tags = output("git", "ls-remote", "--tags", "--refs", remote, "v[0-9]*")
    if tags:
        raise Stop(
            f"this push to {push.branch} changes files behind the container check ({container}), "
            "which runs only in CI; push a branch and open a PR"
        )


def report(selection: Selection) -> None:
    if not selection.checks:
        say("no changes outside the docs paths, nothing to check")


def base_commit(event: str, base: str | None) -> str | None:
    if event == "workflow_dispatch":
        return None
    if not base:
        raise Stop(f"--base is needed for {event}")
    if no_commit(base):
        return None
    if not is_commit(base):
        raise Stop(f"the base {base} is not in this clone")
    return base


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "select"):
        sub = commands.add_parser(name)
        sub.add_argument("--event", choices=EVENTS, required=True)
        sub.add_argument("--base", help="commit the changes are compared with; zeros: none yet")
        sub.add_argument("--head", required=True, help="commit to check")
    hook = commands.add_parser("pre-push")
    hook.add_argument("--test-chart-changes", action="store_true",
                      help="run the task test for changes under chart/ too")  # fmt: skip
    hook.add_argument("remote")
    args = parser.parse_args()

    for name in (signal.SIGTERM, signal.SIGHUP):  # leave through the cleanup of the checkout
        signal.signal(name, lambda number, _: sys.exit(128 + number))
    try:
        if args.command == "pre-push":
            pre_push(args.remote, test_chart_changes=args.test_chart_changes)
            return 0
        base = base_commit(args.event, args.base)
        with checkout(args.head) as tree:
            selection = select(tree, args.event, base, args.head)
            if args.command == "run":
                report(selection)
                run(tree, selection.checks, base, args.head)
                return 0
        print(f"checks={','.join(selection.checks)}")
        print(f"container-check={selection.container}")
        print(f"image-dockerfile={selection.dockerfile}")
        print(f"image-context={Path(selection.dockerfile).parent if selection.dockerfile else ''}")
    except Stop as stop:
        print(f"workload-check: {stop}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
