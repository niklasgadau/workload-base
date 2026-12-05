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
  `homelab.niklasgadau.uk/restic-repository`), read from the secret `<volume>-restic`.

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
- CiliumNetworkPolicies that make the namespace default-deny, with built-in allows for traffic
  inside the namespace, DNS to kube-dns, ingress from the gateways on the exposed port and the
  movers' egress to the backup target's IP and port. Further traffic is listed in `egress.fqdns`,
  `egress.workloads`, `egress.world` (needs `egress.worldReason`), `ingress.workloads` and
  `ingress.world`. A cross-workload call needs both halves: `egress.workloads` in the caller,
  `ingress.workloads` in the callee.

Cluster-wide inputs come from `global.homelab` (apps/cluster.yaml in homelab-k8s);
[chart/ci/global-stub.yaml](chart/ci/global-stub.yaml) is the stub the tests and CI render with.

## Reusable workflows

| Workflow | Does |
|---|---|
| `commit-format.yml` | every new commit subject matches `feat\|fix: #<ticket> <text>` (input `pattern`) |
| `chart.yml` | helm lint, helm unittest (snapshots must be committed), helm template + kubeconform with CRDs-catalog schemas |
| `svu.yml` | tags the next svu version and creates its GitHub release; outputs `tag` and `version` |
| `chart-release.yml` | packages the chart with `version` and pushes it to `oci://ghcr.io/<owner>/charts` |

[.github/workflows/ci.yml](.github/workflows/ci.yml) shows how they chain; other repos call them
as `niklasgadau/workload-base/.github/workflows/<name>.yml@<tag>`.

## Development

Tools are pinned in `mise.toml` (CI pins the same versions in the workflows), plus the
helm-unittest plugin:

```sh
mise install
helm plugin install https://github.com/helm-unittest/helm-unittest.git --version v1.3.0 --verify=false
helm unittest chart     # -u updates the snapshot after a deliberate change
helm template example chart -f chart/ci/global-stub.yaml -f chart/ci/example-values.yaml \
  | kubeconform -strict -summary -kubernetes-version 1.34.12 -schema-location default \
      -schema-location 'https://raw.githubusercontent.com/datreeio/CRDs-catalog/a156431e79b70bc42c4a280a90abc1d5f1045e69/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
```

Every gap a cutover finds becomes a failing chart test first.
