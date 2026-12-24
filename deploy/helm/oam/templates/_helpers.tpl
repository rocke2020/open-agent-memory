{{- define "oam.selector" -}}
app.kubernetes.io/name: oam
app.kubernetes.io/instance: {{ .release | quote }}
app.kubernetes.io/component: {{ .role }}
{{- end -}}

{{- define "oam.image" -}}
{{- default (printf "ghcr.io/rocke2020/open-agent-memory:%s" .Chart.AppVersion) .Values.image.reference | quote -}}
{{- end -}}

{{- define "oam.config" -}}
{{- $mode := "api_key" -}}
{{- if .Values.secrets.inspector -}}
{{- $mode = "standalone" -}}
{{- end -}}
{{- $topology := dict "auth" (dict "mode" $mode) "worker" (dict "embedded_enabled" false) -}}
{{- mergeOverwrite (deepCopy .Values.oamConfig) $topology | toYaml -}}
{{- end -}}

{{- define "oam.podSettings" -}}
automountServiceAccountToken: false
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  seccompProfile:
    type: RuntimeDefault
{{- with .Values.image.pullSecrets }}
imagePullSecrets:
  {{- range . }}
  - name: {{ . | quote }}
  {{- end }}
{{- end }}
{{- end -}}

{{- define "oam.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  capabilities:
    drop: [ALL]
{{- end -}}

{{- define "oam.secretEnv" -}}
{{- $name := .name -}}
{{- range .keys }}
- name: {{ . }}
  valueFrom:
    secretKeyRef:
      name: {{ $name | quote }}
      key: {{ . }}
{{- end -}}
{{- end -}}

{{- define "oam.inspectorEnv" -}}
{{- with .Values.secrets.inspector -}}
{{- include "oam.secretEnv" (dict "name" . "keys" (list "OAM_ROOT_API_KEY" "OAM_WEB_ACCESS_KEY")) -}}
{{- end -}}
{{- end -}}

{{- define "oam.volumeMounts" -}}
volumeMounts:
  - name: config
    mountPath: /etc/oam/operator.yaml
    subPath: operator.yaml
    readOnly: true
  {{- if .Values.database.caConfigMap }}
  - name: db-ca
    mountPath: /etc/oam/db-ca
    readOnly: true
  {{- end }}
{{- end -}}

{{- define "oam.volumes" -}}
volumes:
  - name: config
    configMap:
      name: {{ .configName }}
  {{- with .root.Values.database.caConfigMap }}
  - name: db-ca
    configMap:
      name: {{ . | quote }}
  {{- end }}
{{- end -}}
