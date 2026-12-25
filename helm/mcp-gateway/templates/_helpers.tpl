{{/* ---------------------------------------------------------------- ---
    Именованные шаблоны чарта mcp-gateway.
--- */}}

{{- define "mcp-gateway.name" -}}
{{ default .Chart.Name .Values.nameOverride }}
{{- end }}

{{- define "mcp-gateway.chart" -}}
{{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end }}

{{- define "mcp-gateway.selectorLabels" -}}
app.kubernetes.io/name: {{ include "mcp-gateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "mcp-gateway.labels" -}}
{{ include "mcp-gateway.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/component: gateway
helm.sh/chart: {{ include "mcp-gateway.chart" . }}
{{- end }}

{{/* --- URL стораджа состояния -------------------------------------------------
    Приоритет: redis.externalUrl (prod) → встроенный Redis чарта (dev/test). */}}
{{- define "mcp-gateway.redisUrl" -}}
{{- if .Values.redis.externalUrl -}}
{{- .Values.redis.externalUrl -}}
{{- else if .Values.redis.enabled -}}
redis://{{ .Chart.Name }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}/0
{{- end -}}
{{- end }}

{{- define "mcp-gateway.secretName" -}}
{{- .Values.secret.existingSecret | default .Chart.Name -}}
{{- end }}
