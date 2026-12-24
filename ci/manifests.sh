#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# Every bundle in deploy/ builds with kustomize and passes kubeconform's strict schemas of the Kubernetes release the
# acceptance gate runs; the snapshot classes' schemas come from the CRDs-catalog. kubeconform reads local files only:
# each schema a bundle needs is downloaded once per machine from its pinned commit. With every source pinned, a bundle
# that passed with the same files and this script passes again, so a pass is recorded under the hash of both and a run
# with nothing changed needs no network.
set -e
cd "$(git rev-parse --show-toplevel)"
KUBERNETES_VERSION=1.38.0
KUBERNETES_SCHEMAS=d1c4696e4196b30341bd6831f1eaead0585ce936
CRDS_CATALOG=949aa8790a8382b195262b7b0655f7c91989fb62
# kustomize runs git for remote resources; the GIT_ variables of a git hook would point it at this repository.
for v in $(env | grep -o '^GIT_[A-Za-z_]*'); do unset "$v"; done
cache=${XDG_CACHE_HOME:-$HOME/.cache}
schemas=$cache/qcow2-csi-schemas
builtin=yannh/kubernetes-json-schema/$KUBERNETES_SCHEMAS/v$KUBERNETES_VERSION-standalone-strict
snapshot=datreeio/CRDs-catalog/$CRDS_CATALOG/snapshot.storage.k8s.io
mkdir -p "$cache/qcow2-csi-manifests" "$schemas/$builtin" "$schemas/$snapshot"
for k in $(git ls-files 'deploy/**kustomization.yaml'); do
  dir=${k%/*}
  passed=$cache/qcow2-csi-manifests/$( { git ls-files -z "$dir" | xargs -0 cat; cat "$0"; } | sha256sum | cut -c1-16)
  if [ -f "$passed" ]; then
    echo "$dir: passed with these files before"
    continue
  fi
  echo "$dir"
  bundle=$(kustomize build "$dir")
  printf '%s\n' "$bundle" | yq -N 'select(.kind != "CustomResourceDefinition") | .kind + " " + .apiVersion' |
    tr '[:upper:]' '[:lower:]' | sort -u | while read -r kind api; do
    group=${api%%[./]*}
    case $api in
      snapshot.storage.k8s.io/*) file=$snapshot/${kind}_${api#*/}.json ;;
      */*) file=$builtin/$kind-$group-${api#*/}.json ;;
      *) file=$builtin/$kind-$api.json ;;
    esac
    if [ ! -f "$schemas/$file" ]; then
      url=https://raw.githubusercontent.com/$file
      curl -fsS -o "$schemas/$file.part" "$url" || { echo "cannot download $url"; exit 1; }
      mv "$schemas/$file.part" "$schemas/$file"
    fi
  done
  printf '%s\n' "$bundle" | kubeconform -schema-location "$schemas/$builtin/{{.ResourceKind}}{{.KindSuffix}}.json" \
    -schema-location "$schemas/$snapshot/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json" \
    -strict -summary -skip CustomResourceDefinition
  touch "$passed"
done
