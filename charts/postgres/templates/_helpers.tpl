{{- /*
Copyright 2026 The Nexus Authors
SPDX-License-Identifier: Apache-2.0
*/ -}}
{{- define "nexus.blueprint" -}}postgres{{- end }}

{{/* The CloudNativePG Cluster. Not "postgres": see values.yaml. */}}
{{- define "nexus.cluster" -}}postgres-db{{- end }}

{{- define "nexus.selectorLabels" -}}
app.kubernetes.io/name: {{ include "nexus.blueprint" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "nexus.labels" -}}
{{ include "nexus.selectorLabels" . }}
app.kubernetes.io/part-of: nexus
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | quote }}
tlm.quantaspace.com/tenant: {{ include "nexus.tenant" . | quote }}
tlm.quantaspace.com/service: {{ include "nexus.blueprint" . }}
{{- end }}

{{/* The tenant label stays truthful only when the release lives in tenant-<tenantName>. */}}
{{- define "nexus.tenant" -}}
{{- $t := required "tenantName is required" .Values.tenantName -}}
{{- if ne .Release.Namespace (printf "tenant-%s" $t) -}}
{{- fail (printf "release namespace %q must be tenant-%s" .Release.Namespace $t) -}}
{{- end -}}
{{- $t -}}
{{- end }}

{{/* Fails the render when apps repeats a name; a structural CRD cannot declare uniqueItems. */}}
{{- define "nexus.apps" -}}
{{- if ne (len .Values.apps) (len (uniq .Values.apps)) -}}
{{- fail (printf "apps must not repeat a name: %v" .Values.apps) -}}
{{- end -}}
{{- join " " .Values.apps -}}
{{- end }}
