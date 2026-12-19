"""check/workload_check.py as CI calls it: commit range and event come in from outside."""

import subprocess
from pathlib import Path

import pytest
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


def test_an_unknown_base_fails(repo):
    args = [str(COMMAND), "run", "--event", "push", "--base", "1" * 40, "--head", "HEAD"]
    result = subprocess.run(args, cwd=repo, capture_output=True, text=True)
    assert result.returncode == 1
    assert "is not in this clone" in result.stderr
