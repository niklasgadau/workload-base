# workload-base

Shared base chart, check command and reusable CI workflows for the workloads of the homelab cluster. One version
for everything, tagged by [svu](https://github.com/caarlos0/svu) from the conventional commits on
`main`.

## Base chart

`oci://ghcr.io/niklasgadau/charts/workload-base`, an ordinary application chart (not a library
chart). A workload chart depends on it with the alias `base`, so its values live under `base:`:

```yaml
# Chart.yaml of the workload chart
dependencies:
  - name: workload-base
    alias: base
    version: 0.1.0
    repository: oci://ghcr.io/niklasgadau/charts
```

```yaml
# values of the workload chart
base:
  runAs: {uid: 1000, gid: 1000}
  appSelector:
    app.kubernetes.io/name: example
  volumes:
    data:
      class: local-auto
      size: 2Gi
```

The values contract is documented in [chart/values.yaml](chart/values.yaml). Per `local-auto`
volume the chart renders:

- a PersistentVolumeClaim that neither helm nor ArgoCD deletes, restored from its
  ReplicationDestination before the app starts (always, there is no flag to skip it);
- a ReplicationSource (restic, `copyMethod: Snapshot`, hourly by default) whose mover runs next to
  the pod that mounts the claim (required podAffinity on the node); a claim whose pod runs only
  now and then (CronJob) takes `copyMethod: Direct`, its mover reads the claim itself and needs no
  running pod;
- a ReplicationDestination without mover affinity, so the Rescuer can pin it to a surviving node;
- movers running as the `runAs` uid/gid, unprivileged;
- the label `homelab.niklasgadau.uk/storage-class: local-auto` and the claim reference
  `homelab.niklasgadau.uk/claim: <volume>` on all three;
- restic repository `backups/homelab/<release>/<volume>` in the backup bucket (annotation
  `homelab.niklasgadau.uk/restic-repository`), read from the secret `<volume>-restic`; a volume
  whose repository predates the base chart keeps it with `resticPath` (relative to the bucket)
  until its data moves to the convention.

Volumes above 50Gi fail the render unless they set `acceptSlowRestore: true`.

The other classes:

- `local`: the same objects with daily backups (03:00, 7 daily / 4 weekly / 6 monthly) and the
  label `homelab.niklasgadau.uk/storage-class: local`, so the Rescuer leaves it alone; restored by
  hand after a node loss.
- `max-data`: a static local PersistentVolume `<namespace>-<volume>` on max's RAID
  (`/mnt/data/<path>`, node from `global.homelab.maxNodeName`, reclaim `Retain`) bound to its
  claim, no VolSync. A workload with a max-data claim runs on max only: its
  ReplicationDestinations get a nodeAffinity to max, and a `local-auto` volume next to it fails
  the render.
- `none`: nothing; the app mounts an emptyDir.

A pod mounts at most one `local` or `local-auto` claim: two such claims with the same pod selector
fail the render (further directories go on subPaths of one claim).

`database:` adds one database pod from the official `postgres` or `mariadb` image, or for
engine `postgres` from `pgvector/pgvector` (the official image plus the vector extension; same
port, data directory and user), tag set in the workload's values, where Renovate bumps it. Any
other image fails the render. The component is a Deployment and Service `<release>-<engine>`, its
data directory on one of the workload's volumes (`database.volume`, any class but `none`).
User and password come from the workload secret (`workloadSecret.enabled` is required; keys `DATABASE_USER`, `DATABASE_PASSWORD` by
default), the database name defaults to the release. The pod and the movers of its claim run as
the image's database user (999); the backup mover runs next to the database pod. The container
has a memory request and limit by default; `database.resources` overrides them.

Besides the volumes the chart renders:

- ExternalSecrets from the cluster's secret store: per backed-up volume `<volume>-restic` (the
  backup credentials plus its `RESTIC_REPOSITORY`); with `pullSecret: true` the pull secret
  `ghcr-pull`; with `workloadSecret.enabled` the workload's one secret from
  `/homelab/<release>`, named after the release unless `workloadSecret.name` is set.
- With `exposure: internal | public` one HTTPRoute named after `route.service`:
  `<label>.home.<domain>` on the internal gateway always, `<label>.<domain>` on the public gateway
  too for `public`, request timeout 300s unless `route.timeouts` says otherwise.
  `route.publicOnly: true` (only with `public`, otherwise the render fails) drops the internal
  name and gateway, for an app bound to one hostname such as an SSO's passkeys.
- Per entry of `additionalRoutes` (further names, each with its own `label`, `exposure`, `service`
  and `port`) one more HTTPRoute `<service>-<label>` by the same rules.
- `paths` of a route limits it to those path prefixes (whole path elements); the gateway answers
  any other path with 404.
- CiliumNetworkPolicies that make the namespace default-deny, with built-in allows for traffic
  inside the namespace, DNS to kube-dns, ingress from the gateways on the port of every exposed
  route and the movers' egress to the backup target and port. The target
  (`global.homelab.backup.endpoint`) is an IPv4 address (a CIDR rule) or a Service `<name>.<namespace>.svc` (its pods: the namespace
  plus `app.kubernetes.io/name: <name>`, on the endpoint's port, which must be the pods' port);
  any other host fails the render. Further traffic is listed in `egress.fqdns`,
  `egress.workloads`, `egress.world` (needs `egress.worldReason`), `ingress.workloads` and
  `ingress.world`. A cross-workload call needs both halves: `egress.workloads` in the caller,
  `ingress.workloads` in the callee.

Cluster-wide inputs come from `global.homelab` (apps/cluster.yaml in homelab-k8s);
[chart/ci/global-stub.yaml](chart/ci/global-stub.yaml) is the stub the tests and CI render with.

## Workflows

A workload repo's `ci.yml` (from the [template](template/.github/workflows/ci.yml.jinja)) holds the
workload-base version and the triggers, and calls two reusable workflows of one job each:

| Event | Workflow | Job |
|---|---|---|
| PR that is ready: opened, reopened, pushed to, marked ready | [check.yml](.github/workflows/check.yml) | the [check command](#check-command), then the container check if selected |
| `workflow_dispatch` | `check.yml` | the same, everything selected |
| push to main | [release.yml](.github/workflows/release.yml) | commit format and chart check, then the release |
| draft PR, docs-only change | none | nothing is billed |

A called workflow fetches the command from the commit it comes from itself (`job.workflow_sha`), so
the version in `ci.yml` pins the workflows and the command, and the pre-push hook reads the same
line.

**Container check.** The workflow builds the repo's image with the cache of main and loads it as
`$IMAGE`; then it runs `mise run test-container`, if the repo has that task. The task should use
`$IMAGE` when it is set instead of building once more. Without the task, the build is the check.

**Release.** The version comes from [svu](https://github.com/caarlos0/svu) and the commits since the
last tag; without a feat or fix since then nothing is released. In this order: image
`ghcr.io/<owner>/<repo>:<version>` and `:latest` (with an own image only), chart
`oci://ghcr.io/<owner>/charts/<chart>:<version>`, git tag `v<version>`, GitHub release. So a tag
exists only when image and chart do. After a failure, rerun the job or push a fix:

| Failed at | A rerun |
|---|---|
| image, chart or git tag | works out the same version, since the tag is missing, and pushes over what is there |
| GitHub release | finds the tag on the commit and only creates the release |
| anything, but a newer push was released since | releases nothing: that release contains this commit |
| anything, but a force push dropped the commit from main | releases nothing |

**Concurrency.** A push to a PR cancels the PR's older run, and so does converting it to a draft. A
running release is never cancelled, but GitHub keeps only one run waiting behind it: the one started
last. If that is the run of a newer push, nothing is lost, since it releases everything since the
last tag. If it is an older failed run that you rerun by hand, it cancels the waiting newer one, and
its release ends at the older commit: rerun the cancelled run afterwards.

**Caches.** Only the release job on main saves caches (docker build cache, the tools of
[mise.toml](mise.toml)). A PR can read those, but nobody else could read what a PR saves.

This repo's own [ci.yml](.github/workflows/ci.yml) runs the checks of a ready PR in two parallel
jobs, since a public repo's minutes are free; a manual run and the release use the workflows above.

## Check command

[check/workload_check.py](check/workload_check.py) holds the checks of a workload repo and the
selection of what a change needs. The pre-push hook and CI both call it; neither has check logic
of its own. It works on a clean checkout of the commit it is given, never on the working tree, and
needs Python 3.11+, git, [mise](https://mise.jdx.dev) and, for the hook, gh; mise installs the
tools of the chart check at the versions in [mise.toml](mise.toml). A missing tool fails the
command and is named.

```sh
workload_check.py run    --event <event> --base <commit> --head <commit>   # run the checks
workload_check.py select --event <event> --base <commit> --head <commit>   # only print the selection
```

| Check | Does |
|---|---|
| `commit-format` | every commit subject in `base..head` matches `feat\|fix: #<ticket> <text>`; merge commits and Renovate's commits are exempt. No commit, these included, has one of GitHub's skip markers in its message (`[skip ci]`, `[ci skip]`, `[no ci]`, `[skip actions]`, `[actions skip]`, the trailer `skip-checks: true`) |
| `chart` | helm dependency build, lint, helm-unittest (snapshots must be committed), render with `chart/ci/global-stub.yaml` and `chart/ci/example-values.yaml`, kubeconform with CRDs-catalog schemas; the release name is the chart's name |
| `test` | the repo's own tests: its mise task `test`, if it has one |
| container check | the image build and the mise task `test-container`, whichever the repo has; selected here, run by [check.yml](#workflows) only |

Both tasks are optional and live in the repo's `mise.toml`, with the tools they need. The user's
global mise tools are switched off for them, as they are missing in CI too:

```toml
[tools]
uv = "0.13.14"

[tasks.test]
run = "uv run pytest"

[tasks.test-container]
run = "sh scripts/compose-smoke.sh"   # tests $IMAGE
```

Path selection, over everything that changed since the merge base of `base` and `head`:

| Changed | Runs |
|---|---|
| only docs | nothing |
| only `chart/` (and docs) | `commit-format`, `chart` |
| anything else, so also `ci.yml`, `mise.toml` and the hook | everything |

Docs are the `paths-ignore` of the repo's `ci.yml` (`README.md`, `CLAUDE.md` and `research/**` from
the template), so GitHub and the command use one list; `*` and `**` are supported. A repo may add
paths that none of its tests read.

The event is GitHub's: `pull_request` selects as above; `push`, the release on main, leaves out
`test` and the container check; `workflow_dispatch` runs everything but `commit-format`, without a
`--base`. In a workflow the base of a PR is best given as `origin/<base branch>`, a push's as
`github.event.before` (zeros: nothing to compare with, everything counts). `select` prints lines
for `$GITHUB_OUTPUT`:

| Key | Value |
|---|---|
| `checks` | comma-separated, empty when nothing runs |
| `container-check` | `test-container`, `image` or empty |
| `image-dockerfile`, `image-context` | the Dockerfile at the root, otherwise the only one in a subdirectory, and its directory; empty without an own image. Independent of the changes |

### Pre-push hook

The template's `.githooks/pre-push` reads the workload-base version from the pushed commit's
`ci.yml`, fetches this repo at that version once into `~/.cache/workload-base/<version>` and runs
the command there.

- Checked: pushes to main, and pushes to a branch whose PR is ready. The PR is checked as a whole,
  as in CI.
- Unchecked: branches without a PR or with a draft PR, tags, deletions. Also, with a notice, a branch
  whose `ci.yml` is missing, pins no version or pins one from before the check command: its CI runs
  the old workflows. Such a push to main is refused.
- Refused: a push to main with changes that select the container check, since that runs only in CI;
  it goes through a PR. This starts with the repo's first release tag, so a new repo can be pushed.

[check/gate.py](check/gate.py) is that gate without the checks. This repo uses it too
([.githooks/pre-push](.githooks/pre-push)), with the command of the pushed commit itself; its own
tests cover `chart/`, so they also run for a chart change.

## Template

A new workload repo comes from the copier template in [template/](template/)
([copier.yml](copier.yml) holds the questions), pinned to a release:

```sh
uvx copier copy --vcs-ref <tag> gh:niklasgadau/workload-base <repo>
uvx copier update            # later: carries template changes into the repo (.copier-answers.yml)
```

The question `chart_kind` picks how the chart packages the app:

| Kind | Chart | Image |
|---|---|---|
| `own-code` | own Deployment and Service in `chart/templates/` with helm-unittest tests in `chart/tests/` | own `Dockerfile`, private on ghcr (`base.pullSecret: true`) |
| `upstream-chart` | depends on the upstream chart; its values under the chart's name | the upstream chart's |
| `app-template` | depends on bjw-s app-template (alias `app`) | an upstream image |

Every kind gets:

- `chart/Chart.yaml` depending on `workload-base` (alias `base`) at the template's version,
  `chart/values.yaml` with a volume `data` (local-auto) and the app security context pre-filled
  (runAsNonRoot, the `uid`/`gid` answers mirrored in `base.runAs`, fsGroup, seccomp
  RuntimeDefault, no privilege escalation, all capabilities dropped; Pod Security `restricted`);
- `chart/ci/example-values.yaml` plus `chart/ci/global-stub.yaml` (a copy of this repo's stub);
- `.github/workflows/ci.yml` calling the two [workflows](#workflows) at the same version as the
  chart;
- `CLAUDE.md` with the section "Pushing and CI", the rules for getting a change onto main;
- `.githooks/pre-push` (see [Pre-push hook](#pre-push-hook)) and `.githooks/commit-msg`;
- `renovate.json` extending the workload preset below, `.gitignore`.

An existing repo keeps its `Dockerfile` and `README.md` (`_skip_if_exists`). One whose
Dockerfile is in a subdirectory gets no placeholder at the root, on copy and on update, so the check
command builds that one (with several it stops, as before). In a `CLAUDE.md` with
own text, `copier update` puts the section below that text, between conflict markers: delete the
markers. From then on later updates merge by themselves. `copier copy` would replace the file;
homelab-k8s's `scaffold.py` keeps it and adds the section. A conflict in `ci.yml` is settled with
the template's side, plus the repo's own docs paths.

The release name is the workload name; app-template's pod labels and the base chart's `appSelector`
rely on it.

[tests/test_template.py](tests/test_template.py) generates each kind and checks it
(check command against this checkout's base chart, image build, actionlint).

## Renovate presets

| Preset | For |
|---|---|
| [renovate/default.json5](renovate/default.json5) | every workload repo and this one: the policy of `base.json5` plus the pins a workload repo contains |
| [renovate/base.json5](renovate/base.json5) | the policy alone, for a repo with its own managers and groups (homelab-k8s); the repo's own `schedule` and `packageRules` win |

```json
{ "extends": ["github>niklasgadau/workload-base//renovate/default.json5"] }
```

Repos read the presets from `main`: a merge here takes effect in all of them at once, without a
release.

The policy (`base.json5`):

| Topic | Rule |
|---|---|
| schedule | all day on the 1st of the month, Europe/Berlin; on other days Renovate neither opens, updates nor merges a PR. Security fixes ignore the schedule; for an urgent update tick its checkbox in the Dependency Dashboard |
| groups | all non-majors in one PR per repo, each major in its own |
| release age | 7 days, own charts included, security fixes excepted. Registries without release dates (ghcr and every other image registry but Docker Hub) cannot be checked: their updates come without the wait |
| merge | every PR merges itself once its checks are green, majors included; a PR without any check is not merged |
| database majors | a new major of `postgres`, `mariadb` or `pgvector/pgvector` waits for approval in the Dependency Dashboard and carries the label `db-major`; whoever merges it runs the export/import upgrade first (for pgvector: its extension upgrade). The PostgreSQL major of `pgvector/pgvector` is the tag's suffix (`1.0.0-pg18-bookworm`), which Renovate never changes: it offers no newer PostgreSQL major there, that move is made by hand |
| rebase | only on a conflict, so a merge does not restart CI in every open PR |
| commits | `feat:` for a major (svu releases a minor version), `fix:` for everything else (a patch); the check `commit-format` skips Renovate's commits |

What `default.json5` adds:

| Rule | Effect |
|---|---|
| workload-base | the base chart (`chart/Chart.yaml`) and the workflow ref move to the same version in one PR, in a major too; the chart's versions and release dates come from this repo's git tags |
| database image | `base.database.image` in any `values*.yaml`, matched by a regex over the `database:` block (`repository` before `tag`); helm-values is switched off for these images so the pin is not found twice |

## Development

Tools, the Kubernetes schema version and the CRDs-catalog ref are pinned in
[mise.toml](mise.toml), their one source. The chart check of a commit:

```sh
mise install
check/workload_check.py run --event workflow_dispatch --head HEAD   # chart check and tests/
mise exec -- untt chart       # helm-unittest; -u updates the snapshot after a deliberate change
```

[tests/](tests/) generates each chart kind into a temp dir and checks it, pushes through the hook to
a local remote and calls the command as CI does (needs network for charts and schemas, docker or
podman for the image test):

```sh
mise run test
```

Renovate presets: the validator, and a dry run over a small workload repo with old pins
([tests/test_renovate.py](tests/test_renovate.py); skipped without Renovate on the PATH, as in CI).
Node 24 because on Node 26 the dry run loses files now and then. The token is for version lookups:

```sh
mise exec node@24 -- npx --package renovate -- renovate-config-validator --strict --no-global renovate/*.json5
GITHUB_COM_TOKEN=$(gh auth token) mise exec node@24 -- npx --package renovate -- \
  uv run --no-project --with-requirements tests/requirements.txt pytest tests/test_renovate.py
```

Every gap a cutover finds becomes a failing chart test first.
