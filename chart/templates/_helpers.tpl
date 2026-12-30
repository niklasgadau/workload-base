{{/*
Names of the workload's volumes, sorted, without those set to null (an overriding values file
removes a volume that way). Every template ranges over these, never over .Values.volumes.
*/}}
{{- define "workload-base.volumeNames" -}}
{{- $names := list -}}
{{- range $name, $volume := .Values.volumes -}}
{{- if $volume }}{{ $names = append $names $name }}{{ end -}}
{{- end -}}
{{- $names | toJson -}}
{{- end }}

{{/*
A cluster-wide input: global.homelab.<key> for a dotted key (e.g. backup.endpoint), required.
A map comes back as YAML. Takes dict "root" and "key".
*/}}
{{- define "workload-base.global" -}}
{{- $value := .root.Values.global -}}
{{- range splitList "." (printf "homelab.%s" .key) -}}
{{- $value = get ($value | default dict) . -}}
{{- end -}}
{{- $value = required (printf "global.homelab.%s is required" .key) $value -}}
{{- if kindIs "map" $value }}{{ toYaml $value }}{{ else }}{{ toString $value }}{{ end -}}
{{- end }}

{{/* Access mode of a volume's claim (takes the volume). */}}
{{- define "workload-base.accessMode" -}}
{{- .accessMode | default "ReadWriteOnce" -}}
{{- end }}

{{/* Labels on every object of the base chart. */}}
{{- define "workload-base.labels" -}}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}

{{/*
Security context of every VolSync mover: the uid and gid of the pod that mounts the claim (the
app's runAs, or the database's for its claim), never privileged. Takes dict "runAs" and "key"
(the values path named in the error).
*/}}
{{- define "workload-base.moverSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ required (printf "%s.uid is required for volumes with backups" .key) .runAs.uid }}
runAsGroup: {{ required (printf "%s.gid is required for volumes with backups" .key) .runAs.gid }}
fsGroup: {{ .runAs.gid }}
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{/*
Labels of a volume's claim, ReplicationSource and ReplicationDestination. The storage-class label
is the Rescuer's only selector; the claim label ties source and destination to their claim.
*/}}
{{- define "workload-base.volumeLabels" -}}
{{ include "workload-base.labels" .root }}
homelab.niklasgadau.uk/storage-class: {{ .volume.class }}
homelab.niklasgadau.uk/claim: {{ .name }}
{{- end }}

{{/*
restic repository of a volume: backups/homelab/<release>/<volume> in the backup bucket, or the
volume's resticPath (a repository from before the base chart). The restic secret of the volume
(<volume>-restic) carries it as RESTIC_REPOSITORY.
*/}}
{{- define "workload-base.resticRepository" -}}
{{- printf "s3:%s/%s/%s"
      (include "workload-base.global" (dict "root" .root "key" "backup.endpoint") | trimSuffix "/")
      (include "workload-base.global" (dict "root" .root "key" "backup.bucket"))
      (.volume.resticPath | default (printf "backups/homelab/%s/%s" .root.Release.Name .name)) -}}
{{- end }}

{{/*
The volume classes, the one source of their lists: the keys a volume of the class takes, whether
VolSync backs it up and restores it (backup), and whether it keeps data a database can live on.
*/}}
{{- define "workload-base.classes" -}}
{{- $backedUpKeys := list "class" "size" "accessMode" "schedule" "retain" "appSelector" "copyMethod" "acceptSlowRestore" "resticPath" -}}
{{- dict
      "local" (dict "keys" $backedUpKeys "backup" true "keepsData" true)
      "local-auto" (dict "keys" $backedUpKeys "backup" true "keepsData" true)
      "max-data" (dict "keys" (list "class" "size" "accessMode" "path") "backup" false "keepsData" true)
      "none" (dict "keys" (list "class") "backup" false "keepsData" false)
    | toJson -}}
{{- end }}

{{/* Names of the classes whose volumes pass a test of workload-base.classes ("backup", "keepsData"). */}}
{{- define "workload-base.classesWith" -}}
{{- $names := list -}}
{{- range $name, $class := include "workload-base.classes" . | fromJson -}}
{{- if get $class $.property }}{{ $names = append $names $name }}{{ end -}}
{{- end -}}
{{- $names | toJson -}}
{{- end }}

{{/*
Fails on a volume outside the values contract: an unknown class or a key its class does not take
(there is deliberately no key to skip the restore before start), or a size above the limit.
*/}}
{{- define "workload-base.checkVolume" -}}
{{- $classes := include "workload-base.classes" .root | fromJson -}}
{{- $names := keys $classes | sortAlpha -}}
{{- if not (has .volume.class $names) -}}
{{- fail (printf "volumes.%s: unknown class %v (known: %s)" .name .volume.class (join ", " $names)) -}}
{{- end -}}
{{- $keys := (get $classes .volume.class).keys -}}
{{- range $key, $_ := .volume -}}
{{- if not (has $key $keys) -}}
{{- fail (printf "volumes.%s: unknown key %s for class %s (known: %s)" $.name $key $.volume.class (join ", " $keys)) -}}
{{- end -}}
{{- end -}}
{{- if has .volume.class (include "workload-base.backupClasses" .root | fromJsonArray) -}}
{{- include "workload-base.checkSize" . -}}
{{- end -}}
{{- if hasKey .volume "copyMethod" -}}
{{- if not (has .volume.copyMethod (list "Snapshot" "Direct")) -}}
{{- fail (printf "volumes.%s: unknown copyMethod %v (known: Snapshot, Direct)" .name .volume.copyMethod) -}}
{{- end -}}
{{- end -}}
{{- with .volume.resticPath -}}
{{- if or (hasPrefix "/" .) (has ".." (splitList "/" .)) -}}
{{- fail (printf "volumes.%s: resticPath %s must stay in the bucket (relative, without ..)" $.name .) -}}
{{- end -}}
{{- end -}}
{{- if eq .volume.class "max-data" -}}
{{- $path := required (printf "volumes.%s: path (relative to /mnt/data on max) is required for class max-data" .name) .volume.path | toString -}}
{{- if or (hasPrefix "/" $path) (has ".." (splitList "/" $path)) -}}
{{- fail (printf "volumes.%s: path %s must stay under /mnt/data (relative, without ..)" .name $path) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Restores above this size take too long for local-auto's promise; a volume above it needs
acceptSlowRestore. Fails on a size that is not a plain Kubernetes quantity.
*/}}
{{- define "workload-base.checkSize" -}}
{{- $factors := dict "" 1.0 "k" 1e3 "M" 1e6 "G" 1e9 "T" 1e12 "P" 1e15 "Ki" 1024.0 "Mi" 1048576.0 "Gi" 1073741824.0 "Ti" 1099511627776.0 "Pi" 1125899906842624.0 -}}
{{- $size := toString .volume.size -}}
{{- $parts := regexFindAll "^([0-9]+(?:\\.[0-9]+)?)(k|M|G|T|P|Ki|Mi|Gi|Ti|Pi)?$" $size 1 -}}
{{- if not $parts -}}
{{- fail (printf "volumes.%s: size %s is no Kubernetes quantity (e.g. 2Gi)" .name $size) -}}
{{- end -}}
{{- $unit := regexReplaceAll "^[0-9.]+" $size "" -}}
{{- $bytes := mulf (float64 (trimSuffix $unit $size)) (get $factors $unit) -}}
{{- if and (gt $bytes (mulf 50.0 1073741824.0)) (not .volume.acceptSlowRestore) -}}
{{- fail (printf "volumes.%s: %s is above 50Gi, whose restore after a node loss is slow; set acceptSlowRestore: true to accept that" .name $size) -}}
{{- end -}}
{{- end }}

{{/* Node name of max, which holds the RAID under /mnt/data. */}}
{{- define "workload-base.maxNodeName" -}}
{{- include "workload-base.global" (dict "root" . "key" "maxNodeName") -}}
{{- end }}

{{/* Name of the workload secret: the release's, unless workloadSecret.name is set. */}}
{{- define "workload-base.workloadSecretName" -}}
{{- .Values.workloadSecret.name | default .Release.Name -}}
{{- end }}

{{/*
The database engines, the one source of their list: the accepted images with the port and data
directory they share. pgvector/pgvector is the official postgres image plus the extension.
*/}}
{{- define "workload-base.engines" -}}
{{- dict
      "postgres" (dict "port" 5432 "mountPath" "/var/lib/postgresql/data" "images" (list "postgres" "docker.io/library/postgres" "pgvector/pgvector" "docker.io/pgvector/pgvector"))
      "mariadb" (dict "port" 3306 "mountPath" "/var/lib/mysql" "images" (list "mariadb" "docker.io/library/mariadb"))
    | toJson -}}
{{- end }}

{{/* Name of the database's Deployment and Service: <release>-<engine>. */}}
{{- define "workload-base.databaseName" -}}
{{- printf "%s-%s" .Release.Name .Values.database.engine -}}
{{- end }}

{{/* matchLabels of the database pod; its claim's backup mover runs next to it. */}}
{{- define "workload-base.databaseSelector" -}}
app.kubernetes.io/name: {{ .Values.database.engine }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: database
{{- end }}

{{/*
Fails on a database outside the values contract: an unknown engine or key, an image other than
the engine's accepted ones, a missing tag, or a volume that is not a backed-up or max-data claim
of the workload.
*/}}
{{- define "workload-base.checkDatabase" -}}
{{- $db := .Values.database -}}
{{- $engines := include "workload-base.engines" . | fromJson -}}
{{- if not (hasKey $engines $db.engine) -}}
{{- fail (printf "database.engine: unknown engine %v (known: %s)" $db.engine (keys $engines | sortAlpha | join ", ")) -}}
{{- end -}}
{{- $keys := list "engine" "volume" "image" "name" "runAs" "secretKeys" "resources" -}}
{{- range $key, $_ := $db -}}
{{- if not (has $key $keys) -}}
{{- fail (printf "database: unknown key %s (known: %s)" $key (join ", " $keys)) -}}
{{- end -}}
{{- end -}}
{{- $images := get (get $engines $db.engine) "images" -}}
{{- if not (has $db.image.repository $images) -}}
{{- fail (printf "database.image.repository: %v is not the official %s image (%s)" $db.image.repository $db.engine (join " or " $images)) -}}
{{- end -}}
{{- if not .Values.workloadSecret.enabled -}}
{{- fail "database: needs workloadSecret.enabled, the workload secret holds its user and password" -}}
{{- end -}}
{{- $_ := required "database.image.tag is required (set in the workload's values, where Renovate bumps it)" $db.image.tag -}}
{{- $volume := get (.Values.volumes | default dict) (required "database.volume (the name of its claim in volumes) is required" $db.volume) -}}
{{- if not $volume -}}
{{- fail (printf "database.volume: %s is not in volumes" $db.volume) -}}
{{- end -}}
{{- $keepsData := include "workload-base.classesWith" (dict "property" "keepsData") | fromJsonArray -}}
{{- if not (has $volume.class $keepsData) -}}
{{- fail (printf "database.volume: class %s of volumes.%s keeps no data; use %s" $volume.class $db.volume (join ", " $keepsData)) -}}
{{- end -}}
{{- if hasKey $volume "appSelector" -}}
{{- fail (printf "volumes.%s: the database's claim takes no appSelector, its mover runs next to the database pod" $db.volume) -}}
{{- end -}}
{{- if eq ($volume.copyMethod | default "Snapshot") "Direct" -}}
{{- fail (printf "volumes.%s: the database's claim takes no copyMethod Direct, a running database needs a point-in-time snapshot" $db.volume) -}}
{{- end -}}
{{- end }}

{{/* Labels of the database's objects: the chart's labels plus the database pod's selector. */}}
{{- define "workload-base.databaseLabels" -}}
{{- merge (include "workload-base.databaseSelector" . | fromYaml) (include "workload-base.labels" . | fromYaml) | toYaml -}}
{{- end }}

{{/* Classes whose volumes VolSync backs up and restores. */}}
{{- define "workload-base.backupClasses" -}}
{{- include "workload-base.classesWith" (dict "property" "backup") -}}
{{- end }}

{{/* secretStoreRef and refresh interval of every ExternalSecret of the chart. */}}
{{- define "workload-base.secretStore" -}}
refreshInterval: {{ .Values.secretRefreshInterval }}
secretStoreRef:
  kind: {{ include "workload-base.global" (dict "root" . "key" "secretStore.kind") }}
  name: {{ include "workload-base.global" (dict "root" . "key" "secretStore.name") }}
{{- end }}

{{/*
Policy allow-<direction>-workloads for the namespaces listed in <direction>.workloads, the caller's
(egress) or the callee's (ingress) half of a cross-workload call. Takes dict "root" and "direction".
*/}}
{{- define "workload-base.workloadsPolicy" }}
{{- $peer := ternary "toEndpoints" "fromEndpoints" (eq .direction "egress") }}
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata:
  name: allow-{{ .direction }}-workloads
  labels:
    {{- include "workload-base.labels" .root | nindent 4 }}
spec:
  endpointSelector: {}
  {{ .direction }}:
    {{- range (get .root.Values .direction).workloads }}
    - {{ $peer }}:
        - matchLabels:
            k8s:io.kubernetes.pod.namespace: {{ required (printf "%s.workloads[].name is required" $.direction) .name }}
      {{- include "workload-base.workloadPorts" . | nindent 6 }}
    {{- end }}
{{- end }}

{{/* toPorts of a cross-workload rule: TCP on each listed port, all ports without a list. */}}
{{- define "workload-base.workloadPorts" -}}
{{- with .ports -}}
toPorts:
  - ports:
      {{- range . }}
      - port: {{ . | toString | quote }}
        protocol: TCP
      {{- end }}
{{- end }}
{{- end }}

{{/*
The exposed routes of the workload as a JSON list, the main route (exposure, route) first, then
additionalRoutes; a route with exposure none is left out. Both the HTTPRoutes and the gateway's
network policy range over it. Fails on a route outside the values contract. Each has name (of its HTTPRoute), label, exposure,
publicOnly, service, port, targetPort, paths and timeouts.
*/}}
{{- define "workload-base.routes" -}}
{{- $main := merge (dict "key" "route" "exposureKey" "exposure" "exposure" (.Values.exposure | default "none")) .Values.route -}}
{{- $candidates := list $main -}}
{{- $keys := list "label" "exposure" "publicOnly" "service" "port" "targetPort" "paths" "timeouts" -}}
{{- range $i, $route := .Values.additionalRoutes -}}
{{- $key := printf "additionalRoutes[%d]" $i -}}
{{- range $name, $_ := $route -}}
{{- if not (has $name $keys) -}}
{{- fail (printf "%s: unknown key %s (known: %s)" $key $name (join ", " $keys)) -}}
{{- end -}}
{{- end -}}
{{- $_ := required (printf "%s.exposure is required" $key) $route.exposure -}}
{{- $candidates = append $candidates (merge (dict "key" $key "exposureKey" (printf "%s.exposure" $key)) $route) -}}
{{- end -}}
{{- $exposures := list "none" "internal" "public" -}}
{{- $routes := list -}}
{{- $labels := list -}}
{{- range $i, $route := $candidates -}}
{{- if not (has $route.exposure $exposures) -}}
{{- fail (printf "%s: unknown value %v (known: %s)" $route.exposureKey $route.exposure (join ", " $exposures)) -}}
{{- end -}}
{{- if ne $route.exposure "none" -}}
{{- $label := required (printf "%s.label is required with an exposure" $route.key) $route.label -}}
{{- if has $label $labels -}}
{{- fail (printf "%s.label: %s is already the label of another route" $route.key $label) -}}
{{- end -}}
{{- $labels = append $labels $label -}}
{{- if and $route.publicOnly (ne $route.exposure "public") -}}
{{- fail (printf "%s.publicOnly needs exposure: public (is %s)" $route.key $route.exposure) -}}
{{- end -}}
{{- $service := required (printf "%s.service is required with an exposure" $route.key) $route.service -}}
{{- $port := required (printf "%s.port is required with an exposure" $route.key) $route.port -}}
{{- if not (kindIs "invalid" $route.paths) -}}
{{- if not $route.paths -}}
{{- fail (printf "%s.paths is empty; leave it out to serve every path" $route.key) -}}
{{- end -}}
{{- range $route.paths -}}
{{- if not (hasPrefix "/" .) -}}
{{- fail (printf "%s.paths: %s does not start with /" $route.key .) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $routes = append $routes (dict
      "name" (ternary $service (printf "%s-%s" $service $label) (eq $i 0))
      "label" $label
      "exposure" $route.exposure
      "publicOnly" ($route.publicOnly | default false)
      "service" $service
      "port" $port
      "targetPort" ($route.targetPort | default $port)
      "paths" $route.paths
      "timeouts" ($route.timeouts | default $.Values.route.timeouts)) -}}
{{- end -}}
{{- end -}}
{{- $routes | toJson -}}
{{- end }}
