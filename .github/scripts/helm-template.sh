#!/usr/bin/env bash
# Render every HelmRelease against the chart version it pins. This is what
# catches a values schema break on a chart bump, or a HelmRelease pointing at
# the wrong chart entirely.
set -uo pipefail
subst() {
  sed -E -e 's/\$\{GATEWAY_DOMAIN\}/example.com/g' \
         -e 's/\$\{ALERT_EMAIL_(FROM|TO)\}/noreply@example.com/g' \
         -e 's/\$\{[A-Z_][A-Z0-9_]*\}/10.0.0.1/g'
}
# charts with a kubeVersion constraint fail against helm's built-in default
kube=$(yq '.kubernetesVersion' talos/topf.yaml)
rc=0
added=""
files=()
while IFS= read -r f; do files+=("$f"); done < <(grep -rl "kind: HelmRelease" apps infrastructure --include='*.yaml' 2>/dev/null | sort)
for f in "${files[@]}"; do
  name=$(yq -P 'select(.kind=="HelmRelease") | .metadata.name' "$f" | head -1)
  chart=$(yq -P 'select(.kind=="HelmRelease") | .spec.chart.spec.chart' "$f" | head -1)
  ver=$(yq -P 'select(.kind=="HelmRelease") | .spec.chart.spec.version' "$f" | head -1)
  src=$(yq -P 'select(.kind=="HelmRelease") | .spec.chart.spec.sourceRef.name' "$f" | head -1)
  case "$chart" in ""|null) continue;; esac
  url=$(yq -P "select(.metadata.name == \"$src\") | .spec.url" infrastructure/sources/*.yaml 2>/dev/null | grep -v '^null$' | head -1)
  if [ -z "$url" ]; then
    echo "  FAIL $name: no HelmRepository named '$src' in infrastructure/sources"; rc=1; continue
  fi
  # an OCI registry has no index to add: the chart is addressed by URL
  case "$url" in
    oci://*) ref="${url%/}/$chart";;
    *)
      ref="$src/$chart"
      case " $added " in *" $src "*) ;; *) helm repo add --force-update "$src" "$url" >/dev/null 2>&1; added="$added $src";; esac;;
  esac
  yq -P 'select(.kind=="HelmRelease") | .spec.values' "$f" | subst > /tmp/vals.yaml
  if helm template "$name" "$ref" --version "$ver" --kube-version "$kube" -f /tmp/vals.yaml >/dev/null 2>/tmp/helm.err; then
    echo "  ok   $name -> $chart $ver ($src)"
  # helm 4.3.3+ refuses a values schema whose $ref points at a URL (security
  # fix, helm/helm#33046; authelia's chart does). Still render the templates,
  # without schema validation, for that case only.
  elif grep -q 'external schema \$ref resolution is not supported' /tmp/helm.err &&
       helm template "$name" "$ref" --version "$ver" --kube-version "$kube" -f /tmp/vals.yaml --skip-schema-validation >/dev/null 2>/tmp/helm.err; then
    echo "  ok   $name -> $chart $ver ($src) [schema not validated: external \$ref]"
  else
    echo "  FAIL $name -> $chart $ver ($src)"; sed 's/^/        /' /tmp/helm.err | head -5; rc=1
  fi
done
exit $rc
