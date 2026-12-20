"""Tests of the copier template: generate a workload repo per chart kind, then run its checks
(check/workload_check.py), build its image and look at what its chart renders.

The generated Chart.yaml pins the released base chart on ghcr; the tests point that dependency at
chart/ of this checkout instead, so a template change and a base chart change are tested together.
"""

import os
import shutil
import subprocess
from pathlib import Path

import copier
import pytest
import yaml
from workload_check import VALUES
from workload_repo import (
    APP_TEMPLATE,
    CI,
    COMMAND,
    KINDS,
    OWN_CODE,
    REPO,
    commit_all,
    container_tool,
    generate,
    run,
    use_local_base_chart,
)


def ci_jobs(repo: Path) -> dict:
    return yaml.safe_load((repo / CI).read_text())["jobs"]


def render(repo: Path) -> list[dict]:
    """The objects of the chart, rendered as the chart check renders it."""
    use_local_base_chart(repo)
    run("helm", "dependency", "build", "chart", cwd=repo)
    out = run("helm", "template", "demo", "chart", *VALUES, cwd=repo)
    return [doc for doc in yaml.safe_load_all(out) if doc]


@pytest.mark.parametrize("kind", KINDS)
def test_generated_chart_passes_the_chart_check(tmp_path, kind):
    repo = generate(tmp_path / "repo", KINDS[kind])
    use_local_base_chart(repo)
    commit_all(repo)
    run(str(COMMAND), "run", "--event", "workflow_dispatch", "--head", "HEAD", cwd=repo)


@pytest.mark.parametrize("kind", KINDS)
def test_volume_is_backed_up_and_restored(tmp_path, kind):
    kinds = {o["kind"] for o in render(generate(tmp_path / "repo", KINDS[kind]))}
    assert {"PersistentVolumeClaim", "ReplicationSource", "ReplicationDestination"} <= kinds


def app_pods(objects: list[dict]) -> list[dict]:
    return [o["spec"]["template"] for o in objects if o["kind"] == "Deployment"]


@pytest.mark.parametrize("kind", KINDS)
def test_app_pod_runs_restricted_as_the_movers_uid(tmp_path, kind):
    repo = generate(tmp_path / "repo", {**KINDS[kind], "uid": 1234, "gid": 2345})
    objects = render(repo)
    [pod] = app_pods(objects)
    assert pod["spec"]["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 1234,
        "runAsGroup": 2345,
        "fsGroup": 2345,
        "fsGroupChangePolicy": "OnRootMismatch",
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    [container] = pod["spec"]["containers"]
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    [source] = [o for o in objects if o["kind"] == "ReplicationSource"]
    mover = source["spec"]["restic"]["moverSecurityContext"]
    assert (mover["runAsUser"], mover["runAsGroup"]) == (1234, 2345)


@pytest.mark.parametrize("kind", ["own-code", "app-template"])
def test_backup_mover_follows_the_pod_that_mounts_the_claim(tmp_path, kind):
    repo = generate(tmp_path / "repo", KINDS[kind])
    objects = render(repo)
    [pod] = app_pods(objects)
    claims = [v["persistentVolumeClaim"]["claimName"] for v in pod["spec"]["volumes"]]
    assert claims == ["data"]
    [source] = [o for o in objects if o["kind"] == "ReplicationSource"]
    affinity = source["spec"]["restic"]["moverAffinity"]["podAffinity"]
    [term] = affinity["requiredDuringSchedulingIgnoredDuringExecution"]
    assert term["labelSelector"]["matchLabels"].items() <= pod["metadata"]["labels"].items()


@pytest.mark.parametrize(
    "kind,build_image",
    [("own-code", True), ("own-code", False), ("upstream-chart", False), ("app-template", False)],
)
def test_ci_calls_the_two_workflows_of_the_pinned_version(tmp_path, kind, build_image):
    answers = {**KINDS[kind], "base_version": "1.2.3"}
    if kind == "own-code":
        answers["build_image"] = build_image
    repo = generate(tmp_path / "repo", answers)
    workflows = "niklasgadau/workload-base/.github/workflows"
    assert [job["uses"] for job in ci_jobs(repo).values()] == [
        f"{workflows}/check.yml@v1.2.3",
        f"{workflows}/release.yml@v1.2.3",
    ]
    assert (repo / "Dockerfile").exists() == build_image
    [base] = [d for d in yaml.safe_load((repo / "chart" / "Chart.yaml").read_text())["dependencies"] if d["name"] == "workload-base"]
    assert base == {"name": "workload-base", "alias": "base", "version": "1.2.3", "repository": "oci://ghcr.io/niklasgadau/charts"}


def test_base_version_defaults_to_the_last_release_of_the_template(tmp_path):
    repo = tmp_path / "repo"
    copier.run_copy(str(REPO), repo, data=OWN_CODE, defaults=True, vcs_ref="HEAD", quiet=True)
    last_tag = run("git", "describe", "--tags", "--abbrev=0", cwd=REPO).strip()
    [base] = [d for d in yaml.safe_load((repo / "chart" / "Chart.yaml").read_text())["dependencies"] if d["name"] == "workload-base"]
    assert "v" + base["version"] == last_tag


def test_generated_image_builds_and_runs_as_the_chart_uid(tmp_path):
    builder = container_tool()
    if builder is None:
        pytest.skip("needs docker or podman")
    repo = generate(tmp_path / "repo", {**OWN_CODE, "uid": 1234, "gid": 2345})
    tag = f"localhost/workload-base-template-test:{os.getpid()}"
    # As check.yml builds it: the Dockerfile's directory is the context.
    run(builder, "build", "-t", tag, "-f", "Dockerfile", ".", cwd=repo)
    try:
        user = run(builder, "image", "inspect", "-f", "{{.Config.User}}", tag, cwd=repo).strip()
        assert user == "1234:2345"
    finally:
        subprocess.run([builder, "image", "rm", "-f", tag], capture_output=True)


def image_of(repo: Path) -> dict[str, str]:
    """What the check command builds for the repo's HEAD, as CI asks it."""
    out = run(str(COMMAND), "select", "--event", "workflow_dispatch", "--head", "HEAD", cwd=repo)
    lines = dict(line.split("=", 1) for line in out.splitlines() if line.startswith("image-"))
    return {"dockerfile": lines["image-dockerfile"], "context": lines["image-context"]}


def own_dockerfile(repo: Path, path: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text("FROM docker.io/library/busybox:1.37\n")


@pytest.mark.parametrize("directory", ["backend", "services/api"])
def test_scaffold_adds_no_placeholder_beside_a_dockerfile_in_a_subdirectory(tmp_path, directory):
    repo = tmp_path / "repo"
    own_dockerfile(repo, f"{directory}/Dockerfile")
    generate(repo, OWN_CODE)
    assert not (repo / "Dockerfile").exists()
    commit_all(repo)
    assert image_of(repo) == {"dockerfile": f"{directory}/Dockerfile", "context": directory}


# The last release whose template adds the placeholder to every own-code repo.
WITH_PLACEHOLDER = "v0.11.0"


def template_with_an_update(path: Path) -> Path:
    """A clone of this repo with the working tree's template released after all its tags."""
    run("git", "clone", "-q", str(REPO), str(path), cwd=REPO)
    shutil.rmtree(path / "template")
    shutil.copytree(REPO / "template", path / "template")
    shutil.copy2(REPO / "copier.yml", path / "copier.yml")
    run("git", "add", "-A", cwd=path)
    identity = ["-c", "user.name=Owner", "-c", "user.email=owner@example.invalid"]
    run("git", *identity, "commit", "-q", "--allow-empty", "-m", "feat: #7 next", cwd=path)
    run("git", "tag", "v99.0.0", cwd=path)
    return path


@pytest.mark.parametrize("dockerfiles", [["backend/Dockerfile"], ["Dockerfile", "backend/Dockerfile"]])
def test_update_keeps_the_dockerfiles_of_a_repo_as_they_are(tmp_path, dockerfiles):
    template = template_with_an_update(tmp_path / "template")
    repo = tmp_path / "repo"
    copier.run_copy(str(template), repo, data=OWN_CODE, defaults=True, vcs_ref=WITH_PLACEHOLDER, quiet=True)
    (repo / "Dockerfile").unlink()
    for path in dockerfiles:
        own_dockerfile(repo, path)
    commit_all(repo)
    copier.run_update(repo, defaults=True, overwrite=True, vcs_ref="v99.0.0", quiet=True)
    assert "Dockerfile" not in run("git", "status", "--porcelain", cwd=repo)
    assert [p for p in ["Dockerfile", "backend/Dockerfile"] if (repo / p).exists()] == dockerfiles


def test_own_code_chart_has_unit_tests_for_its_templates(tmp_path):
    repo = generate(tmp_path / "repo", OWN_CODE)
    assert list((repo / "chart" / "tests").glob("*_test.yaml"))


@pytest.mark.parametrize("kind", KINDS)
def test_generated_workflow_passes_actionlint(tmp_path, kind):
    if shutil.which("actionlint") is None:
        pytest.skip("needs actionlint")
    repo = generate(tmp_path / "repo", KINDS[kind])
    run("actionlint", CI, cwd=repo)


def test_the_workflows_of_this_repo_pass_actionlint():
    if shutil.which("actionlint") is None:
        pytest.skip("needs actionlint")
    run("actionlint", cwd=REPO)


def test_only_own_code_builds_an_own_image(tmp_path):
    with pytest.raises(ValueError, match="build_image"):
        generate(tmp_path / "repo", {**APP_TEMPLATE, "build_image": True})


def test_own_image_is_pulled_with_the_ghcr_pull_secret(tmp_path):
    repo = generate(tmp_path / "repo", OWN_CODE)
    objects = render(repo)
    assert ("ExternalSecret", "ghcr-pull") in {(o["kind"], o["metadata"]["name"]) for o in objects}
    [pod] = app_pods(objects)
    assert pod["spec"]["imagePullSecrets"] == [{"name": "ghcr-pull"}]
    [container] = pod["spec"]["containers"]
    assert container["image"].startswith("ghcr.io/niklasgadau/demo:")


def test_upstream_image_needs_no_pull_secret(tmp_path):
    repo = generate(tmp_path / "repo", APP_TEMPLATE)
    objects = render(repo)
    assert "ghcr-pull" not in {o["metadata"]["name"] for o in objects}
    [pod] = app_pods(objects)
    assert "imagePullSecrets" not in pod["spec"]


@pytest.mark.parametrize("kind", ["own-code", "app-template"])
def test_internal_exposure_routes_to_the_app_service(tmp_path, kind):
    repo = generate(tmp_path / "repo", {**KINDS[kind], "exposure": "internal", "port": 9898})
    objects = render(repo)
    [route] = [o for o in objects if o["kind"] == "HTTPRoute"]
    assert route["spec"]["hostnames"] == ["demo.home.niklasgadau.uk"]
    [rule] = route["spec"]["rules"]
    [backend] = rule["backendRefs"]
    services = {o["metadata"]["name"]: o for o in objects if o["kind"] == "Service"}
    ports = [p["port"] for p in services[backend["name"]]["spec"]["ports"]]
    assert backend["port"] in ports


def test_no_exposure_renders_no_route(tmp_path):
    repo = generate(tmp_path / "repo", {**OWN_CODE, "exposure": "none"})
    assert "HTTPRoute" not in {o["kind"] for o in render(repo)}
