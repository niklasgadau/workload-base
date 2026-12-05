{{/* Labels on every object of the base chart. */}}
{{- define "workload-base.labels" -}}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end }}

{{/* Security context of every VolSync mover: the app's uid and gid, never privileged. */}}
{{- define "workload-base.moverSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ required "runAs.uid is required for volumes with backups" .Values.runAs.uid }}
runAsGroup: {{ required "runAs.gid is required for volumes with backups" .Values.runAs.gid }}
fsGroup: {{ .Values.runAs.gid }}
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
restic repository of a volume: backups/homelab/<release>/<volume> in the backup bucket. The
restic secret of the volume (<volume>-restic) carries it as RESTIC_REPOSITORY.
*/}}
{{- define "workload-base.resticRepository" -}}
{{- $backup := dig "homelab" "backup" dict (.root.Values.global | default dict) -}}
{{- printf "s3:%s/%s/backups/homelab/%s/%s"
      (required "global.homelab.backup.endpoint is required" $backup.endpoint | trimSuffix "/")
      (required "global.homelab.backup.bucket is required" $backup.bucket)
      .root.Release.Name .name -}}
{{- end }}

{{/*
Fails on a volume outside the values contract: an unknown class or key (there is deliberately no
key to skip the restore before start) or a size above the limit.
*/}}
{{- define "workload-base.checkVolume" -}}
{{- $classes := list "local-auto" -}}
{{- if not (has .volume.class $classes) -}}
{{- fail (printf "volumes.%s: unknown class %v (known: %s)" .name .volume.class (join ", " $classes)) -}}
{{- end -}}
{{- $keys := list "class" "size" "accessMode" "schedule" "retain" "appSelector" "acceptSlowRestore" -}}
{{- range $key, $_ := .volume -}}
{{- if not (has $key $keys) -}}
{{- fail (printf "volumes.%s: unknown key %s (known: %s)" $.name $key (join ", " $keys)) -}}
{{- end -}}
{{- end -}}
{{- include "workload-base.checkSize" . -}}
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

{{/* Classes whose volumes VolSync backs up and restores. */}}
{{- define "workload-base.backupClasses" -}}
{{- list "local-auto" | toJson -}}
{{- end }}

{{/* secretStoreRef and refresh interval of every ExternalSecret of the chart. */}}
{{- define "workload-base.secretStore" -}}
{{- $store := dig "homelab" "secretStore" dict (.Values.global | default dict) -}}
refreshInterval: {{ .Values.secretRefreshInterval }}
secretStoreRef:
  kind: {{ required "global.homelab.secretStore.kind is required" $store.kind }}
  name: {{ required "global.homelab.secretStore.name is required" $store.name }}
{{- end }}

{{/* toPorts of a cross-workload rule: TCP on each listed port, all ports without a list. */}}
{{- define "workload-base.workloadPorts" -}}
{{- with .ports }}
toPorts:
  - ports:
      {{- range . }}
      - port: {{ . | toString | quote }}
        protocol: TCP
      {{- end }}
{{- end }}
{{- end }}
