#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti
# AI co-author trailers and the maintainer's private patterns (PRIVATE_PATTERNS: one regular expression per line,
# matched without case) must match nothing: in the tracked files with no argument, in a commit message file, or in the
# messages of a commit range. A finding names the file and line or the commit, never the text.
# REQUIRE_PRIVATE_PATTERNS=true fails the check when PRIVATE_PATTERNS is empty.
set -e
cd "$(git rev-parse --show-toplevel)"
regex=$(
  {
    printf '%s\n' 'Co-Authored''-By' 'Assisted''-by'
    printf '%s\n' "${PRIVATE_PATTERNS:-}"
  } | grep -v '^[[:space:]]*$' | sed 's/.*/(?:&)/' | paste -sd '|'
)
if [ -z "${PRIVATE_PATTERNS:-}" ] && [ "${REQUIRE_PRIVATE_PATTERNS:-}" = true ]; then
  echo "PRIVATE_PATTERNS is empty"
  exit 1
fi
status=0
if [ $# -eq 0 ]; then
  found=$(git grep -I -n -i -P -e "$regex" | cut -d: -f1,2)
  for at in $found; do echo "$at: matches a pattern"; status=1; done
elif [ -f "$1" ]; then
  if grep -q -i -P -e "$regex" "$1"; then echo "commit message: matches a pattern"; status=1; fi
else
  for sha in $(git rev-list "$1"); do
    if git log -1 --format=%B "$sha" | grep -q -i -P -e "$regex"; then echo "commit $sha: matches a pattern"; status=1; fi
  done
fi
exit $status
