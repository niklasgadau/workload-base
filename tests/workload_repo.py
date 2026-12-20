"""Workload repos generated from this checkout's copier template, shared by the tests."""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import copier
import yaml

REPO = Path(__file__).resolve().parent.parent
COMMAND = REPO / "check" / "workload_check.py"
CI = ".github/workflows/ci.yml"

OWN_CODE = {"name": "demo", "chart_kind": "own-code"}
UPSTREAM = {
    "name": "demo",
    "chart_kind": "upstream-chart",
    "upstream_chart": "podinfo",
    "upstream_repository": "https://stefanprodan.github.io/podinfo",
    "upstream_version": "6.9.2",
}
APP_TEMPLATE = {
    "name": "demo",
    "chart_kind": "app-template",
    "app_image_repository": "ghcr.io/stefanprodan/podinfo",
    "app_image_tag": "6.9.2",
    "port": 9898,
}
KINDS = {"own-code": OWN_CODE, "upstream-chart": UPSTREAM, "app-template": APP_TEMPLATE}


def run(*args: str, cwd: Path) -> str:
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, f"{' '.join(args)}\n{result.stdout}\n{result.stderr}"
    return result.stdout


def generate(dst: Path, answers: dict) -> Path:
    """copier copy from this checkout (uncommitted changes included), defaults for the rest."""
    copier.run_copy(
        str(REPO),
        dst,
        data={"base_version": "0.1.0", **answers},
        defaults=True,
        vcs_ref="HEAD",
        quiet=True,
        unsafe=False,
    )
    return dst


def container_tool() -> str | None:
    """docker as in CI, podman where no docker daemon runs."""
    for tool in ("docker", "podman"):
        if shutil.which(tool) and subprocess.run([tool, "info"], capture_output=True).returncode == 0:
            return tool
    return None


def use_local_base_chart(repo: Path) -> None:
    chart_yaml = repo / "chart" / "Chart.yaml"
    chart = yaml.safe_load(chart_yaml.read_text())
    for dep in chart["dependencies"]:
        if dep["name"] == "workload-base":
            dep["repository"] = f"file://{REPO / 'chart'}"
            dep["version"] = "0.0.0"
    chart_yaml.write_text(yaml.safe_dump(chart, sort_keys=False))


def commit_all(repo: Path) -> None:
    """Make the directory a git repo if it is none, and commit everything."""
    run("git", "init", "-q", "-b", "main", cwd=repo)
    run("git", "add", "-A", cwd=repo)
    identity = ["-c", "user.name=Owner", "-c", "user.email=owner@example.invalid"]
    run("git", *identity, "commit", "-q", "--allow-empty", "-m", "feat: #7 change", cwd=repo)


# --- with a remote, an active hook and a fake gh ---

VERSION = "9.8.7"
OLD_VERSION = "0.8.0"
WORKLOAD_BASE_URL = "https://github.com/niklasgadau/workload-base"
FAKE_GH = """#!/bin/sh
echo "$@" >> "$FAKE_GH_DIR/calls"
case "$1 $2" in
  "release view") cat "$FAKE_GH_DIR/release-$3" ;;
  "release create") [ ! -e "$FAKE_GH_DIR/broken" ] && echo "$3" > "$FAKE_GH_DIR/release-$3" ;;
  *) cat "$FAKE_GH_DIR/prs.json" ;;
esac
"""
TESTS_RAN = "own tests of demo ran"


def git(cwd: Path, *args: str) -> str:
    return run("git", *args, cwd=cwd).strip()


@dataclass
class Workload:
    path: Path
    remote: Path
    gh: Path
    env: dict[str, str] = field(default_factory=dict)

    def write(self, name: str, text: str) -> None:
        (self.path / name).parent.mkdir(parents=True, exist_ok=True)
        (self.path / name).write_text(text)

    def commit(self, subject: str = "feat: #7 change", author: str = "Owner") -> None:
        """Past the commit-msg hook, so that a bad subject gets as far as the push."""
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "--no-verify", "-m", subject,
            "--author", f"{author} <{author}@example.invalid>")  # fmt: skip

    def commit_file(self, name: str, text: str) -> None:
        self.write(name, text)
        self.commit()

    def branch_with_pr(self, *, draft: bool) -> None:
        git(self.path, "switch", "-q", "-c", "topic")
        (self.gh / "prs.json").write_text(json.dumps([{"isDraft": draft, "baseRefName": "main"}]))

    def push(self, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        """git push of the checked-out branch; stdout holds everything that was printed."""
        return subprocess.run(
            ["git", "push", "origin", "HEAD"],
            cwd=cwd or self.path,
            env={**os.environ, **self.env, **env},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def pushed(self) -> bool:
        """The remote branch is at the local commit."""
        branch = git(self.path, "branch", "--show-current")
        heads = git(self.path, "ls-remote", str(self.remote), f"refs/heads/{branch}")
        return heads.split("\t")[0] == git(self.path, "rev-parse", "HEAD")


def workload(tmp_path: Path, answers: dict) -> Workload:
    """A workload repo with its first commit on main of the remote, and the hook active."""
    repo = Workload(tmp_path / "demo", tmp_path / "demo.git", tmp_path / "gh")
    generate(repo.path, {**answers, "base_version": VERSION})
    use_local_base_chart(repo.path)
    repo.write(
        "mise.toml",
        f'[tasks.test]\nrun = "echo {TESTS_RAN}; test ! -e broken-app"\n',
    )
    repo.gh.mkdir()
    (repo.gh / "gh").write_text(FAKE_GH)
    (repo.gh / "gh").chmod(0o755)
    (repo.gh / "prs.json").write_text("[]")
    repo.env = {"FAKE_GH_DIR": str(repo.gh), "PATH": f"{repo.gh}:{os.environ['PATH']}"}
    git(tmp_path, "init", "-q", "--bare", str(repo.remote))
    git(repo.path, "init", "-q")
    git(repo.path, "remote", "add", "origin", str(repo.remote))
    repo.commit("feat: #7 scaffold demo")
    git(repo.path, "push", "-q", "origin", "main")
    git(repo.path, "config", "core.hooksPath", ".githooks")
    return repo


def ran(output: str) -> set[str]:
    """The checks of the command that ran, from its output."""
    return {
        line.removeprefix("workload-check: run ")
        for line in output.splitlines()
        if line.startswith("workload-check: run ")
    }
