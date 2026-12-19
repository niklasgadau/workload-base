"""Caches and helm settings of the tests, apart from the user's: no configured chart repositories,
no command cache of real workload-base versions."""

import pytest


@pytest.fixture(scope="session", autouse=True)
def isolated_user_dirs(tmp_path_factory):
    root = tmp_path_factory.mktemp("user")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(root / "cache"))
        patch.setenv("HELM_REPOSITORY_CONFIG", str(root / "repositories.yaml"))
        patch.setenv("HELM_REPOSITORY_CACHE", str(root / "repository"))
        yield
