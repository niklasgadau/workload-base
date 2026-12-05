"""Tests of the copier template: generate a workload repo per chart kind, then run the checks its
CI runs with the reusable workflows of this repo (chart.yml, image.yml).

The generated Chart.yaml pins the released base chart on ghcr; the tests point that dependency at
chart/ of this checkout instead, so a template change and a base chart change are tested together.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import copier
import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"


def env_pin(workflow: str, name: str) -> str:
    """A tool pin from the env of a reusable workflow, so the tests check what CI checks."""
    return yaml.safe_load((WORKFLOWS / workflow).read_text())["env"][name]


KUBECONFORM_ARGS = [
    "-strict",
    "-summary",
    "-kubernetes-version",
    env_pin("chart.yml", "KUBERNETES_SCHEMA_VERSION"),
    "-schema-location",
    "default",
    "-schema-location",
    "https://raw.githubusercontent.com/datreeio/CRDs-catalog/"
    + env_pin("chart.yml", "CRDS_CATALOG_REF")
    + "/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json",
]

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


def chart_values_args(repo: Path, workflow_with: dict) -> list[str]:
    """The -f arguments chart.yml builds from its `values` input (default from chart.yml)."""
    values = workflow_with.get("values") or chart_input_default("values")
    args = []
    for file in values.split():
        args += ["-f", f"chart/{file}"]
    return args


def chart_input_default(name: str):
    workflow = yaml.safe_load((WORKFLOWS / "chart.yml").read_text())
    return workflow[True]["workflow_call"]["inputs"][name]["default"]


def ci_jobs(repo: Path) -> dict:
    return yaml.safe_load((repo / ".github" / "workflows" / "ci.yml").read_text())["jobs"]


def render(repo: Path) -> list[dict]:
    """What chart.yml does: dependency build, lint, unittest, template + kubeconform."""
    use_local_base_chart(repo)
    chart_with = ci_jobs(repo)["chart"].get("with", {})
    values = chart_values_args(repo, chart_with)
    release = chart_with.get("release-name") or chart_input_default("release-name")
    run("helm", "dependency", "build", "chart", cwd=repo)
    run("helm", "lint", "chart", *values, cwd=repo)
    if (repo / "chart" / "tests").is_dir():
        run("helm", "unittest", "chart", cwd=repo)
    out = run("helm", "template", release, "chart", *values, cwd=repo)
    (repo / "render.yaml").write_text(out)
    run("kubeconform", *KUBECONFORM_ARGS, "render.yaml", cwd=repo)
    return [doc for doc in yaml.safe_load_all(out) if doc]


@pytest.mark.parametrize("kind", KINDS)
def test_generated_chart_passes_the_chart_workflow_checks(tmp_path, kind):
    repo = generate(tmp_path / "repo", KINDS[kind])
    objects = render(repo)
    kinds = {o["kind"] for o in objects}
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
def test_ci_calls_the_reusable_workflows_of_the_pinned_version(tmp_path, kind, build_image):
    answers = {**KINDS[kind], "base_version": "1.2.3"}
    if kind == "own-code":
        answers["build_image"] = build_image
    repo = generate(tmp_path / "repo", answers)
    jobs = ci_jobs(repo)
    called = set()
    for name, job in jobs.items():
        path, ref = job["uses"].split("@")
        owner_repo, workflow = path.split("/.github/workflows/")
        assert (owner_repo, ref) == ("niklasgadau/workload-base", "v1.2.3"), name
        inputs = yaml.safe_load((WORKFLOWS / workflow).read_text())[True]["workflow_call"].get("inputs") or {}
        assert set(job.get("with", {})) <= set(inputs), name
        required = {k for k, v in inputs.items() if v.get("required")}
        assert required <= set(job.get("with", {})), name
        called.add(workflow)
    expected = {"commit-format.yml", "chart.yml", "svu.yml", "chart-release.yml"}
    assert called == (expected | {"image.yml"} if build_image else expected)
    assert (repo / "Dockerfile").exists() == build_image
    [base] = [d for d in yaml.safe_load((repo / "chart" / "Chart.yaml").read_text())["dependencies"] if d["name"] == "workload-base"]
    assert base == {"name": "workload-base", "alias": "base", "version": "1.2.3", "repository": "oci://ghcr.io/niklasgadau/charts"}


def test_base_version_defaults_to_the_last_release_of_the_template(tmp_path):
    repo = tmp_path / "repo"
    copier.run_copy(str(REPO), repo, data=OWN_CODE, defaults=True, vcs_ref="HEAD", quiet=True)
    last_tag = run("git", "describe", "--tags", "--abbrev=0", cwd=REPO).strip()
    [base] = [d for d in yaml.safe_load((repo / "chart" / "Chart.yaml").read_text())["dependencies"] if d["name"] == "workload-base"]
    assert "v" + base["version"] == last_tag


def image_builder() -> str | None:
    """docker as in CI, podman where no docker daemon runs."""
    for tool in ("docker", "podman"):
        if shutil.which(tool) and subprocess.run([tool, "info"], capture_output=True).returncode == 0:
            return tool
    return None


def test_generated_image_builds_and_runs_as_the_chart_uid(tmp_path):
    builder = image_builder()
    if builder is None:
        pytest.skip("needs docker or podman")
    repo = generate(tmp_path / "repo", {**OWN_CODE, "uid": 1234, "gid": 2345})
    tag = f"localhost/workload-base-template-test:{os.getpid()}"
    # image.yml builds with docker/build-push-action, context . and file Dockerfile by default.
    run(builder, "build", "-t", tag, "-f", "Dockerfile", ".", cwd=repo)
    try:
        user = run(builder, "image", "inspect", "-f", "{{.Config.User}}", tag, cwd=repo).strip()
        assert user == "1234:2345"
    finally:
        subprocess.run([builder, "image", "rm", "-f", tag], capture_output=True)


def test_own_code_chart_has_unit_tests_for_its_templates(tmp_path):
    repo = generate(tmp_path / "repo", OWN_CODE)
    assert list((repo / "chart" / "tests").glob("*_test.yaml"))


@pytest.mark.parametrize("kind", KINDS)
def test_generated_workflow_passes_actionlint(tmp_path, kind):
    if shutil.which("actionlint") is None:
        pytest.skip("needs actionlint")
    repo = generate(tmp_path / "repo", KINDS[kind])
    run("actionlint", ".github/workflows/ci.yml", cwd=repo)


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
