#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# Run a command in the Containerfile's test stage, which holds a copy of the repository. With QCOW2_CSI_BUILD_CACHE
# set to a registry repository, the stage's layers come from and go to it.
set -e
root=$(git rev-parse --show-toplevel)
# Run by its ID: another checkout's build takes over the name.
image=$(podman build -q --target test ${QCOW2_CSI_BUILD_CACHE:+--cache-from "$QCOW2_CSI_BUILD_CACHE" --cache-to "$QCOW2_CSI_BUILD_CACHE"} \
  -t localhost/qcow2-csi-test "$root")
exec podman run --rm "$image" "$@"
