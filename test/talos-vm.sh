#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# One-node Talos VM in libvirt for the acceptance gate.
#   test/talos-vm.sh up     create the VM, install Talos, bootstrap Kubernetes, start the in-cluster registry
#   test/talos-vm.sh down   remove the VM and its files
# State (talosconfig, kubeconfig) lives in $WORK; the registry is 127.0.0.1:5000 inside the node and
# $NODE_IP:5000 from the host that runs the VM.
set -euo pipefail

TALOS_VERSION=v1.15.0
KUBERNETES_VERSION=1.38.0  # also the version of the e2e suite in test/acceptance.sh
SCHEMATIC=376567988ad370138ad8b2698212367b8edcb69b5fd68c80be1f2ec7d603b4ba  # plain Talos, no extensions
VM=qcow2-csi-test
VMDIR=/var/lib/libvirt/images/$VM
WORK=${WORK:-$HOME/.cache/qcow2-csi/vm}
CACHE=$HOME/.cache/qcow2-csi
REPO=$(cd "$(dirname "$0")/.." && pwd)
export LIBVIRT_DEFAULT_URI=qemu:///system TALOSCONFIG=$WORK/talosconfig KUBECONFIG=$WORK/kubeconfig

node_ip() {
  virsh domifaddr "$VM" --source lease 2>/dev/null | awk '/ipv4/ {sub("/.*", "", $4); print $4; exit}'
}

# until_true SECONDS COMMAND...: run COMMAND every 3 seconds until it succeeds; fail after SECONDS. Only for states
# that offer no watch: a DHCP lease, an API that is not up yet, a kubelet stats sample. Deadlines here follow
# test/acceptance.sh: twice the slowest wait measured ("slowest"), rounded up to whole minutes.
until_true() {
  local seconds=$1 end=$((SECONDS + $1))
  shift
  until "$@"; do
    if ((SECONDS >= end)); then
      echo "not true within ${seconds}s: $*" >&2
      return 1
    fi
    sleep 3  # allow-sleep: the state has no watch to wait on
  done
}

up() {
  mkdir -p "$WORK" "$CACHE"
  local iso=$CACHE/talos-$TALOS_VERSION-metal-amd64.iso
  [ -f "$iso" ] || curl -fL -o "$iso.part" \
    "https://factory.talos.dev/image/$SCHEMATIC/$TALOS_VERSION/metal-amd64.iso" && mv -f "$iso.part" "$iso" 2>/dev/null || true
  sudo install -d -m 0711 "$VMDIR"
  sudo cp "$iso" "$VMDIR/talos.iso"
  virt-install --connect 'qemu:///system?socket=/var/run/libvirt/virtqemud-sock' --name "$VM" --memory 6144 --vcpus 4 --cpu host-passthrough --osinfo linux2024 \
    --disk "path=$VMDIR/disk.qcow2,size=20,bus=virtio,format=qcow2" --cdrom "$VMDIR/talos.iso" \
    --boot hd,cdrom --network network=default,model=virtio \
    --graphics vnc,listen=127.0.0.1 --video virtio --noautoconsole >/dev/null
  local ip=""
  until_true 60 eval 'ip=$(node_ip); [ -n "$ip" ]'  # slowest 13 s
  echo "$ip" > "$WORK/ip"
  echo "VM $VM at $ip; waiting for Talos maintenance mode"
  until_true 60 eval 'talosctl -n "$ip" -e "$ip" get disks --insecure >/dev/null 2>&1'  # slowest 1 s

  rm -f "$WORK"/{controlplane,worker}.yaml "$WORK/talosconfig"
  talosctl gen config "$VM" "https://$ip:6443" -o "$WORK" --kubernetes-version "$KUBERNETES_VERSION" \
    --config-patch-control-plane @"$REPO/test/talos-test-patch.yaml" --config-patch @"$REPO/deploy/talos-patch.yaml" >/dev/null
  talosctl config endpoint "$ip"
  talosctl config node "$ip"
  talosctl apply-config --insecure -n "$ip" -e "$ip" --file "$WORK/controlplane.yaml"
  echo "installing; waiting for Talos to boot from disk and wait for the bootstrap"
  until_true 60 eval '[ "$(talosctl get machinestatus -o jsonpath="{.spec.stage}" 2>/dev/null)" = running ]'  # slowest 22 s
  talosctl bootstrap
  echo "waiting for the API server and the node"
  until_true 120 eval 'talosctl kubeconfig "$WORK/kubeconfig" --force >/dev/null 2>&1 &&
    grep -q node <<<"$(kubectl get nodes -o name 2>/dev/null)"'  # slowest 47 s
  kubectl wait --for=condition=Ready node --all --timeout=1m  # slowest 12 s
  kubectl apply -f "$REPO/test/registry.yaml"
  kubectl -n registry rollout status daemonset/registry --timeout=1m  # slowest 8 s
  echo "ready: TALOSCONFIG=$TALOSCONFIG KUBECONFIG=$KUBECONFIG registry $ip:5000"
}

down() {
  if virsh dominfo "$VM" >/dev/null 2>&1; then
    virsh destroy "$VM" >/dev/null 2>&1 || true
    virsh undefine "$VM" --nvram --remove-all-storage >/dev/null 2>&1 || virsh undefine "$VM" --remove-all-storage
  fi
  sudo rm -rf "$VMDIR"
  rm -rf "$WORK"
}

"$@"
