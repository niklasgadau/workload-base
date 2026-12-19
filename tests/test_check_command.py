"""check/workload_check.py as CI calls it: commit range and event come in from outside."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from workload_check import PINS
from workload_repo import COMMAND, OWN_CODE, commit_all, generate, run, use_local_base_chart

TASKS = '[tasks.test]\nrun = "echo own tests ran"\n'
ZEROS = "0" * 40


@pytest.fixture
def repo(tmp_path) -> Path:
    path = generate(tmp_path / "demo", OWN_CODE)
    use_local_base_chart(path)
    (path / "mise.toml").write_text(TASKS)
    commit_all(path)
    return path


def change(repo: Path, name: str, text: str = "changed\n") -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    commit_all(repo)


def selection(repo: Path, event: str = "pull_request", base: str = "HEAD^") -> dict[str, str]:
    out = run(str(COMMAND), "select", "--event", event, "--base", base, "--head", "HEAD", cwd=repo)
    return dict(line.split("=", 1) for line in out.splitlines())


IMAGE = {"image-dockerfile": "Dockerfile", "image-context": "."}


@pytest.mark.parametrize(
    "path,checks,container",
    [
        ("app.py", "commit-format,chart,test", "image"),
        ("chart/templates/extra.yaml", "commit-format,chart", ""),
        ("README.md", "", ""),
    ],
)
def test_a_pr_selects_by_its_changed_paths(repo, path, checks, container):
    change(repo, path)
    assert selection(repo) == {"checks": checks, "container-check": container, **IMAGE}


def test_the_release_on_main_repeats_no_tests_but_knows_the_image(repo):
    change(repo, "app.py")
    expected = {"checks": "commit-format,chart", "container-check": "", **IMAGE}
    assert selection(repo, "push") == expected


def test_a_manual_run_runs_everything_without_a_range(repo):
    change(repo, "README.md")
    expected = {"checks": "chart,test", "container-check": "image", **IMAGE}
    assert selection(repo, "workflow_dispatch", base="") == expected


def test_the_task_test_container_replaces_the_plain_image_build(repo):
    change(repo, "mise.toml", TASKS + '[tasks.test-container]\nrun = "true"\n')
    assert selection(repo) == {
        "checks": "commit-format,chart,test",
        "container-check": "test-container",
        **IMAGE,
    }


def test_an_image_in_a_subdirectory_is_built_there(repo):
    (repo / "backend").mkdir()
    (repo / "Dockerfile").rename(repo / "backend" / "Dockerfile")
    commit_all(repo)
    image = {"image-dockerfile": "backend/Dockerfile", "image-context": "backend"}
    assert selection(repo).items() >= {"container-check": "image", **image}.items()


def test_a_repo_without_image_and_tasks_has_only_the_chart_to_check(tmp_path):
    path = generate(tmp_path / "demo", {**OWN_CODE, "build_image": False})
    commit_all(path)
    assert selection(path, base=ZEROS) == {
        "checks": "commit-format,chart",
        "container-check": "",
        "image-dockerfile": "",
        "image-context": "",
    }


def test_run_runs_the_selected_checks(repo):
    change(repo, "app.py")
    args = [str(COMMAND), "run", "--base", "HEAD^", "--head", "HEAD", "--event"]
    assert "own tests ran" in run(*args, "pull_request", cwd=repo)
    release = run(*args, "push", cwd=repo)
    assert "run chart" in release
    assert "own tests ran" not in release


def test_a_task_gets_the_tools_of_the_repo_not_the_workstations(repo, tmp_path, monkeypatch):
    """As with an activated mise: another version of the tool comes before mise's shims on PATH."""
    homebrew = tmp_path / "homebrew"
    homebrew.mkdir()
    (homebrew / "uv").write_text("#!/bin/sh\necho uv of the workstation\n")
    (homebrew / "uv").chmod(0o755)
    shims = json.loads(run("mise", "doctor", "--json", cwd=tmp_path))["dirs"]["shims"]
    monkeypatch.setenv("PATH", os.pathsep.join([str(homebrew), shims, os.environ["PATH"]]))
    pin = PINS["tools"]["uv"]
    tasks = f'[tools]\nuv = "{pin}"\n\n[tasks.test]\nrun = "uv --version"\n'
    change(repo, "mise.toml", tasks)
    args = ["--event", "pull_request", "--base", "HEAD^", "--head", "HEAD"]
    out = run(str(COMMAND), "run", *args, cwd=repo)
    assert f"uv {pin}" in out
    assert "of the workstation" not in out


def commit(repo: Path, message: str, author: str = "Owner") -> None:
    git = ["git", "-c", "user.name=Owner", "-c", "user.email=owner@example.invalid"]
    by = f"{author} <{author}@example.invalid>"
    run(*git, "commit", "-q", "--allow-empty", "--author", by, "-m", message, cwd=repo)


def commit_format(repo: Path, base: str) -> subprocess.CompletedProcess[str]:
    """The run over base..HEAD, for commits the check refuses: nothing after it runs."""
    args = [str(COMMAND), "run", "--event", "push", "--base", base, "--head", "HEAD"]
    result = subprocess.run(args, cwd=repo, capture_output=True, text=True)
    assert result.returncode == 1
    assert "commit-format failed" in result.stderr
    return result


MARKERS = [
    "[skip ci]", "[ci skip]", "[no ci]", "[skip actions]", "[actions skip]", "skip-checks: true",
]  # fmt: skip


def test_a_skip_marker_anywhere_in_a_message_is_refused(repo):
    change(repo, "app.py")
    base = run("git", "rev-parse", "HEAD^", cwd=repo).strip()
    for number, marker in enumerate(MARKERS):
        commit(repo, f"fix: #{number} marker below\n\nText.\n\n\n{marker}")
    commit(repo, "fix: #20 in the subject [skip ci]")
    commit(repo, "fix: Update app\n\n[skip ci]", author="renovate[bot]")
    run("git", "switch", "-q", "-c", "side", "HEAD^", cwd=repo)
    commit(repo, "fix: #21 skip ci and skip-checks: true in a sentence are no markers")
    identity = ["-c", "user.name=Owner", "-c", "user.email=owner@example.invalid"]
    run("git", *identity, "merge", "-q", "-m", "Merge side\n\n[no ci]", "main", cwd=repo)

    refused = commit_format(repo, base).stderr
    for number, marker in enumerate(MARKERS):
        assert f"fix: #{number} marker below: {marker}" in refused
    assert "fix: #20 in the subject [skip ci]: [skip ci]" in refused
    assert "fix: Update app: [skip ci]" in refused
    assert "Merge side: [no ci]" in refused
    assert "#21" not in refused
    assert "expected 'feat|fix" not in refused


SUBJECTS = {
    "feat: #7 text": True,
    "fix: #1234 text: with #8 and (more)": True,
    "fix: #7 ümlaut": True,
    "fix: #7  two spaces": False,
    "fix: #7": False,
    "fix:#7 text": False,
    "fix: 7 text": False,
    "fix: #a text": False,
    "fix #7 text": False,
    "Fix: #7 text": False,
    "fix(chart): #7 text": False,
    "feat!: #7 text": False,
    "chore: #7 text": False,
    "a fix: #7 text": False,
}


def test_the_commit_msg_hook_and_the_check_judge_subjects_alike(repo, tmp_path):
    change(repo, "app.py")
    base = run("git", "rev-parse", "HEAD^", cwd=repo).strip()
    hook = {}
    for subject in SUBJECTS:
        commit(repo, subject)
        (tmp_path / "message").write_text(f"{subject}\n\nbody\n")
        args = [str(repo / ".githooks" / "commit-msg"), str(tmp_path / "message")]
        hook[subject] = subprocess.run(args, capture_output=True).returncode == 0
    refused = {line.partition(" ")[2] for line in commit_format(repo, base).stderr.splitlines()}
    check = {subject: subject not in refused for subject in SUBJECTS}
    assert check == hook == SUBJECTS


def test_an_unknown_base_fails(repo):
    args = [str(COMMAND), "run", "--event", "push", "--base", "1" * 40, "--head", "HEAD"]
    result = subprocess.run(args, cwd=repo, capture_output=True, text=True)
    assert result.returncode == 1
    assert "is not in this clone" in result.stderr
