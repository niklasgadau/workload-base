"""Workload repos generated from this checkout's copier template, shared by the tests."""

import subprocess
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
    run("git", *identity, "commit", "-q", "-m", "feat: #7 change", cwd=repo)
