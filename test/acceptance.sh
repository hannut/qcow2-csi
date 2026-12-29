#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# The acceptance gate of SPEC.md: a fresh single-node Talos VM, the eleven acceptance items, the driver pod's memory, no
# OOM kill and the run's 21 minutes; then the VM is removed (KEEP=1 keeps it). Prints PASS or FAIL per item; exits 1
# if any fails. A wait's deadline is twice the slowest that wait took in SPEC.md's measuring runs (the value in its
# comment, "slowest"), rounded up to whole minutes; a deadline only stops a wait that hangs.
#   test/acceptance.sh
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=test/talos-vm.sh
source test/talos-vm.sh
OUT=$CACHE/acceptance
E2E=$CACHE/kubernetes-test-v$KUBERNETES_VERSION/kubernetes/test/bin
NS=acceptance
BUSYBOX=docker.io/library/busybox:1.38.0@sha256:850f8d5ddea5167d5818f023fbbf809d9dcffc9d3c844e597e26b27b401ab7d5
declare -A RESULT

log() { printf '%(%H:%M:%S)T %s\n' -1 "$*"; }
k() { kubectl -n "$NS" "$@"; }

# pvc NAME SIZE [Block] [SOURCE_KIND SOURCE_NAME]
pvc() {
  jq -n --arg n "$1" --arg s "$2" --arg m "${3:-Filesystem}" --arg kind "${4:-}" --arg src "${5:-}" '{
    apiVersion: "v1", kind: "PersistentVolumeClaim", metadata: {name: $n},
    spec: ({accessModes: ["ReadWriteOnce"], storageClassName: "qcow2", volumeMode: $m,
            resources: {requests: {storage: $s}}}
           + if $kind == "" then {} else {dataSource: {kind: $kind, name: $src,
               apiGroup: (if $kind == "VolumeSnapshot" then "snapshot.storage.k8s.io" else null end)}} end)
  }' | k apply -f - >/dev/null
}

# pod NAME CLAIM SCRIPT [block]: busybox runs SCRIPT once with the claim at /data (Filesystem) or /dev/xvda (Block)
# and a memory-backed /src; with PRIORITY set, in that priority class.
pod() {
  jq -n --arg n "$1" --arg c "$2" --arg s "$3" --arg b "${4:-}" --arg img "$BUSYBOX" --arg p "${PRIORITY:-}" '{
    apiVersion: "v1", kind: "Pod", metadata: {name: $n},
    spec: ({restartPolicy: "Never", terminationGracePeriodSeconds: 1,
      containers: [{name: "c", image: $img, command: ["sh", "-c", $s],
        volumeMounts: ([{name: "src", mountPath: "/src"}]
          + if $b == "" then [{name: "v", mountPath: "/data"}] else [] end),
        volumeDevices: (if $b == "" then [] else [{name: "v", devicePath: "/dev/xvda"}] end)}],
      volumes: [{name: "v", persistentVolumeClaim: {claimName: $c}}, {name: "src", emptyDir: {medium: "Memory"}}]}
      + if $p == "" then {} else {priorityClassName: $p} end)
  }' | k apply -f - >/dev/null
}

# watch_until SECONDS PATTERN CHECK COMMAND...: read the stream COMMAND prints (kubectl get -w, kubectl logs -f) and
# succeed at the first line that matches PATTERN and after which CHECK (evaluated) succeeds; fail when the stream ends
# or SECONDS pass.
watch_until() {
  local seconds=$1 pattern=$2 check=$3 line found=1
  shift 3
  while IFS= read -r line; do
    if [[ $line =~ $pattern ]] && eval "$check"; then
      found=0
      break
    fi
  done < <(exec timeout "$seconds" "$@")
  kill "$!" 2>/dev/null || true
  return "$found"
}

# finish NAME [NAMESPACE]: wait for the pod to end; succeed if it exited 0. Slowest 21 s: the fill writer of item 10.
finish() {
  local ns=${2:-$NS}
  watch_until 60 '^(Succeeded|Failed)$' true \
    kubectl -n "$ns" get pod "$1" -w -o jsonpath='{.status.phase}{"\n"}' || true
  [[ $(kubectl -n "$ns" get pod "$1" -o jsonpath='{.status.phase}') == Succeeded ]]
}

# running NAME: wait until the pod is ready. Slowest 175 s: the fill writer of item 10, on a new 64 GiB claim.
running() { k wait --for=condition=Ready "pod/$1" --timeout=6m >/dev/null; }

# logged POD PATTERN: wait until the pod logs a line matching PATTERN; with NEW set, a line logged after
# the call. Slowest 2 s.
logged() {
  watch_until 60 "$2" true kubectl -n "$NS" logs -f ${NEW:+--tail=0} "$1"
}

# image_kib CLAIM: blocks the claim's image file takes on EPHEMERAL.
image_kib() {
  kubectl -n qcow2-csi exec inspect -- du -k "/store/volumes/$(k get pvc "$1" -o jsonpath='{.spec.volumeName}').qcow2" |
    cut -f1
}

# driver_ready: the rollout is done (slowest 20 s) and its pod is ready (slowest 18 s).
driver_ready() {
  kubectl -n qcow2-csi rollout status ds/qcow2-csi --timeout=1m >/dev/null
  kubectl -n qcow2-csi wait --for=jsonpath='{.status.numberReady}'=1 ds/qcow2-csi --timeout=1m >/dev/null
}

item1() {
  kubectl apply -f test/sanity.yaml >/dev/null
  local passed=0
  finish csi-sanity qcow2-csi || passed=1
  kubectl -n qcow2-csi logs csi-sanity >"$OUT/sanity.log"
  sed 's/\x1b\[[0-9;]*m//g' "$OUT/sanity.log" | grep -E '^Ran |Passed \|'
  return "$passed"
}

# e2e PASS: the suite's Serial specs alone (slowest 74 s), or the rest in parallel (slowest 334 s); output to
# $OUT/e2e-PASS.log, exit code to .rc.
e2e() {
  local args=(--no-color --timeout=12m --focus='External.Storage' --skip='\[Disruptive\]|\[Serial\]' -p --procs=8)
  [[ $1 == serial ]] && args=(--no-color --timeout=3m --focus='External.Storage.*\[Serial\]' --skip='\[Disruptive\]')
  set +e
  "$E2E/ginkgo" "${args[@]}" "$E2E/e2e.test" -- -kubeconfig="$KUBECONFIG" \
    -storage.testdriver="$PWD/test/e2e-driver.yaml" -report-dir="$OUT/e2e-$1" >"$OUT/e2e-$1.log" 2>&1
  echo $? >"$OUT/e2e-$1.rc"
  set -e
}

item2() {
  grep -E '^(Ran|SUCCESS!|FAIL!)' "$OUT/e2e-serial.log" "$OUT/e2e-parallel.log"
  [[ $(cat "$OUT/e2e-serial.rc" "$OUT/e2e-parallel.rc") == $'0\n0' ]]
}

item3() {
  pvc fs 1Gi
  pvc blk 64Mi Block
  pod fs-w fs 'echo hello > /data/f && sync'
  pod blk-w blk 'echo blockdata | dd of=/dev/xvda conv=fsync' block
  finish fs-w
  finish blk-w
  pod fs-r fs 'cat /data/f'
  pod blk-r blk 'head -c 9 /dev/xvda' block
  finish fs-r
  finish blk-r
  [[ $(k logs fs-r) == hello && $(k logs blk-r) == blockdata ]]
}

item4() {
  pvc seq 1Gi
  pod seq-w seq 'i=0; while :; do i=$((i+1)); echo $i >> /data/seq; sync -d /data/seq; [ $i = 200 ] && echo written; done'
  running seq-w
  logged seq-w '^written$'
  k apply -f - >/dev/null <<EOF
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshot
metadata: {name: seq}
spec: {volumeSnapshotClassName: qcow2, source: {persistentVolumeClaimName: seq}}
EOF
  k wait --for=jsonpath='{.status.readyToUse}'=true volumesnapshot/seq --timeout=1m >/dev/null  # slowest 2 s
  pvc seq-restore 2Gi Filesystem VolumeSnapshot seq
  # Every line is its own number, so the restore is a clean prefix of what the writer wrote; the restore is larger
  # than its source and its filesystem grew with it: XFS on the 2 GiB claim shows 2031616 KiB, on the 1 GiB source
  # under 1048576 KiB.
  pod seq-r seq-restore 'awk "NR != \$1 {bad=1} END {print NR, bad+0}" /data/seq; df -k /data | awk "NR == 2 {print \$2}"'
  finish seq-r
  local lines bad kib
  read -r lines bad kib <<<"$(k logs seq-r | tr '\n' ' ')"
  echo "restored $lines lines, $bad out of order, filesystem $kib KiB"
  [[ $(k get pod seq-w -o jsonpath='{.status.phase}') == Running ]]
  ((lines >= 200 && bad == 0 && kib > 1800000))
  k delete pod seq-w --wait=false >/dev/null
}

item5() {
  pvc src 1Gi
  pod src-w src 'dd if=/dev/urandom of=/data/r bs=1M count=64 2>/dev/null && md5sum /data/r > /data/md5 && sync'
  finish src-w
  pvc clone 1Gi Filesystem PersistentVolumeClaim src
  pod clone-r clone 'md5sum -c /data/md5'
  finish clone-r
}

# replaced: wait until the driver pod that served before is gone (slowest 3 s) and its replacement is ready.
replaced() {
  kubectl -n qcow2-csi wait --for=delete "$1" --timeout=1m >/dev/null
  driver_ready
}

item6() {
  pvc w6 1Gi
  # A line every 100 writes: a new line shows that writes go through.
  pod w6 w6 'n=0; while dd if=/dev/urandom of=/data/w bs=64k count=1 oflag=direct conv=notrunc 2>/dev/null; do
               n=$((n+1)); [ $((n % 100)) = 0 ] && echo "$n writes"; done; echo IOERR; exit 1'
  running w6
  NEW=1 logged w6 ' writes$'
  local old
  old=$(kubectl -n qcow2-csi get pod -l app=qcow2-csi -o name)
  kubectl -n qcow2-csi delete "$old" --wait=false >/dev/null
  replaced "$old"
  NEW=1 logged w6 ' writes$'
  old=$(kubectl -n qcow2-csi get pod -l app=qcow2-csi -o name)
  kubectl -n qcow2-csi set image ds/qcow2-csi driver="127.0.0.1:5000/qcow2-csi:test2" >/dev/null
  replaced "$old"
  NEW=1 logged w6 ' writes$'
  k get pod w6 -o jsonpath='{.status.phase} {.status.containerStatuses[0].restartCount}{"\n"}'
  [[ $(k get pod w6 -o jsonpath='{.status.phase}') == Running ]] && ! grep -q IOERR <<<"$(k logs w6)"
}

# Runs right after item 6's upgrade, with its volume w6 in use. The reboot, slowest 188 s, has a budget of 240 s: SPEC.md's
# margin of 25%.
item7() {
  local start=$SECONDS
  talosctl reboot --wait --timeout 7m >/dev/null
  kubectl wait --for=condition=Ready node --all --timeout=1m >/dev/null  # slowest 1 s
  echo "reboot took $((SECONDS - start))s, budget 240s"
  ((SECONDS - start <= 240))
  driver_ready
  k delete pod --all --wait=true --timeout=1m >/dev/null  # slowest 1 s
  pod fs-r2 fs 'cat /data/f'
  pod blk-r2 blk 'head -c 9 /dev/xvda' block
  pod clone-r2 clone 'md5sum -c /data/md5'
  pod w6-r w6 'test -s /data/w'
  finish w6-r
  finish fs-r2
  finish blk-r2
  finish clone-r2
  [[ $(k logs fs-r2) == hello && $(k logs blk-r2) == blockdata ]]
  # Released cleanly: XFS replays its log at mount only after an unclean unmount.
  talosctl dmesg >"$OUT/dmesg.log"
  ! grep -E 'XFS \(dm-[0-9]+\): Starting recovery' "$OUT/dmesg.log"
}

item8() {
  pvc trim 2Gi
  pod trim-w trim 'dd if=/dev/urandom of=/data/big bs=1M count=400 2>/dev/null && sync'
  finish trim-w
  pod trim-hold trim 'rm /data/big && sync && echo removed && exec sleep infinity'
  running trim-hold
  logged trim-hold '^removed$'
  local full vid
  full=$(image_kib trim)
  vid=$(k get pvc trim -o jsonpath='{.spec.volumeName}')
  # TRIM_INTERVAL is 60s in the test overlay; a trim that began before the removal may leave the space, so the
  # deadline is two intervals and the trim, not a measurement (slowest 49 s). The 400 MiB file is 409600 KiB.
  watch_until 150 "trimmed $vid\$" '(( $(image_kib trim) < full - 300000 ))' \
    kubectl -n qcow2-csi logs -f --tail=0 ds/qcow2-csi -c driver
  echo "image $full KiB with the file, $(image_kib trim) KiB after trim"
  k delete pod trim-hold --wait=false >/dev/null
}

item9() {
  pvc grow 1Gi
  pod grow-w grow 'echo data > /data/f && sync && exec sleep infinity'
  running grow-w
  k patch pvc grow -p '{"spec":{"resources":{"requests":{"storage":"3Gi"}}}}' >/dev/null
  # Kubelet sets the claim's capacity once the node has grown the filesystem: slowest 91 s. XFS on the 3 GiB claim
  # shows 3080192 KiB, on the 1 GiB one under 1048576 KiB.
  k wait --for=jsonpath='{.status.capacity.storage}'=3Gi pvc/grow --timeout=4m >/dev/null
  (($(k exec grow-w -- df -k /data | awk "NR == 2 {print \$2}") > 2900000))
  k exec grow-w -- df -h /data | tail -1
  [[ $(k exec grow-w -- cat /data/f) == data ]]
  k delete pod grow-w --wait=false >/dev/null
}

item10() {
  pvc fill 64Gi
  # The writer exits 3 when a write fails; kubelet may delete its log once EPHEMERAL is full, the exit code stays.
  # Kubelet evicts pods at 15% free space, before the store is full; it never evicts a critical pod.
  PRIORITY=system-node-critical pod fill-w fill 'head -c 64m /dev/urandom > /src/r; n=0
                   while dd if=/src/r of=/data/fill bs=1M seek=$n oflag=direct conv=notrunc; do n=$((n+64)); done
                   echo "$n MiB written"; exit 3'
  running fill-w
  # Ballast: all of EPHEMERAL but 3 GiB at once, so the writer fills the rest in seconds whatever the disk's speed.
  # Its emptyDir goes with the pod. It starts after the writer: under DiskPressure no new pod is scheduled.
  jq -n --arg img "$BUSYBOX" --arg s 'a=$(df -k /b | awk "NR == 2 {print \$4}")
                                       fallocate -l $(((a - 3145728) * 1024)) /b/ballast; exec sleep infinity' '{
    apiVersion: "v1", kind: "Pod", metadata: {name: "ballast"},
    spec: {priorityClassName: "system-node-critical", terminationGracePeriodSeconds: 1,
      containers: [{name: "c", image: $img, command: ["sh", "-c", $s], volumeMounts: [{name: "b", mountPath: "/b"}]}],
      volumes: [{name: "b", emptyDir: {}}]}
  }' | k apply -f - >/dev/null
  finish fill-w || true
  k logs fill-w || true
  local errors=0
  [[ $(k get pod fill-w -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}') == 3 ]] || errors=1
  k delete pod ballast fill-w --wait=true --timeout=1m >/dev/null  # slowest 3 s
  k delete pvc fill --wait=true --timeout=1m >/dev/null  # slowest 1 s
  kubectl wait --for=condition=DiskPressure=false node --all --timeout=2m >/dev/null  # slowest 39 s
  pod fs-r3 fs 'cat /data/f'
  pod clone-r3 clone 'md5sum -c /data/md5'
  finish fs-r3
  finish clone-r3
  [[ $(k logs fs-r3) == hello ]]
  ((errors == 0))
}

# volume_stat CLAIM KEY: kubelet's metric kubelet_volume_stats_KEY of the claim; 0 while kubelet publishes none.
volume_stat() {
  kubectl get --raw "/api/v1/nodes/$(kubectl get node -o jsonpath='{.items[0].metadata.name}')/proxy/metrics" |
    awk -v m="kubelet_volume_stats_$2{namespace=\"$NS\",persistentvolumeclaim=\"$1\"}" \
      '$1 == m {v = $2} END {printf "%.0f\n", v}'
}

# Kubelet looks for new pods every minute and reads a pod's volumes again 1 to 2 minutes after the last time. The
# deadlines are those 3 and 2 minutes and one more, not measurements.
item11() {
  pvc stats 1Gi
  pvc stats-blk 64Mi Block
  pod stats-w stats 'exec sleep infinity'
  pod stats-b stats-blk 'exec sleep infinity' block
  running stats-w
  running stats-b
  until_true 240 eval '(($(volume_stat stats used_bytes) > 0 && $(volume_stat stats-blk capacity_bytes) > 0))'
  local bytes inodes key
  bytes=$(volume_stat stats used_bytes)
  inodes=$(volume_stat stats inodes_used)
  echo "empty: $bytes bytes and $inodes inodes used; Block capacity $(volume_stat stats-blk capacity_bytes)"
  (($(volume_stat stats-blk capacity_bytes) == 64 * 1048576))
  k exec stats-w -- sh -c 'dd if=/dev/urandom of=/data/big bs=1M count=300 2>/dev/null
    mkdir /data/d; for i in $(seq 498); do : > /data/d/$i; done; sync'
  # 300 MiB in one file, and 500 inodes: it, a folder and 498 empty files.
  until_true 180 eval '(($(volume_stat stats used_bytes) >= bytes + 300 * 1048576))'
  for key in capacity_bytes used_bytes available_bytes inodes inodes_used inodes_free; do
    echo "written: $key $(volume_stat stats "$key")"
  done
  k exec stats-w -- df -k /data | tail -1
  (($(volume_stat stats used_bytes) < bytes + 310 * 1048576))
  (($(volume_stat stats inodes_used) == inodes + 500))
  (($(volume_stat stats used_bytes) + $(volume_stat stats available_bytes) == $(volume_stat stats capacity_bytes)))
  k delete pod stats-w stats-b --wait=false >/dev/null
}

# run N: one acceptance item in a subshell where set -e applies; its output goes to $OUT/itemN.log.
run() {
  log "item $1 ..."
  set +e
  (set -e; "item$1") >"$OUT/item$1.log" 2>&1
  local rc=$?
  set -e
  if ((rc == 0)); then RESULT[$1]=PASS; else RESULT[$1]=FAIL; fi
  log "item $1: ${RESULT[$1]}"
  sed 's/^/    /' "$OUT/item$1.log" | tail -9
}

# rss_mib: the driver pod's anonymous memory in MiB (kubelet stats summary, rssBytes); during a rollout, the larger
# pod. Page cache is left out: it is charged to whichever pod first reads a file, such as the image after a reboot.
rss_mib() {
  kubectl get --raw "/api/v1/nodes/$(kubectl get node -o jsonpath='{.items[0].metadata.name}')/proxy/stats/summary" |
    jq '[.pods[] | select(.podRef.namespace == "qcow2-csi" and (.podRef.name | startswith("qcow2-csi-")))
         | [.containers[].memory.rssBytes] | add] | max / 1048576 | ceil'
}

# containers: "NAME MIB MILLICORES" per container of the driver pod, memory as rss_mib counts it and CPU as kubelet's
# usageNanoCores; the values feed SPEC.md's resources row.
containers() {
  kubectl get --raw "/api/v1/nodes/$(kubectl get node -o jsonpath='{.items[0].metadata.name}')/proxy/stats/summary" |
    jq -r '.pods[] | select(.podRef.namespace == "qcow2-csi" and (.podRef.name | startswith("qcow2-csi-")))
           | .containers[] | "\(.name) \(.memory.rssBytes / 1048576 | ceil) \(.cpu.usageNanoCores / 1000000 | ceil)"'
}

# sampled_since TIME: kubelet's stats hold a memory sample taken after TIME (RFC 3339, the node's clock) for every
# container of the driver pod.
sampled_since() {
  kubectl get --raw "/api/v1/nodes/$(kubectl get node -o jsonpath='{.items[0].metadata.name}')/proxy/stats/summary" |
    jq -e --arg t "$1" --argjson n "$(kubectl -n qcow2-csi get pod -l app=qcow2-csi -o json |
      jq '.items[0].spec.containers | length')" '
      [.pods[] | select(.podRef.namespace == "qcow2-csi" and (.podRef.name | startswith("qcow2-csi-")))
       | .containers[] | select(.memory.time > $t)] | length == $n' >/dev/null
}

# oom_killed: the containers in the driver's namespace whose last end was an OOM kill. The pods are replaced and the
# node reboots during the run, so it is sampled all along.
oom_killed() {
  kubectl -n qcow2-csi get pods -o json |
    jq -r '.items[].status.containerStatuses[]? | select(.lastState.terminated.reason == "OOMKilled") | .name'
}

# budget NAME MIB LIMIT: SPEC.md's runtime cost row.
budget() {
  if (($2 <= $3)); then RESULT[$1]=PASS; else RESULT[$1]=FAIL; fi
  log "$1: $2 MiB, budget $3 MiB: ${RESULT[$1]}"
}

trap '[[ -n ${KEEP:-} ]] || down' EXIT
rm -rf "$OUT"
mkdir -p "$OUT"
log "building images; creating the VM"
# Uncached, the driver image builds in 33 s and csi-sanity in 19 s at the slowest.
timeout 2m podman build -q -t localhost/qcow2-csi:test . >"$OUT/build.log" 2>&1 &
BUILD=$!
timeout 2m podman build -q -f test/sanity.Containerfile -t localhost/csi-sanity:test . >"$OUT/sanity-build.log" 2>&1 &
SANITY_BUILD=$!
if [[ ! -x $E2E/e2e.test ]]; then
  mkdir -p "$CACHE/kubernetes-test-v$KUBERNETES_VERSION"
  curl -fsSL "https://dl.k8s.io/v$KUBERNETES_VERSION/kubernetes-test-linux-amd64.tar.gz" |
    tar -xz -C "$CACHE/kubernetes-test-v$KUBERNETES_VERSION" kubernetes/test/bin/e2e.test kubernetes/test/bin/ginkgo
fi
down
up >"$OUT/vm.log" 2>&1
wait "$BUILD"
wait "$SANITY_BUILD"
ip=$(cat "$WORK/ip")
for image in qcow2-csi:test csi-sanity:test; do
  podman push -q --tls-verify=false "localhost/$image" "$ip:5000/$image"
done
podman push -q --tls-verify=false localhost/qcow2-csi:test "$ip:5000/qcow2-csi:test2"
log "installing ($((SECONDS / 60))m$((SECONDS % 60))s)"
kubectl label node --all qcow2.csi.hannut.github.io/node=true >/dev/null
kubectl apply -k deploy/snapshot >/dev/null
kubectl wait --for=condition=Established crd --all --timeout=1m >/dev/null  # slowest 1 s
kubectl apply -k test/overlay >/dev/null
kubectl apply -f test/inspect.yaml -f test/node-shell.yaml >/dev/null
kubectl create namespace "$NS" >/dev/null
kubectl label namespace "$NS" pod-security.kubernetes.io/warn=baseline >/dev/null
driver_ready
kubectl -n qcow2-csi wait --for=condition=Ready pod/inspect pod/node-shell --timeout=1m >/dev/null  # slowest 1 s
# Idle: kubelet's first sample of every container after the driver pod became ready; slowest 16 s.
until_true 60 sampled_since "$(kubectl -n qcow2-csi get pod -l app=qcow2-csi \
  -o jsonpath='{.items[0].status.conditions[?(@.type=="Ready")].lastTransitionTime}')"
budget idle-memory "$(rss_mib)" 82
log "idle MiB and millicores per container: $(containers | sort | tr '\n' ' ')"
while sleep 5; do  # allow-sleep: samples memory for the peak; kubelet's stats have no watch
  rss_mib || true
  containers >>"$OUT/containers.log" || true
  oom_killed >>"$OUT/oom.log" || true
done >"$OUT/rss.log" 2>/dev/null &
SAMPLER=$!

run 1
log "item 2: the e2e suite's Serial specs, then the rest alongside items 3, 4, 5, 8, 9 and 11"
e2e serial
e2e parallel &
E2E_PID=$!
for n in 3 4 5 8 9 11; do run "$n"; done
wait "$E2E_PID"
run 2
for n in 6 7 10; do run "$n"; done
kill "$SAMPLER" || true
budget peak-memory "$(sort -n "$OUT/rss.log" | tail -1)" 130
log "peak MiB and millicores per container: $(awk '$2 > m[$1] {m[$1] = $2} $3 > c[$1] {c[$1] = $3}
  END {for (n in m) print n, m[n], c[n]}' "$OUT/containers.log" | sort | tr '\n' ' ')"

oom_killed >>"$OUT/oom.log"
oom=$(sort -u "$OUT/oom.log" | tr '\n' ' ')
if [[ -z $oom ]]; then RESULT[oom]=PASS; else RESULT[oom]=FAIL; fi
log "containers OOM-killed: ${oom:-none }: ${RESULT[oom]}"
if ((SECONDS <= 1260)); then RESULT[time]=PASS; else RESULT[time]=FAIL; fi
log "done in $((SECONDS / 60))m$((SECONDS % 60))s, budget 21m: ${RESULT[time]}; logs in $OUT"
failed=0
for n in 1 2 3 4 5 6 7 8 9 10 11 idle-memory peak-memory oom time; do
  echo "$([[ $n == [0-9]* ]] && echo "item ")$n: ${RESULT[$n]:-FAIL}"
  [[ ${RESULT[$n]:-FAIL} == PASS ]] || failed=1
done
exit "$failed"
