# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""Fail on a test that catches no mutant of the last `mutmut run`, and list those that catch none on their own.

Each test runs once more for every killed mutant in the functions it reaches, without stopping at the first failure,
spread over one process per CPU. A test that catches only mutants another test also catches is a candidate to delete or
fold into a parametrized test; it can still be worth keeping for the behaviour it names.
"""

import contextlib
import json
import os
import re
import shutil
import signal
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat
from pathlib import Path
lazy from types import FrameType

import pytest
from _pytest.runner import runtestprotocol
from hypothesis import Phase, settings
from mutmut.mutation.trampoline import set_mutant_under_test

MUTANTS = Path("mutants").resolve()
KILLED = {1, 3}  # mutmut's exit codes for a killed mutant
SECONDS_PER_RUN = 5  # pytest's limit for a test; a run cut off counts as caught
PROCESSES = os.process_cpu_count() or 1


class RunTimeoutError(BaseException):
    """A BaseException, so that neither the test nor Hypothesis takes it for a test failure."""


def on_alarm(_signum: int, _frame: FrameType | None) -> None:
    raise RunTimeoutError


def empty_folder(folder: Path) -> None:
    """Remove what one run of a test wrote: pytest keeps a failed test's files, one set for every mutant it catches."""
    for left in folder.iterdir():
        shutil.rmtree(left, ignore_errors=True)


class Part:
    """A pytest plugin that runs one process's share of the pairs of a test and a mutant it reaches."""

    def __init__(self, number: int, mutants_by_test: dict[str, list[str]]) -> None:
        self.number = number
        self.mutants_by_test = mutants_by_test
        self.pairs = 0
        self.caught: list[tuple[str, str]] = []
        self.tests: set[str] = set()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> bool:
        self.tests.add(item.nodeid)
        for mutant in self.mutants_by_test.get(item.nodeid, []):
            self.pairs += 1
            if self.pairs % PROCESSES != self.number:
                continue
            set_mutant_under_test(mutant)
            signal.alarm(SECONDS_PER_RUN)
            try:
                reports = runtestprotocol(item, log=False, nextitem=None)
                caught = any(report.failed for report in reports)
            except RunTimeoutError:
                caught = True
            finally:
                signal.alarm(0)
                set_mutant_under_test("")
                empty_folder(Path(item.config.option.basetemp))
            if caught:
                self.caught.append((mutant, item.nodeid))
        return True


def run_part(
    number: int, mutants_by_test: dict[str, list[str]]
) -> tuple[list[tuple[str, str]], set[str]]:
    # The mutated copy is imported ahead of the installed original, as mutmut does.
    sys.path[:0] = [str(p) for p in (MUTANTS / "src", MUTANTS) if p.exists()]
    os.chdir(MUTANTS)
    signal.signal(signal.SIGALRM, on_alarm)
    # A failure only needs to be seen: shrinking and explaining it cost minutes per mutant.
    settings.register_profile(
        "kill-matrix",
        database=None,
        phases=[Phase.explicit, Phase.reuse, Phase.generate],
    )
    settings.load_profile("kill-matrix")
    part = Part(number, mutants_by_test)
    options = ["-q", "--no-header", "--tb=native", "-W", "ignore"]
    options += ["-p", "no:randomly", "-p", "no:cacheprovider"]
    # pytest's limit would count all runs of one test together.
    options += ["-o", "faulthandler_timeout=0"]
    with (
        Path(os.devnull).open("w", encoding="utf-8") as nowhere,
        contextlib.redirect_stdout(nowhere),
        contextlib.redirect_stderr(nowhere),
    ):
        pytest.main(options, plugins=[part])
    return part.caught, part.tests


def main() -> int:
    stats_file = MUTANTS / "mutmut-stats.json"
    if not stats_file.exists():
        sys.stderr.write("No mutants: run `mutmut run` first.\n")
        return 2
    tests_by_function = json.loads(stats_file.read_text())[
        "tests_by_mangled_function_name"
    ]
    exit_codes: dict[str, int] = {}
    for meta in MUTANTS.rglob("*.meta"):
        exit_codes |= json.loads(meta.read_text())["exit_code_by_key"]
    killed = sorted(name for name, code in exit_codes.items() if code in KILLED)
    mutants_by_test: dict[str, list[str]] = defaultdict(list)
    for mutant in killed:
        for test in tests_by_function.get(re.sub(r"__mutmut_\d+$", "", mutant), []):
            mutants_by_test[test].append(mutant)

    caught_by: dict[str, set[str]] = defaultdict(set)
    kills: dict[str, set[str]] = defaultdict(set)
    tests: set[str] = set()
    pool = ProcessPoolExecutor(PROCESSES)
    for caught, collected in pool.map(
        run_part, range(PROCESSES), repeat(dict(mutants_by_test))
    ):
        tests |= collected
        for mutant, test in caught:
            caught_by[mutant].add(test)
            kills[test].add(mutant)
    # A mutant can leave a thread blocked forever, which a normal end of its process would wait for.
    pool.kill_workers()

    lost = [mutant for mutant in killed if mutant not in caught_by]
    if lost:
        sys.stderr.write(
            f"{len(lost)} mutants mutmut killed failed no test here: {lost[:3]}\n"
        )
        return 2

    reached = tests & mutants_by_test.keys()
    nothing = sorted(reached - kills.keys())
    shared = sorted(
        test
        for test, mutants in kills.items()
        if all(len(caught_by[m]) > 1 for m in mutants)
    )
    out = sys.stdout
    out.write(
        f"\n{len(killed)} killed mutants, {len(kills)} of {len(tests)} tests catch at least one.\n"
    )
    out.write(f"{len(tests - reached)} tests reach only code mutmut does not mutate.\n")
    out.write(f"\nCatch no mutant ({len(nothing)}):\n")
    out.writelines(f"  {test}\n" for test in nothing)
    out.write(
        f"\nCatch only mutants another test also catches, so remove one at a time and rerun ({len(shared)}):\n"
    )
    out.writelines(f"  {test}  ({len(kills[test])} shared)\n" for test in shared)
    return 1 if nothing else 0


if __name__ == "__main__":
    raise SystemExit(main())
