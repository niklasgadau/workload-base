# workload-base

Shared base chart and reusable CI workflows for the workloads of the homelab cluster. One version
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
  the pod that mounts the claim (required podAffinity on the node);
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

`database:` adds one database pod from the official `postgres` or `mariadb` image (tag set in
the workload's values, where Renovate bumps it), a Deployment and Service `<release>-<engine>`,
its data directory on one of the workload's volumes (`database.volume`, any class but `none`).
User and password come from the workload secret (`workloadSecret.enabled` is required; keys `DATABASE_USER`, `DATABASE_PASSWORD` by
default), the database name defaults to the release. The pod and the movers of its claim run as
the image's database user (999); the backup mover runs next to the database pod.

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

## Reusable workflows

| Workflow | Does |
|---|---|
| `commit-format.yml` | every new commit subject matches `feat\|fix: #<ticket> <text>` (input `pattern`); commits by `skip-authors` (default `renovate[bot]`) are not checked |
| `chart.yml` | helm dependency build, helm lint, helm unittest (snapshots must be committed), helm template + kubeconform with CRDs-catalog schemas |
| `image.yml` | builds the repo's Dockerfile; with `push: true` pushes `ghcr.io/<owner>/<repo>:<version>` and `:latest` (the caller grants `packages: write`) |
| `svu.yml` | tags the next svu version and creates its GitHub release; outputs `tag` and `version` |
| `chart-release.yml` | packages the chart (with its dependencies) with `version` and pushes it to `oci://ghcr.io/<owner>/charts` |

[.github/workflows/ci.yml](.github/workflows/ci.yml) shows how they chain; other repos call them
as `niklasgadau/workload-base/.github/workflows/<name>.yml@<tag>`.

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
| `own-code` | own Deployment and Service in `chart/templates/` with helm-unittest tests in `chart/tests/` | own `Dockerfile`, built by `image.yml`, private on ghcr (`base.pullSecret: true`) |
| `upstream-chart` | depends on the upstream chart; its values under the chart's name | the upstream chart's |
| `app-template` | depends on bjw-s app-template (alias `app`) | an upstream image |

Every kind gets:

- `chart/Chart.yaml` depending on `workload-base` (alias `base`) at the template's version,
  `chart/values.yaml` with a volume `data` (local-auto) and the app security context pre-filled
  (runAsNonRoot, the `uid`/`gid` answers mirrored in `base.runAs`, fsGroup, seccomp
  RuntimeDefault, no privilege escalation, all capabilities dropped; Pod Security `restricted`);
- `chart/ci/example-values.yaml` plus `chart/ci/global-stub.yaml` (a copy of this repo's stub);
- `.github/workflows/ci.yml` calling the reusable workflows at the same version as the chart:
  commit-format, chart, image (own-code), and on main svu, image push, chart release;
- `renovate.json` extending the workload preset below, `.githooks/commit-msg`, `.gitignore`.

An existing repo keeps its `Dockerfile` and `README.md` (`_skip_if_exists`). The release name is
the workload name; app-template's pod labels and the base chart's `appSelector` rely on it.

[tests/test_template.py](tests/test_template.py) generates each kind and runs what its CI runs
(chart checks against this checkout's base chart, image build, actionlint).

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
| database majors | a new major of `postgres` or `mariadb` waits for approval in the Dependency Dashboard and carries the label `db-major`; whoever merges it runs the export/import upgrade first |
| rebase | only on a conflict, so a merge does not restart CI in every open PR |
| commits | `feat:` for a major (svu releases a minor version), `fix:` for everything else (a patch); `commit-format.yml` skips Renovate's commits |

What `default.json5` adds:

| Rule | Effect |
|---|---|
| workload-base | the base chart (`chart/Chart.yaml`) and the workflow ref move to the same version in one PR, in a major too; the chart's versions and release dates come from this repo's git tags |
| CI tool pins | a `# renovate: datasource=... depName=... [extractVersion=...]` comment above a value in any workflow file makes it a pin; a major of helm, kubeconform, svu or actionlint moves in one PR with its `mise.toml` pin |
| database image | `base.database.image` in any `values*.yaml`, matched by a regex over the `database:` block (`repository` before `tag`); helm-values is switched off for these images so the pin is not found twice |

## Development

Tools are pinned in `mise.toml` (CI pins the same versions in the workflows); the helm-unittest
plugin, the Kubernetes schema version and the CRDs-catalog ref are read from the env of
[chart.yml](.github/workflows/chart.yml), their one source:

```sh
mise install
pin() { yq -r ".env.$1" .github/workflows/chart.yml; }
helm plugin install https://github.com/helm-unittest/helm-unittest.git --version "$(pin HELM_UNITTEST_VERSION)" --verify=false
helm unittest chart     # -u updates the snapshot after a deliberate change
helm template example chart -f chart/ci/global-stub.yaml -f chart/ci/example-values.yaml \
  | kubeconform -strict -summary -kubernetes-version "$(pin KUBERNETES_SCHEMA_VERSION)" -schema-location default \
      -schema-location "https://raw.githubusercontent.com/datreeio/CRDs-catalog/$(pin CRDS_CATALOG_REF)/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
```

Template tests (generate each chart kind into a temp dir and check it; needs network for the
upstream charts and schemas, docker or podman for the image test):

```sh
mise exec -- uv run --no-project --with-requirements tests/requirements.txt pytest tests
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
