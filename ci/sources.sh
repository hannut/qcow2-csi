#!/bin/bash
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# Run by the Containerfile's sources stage: collects into /release/licenses and /release/sources the licence texts and
# the source of everything in the runtime image. That is the Debian packages of the distroless base (/base) and of the
# files the build stage copies (/out), CPython as uv installs it, and the locked runtime Python packages.
set -euo pipefail
lic=/release/licenses
src=/release/sources
mkdir -p "$lic/debian" "$lic/python" "$src/debian" "$src/python"
cp /opt/app/LICENSE "$lic/qcow2-csi"

# "package source version" for each Debian package; a binNMU names its source version in brackets.
{
  for f in /base/status.d/*; do
    [[ $f == *.md5sums ]] && continue
    awk '/^Package:/ {p = $2} /^Version:/ {v = $2} /^Source:/ {s = $2; if ($3 != "") sv = substr($3, 2, length($3) - 2)}
      END {print p, (s != "" ? s : p), (sv != "" ? sv : v)}' "$f"
    pkg=$(awk '/^Package:/ {print $2}' "$f")
    cp "/base/doc/$pkg/copyright" "$lic/debian/$pkg"
  done
  find /out -type f -printf '/%P\n' | while read -r f; do dpkg -S "$f" 2>/dev/null || dpkg -S "/usr$f"; done |
    sed 's/: .*//; s/:[a-z0-9]*$//; s/, /\n/g' | sort -u | while read -r pkg; do
      dpkg-query -W -f '${Package} ${source:Package} ${source:Version}\n' "$pkg"
      cp "/usr/share/doc/$pkg/copyright" "$lic/debian/$pkg"
    done
} | sort -u >/tmp/packages

# The archive holds the current version of each source; an older one comes from snapshot.debian.org.
cd "$src/debian"
cut -d' ' -f2,3 /tmp/packages | sort -u | while read -r name version; do
  apt-get source --download-only -qq "$name=$version" 2>/dev/null && continue
  curl -fsS "https://snapshot.debian.org/mr/package/$name/$version/srcfiles?fileinfo=1" |
    jq -r '.fileinfo | to_entries[] | "\(.key) \(.value[0].name)"' | while read -r sha1 file; do
      curl -fsS -o "$file" "https://snapshot.debian.org/file/$sha1"
      echo "$sha1  $file" | sha1sum -c --quiet
    done
done

# CPython as python-build-standalone builds it, and the sdists of the locked runtime packages.
cd /src
python=$(uv python find)
prefix=$(dirname "$(dirname "$python")")
version=$("$python" -c 'import platform; print(platform.python_version())')
build=$(cat "$prefix/BUILD")
cp "$prefix"/lib/python3*/LICENSE.txt "$lic/python/cpython"
curl -fsSL -o "$src/python/Python-$version.tar.xz" "https://www.python.org/ftp/python/$version/Python-$version.tar.xz"
curl -fsSL -o "$src/python/python-build-standalone-$build.tar.gz" \
  "https://github.com/astral-sh/python-build-standalone/archive/refs/tags/$build.tar.gz"
"$python" - <<'PY' | while read -r url sha256; do
import tomllib
names = {line.split("==")[0].lower() for line in open("/tmp/req.txt") if "==" in line}
for package in tomllib.load(open("uv.lock", "rb"))["package"]:
    if package["name"] in names:
        print(package["sdist"]["url"], package["sdist"]["hash"].removeprefix("sha256:"))
PY
  file="$src/python/${url##*/}"
  curl -fsSL -o "$file" "$url"
  echo "$sha256  $file" | sha256sum -c --quiet
done
for info in /opt/site/*.dist-info; do
  name=$(basename "$info" .dist-info)
  mkdir -p "$lic/python/$name"
  find "$info" -type f \( -path '*/licenses/*' -o -name 'LICENSE*' \) -exec cp {} "$lic/python/$name/" \;
done
