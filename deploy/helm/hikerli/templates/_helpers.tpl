{{- define "hikerli.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}{{ .Release.Name | trunc 50 }}{{- else -}}{{ printf "%s-%s" .Release.Name .Chart.Name | trunc 50 }}{{- end -}}
{{- end -}}

{{- define "hikerli.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "hikerli.selector" -}}
app.kubernetes.io/name: {{ .root.Chart.Name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "hikerli.image" -}}
{{ .image.repository }}:{{ .image.tag | default .root.Chart.AppVersion }}
{{- end -}}

{{/* The Secret holding the database password, and its key. */}}
{{- define "hikerli.dbSecret" -}}
{{- if .Values.externalSecret.enabled -}}{{ include "hikerli.fullname" . }}-secrets{{- else -}}{{ include "hikerli.fullname" . }}-db{{- end -}}
{{- end -}}
{{- define "hikerli.dbPasswordKey" -}}
{{- if .Values.externalSecret.enabled -}}DB_PASSWORD{{- else -}}password{{- end -}}
{{- end -}}

{{- define "hikerli.securityContext" -}}
allowPrivilegeEscalation: false
runAsNonRoot: true
capabilities:
  drop: [ALL]
seccompProfile:
  type: RuntimeDefault
{{- end -}}
