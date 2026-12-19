"""The gate of the pre-push hook: which pushes are checked, and against which base.

Checked are pushes to main and to a branch with a ready PR. Branches without a PR or with a draft
PR, tags and deletions pass. Knows nothing about the checks themselves.
"""

import json
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

MAIN = "main"
BRANCHES = "refs/heads/"


class Stop(Exception):
    """A refusal, with the reason and what to do next."""


@dataclass(frozen=True)
class Push:
    branch: str
    head: str
    base: str | None  # None: the branch is new on the remote, every commit counts


def output(*args: str, cwd: str | None = None, env: dict[str, str] | None = None) -> str:
    """stdout of a command; a missing or failing one stops and is named."""
    try:
        result = subprocess.run(
            args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True
        )
    except FileNotFoundError:
        raise Stop(f"{args[0]} is missing; install it and try again") from None
    if result.returncode != 0:
        raise Stop(f"{' '.join(args)} failed:\n{(result.stderr or result.stdout).strip()}")
    return result.stdout


def is_commit(name: str) -> bool:
    args = ["git", "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"]
    return subprocess.run(args, capture_output=True).returncode == 0


def no_commit(sha: str) -> bool:
    """git and GitHub write a missing side of a push as zeros."""
    return not sha.strip("0")


def pushes_to_check(hook_input: Iterable[str], remote: str) -> Iterator[Push]:
    """The pushes git announces on the hook's stdin, without those that pass unchecked."""
    for line in hook_input:
        _, head, ref, remote_head = line.split()
        if no_commit(head) or not ref.startswith(BRANCHES):
            continue
        branch = ref.removeprefix(BRANCHES)
        if branch == MAIN:
            if no_commit(remote_head):
                yield Push(branch, head, None)
            elif is_commit(remote_head):
                yield Push(branch, head, remote_head)
            else:
                raise Stop(f"{remote} has newer commits on {MAIN}; run git fetch {remote}")
            continue
        bases = ready_pr_bases(branch)
        if not bases:
            print(f"pre-push: {branch} has no ready PR, not checked", flush=True)
        for name in bases:
            base = f"refs/remotes/{remote}/{name}"
            if not is_commit(base):
                raise Stop(f"the PR base {remote}/{name} is unknown here; run git fetch {remote}")
            yield Push(branch, head, base)


def ready_pr_bases(branch: str) -> list[str]:
    """Base branches of the open PRs of a branch that are not drafts."""
    prs = output("gh", "pr", "list", "--head", branch, "--state", "open",
                 "--json", "isDraft,baseRefName")  # fmt: skip
    return [pr["baseRefName"] for pr in json.loads(prs) if not pr["isDraft"]]
