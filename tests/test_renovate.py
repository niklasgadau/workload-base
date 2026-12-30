"""Tests of the Renovate presets: a real Renovate dry run (--platform=local) over a small workload
repo with old pins, against the live registries. Every pin is old enough to have both a newer
minor and a newer major, so the expectations do not depend on today's versions.

Renovate comes from npx, see README.md ("Development"); without it on PATH (as in CI) the tests are
skipped.
"""

import functools
import http.server
import json
import os
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PRESETS = Path(__file__).resolve().parent.parent / "renovate"
PUBLISHED = "github>niklasgadau/workload-base//renovate/"
NON_MAJOR = {"minor", "patch", "pin", "pinDigest", "digest"}

pytestmark = pytest.mark.skipif(shutil.which("renovate") is None, reason="needs renovate")

FILES = {
    "chart/Chart.yaml": """\
apiVersion: v2
name: demo
version: 0.0.0
dependencies:
  - name: workload-base
    alias: base
    version: 0.1.0
    repository: oci://ghcr.io/niklasgadau/charts
  - name: app-template
    alias: app
    version: 4.1.0
    repository: oci://ghcr.io/bjw-s-labs/helm
""",
    "chart/values.yaml": """\
base:
  database:
    engine: postgres
    image:
      repository: docker.io/library/postgres
      tag: "16.1"
""",
    # Not ci.yml: the preset must not depend on the names of the workflow files.
    ".github/workflows/some-name.yml": """\
on: push
jobs:
  shared:
    uses: niklasgadau/workload-base/.github/workflows/check.yml@v0.1.0
  own:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v3
""",
    "mise.toml": """\
[tools]
helm = "3.15.0"
""",
}


@pytest.fixture(scope="module")
def preset_url(tmp_path_factory):
    """The presets of this checkout over HTTP, references between them included: the published
    reference would read them from main."""
    served = tmp_path_factory.mktemp("presets")
    with http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=served)
    ) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        for preset in PRESETS.glob("*.json5"):
            (served / preset.name).write_text(preset.read_text().replace(f'"{PUBLISHED}', f'"{url}'))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield url
        server.shutdown()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def dry_run(tmp: Path, preset: str, files: dict[str, str] = FILES, **config) -> dict[str, list[dict]]:
    """The branches Renovate would open: branch name -> its updates with their resolved config."""
    repo = tmp / "repo"
    for name, content in {**files, "renovate.json": json.dumps({"extends": [preset], **config})}.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    env = {
        **os.environ,
        "RENOVATE_BASE_DIR": str(tmp / "renovate"),
        "LOG_LEVEL": "trace",  # the resolved config per branch is only logged there
        "LOG_FORMAT": "json",
    }
    result = subprocess.run(
        ["renovate", "--platform=local"], cwd=repo, env=env, capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    logs = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    # Renovate loses the output of `git ls-files` now and then on Node 26; Node 24 does not.
    assert "No renovate config file found" not in {log["msg"] for log in logs}, "run it on Node 24"
    branches = {}
    for log in logs:
        if log["msg"] == "generateBranchConfig":
            updates = [u for u in log["config"] if not u.get("pendingChecks")]
            if updates:
                branches[updates[0]["branchName"]] = updates
    assert branches, result.stdout[-3000:]
    return branches


@pytest.fixture(scope="module")
def branches(preset_url, tmp_path_factory):
    return dry_run(tmp_path_factory.mktemp("workload"), f"{preset_url}default.json5")


def deps(updates: list[dict]) -> set[str]:
    return {u["depName"] for u in updates}


def majors(branches) -> list[list[dict]]:
    return [us for us in branches.values() if {u["updateType"] for u in us} == {"major"}]


def test_all_non_majors_share_one_automerged_branch(branches):
    [group] = [us for us in branches.values() if {u["updateType"] for u in us} & NON_MAJOR]
    assert {u["updateType"] for u in group} <= NON_MAJOR
    assert deps(group) == {
        "workload-base",
        "niklasgadau/workload-base",
        "app-template",
        "docker.io/library/postgres",
        "helm",
    }
    for update in group:
        assert (update["automerge"], update["automergeType"]) == (True, "pr")
        assert not update["dependencyDashboardApproval"]
        assert update["commitMessagePrefix"] == "fix:"


def test_each_major_has_its_own_automerged_branch(branches):
    assert sorted(sorted(deps(us)) for us in majors(branches)) == [
        ["actions/checkout"],
        ["app-template"],
        ["docker.io/library/postgres"],
        ["helm"],
    ]
    for updates in majors(branches):
        assert {u["commitMessagePrefix"] for u in updates} == {"feat:"}
        if deps(updates) != {"docker.io/library/postgres"}:
            assert all(u["automerge"] and not u["dependencyDashboardApproval"] for u in updates)


@pytest.mark.parametrize("image,tag", [("postgres", "16.1"), ("docker.io/library/mariadb", "10.11.2")])
def test_database_major_waits_for_approval(preset_url, tmp_path, image, tag):
    values = f"base:\n  database:\n    image:\n      repository: {image}\n      tag: {tag}\n"
    branches = dry_run(tmp_path, f"{preset_url}default.json5", {"chart/values.yaml": values})
    [[major]] = majors(branches)
    assert major["dependencyDashboardApproval"]
    assert set(major["addLabels"]) == {"db-major"}
    [[minor]] = [us for us in branches.values() if us != [major]]
    assert minor["automerge"] and not minor["dependencyDashboardApproval"]
    assert minor["addLabels"] == []


@pytest.mark.parametrize("image", ["pgvector/pgvector", "docker.io/pgvector/pgvector"])
def test_pgvector_is_found_once_and_keeps_its_postgres_major(preset_url, tmp_path, image):
    """The PostgreSQL major sits in the tag's suffix: no update may change it, although tags for
    newer PostgreSQL majors exist. A major of pgvector itself waits like a postgres major."""
    values = f"base:\n  database:\n    image:\n      repository: {image}\n      tag: 0.8.0-pg17-bookworm\n"
    branches = dry_run(tmp_path, f"{preset_url}default.json5", {"chart/values.yaml": values})
    updates = [u for us in branches.values() for u in us]
    assert {(u["depName"], u["manager"]) for u in updates} == {(image, "regex")}
    assert [u["newValue"].partition("-")[2] for u in updates] == ["pg17-bookworm"] * len(updates)
    [[major]] = majors(branches)
    assert major["dependencyDashboardApproval"]
    assert set(major["addLabels"]) == {"db-major"}
    [[minor]] = [us for us in branches.values() if us != [major]]
    assert minor["automerge"] and not minor["dependencyDashboardApproval"]
    assert minor["addLabels"] == []


def test_base_chart_and_workflows_move_to_the_same_version(branches):
    versions = {
        u["newVersion"].removeprefix("v")
        for us in branches.values()
        for u in us
        if u["depName"].endswith("workload-base")
    }
    assert len(versions) == 1


def test_base_chart_and_workflows_share_a_major(preset_url, tmp_path):
    """workload-base has no 1.0 yet: dropping the leading "0." turns its minors into majors."""
    files = {
        "chart/Chart.yaml": FILES["chart/Chart.yaml"].replace("version: 0.1.0", 'version: "1.0"'),
        ".github/workflows/some-name.yml": FILES[".github/workflows/some-name.yml"].replace("@v0.1.0", "@v1.0"),
    }
    branches = dry_run(
        tmp_path,
        f"{preset_url}default.json5",
        files,
        packageRules=[
            {
                "matchPackageNames": ["/workload-base$/"],
                "extractVersion": r"^v?0\.(?<version>.*)$",
                "versioning": "loose",
            }
        ],
    )
    [updates] = [us for us in majors(branches) if "workload-base" in deps(us)]
    assert deps(updates) == {"workload-base", "niklasgadau/workload-base"}


def test_updates_are_at_least_seven_days_old(branches):
    """Own charts included; undated releases (ghcr has no release dates) come without the wait."""
    newest = datetime.now(timezone.utc) - timedelta(days=7)
    updates = [u for us in branches.values() for u in us]
    undated = {u["depName"] for u in updates if not u.get("releaseTimestamp")}
    assert undated == {"app-template"}
    for update in updates:
        assert update["minimumReleaseAge"] == "7 days"
        if update["depName"] not in undated:
            assert datetime.fromisoformat(update["releaseTimestamp"]) <= newest, update["depName"]


def test_workload_repos_update_on_the_first_of_the_month(branches):
    for updates in branches.values():
        for update in updates:
            assert update["schedule"] == ["* * 1 * *"]
            assert update["timezone"] == "Europe/Berlin"
            assert update["updateNotScheduled"] is False


def test_base_preset_leaves_schedule_and_groups_to_the_repo(preset_url, tmp_path):
    """homelab-k8s extends the base preset alone, with its own schedule and groups."""
    branches = dry_run(
        tmp_path,
        f"{preset_url}base.json5",
        {"mise.toml": FILES["mise.toml"]},
        schedule=["* * * * 6"],
        packageRules=[
            {"matchManagers": ["mise"], "matchUpdateTypes": ["minor", "patch"], "groupName": "tools"}
        ],
    )
    assert set(branches) == {"renovate/tools", "renovate/helm-4.x"}
    for [update] in branches.values():
        assert update["schedule"] == ["* * * * 6"]
        assert update["automerge"]
