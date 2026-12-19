"""Caches and helm settings of the tests, apart from the user's: no configured chart repositories,
no command cache of real workload-base versions."""

import shutil
import sys

import pytest
from workload_repo import OLD_VERSION, REPO, VERSION, WORKLOAD_BASE_URL, git

sys.path.append(str(REPO / "check"))  # for the values the tests read from the command


@pytest.fixture(scope="session", autouse=True)
def isolated_user_dirs(tmp_path_factory):
    root = tmp_path_factory.mktemp("user")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        patch.setenv("HELM_REPOSITORY_CONFIG", str(root / "repositories.yaml"))
        patch.setenv("HELM_REPOSITORY_CACHE", str(root / "repository"))
        yield


@pytest.fixture(scope="session")
def workload_base(tmp_path_factory) -> None:
    """The git configuration of every push: an identity, and this checkout as release VERSION of
    workload-base behind its GitHub URL, after OLD_VERSION without the check command."""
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
        git(source, "add", "chart")
        git(source, "commit", "-q", "-m", "feat: #1 old release")
        git(source, "tag", f"v{OLD_VERSION}")
        git(source, "add", "-A")
        git(source, "commit", "-q", "-m", "feat: #1 release")
        git(source, "tag", f"v{VERSION}")
        # The default branch has moved on; a run that does not stick to the pinned version fails.
        git(source, "switch", "-q", "-c", "next")
        (source / "check" / "workload_check.py").write_text("raise SystemExit('wrong version')\n")
        git(source, "commit", "-q", "-a", "-m", "feat: #1 next release")
        yield
