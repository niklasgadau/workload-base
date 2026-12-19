"""Runs a generated repo's ci.yml as GitHub would: the trigger, the called workflows of the pinned
workload-base version, the conditions, and the steps. `run` steps run for real in bash; of the
actions, checkout clones for real and the docker ones are recorded.
"""

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from workload_repo import CI, WORKLOAD_BASE_URL, Workload, git

TOKEN = re.compile(r"\s*('[^']*'|&&|\|\||==|!=|!|\(|\)|[A-Za-z_][\w.-]*)")
PYTHON = {"&&": " and ", "||": " or ", "!": " not ", "true": "True", "false": "False"}


def evaluate(expression: str, contexts: dict):
    """A GitHub expression; an unknown property is null, as on GitHub."""

    def value(path: str):
        found = contexts
        for key in path.split("."):
            found = (found or {}).get(key)
        return found

    python, rest = "", expression.strip()
    while rest:
        token = TOKEN.match(rest)
        assert token, f"expression not understood: {rest}"
        rest = rest[token.end() :]
        word = token[1]
        if word in PYTHON or not word[0].isalpha():
            python += PYTHON.get(word, word)
        else:
            python += f"value({word!r})"
    return eval(python, {"value": value})


def resolve(text: object, contexts: dict) -> str:
    def string(match: re.Match[str]) -> str:
        result = evaluate(match[1], contexts)
        return "" if result is None else str(result).lower() if result in (True, False) else str(result)

    return re.sub(r"\$\{\{(.*?)\}\}", string, str(text))


def condition(item: dict, contexts: dict) -> bool:
    return bool(evaluate(re.sub(r"\$\{\{|\}\}", "", str(item.get("if", "true"))), contexts))


def started_jobs(repo: Path, contexts: dict) -> set[str]:
    """Jobs of a repo's ci.yml whose conditions hold, also the one in a workflow it calls by path."""
    started = set()
    for name, job in yaml.safe_load((repo / CI).read_text())["jobs"].items():
        called = job
        if "uses" in job:
            [called] = yaml.safe_load((repo / job["uses"]).read_text())["jobs"].values()
        if condition(job, contexts) and condition(called, contexts):
            started.add(name)
    return started


@dataclass
class Run:
    """What a workflow run did; `failed` names the step it stopped at."""

    jobs: list[str] = field(default_factory=list)
    output: str = ""
    builds: list[dict[str, str]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    failed: str = ""


@dataclass
class Runner:
    repo: Workload
    directory: Path
    registry: str = "registry.invalid"
    broken_build: bool = False
    runs: int = 0

    def run(self, event_name: str, sha: str, payload: dict | None = None, **github: str) -> Run:
        ci = yaml.safe_load(git(self.repo.remote, "show", f"{sha}:{CI}"))
        payload = payload or {}
        triggers = ci[True]  # YAML 1.1 reads the key `on` as true
        result = Run()
        types = (triggers.get(event_name) or {}).get("types")
        if event_name not in triggers or (types and payload.get("action") not in types):
            return result
        contexts = {
            "github": {
                "event_name": event_name, "event": payload, "sha": sha, "actor": "owner",
                "repository": "owner/demo", "repository_owner": "owner", "token": "token",
                **github,
            }
        }  # fmt: skip
        for name, job in ci["jobs"].items():
            path, ref = job["uses"].split("@")
            owner_repo, file = path.split("/.github/")
            assert WORKLOAD_BASE_URL.endswith(owner_repo)
            if condition(job, contexts):
                self.run_called(name, f".github/{file}", ref, contexts, result)
        return result

    def run_called(self, name: str, path: str, ref: str, contexts: dict, result: Run) -> None:
        self.runs += 1
        workspace = self.directory / f"run-{self.runs}"
        base = workspace / "source"
        git(self.directory, "clone", "-q", WORKLOAD_BASE_URL, str(base))
        sha = git(base, "rev-parse", f"{ref}^{{commit}}")
        workflow = yaml.safe_load(git(base, "show", f"{sha}:{path}"))
        repository = WORKLOAD_BASE_URL.removeprefix("https://github.com/")
        contexts = {
            **contexts,
            "job": {"workflow_repository": repository, "workflow_sha": sha},
            "steps": {},
        }
        env = {k: resolve(v, contexts) for k, v in workflow.get("env", {}).items()}
        contexts["env"] = {k: v.replace("ghcr.io", self.registry) for k, v in env.items()}
        contexts["github"] = {**contexts["github"], "workspace": str(workspace)}
        [job] = workflow["jobs"].values()
        if not condition(job, contexts):
            return
        result.jobs.append(name)
        for step in job["steps"]:
            if not condition(step, contexts):
                continue
            if "uses" in step:
                inputs = {k: resolve(v, contexts) for k, v in step.get("with", {}).items()}
                ok = self.action(step["uses"], inputs, workspace, contexts, result)
            else:
                ok = self.script(step, job, workspace, contexts, result)
            if not ok:
                result.failed = step.get("name", step.get("uses"))
                return

    def action(
        self, uses: str, inputs: dict, workspace: Path, contexts: dict, result: Run
    ) -> bool:
        action = uses.split("@")[0]
        result.actions.append(action)
        if action == "actions/checkout":
            own = "repository" not in inputs
            url = f"file://{self.repo.remote}" if own else f"https://github.com/{inputs['repository']}"
            ref = contexts["github"]["sha"] if own else inputs.get("ref") or "HEAD"
            target = workspace / inputs["path"]
            git(workspace, "clone", "-q", url, str(target))
            git(target, "fetch", "-q", "origin", ref)
            git(target, "checkout", "-q", "--detach", ref)
        elif action == "docker/build-push-action":
            if self.broken_build:
                return False
            result.builds.append(inputs)
        return True

    def script(
        self, step: dict, job: dict, workspace: Path, contexts: dict, result: Run
    ) -> bool:
        output = workspace / "output"
        output.write_text("")
        env = {
            **os.environ,
            **self.repo.env,
            **contexts["env"],
            **{k: resolve(v, contexts) for k, v in step.get("env", {}).items()},
            "GITHUB_EVENT_NAME": contexts["github"]["event_name"],
            "GITHUB_WORKSPACE": str(workspace),
            "GITHUB_OUTPUT": str(output),
        }
        directory = workspace / job["defaults"]["run"]["working-directory"]
        done = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", resolve(step["run"], contexts)],
            cwd=directory, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        result.output += done.stdout
        if "id" in step:
            pairs = [line.split("=", 1) for line in output.read_text().splitlines()]
            contexts["steps"][step["id"]] = {"outputs": dict(pairs)}
        return done.returncode == 0
