# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# csi-sanity for acceptance item 1, run as a pod next to the driver.
FROM docker.io/library/golang:1.27.5-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50 AS build
RUN CGO_ENABLED=0 GOBIN=/out go install github.com/kubernetes-csi/csi-test/v5/cmd/csi-sanity@v5.7.0

FROM gcr.io/distroless/static-debian13@sha256:4c2cd1dee442c9a99924a378c7c126fac8fef14771579ef567c3f2bdd7a5122a
COPY --from=build /out/csi-sanity /csi-sanity
ENTRYPOINT ["/csi-sanity"]
