#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# SPEC.md's budgets that need no build: cluster objects, other images, settings, resources, dependencies and docs.
set -e
cd "$(git rev-parse --show-toplevel)"
status=0
fail() { echo "$*"; status=1; }
bundle=$(kustomize build deploy/driver)

[ "$(printf '%s\n' "$bundle" | grep -c '^kind: DaemonSet$')" -eq 1 ] || fail "driver bundle: not exactly one DaemonSet"
banned='Deployment|StatefulSet|ReplicaSet|Job|CronJob|CustomResourceDefinition|APIService'
banned="$banned|MutatingWebhookConfiguration|ValidatingWebhookConfiguration"
extra=$(printf '%s\n' "$bundle" | grep -E "^kind: ($banned)$" || true)
[ -z "$extra" ] || fail "driver bundle: $extra"

images=$(printf '%s\n' "$bundle" | sed -n 's/^ *image: //p' | sed 's/:[^/]*$//' | sort | tr '\n' ' ')
s=registry.k8s.io/sig-storage/csi
want="ghcr.io/hannut/qcow2-csi $s-node-driver-registrar $s-provisioner $s-resizer $s-snapshotter "
[ "$images" = "$want" ] || fail "driver bundle images: $images"

settings=$(printf '%s\n' "$bundle" | grep -E '^ *- \{?name: [A-Z_]+' |
  grep -v -e 'name: TRIM_INTERVAL' -e 'name: NODE_NAME$' || true)
[ -z "$settings" ] || fail "settings other than TRIM_INTERVAL: $settings"

pod='select(.kind == "DaemonSet") | .spec.template.spec'
[ "$(printf '%s\n' "$bundle" | yq "$pod | .priorityClassName" | grep -v -e '^---$' -e '^$')" = system-node-critical ] ||
  fail "driver pod: not system-node-critical"
resources=$(printf '%s\n' "$bundle" | yq -r "$pod | .containers[] | [.name, .resources.requests.cpu // \"-\",
  .resources.requests.memory // \"-\", .resources.limits.cpu // \"-\", .resources.limits.memory // \"-\"] | join(\" \")" |
  grep -v -e '^---$' -e '^$')
while read -r name cpu memory cpu_limit memory_limit; do
  [ "$cpu" != - ] && [ "$memory" != - ] || fail "$name: no CPU or memory request"
  [ "$cpu_limit" = - ] || fail "$name: a CPU limit"
  if [ "$name" = driver ]; then
    [ "$memory_limit" = - ] || fail "driver: a memory limit"
  else
    [ "$memory_limit" != - ] || fail "$name: no memory limit"
  fi
done <<EOF
$resources
EOF

deps=$(sed -n '/^dependencies = \[/,/\]/p; /^dev = \[/,/\]/p' pyproject.toml | grep -o '"[A-Za-z0-9_.-]*' | tr -d '"')
for dep in $deps; do
  grep -q "\`$dep\`" README.md || fail "dependency not in the README's Dependencies table: $dep"
done

docs=$(git ls-files '*.md' |
  grep -v -x -e README.md -e SPEC.md -e CHANGELOG.md -e SECURITY.md -e CONTRIBUTING.md \
    -e .github/pull_request_template.md || true)
[ -z "$docs" ] || fail "docs beyond the five and the pull request template: $docs"
exit $status
