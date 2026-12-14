{{- /*
Copyright 2026 The Nexus Authors
SPDX-License-Identifier: Apache-2.0
*/ -}}
{{- define "nexus.blueprint" -}}realtime-gateway{{- end }}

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

{{- define "nexus.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end }}
