"""Run the test suite, one process per module, several modules at a time.

    python scripts/run_tests.py [-j 4] [--no-skips] [test_module ...]

It fails when a module fails, when a module runs no test, and when the whole
suite runs fewer than MINIMUM tests, so a module that is empty or lost cannot
pass. --no-skips also fails on a skipped test: CI offers everything a test
can ask for, so a skip there is a check that did not run.
"""

import argparse
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Raise it when you add tests. Lower it only in a change that removes some.
MINIMUM = 2268


def run(module: str) -> tuple[str, bool, int, int, float, str]:
    start = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", f"{module}.py"],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
    )
    ran = re.findall(r"^Ran (\d+) tests? in ", done.stdout, re.M)
    skipped = re.findall(r"^(?:OK|FAILED|NO TESTS RAN) \(.*skipped=(\d+)", done.stdout, re.M)
    count = int(ran[-1]) if ran else 0
    return (module, done.returncode == 0 and count > 0, count, int(skipped[-1]) if skipped else 0,
            time.monotonic() - start, done.stdout)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the test suite, one process per module.")
    parser.add_argument("-j", type=int, default=4, metavar="N", help="modules at a time (default 4)")
    parser.add_argument("--no-skips", action="store_true", help="fail on a skipped test")
    parser.add_argument("modules", nargs="*", help="only these modules, with no minimum")
    args = parser.parse_args()

    # The largest files first, so a slow module does not start last.
    files = sorted((ROOT / "tests").glob("test_*.py"), key=lambda path: -path.stat().st_size)
    modules = args.modules or [path.stem for path in files]
    failed, total, skips, start = [], 0, 0, time.monotonic()
    with ThreadPoolExecutor(args.j) as pool:
        for module, ok, count, skipped, seconds, output in pool.map(run, modules):
            print(f"{'ok  ' if ok else 'FAIL'} {module}: {count} tests, {skipped} skipped, {seconds:.1f}s", flush=True)
            total, skips = total + count, skips + skipped
            if not ok:
                failed.append(module)
                print(output, flush=True)

    print(f"\n{total} tests in {len(modules)} modules, {skips} skipped, {time.monotonic() - start:.1f}s")
    if failed:
        print(f"FAILED: {', '.join(failed)}")
    if not args.modules and total < MINIMUM:
        failed.append("total")
        print(f"FAILED: {total} tests ran, at least {MINIMUM} expected")
    if args.no_skips and skips:
        failed.append("skips")
        print(f"FAILED: {skips} tests were skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
