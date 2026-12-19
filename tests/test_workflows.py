"""ci.yml of a generated repo with the check and release workflows it calls, run by a stand-in for
GitHub (github_runner.py). Charts go to a real registry; image builds are only recorded. Asserts on
what ran, what was published and which tags and releases exist afterwards.
"""

import json
import subprocess
import time
import urllib.error
import urllib.request

import pytest
from github_runner import Run, Runner, started_jobs
from workload_repo import KINDS, OWN_CODE, REPO, Workload, container_tool, git, ran, workload


@pytest.fixture
def repo(workload_base, tmp_path) -> Workload:
    return workload(tmp_path, OWN_CODE)


@pytest.fixture
def github(repo, tmp_path) -> Runner:
    return Runner(repo, tmp_path, registry="ghcr.io")


# --- check ---------------------------------------------------------------------------------------


def pull_request(github: Runner, action: str, *, draft: bool) -> Run:
    """The event of a PR of the checked-out branch; GitHub checks out its merge with main."""
    path = github.repo.path
    topic = git(path, "branch", "--show-current")
    git(path, "switch", "-q", "--detach", "origin/main")
    git(path, "merge", "-q", "--no-ff", "-m", f"Merge {topic} into main", topic)
    git(path, "push", "-q", "--no-verify", "-f", "origin", "HEAD:refs/pull/1/merge")
    merge = git(path, "rev-parse", "HEAD")
    git(path, "switch", "-q", topic)
    payload = {"action": action, "pull_request": {"number": 1, "draft": draft}}
    return github.run("pull_request", merge, payload, base_ref="main", ref="refs/pull/1/merge")


def test_the_check_workflow_runs_the_command_of_the_hook_at_its_version(github):
    """Both stick to the version in ci.yml: a later workload-base would fail (conftest.py)."""
    github.repo.branch_with_pr(draft=False)
    github.repo.commit_file("app.py", "print()\n")
    hook = github.repo.push()
    assert hook.returncode == 0, hook.stdout
    check = pull_request(github, "synchronize", draft=False)
    assert check.failed == "", check.output
    assert ran(check.output) == ran(hook.stdout) == {"commit-format", "chart", "test"}


@pytest.mark.parametrize(
    "action,draft,jobs",
    [
        ("opened", True, []),
        ("synchronize", True, []),
        ("reopened", True, []),
        ("converted_to_draft", True, []),
        ("opened", False, ["check"]),
        ("reopened", False, ["check"]),
        ("ready_for_review", False, ["check"]),
        ("edited", False, []),
    ],
)
def test_only_a_ready_pr_starts_a_job(github, action, draft, jobs):
    github.repo.branch_with_pr(draft=draft)
    github.repo.commit_file("chart/templates/extra.yaml", "# changed\n")
    assert pull_request(github, action, draft=draft).jobs == jobs


READY = {"action": "synchronize", "pull_request": {"draft": False}}
DRAFT = {"action": "synchronize", "pull_request": {"draft": True}}


@pytest.mark.parametrize(
    "event,payload,jobs",
    [
        ("pull_request", READY, {"chart", "template"}),
        ("pull_request", DRAFT, set()),
        ("push", {}, {"template", "release"}),
        ("workflow_dispatch", {}, {"everything"}),
    ],
)
def test_workload_base_itself_runs_no_job_for_a_draft(event, payload, jobs):
    assert started_jobs(REPO, {"github": {"event_name": event, "event": payload}}) == jobs


def test_a_manual_run_checks_everything(github):
    run = github.run("workflow_dispatch", git(github.repo.path, "rev-parse", "HEAD"))
    assert (run.jobs, run.failed) == (["check"], ""), run.output
    assert ran(run.output) == {"chart", "test"}
    assert len(run.builds) == 1


TASKS = '[tasks.test]\nrun = "true"\n[tasks.test-container]\nrun = "echo checked $IMAGE"\n'


def test_the_image_is_built_once_and_handed_to_the_task_test_container(github):
    github.repo.branch_with_pr(draft=False)
    github.repo.commit_file("mise.toml", TASKS)
    run = pull_request(github, "ready_for_review", draft=False)
    assert run.failed == "", run.output
    [build] = run.builds
    assert (build["tags"], build["load"]) == ("ghcr.io/owner/demo:check", "true")
    assert "checked ghcr.io/owner/demo:check" in run.output


def test_a_chart_change_builds_no_image(github):
    github.repo.branch_with_pr(draft=False)
    github.repo.commit_file("chart/templates/extra.yaml", "# changed\n")
    run = pull_request(github, "synchronize", draft=False)
    assert ran(run.output) == {"commit-format", "chart"}
    assert docker_actions(run) == []


def docker_actions(run: Run) -> list[str]:
    return [action for action in run.actions if action.startswith("docker/")]


# --- release -------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def registry() -> str:
    """An empty registry on this host."""
    tool = container_tool()
    if tool is None:
        pytest.skip("needs docker or podman")
    container = subprocess.check_output(
        [tool, "run", "-d", "--rm", "-p", "127.0.0.1::5000", "docker.io/library/registry:3.0.0"],
        text=True,
    ).strip()
    try:
        port = subprocess.check_output([tool, "port", container, "5000"], text=True)
        host = "localhost:" + port.split(":")[-1].strip()
        for _ in range(50):
            try:
                urllib.request.urlopen(f"http://{host}/v2/")
                break
            except OSError:
                time.sleep(0.2)
        yield host
    finally:
        subprocess.run([tool, "rm", "-f", container], capture_output=True)


def published_charts(registry: str, owner: str) -> list[str]:
    try:
        with urllib.request.urlopen(f"http://{registry}/v2/{owner}/charts/demo/tags/list") as page:
            return sorted(json.load(page)["tags"])
    except urllib.error.HTTPError:
        return []


class Main:
    """main of a workload repo and its release runs, each repo with an owner of its own, so that
    the tests can share the registry."""

    def __init__(self, repo: Workload, registry: str):
        self.repo, self.registry = repo, registry
        self.owner = repo.path.parent.name.replace("_", "-").lower()
        self.github = Runner(repo, repo.path.parent, registry=registry)

    def push(self) -> tuple[str, str]:
        """Push main past the hook; the push as a release run gets it (before, after)."""
        before = git(self.repo.remote, "rev-parse", "main")
        git(self.repo.path, "push", "-q", "--no-verify", "origin", "main")
        return before, git(self.repo.path, "rev-parse", "HEAD")

    def release(self, push: tuple[str, str]) -> Run:
        before, after = push
        return self.github.run(
            "push", after, {"before": before},
            ref="refs/heads/main", repository=f"{self.owner}/demo", repository_owner=self.owner,
        )  # fmt: skip

    def commit(self, name: str = "app.py", subject: str = "fix: #7 change", **kwargs) -> None:
        self.repo.write(name, subject)
        self.repo.commit(subject, **kwargs)

    def charts(self) -> list[str]:
        return published_charts(self.registry, self.owner)

    def tags(self) -> list[str]:
        return git(self.repo.remote, "tag").split()

    def github_releases(self) -> list[str]:
        return sorted(p.read_text().strip() for p in self.repo.gh.glob("release-*"))

    def image_tags(self, run: Run) -> list[str]:
        prefix = f"{self.registry}/{self.owner}/demo:"
        return [tag.removeprefix(prefix) for build in run.builds for tag in build["tags"].split()]


@pytest.fixture
def main(repo, registry) -> Main:
    """The first commit is released as v0.1.0."""
    git(repo.remote, "tag", "v0.1.0", "main")
    (repo.gh / "release-v0.1.0").write_text("v0.1.0\n")
    return Main(repo, registry)


def test_a_push_to_main_releases_image_chart_and_tag_in_one_version(main):
    main.commit(subject="feat: #7 change")
    run = main.release(main.push())
    assert (run.jobs, run.failed) == (["release"], ""), run.output
    assert ran(run.output) == {"commit-format", "chart"}
    assert main.image_tags(run) == ["0.2.0", "latest"]
    assert main.charts() == ["0.2.0"]
    assert main.tags() == ["v0.1.0", "v0.2.0"]
    assert main.github_releases() == ["v0.1.0", "v0.2.0"]
    assert git(main.repo.remote, "rev-parse", "v0.2.0") == git(main.repo.path, "rev-parse", "HEAD")


def test_without_a_feat_or_fix_nothing_is_released(main):
    main.commit(subject="chore: bump", author="renovate[bot]")
    run = main.release(main.push())
    assert run.failed == "", run.output
    assert (run.builds, main.charts(), main.tags()) == ([], [], ["v0.1.0"])


def break_image(main: Main) -> None:
    main.github.broken_build = True


def break_chart(main: Main) -> None:
    main.github.registry = "localhost:1"


def break_tag(main: Main) -> None:
    hook = main.repo.remote / "hooks" / "update"
    hook.write_text('#!/bin/sh\ncase "$1" in refs/tags/*) exit 1 ;; esac\n')
    hook.chmod(0o755)


def break_release(main: Main) -> None:
    (main.repo.gh / "broken").touch()


def repair(main: Main) -> None:
    main.github.broken_build, main.github.registry = False, main.registry
    (main.repo.remote / "hooks" / "update").unlink(missing_ok=True)
    (main.repo.gh / "broken").unlink(missing_ok=True)


@pytest.mark.parametrize(
    "failure,charts,tags",
    [
        (break_image, [], ["v0.1.0"]),
        (break_chart, [], ["v0.1.0"]),
        (break_tag, ["0.1.1"], ["v0.1.0"]),
        (break_release, ["0.1.1"], ["v0.1.0", "v0.1.1"]),
    ],
)
def test_a_rerun_completes_a_release_that_failed_halfway(main, failure, charts, tags):
    main.commit()
    push = main.push()
    failure(main)
    failed = main.release(push)
    assert failed.failed
    assert (main.charts(), main.tags(), main.github_releases()) == (charts, tags, ["v0.1.0"])

    repair(main)
    rerun = main.release(push)
    assert rerun.failed == "", rerun.output
    assert main.charts() == ["0.1.1"]
    assert main.tags() == main.github_releases() == ["v0.1.0", "v0.1.1"]


def test_a_replaced_or_failed_release_comes_with_the_next_one(main):
    main.commit(subject="feat: #7 never released on its own")
    replaced = main.push()
    main.commit()
    run = main.release(main.push())
    assert run.failed == "", run.output
    assert main.tags() == ["v0.1.0", "v0.2.0"]
    # Rerunning the older push later publishes nothing over the newer release.
    late = main.release(replaced)
    assert (late.failed, late.builds, main.charts()) == ("", [], ["0.2.0"]), late.output
    assert main.tags() == ["v0.1.0", "v0.2.0"]


@pytest.mark.parametrize("tagged", [False, True])
def test_a_rerun_for_a_commit_a_force_push_dropped_releases_nothing(main, tagged):
    """Also not the GitHub release that a tagged commit lacks."""
    main.commit("a.py", "feat: #7 dropped")
    dropped = main.push()
    if tagged:
        git(main.repo.remote, "tag", "v0.2.0", dropped[1])
    git(main.repo.path, "reset", "-q", "--hard", "HEAD^")
    main.commit("b.py")
    git(main.repo.path, "push", "-q", "-f", "--no-verify", "origin", "main")
    tags = main.tags()

    rerun = main.release(dropped)
    assert rerun.failed == "", rerun.output
    assert "not in the history of origin/main, nothing is released" in rerun.output
    assert (rerun.builds, main.charts(), main.tags()) == ([], [], tags)
    assert main.github_releases() == ["v0.1.0"]


def test_a_broken_chart_or_commit_subject_releases_nothing(main):
    main.commit(subject="fix: no ticket")
    run = main.release(main.push())
    assert "fix: no ticket" in run.output
    assert (run.failed, run.builds, main.charts(), main.tags()) == ("Checks", [], [], ["v0.1.0"])


def test_a_repo_without_an_image_runs_no_image_step(workload_base, registry, tmp_path):
    repo = workload(tmp_path, KINDS["app-template"])
    main = Main(repo, registry)
    repo.branch_with_pr(draft=False)
    repo.commit_file("extra.txt", "")
    check = pull_request(main.github, "synchronize", draft=False)
    git(repo.path, "switch", "-q", "main")
    main.commit("extra.txt")
    release = main.release(main.push())
    assert (check.failed, release.failed) == ("", ""), check.output + release.output
    assert docker_actions(check) == []
    assert docker_actions(release) == ["docker/login-action"]
    assert main.charts() == ["0.1.0"]
