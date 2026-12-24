#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# Puts what `vale sync` installs for .vale.ini (its pinned packages and the grammars its formats need) into .vale/,
# downloading it once per machine into a cache keyed by the Vale version and .vale.ini. Runs inside a prek hook that
# provides vale.
set -eu
[ -d .vale/Commits ] && exit 0
# prek runs a hook's file batches in parallel: one batch syncs, the others wait for it.
mkdir -p .vale
exec 9>.vale/.sync.lock
flock 9
[ -d .vale/Commits ] && exit 0
cache="${XDG_CACHE_HOME:-$HOME/.cache}/vale-styles/$( { vale --version; cat .vale.ini; } | sha256sum | cut -c1-16)"
if [ ! -d "$cache" ]; then
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  sed "s|^StylesPath *=.*|StylesPath = $tmp/styles|" .vale.ini >"$tmp/.vale.ini"
  vale --config "$tmp/.vale.ini" sync >/dev/null
  mkdir -p "${cache%/*}"
  mv "$tmp/styles" "$cache"
fi
cp -R "$cache"/. .vale/
