# Contributing

`SPEC.md` decides what the driver does. A change of behaviour starts there: open an issue first, and the change to
`SPEC.md` lands before or with the code.

The driver is a clean-room implementation, written from `SPEC.md` alone: a contribution draws on no other
implementation of this driver and no notes about one. A behaviour `SPEC.md` leaves open is settled in an issue and
written into `SPEC.md` first.

## Pull requests

- One change per pull request.
- The gate passes on every commit: `uv run --locked prek run --all-files` (README, "Build and test", lists what it needs
  and checks). Once per clone, `uv run prek install -t pre-commit -t commit-msg` runs it on each commit.
- A change to how volumes are served, staged or snapshotted also passes the acceptance gate, `test/acceptance.sh`.
- Commit messages: a subject `Area: imperative summary` within 72 characters, a body wrapped at 72 that says why, and
  no AI co-author or assistance trailer.
- CI runs the gate, the patterns check and gitleaks on every pull request (README, "CI and releases"). A pull request
  from a fork gets no repository secrets, so its patterns check runs without the maintainer's private list; that list
  runs on every push to this repository and on pull requests from its own branches.
- Each change adds its line under `[Unreleased]` in `CHANGELOG.md`.
- Contributions are licensed under Apache-2.0, the licence of the project.

## Releasing

A release is tagged only when every line below has passed. A line passes on the commit the release tags, or on another
commit when `git diff --quiet OTHER TAGGED` finds no change in what the line reads: the whole tree for lines 1, 6 and 7,
the paths the line names for lines 2 to 5. The gate report names the commit each line ran on.

1. The gate: `uv run --locked prek run --all-files`.
2. The image check: `uv run --locked prek run --all-files --stage manual image`. Paths: `Containerfile`, `.containerignore`,
   `ci/image.sh`, `LICENSE`, `pyproject.toml`, `uv.lock`, `.python-version`, `qcow2_csi/`.
3. Mutation tests: `uv run --locked prek run --all-files --stage manual mutmut`. Paths: `Containerfile`,
   `ci/test-stage.sh`, `prek.toml`, `pyproject.toml`, `uv.lock`, `.python-version`, `qcow2_csi/`, `tests/`.
4. Each test catches a mutant: `uv run --locked prek run --all-files --stage manual kill-matrix`. Paths: those of line 3
   and `ci/kill_matrix.py`.
5. The acceptance gate on the latest stable Talos: `test/acceptance.sh`. Paths: `Containerfile`, `.containerignore`,
   `LICENSE`, `pyproject.toml`, `uv.lock`, `.python-version`, `qcow2_csi/`, `deploy/`, `test/`; an earlier run counts
   only while the Talos and Kubernetes it ran on are still the latest stable.
6. A read of the whole diff since the last release as a stranger would.
7. `CHANGELOG.md`: the `[Unreleased]` entries moved under the new version and date; the new version in
   `pyproject.toml`, `qcow2_csi/csi.py`, `deploy/driver/driver.yaml` and the README's install command.
