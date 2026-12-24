#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# SPEC.md's image budgets: an uncached build in at most 80 seconds, at most 45 MiB compressed, no shell, package
# manager or build tool; then the driver must import and trivy must find no fixable HIGH or CRITICAL vulnerability.
set -e
cd "$(git rev-parse --show-toplevel)"
image=localhost/qcow2-csi:check
archive=$(mktemp)
log=$(mktemp)
trap 'rm -f "$archive" "$log"' EXIT
status=0
start=$(date +%s)
podman build -q --no-cache -t "$image" . >"$log" 2>&1 || { cat "$log"; exit 1; }
took=$(($(date +%s) - start))
echo "built in $took s"
[ "$took" -le 80 ] || { echo "over 80 s"; status=1; }
podman save -q -o "$archive" "$image"
kib=$(gzip -9c "$archive" | wc -c | awk '{print int($1 / 1024)}')
awk -v k="$kib" 'BEGIN {printf "%.1f MiB compressed\n", k / 1024}'
[ "$kib" -le 46080 ] || { echo "over 45 MiB"; status=1; }
podman run --rm --entrypoint /opt/python/bin/python3 "$image" -c '
import os, sys
import qcow2_csi.__main__
banned = {"sh", "bash", "dash", "busybox", "apt", "apt-get", "dpkg", "rpm", "apk", "pip", "pip3", "uv",
          "gcc", "cc", "make", "ld", "as"}
found = [os.path.join(d, n) for d in ("/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", "/opt/python/bin")
         if os.path.isdir(d) for n in os.listdir(d) if n in banned]
print("banned programs:", found or "none")
sys.exit(bool(found))' || status=1
# trivy sends GITHUB_TOKEN to ghcr.io, its second source for the database, which refuses another forge's token.
env -u GITHUB_TOKEN trivy image --no-progress --input "$archive" --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 || status=1
exit $status
