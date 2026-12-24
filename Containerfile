# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# The runtime image's base: distroless (glibc, no shell, no package manager).
FROM gcr.io/distroless/base-nossl-debian13@sha256:aab9cf53da97798026be648b5437aedac7ea65ef03cdc43b2a5f362e07f4f603 AS runtime

# Debian's QEMU and xfsprogs, uv and uv-managed CPython: shared by the build and test stages.
FROM docker.io/library/debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979 AS deps
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends \
      qemu-utils=1:10.0.13+ds-0+deb13u1 xfsprogs=6.13.0-2+deb13u1 \
      ca-certificates=20250419+deb13u1 llvm=1:19.0-63 \
    && rm -rf /var/lib/apt/lists/*
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python
WORKDIR /src
COPY pyproject.toml uv.lock .python-version /src/
RUN uv python install

# Unit tests: the locked development dependencies live in /venv, the repository in /src.
FROM deps AS test
ENV UV_PROJECT_ENVIRONMENT=/venv
RUN uv sync --locked
COPY . /src

# Build stage: CPython without what the driver never imports, and the locked runtime dependencies.
FROM deps AS build
# Not inherited from deps: OCI images do not carry SHELL.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# llvm-strip, because binutils strip breaks this build of CPython. Plain sh, as podman 5.4 ignores SHELL when it builds
# an OCI image.
RUN cp -a "$(dirname "$(dirname "$(uv python find)")")" /opt/python \
    && lib=$(echo /opt/python/lib/python3.*) \
    && rm -rf "$lib/test" "$lib/idlelib" "$lib/tkinter" "$lib/turtledemo" "$lib/ensurepip" "$lib/lib2to3" \
       "$lib/pydoc_data" "$lib/profiling" "$lib/site-packages" "$lib"/config-* "$lib"/lib-dynload/_dbm.* \
       "$lib"/lib-dynload/_tkinter.* /opt/python/include /opt/python/share /opt/python/lib/libpython*.so* \
       /opt/python/lib/libtcl* /opt/python/lib/libtk* /opt/python/lib/itcl* /opt/python/lib/tcl* /opt/python/lib/tk* \
       /opt/python/lib/pkgconfig /opt/python/bin/pip* \
    && find /opt/python -name '*.so*' -exec llvm-strip --strip-unneeded {} + \
    && llvm-strip --strip-unneeded /opt/python/bin/python3.*[0-9]
RUN uv export --frozen --no-dev --no-hashes --format requirements-txt -o /tmp/req.txt \
    && uv pip install --python /opt/python/bin/python3 --target /opt/site -r /tmp/req.txt \
    && find /opt/site -name '*.so' -exec llvm-strip --strip-unneeded {} + \
    && PYTHONPATH=/opt/site /opt/python/bin/python3 -c "import grpc"
COPY LICENSE /opt/app/LICENSE
COPY qcow2_csi /opt/app/qcow2_csi
# The runtime image gets these programs and every library they load except glibc, which it has.
RUN rm -f /opt/app/qcow2_csi/gen/csi.proto && mkdir /out \
    && for bin in /opt/python/bin/python3 /opt/site/grpc/_cython/cygrpc.*.so /usr/bin/qemu-storage-daemon \
                  /usr/bin/qemu-img /usr/sbin/mkfs.xfs /usr/sbin/xfs_growfs; do \
      case "$bin" in /usr/*) cp --parents "$bin" /out;; esac; \
      ldd "$bin" | awk '/=> \//{print $3}' | grep -v -e '/libc\.so' -e '/libm\.so' | xargs -r cp -L --parents -t /out; \
    done \
    && cp -a --parents /usr/share/doc/qemu-utils/copyright /usr/share/doc/xfsprogs/copyright /out

# Release only: the licence texts and the source of everything in the runtime image, collected into /release.
FROM build AS sources
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends curl=8.14.1-2+deb13u7 jq=1.7.1-6+deb13u4 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=runtime /var/lib/dpkg/status.d /base/status.d
COPY --from=runtime /usr/share/doc /base/doc
COPY ci/sources.sh /usr/local/bin/sources.sh
RUN sources.sh

# Runtime.
FROM runtime
COPY --from=build /out/ /
COPY --from=build /opt/python /opt/python
COPY --from=build /opt/site /opt/site
COPY --from=build /opt/app /opt/app
ENV PYTHONPATH=/opt/app:/opt/site PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["/opt/python/bin/python3", "-m", "qcow2_csi"]
