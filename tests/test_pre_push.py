"""The pre-push hook of a generated workload repo, driven by a real git push to a local bare remote.

gh is faked; the command is fetched as on the workstation, from a workload-base repo holding this
checkout at the version the repo's ci.yml pins. Asserts on the push result, the checks that ran
and the output.
"""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from workload_repo import CI, OWN_CODE, REPO, generate, run, use_local_base_chart

VERSION = "9.8.7"
WORKLOAD_BASE_URL = "https://github.com/niklasgadau/workload-base"
FAKE_GH = """#!/bin/sh
echo "$@" >> "$FAKE_GH_DIR/calls"
cat "$FAKE_GH_DIR/prs.json"
"""
TESTS_RAN = "own tests of demo ran"


def git(cwd: Path, *args: str) -> str:
    return run("git", *args, cwd=cwd).strip()


@pytest.fixture(scope="session")
def workload_base(tmp_path_factory) -> None:
    """The git configuration of every push: an identity, and this checkout as release VERSION of
    workload-base behind its GitHub URL."""
    root = tmp_path_factory.mktemp("workload-base")
    source = root / "source"
    source.mkdir()
    for name in git(REPO, "ls-files", "-co", "--exclude-standard").splitlines():
        if (REPO / name).exists():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, source / name)
    config = root / "gitconfig"
    config.write_text(
        "[user]\n\tname = Owner\n\temail = owner@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n"
        f'[url "file://{source}"]\n\tinsteadOf = {WORKLOAD_BASE_URL}\n'
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GIT_CONFIG_GLOBAL", str(config))
        git(source, "init", "-q")
        git(source, "add", "-A")
        git(source, "commit", "-q", "-m", "feat: #1 release")
        git(source, "tag", f"v{VERSION}")
        yield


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


@pytest.fixture
def own_image(workload_base, tmp_path) -> Workload:
    return workload(tmp_path, OWN_CODE)


def ran(output: str) -> set[str]:
    """The checks of the command that ran, from its output."""
    return {
        line.removeprefix("workload-check: run ")
        for line in output.splitlines()
        if line.startswith("workload-check: run ")
    }


ALL = {"commit-format", "chart", "test"}


def test_app_code_on_a_ready_pr_runs_every_check(own_image):
    own_image.branch_with_pr(draft=False)
    own_image.commit_file("app.py", "print()\n")
    result = own_image.push()
    assert result.returncode == 0, result.stdout
    assert own_image.pushed()
    assert ran(result.stdout) == ALL
    assert TESTS_RAN in result.stdout


def test_changes_that_pass_the_gate_unchecked(own_image):
    """A branch without a PR and one with a draft PR, even when the checks would fail."""
    git(own_image.path, "switch", "-q", "-c", "topic")
    own_image.commit_file("broken-app", "")
    no_pr = own_image.push()
    assert (no_pr.returncode, ran(no_pr.stdout)) == (0, set()), no_pr.stdout
    (own_image.gh / "prs.json").write_text('[{"isDraft": true, "baseRefName": "main"}]')
    own_image.commit_file("app.py", "")
    draft = own_image.push()
    assert (draft.returncode, ran(draft.stdout)) == (0, set()), draft.stdout
    assert own_image.pushed()
    assert "pr list --head topic" in (own_image.gh / "calls").read_text()


def test_tags_and_deletions_are_not_checked(own_image):
    git(own_image.path, "tag", "v0.0.1")
    git(own_image.path, "branch", "old")
    for refspec in ("v0.0.1", "old", ":old"):
        pushed = subprocess.run(
            ["git", "push", "origin", refspec],
            cwd=own_image.path, env={**os.environ, **own_image.env}, capture_output=True, text=True,
        )  # fmt: skip
        assert pushed.returncode == 0, pushed.stderr
        assert ran(pushed.stdout + pushed.stderr) == set()


@pytest.mark.parametrize(
    "path,expected",
    [
        ("README.md", set()),
        ("research/notes/a.md", set()),
        ("docs/readme.md", ALL),
        ("chart/templates/extra.yaml", {"commit-format", "chart"}),
        ("app.py", ALL),
        (CI, ALL),
        ("mise.toml", ALL),
        (".githooks/pre-push", ALL),
    ],
)
def test_changed_paths_select_the_checks_on_main(workload_base, tmp_path, path, expected):
    """A repo without an own image, where every change may go to main directly."""
    repo = workload(tmp_path, {**OWN_CODE, "build_image": False})
    git(repo.path, "push", "-q", "origin", "main:refs/tags/v0.1.0")
    old = (repo.path / path).read_text() if (repo.path / path).exists() else ""
    repo.commit_file(path, old + "\n# changed\n")
    result = repo.push()
    assert result.returncode == 0, result.stdout
    assert repo.pushed()
    assert ran(result.stdout) == expected


def test_docs_paths_added_in_ci_yml_select_nothing(own_image):
    ci = own_image.path / CI
    ci.write_text(
        ci.read_text().replace("- research/**\n", "- research/**\n      - docs/**/*.txt\n")
    )
    own_image.commit()
    git(own_image.path, "push", "-q", "--no-verify", "origin", "main")
    own_image.commit_file("docs/a/b.txt", "text\n")
    result = own_image.push()
    assert (result.returncode, ran(result.stdout)) == (0, set()), result.stdout
    own_image.commit_file("docs/a/b.py", "")
    assert ran(own_image.push().stdout) == ALL


def test_a_ready_pr_is_checked_as_a_whole(own_image):
    """CI compares the PR with its base, so a docs push to a PR with app code runs everything."""
    git(own_image.path, "switch", "-q", "-c", "topic")
    own_image.commit_file("app.py", "")
    own_image.push()
    (own_image.gh / "prs.json").write_text('[{"isDraft": false, "baseRefName": "main"}]')
    own_image.commit_file("README.md", "# demo\n")
    assert ran(own_image.push().stdout) == ALL


def refused(repo: Workload, text: str, **env: str) -> str:
    result = repo.push(**env)
    assert result.returncode != 0, result.stdout
    assert not repo.pushed()
    assert text in result.stdout
    return result.stdout


def test_app_code_of_an_own_image_reaches_main_directly_only_before_the_first_release(own_image):
    own_image.commit_file("app.py", "print(1)\n")
    first = own_image.push()
    assert first.returncode == 0, first.stdout
    assert own_image.pushed()
    assert ran(first.stdout) == ALL
    # The release run tags on GitHub; the clone does not know the tag yet.
    git(own_image.remote, "tag", "v0.1.0", "main")

    own_image.commit_file("app.py", "print(2)\n")
    assert ran(refused(own_image, "open a PR")) == set()

    git(own_image.path, "reset", "-q", "--hard", "origin/main")
    own_image.commit_file("chart/templates/extra.yaml", "# chart only\n")
    chart_only = own_image.push()
    assert chart_only.returncode == 0, chart_only.stdout
    assert ran(chart_only.stdout) == {"commit-format", "chart"}


def test_a_forgotten_git_add_is_refused(own_image):
    own_image.branch_with_pr(draft=False)
    own_image.write("mise.toml", '[tasks.test]\nrun = "cat app.py"\n')
    git(own_image.path, "add", "mise.toml")
    own_image.write("app.py", "print()\n")
    git(own_image.path, "commit", "-q", "-m", "feat: #7 read app.py")
    refused(own_image, "test failed")


def test_a_forgotten_snapshot_is_refused(own_image):
    own_image.branch_with_pr(draft=False)
    own_image.commit_file(
        "chart/tests/snapshot_test.yaml",
        "suite: snapshot\ntemplates: [deployment.yaml]\ntests:\n"
        "  - it: matches\n    set: {base: {}}\n    asserts:\n      - matchSnapshot: {path: kind}\n",
    )
    refused(own_image, "snapshots changed or not committed")


def test_a_broken_chart_is_refused(own_image):
    own_image.commit_file("chart/templates/extra.yaml", '{{ fail "broken on purpose" }}\n')
    refused(own_image, "broken on purpose")


def test_an_object_that_breaks_its_schema_is_refused(own_image):
    own_image.commit_file(
        "chart/templates/extra.yaml",
        "apiVersion: v1\nkind: Service\nmetadata: {name: extra}\nspec: {ports: wrong}\n",
    )
    refused(own_image, "chart failed: kubeconform")


def test_a_bad_commit_subject_is_refused_but_not_one_of_renovate(own_image):
    own_image.branch_with_pr(draft=False)
    own_image.write("app.py", "")
    own_image.commit("fix: Update app", author="renovate[bot]")
    renovate = own_image.push()
    assert renovate.returncode == 0, renovate.stdout
    own_image.write("b.py", "")
    own_image.commit("fix: no ticket")
    output = refused(own_image, "fix: no ticket")
    assert "Update app" not in output


@pytest.mark.parametrize("missing", ["mise", "gh", "python3"])
def test_a_missing_tool_is_named(own_image, tmp_path, missing):
    own_image.branch_with_pr(draft=False)
    own_image.commit_file("app.py", "")
    tools = tmp_path / "tools"
    tools.mkdir()
    needed = "cat git mise mkdir mktemp mv python3 rm sed sh sort".split()
    for tool in needed:
        if tool != missing:
            (tools / tool).symlink_to(Path(shutil.which(tool)).resolve())
    if missing != "gh":
        (tools / "gh").symlink_to(own_image.gh / "gh")
    refused(own_image, f"{missing} is missing", PATH=str(tools))


def test_the_working_tree_is_neither_read_nor_touched(own_image):
    own_image.branch_with_pr(draft=False)
    own_image.commit_file("app.py", "committed\n")
    own_image.write("broken-app", "")  # would fail the task test
    own_image.write("chart/values.yaml", "{ not yaml")
    own_image.write("app.py", "staged\n")
    git(own_image.path, "add", "app.py")
    own_image.write("app.py", "edited\n")
    before = git(own_image.path, "status", "--porcelain")
    result = own_image.push()
    assert result.returncode == 0, result.stdout
    assert ran(result.stdout) == ALL
    assert git(own_image.path, "status", "--porcelain") == before
    assert (own_image.path / "app.py").read_text() == "edited\n"
    assert git(own_image.path, "show", ":app.py") == "staged"
    assert len(git(own_image.path, "worktree", "list").splitlines()) == 1


def test_a_push_from_a_linked_worktree_is_checked(own_image, tmp_path):
    linked = tmp_path / "linked"
    git(own_image.path, "worktree", "add", "-q", "-b", "topic", str(linked))
    (own_image.gh / "prs.json").write_text('[{"isDraft": false, "baseRefName": "main"}]')
    (linked / "broken-app").write_text("")
    git(linked, "add", "-A")
    git(linked, "commit", "-q", "-m", "feat: #7 break the app")
    result = own_image.push(cwd=linked)
    assert result.returncode != 0
    assert "test failed" in result.stdout
    assert git(linked, "status", "--porcelain") == ""


def test_the_first_push_of_a_new_repo_is_checked_and_accepted(own_image, tmp_path):
    """Nothing on the remote to compare with: every commit and every path counts."""
    empty = tmp_path / "empty.git"
    git(tmp_path, "init", "-q", "--bare", str(empty))
    git(own_image.path, "remote", "set-url", "origin", str(empty))
    result = own_image.push()
    assert result.returncode == 0, result.stdout
    assert ran(result.stdout) == ALL


def test_workload_base_checks_its_own_pushes(workload_base, tmp_path):
    """Same gate; its own tests also run for a chart change, since they cover chart/."""
    path = tmp_path / "workload-base"
    git(tmp_path, "clone", "-q", WORKLOAD_BASE_URL, str(path))
    repo = Workload(path, tmp_path / "remote.git", tmp_path)
    git(tmp_path, "clone", "-q", "--bare", WORKLOAD_BASE_URL, str(repo.remote))
    git(path, "remote", "set-url", "origin", str(repo.remote))
    git(path, "config", "core.hooksPath", ".githooks")
    pins = (path / "mise.toml").read_text()
    start = pins.index("[tasks.test]")
    repo.write("mise.toml", pins[:start] + f'[tasks.test]\nrun = "echo {TESTS_RAN}"\n')
    repo.commit()
    git(path, "push", "-q", "--no-verify", "origin", "main")
    repo.commit_file("chart/templates/extra.yaml", "# changed\n")
    result = repo.push()
    assert result.returncode == 0, result.stdout
    assert ran(result.stdout) == ALL
    assert TESTS_RAN in result.stdout
    repo.write("chart/templates/extra.yaml", "# again\n")
    repo.commit("fix: no ticket")
    refused(repo, "fix: no ticket")
