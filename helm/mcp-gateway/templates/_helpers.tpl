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
    Приоритет: redis.externalUrl (prod) → встроенный Redis чарта (dev/test).
    Пустая строка, если ни то ни другое не задано (mode=memory). */}}
{{- define "mcp-gateway.redisUrl" -}}
{{- if .Values.redis.externalUrl }}
{{ .Values.redis.externalUrl }}
{{- else if .Values.redis.enabled }}
redis://{{ include "mcp-gateway.name" . }}-redis.{{ .Release.Namespace }}.svc.cluster.local:{{ .Values.redis.port }}/0
{{- end }}
{{- end }}

{{/* --- Warning для helm lint / install ----------------------------------------
    replicaCount > 1 при stateStore.mode=memory → у каждого пода свой реестр:
    регистрации и рестарты разъезжаются. Печатается через sprig `warn` —
    не валит рендер, но виден в выводе helm lint / helm install. */}}
{{- define "mcp-gateway.multiPodWarning" -}}
{{- if and (gt (int .Values.replicaCount) 1) (eq (.Values.stateStore.mode | toString) "memory") }}
{{- warn (printf "[mcp-gateway] stateStore.mode=memory при replicaCount=%d: каждый под держит собственный реестр — поды разъедутся после регистрации/рестарта. Для многоподового режима используйте stateStore.mode=redis (см. docs/ADMIN_GUIDE.md §8)." (int .Values.replicaCount)) }}
{{- end }}
{{- if and (gt (int .Values.autoscaling.minReplicas) 1) (eq (.Values.stateStore.mode | toString) "memory") (not (eq (.Values.replicaCount | toString) (.Values.autoscaling.minReplicas | toString))) }}
{{- end }}
{{- if and .Values.autoscaling.enabled (gt (int .Values.autoscaling.minReplicas) 1) (eq (.Values.stateStore.mode | toString) "memory") }}
{{- warn (printf "[mcp-gateway] autoscaling.minReplicas=%d при stateStore.mode=memory — HPA разведёт реплики с независимыми реестрами. Включите redis-режим." (int .Values.autoscaling.minReplicas)) }}
{{- end }}
{{- end }}
