# Security

## Reporting a vulnerability

Report vulnerabilities privately through GitHub's private vulnerability reporting:
<https://github.com/hannut/qcow2-csi/security/advisories/new>. Do not open a public issue.

Every report gets an answer within 14 days.

## Supported versions

Fixes ship in a new patch release of the newest version only. Released images are never rebuilt or retagged.

## What the driver can do

The driver container runs privileged with `/dev`, `/sys`, kubelet's directory and the store folder from the host: it
creates nbd and device-mapper devices, formats and mounts filesystems. It makes no network calls and sends no
telemetry.
