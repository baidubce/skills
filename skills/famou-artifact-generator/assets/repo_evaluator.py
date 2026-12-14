#!/usr/bin/env python3
"""evaluator.py for a Famou codebase (multi-file) experiment.

Copy this file to the experiment directory as evaluator.py, next to
famou_bundle.py and famou_repo.json. Fill in the three settings and score().
Leave the rest alone.

A candidate is a bundle: the core files of the repository packed into one
file. evaluate() scores it with a fixed flow:

    1. check     validate the bundle syntax and check FILES paths against the repository manifest
    2. sandbox   create an ephemeral temporary copy (hardlinking unchanged files from .famou/backup)
    3. apply     write the candidate's FILES entries to their relative paths in the temporary copy
    4. build     run BUILD_CMD, if the project needs building
    5. score     run the tests and the measurement; return the score and details
    6. cleanup   terminate any leftover child processes and remove the temporary copy

    python3 evaluator.py init.py        # evaluate one bundle by hand
"""

import json
import math
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    # The Famou worker loads this file by path and does not add its directory to sys.path.
    sys.path.insert(0, HERE)
sys.dont_write_bytecode = True  # keep __pycache__ out of the experiment directory

import famou_bundle as fb  # noqa: E402

# --------------------------------------------------------------------------- task-specific
# Fill in the three settings and score(). You may add imports, constants and helper functions to
# this part, and keep extra files next to evaluator.py.

BUILD_CMD = ""  # shell command that builds the copy, e.g. "make -j4"; "" if nothing needs building
BUILD_TIMEOUT = 120  # seconds for BUILD_CMD
SCORE_TIMEOUT = 120  # seconds for each command score() runs


class Reject(Exception):
    """Raise from score() when the candidate is invalid.

    The message becomes error_info and is shown to the LLM on the next
    mutation, so make it say what failed: the failing tests, the violated rule.
    """


# The `ws` object that score() receives. Keep this note when you replace the docstring below.
#
#   ws.path                    pathlib.Path of the copy of the repository
#   ws.run(cmd, timeout=...)   run cmd inside the copy. cmd is a shell string or an argument list;
#                              cwd= (relative to the copy) and env= are optional
#     result.ok                True when the command exited with 0 before the timeout
#     result.returncode        the exit status
#     result.timed_out         True when it was killed at the timeout
#     result.output            stdout and stderr together, at most the last 64 KiB
#     result.tail()            the last 40 lines of the output, for error messages
#
# Each evaluation runs inside a fresh ephemeral directory under .famou/work/: non-core
# files are hardlinked to the read-only .famou/backup/, and core files are written
# directly. Evaluations are lock-free, isolated, and safe to run concurrently; the
# temporary directory is removed automatically when evaluate() finishes.


def score(ws):
    """Step 5. Check correctness, then measure quality. Return (combined_score, metric).

    Never run anything in the user's repository.

    Correctness first: run the repository's own tests and raise Reject if any
    fails, so a candidate cannot buy score by breaking behavior. If those
    tests would let a candidate win without doing the real work, add your own
    check here; helper files you write under ws.path are not part of the
    candidate. Then compute combined_score: numeric, higher is better, above 0
    for every valid candidate, and defined for every value the metric can
    take (a count or a time can be 0). metric is a small dict of auxiliary
    numbers.

        tests = ws.run("ctest --test-dir build --output-on-failure", timeout=SCORE_TIMEOUT)
        if not tests.ok:
            raise Reject("tests failed:\\n" + tests.tail())
        bench = ws.run("./build/bench --json", timeout=SCORE_TIMEOUT)
        if not bench.ok:
            raise Reject("benchmark failed:\\n" + bench.tail())
        seconds = json.loads(bench.output)["seconds"]
        return 1.0 / (1e-9 + seconds), {"seconds": seconds}
    """
    raise NotImplementedError("fill in score() in evaluator.py")


# --------------------------------------------------------------------------- fixed


def build(ws):
    """Step 4. Build the copy with BUILD_CMD."""
    if not BUILD_CMD:
        return
    result = ws.run(BUILD_CMD, timeout=BUILD_TIMEOUT)
    if result.timed_out:
        raise Reject("build timed out after %d s" % BUILD_TIMEOUT)
    if not result.ok:
        raise Reject("build failed:\n" + result.tail())


def evaluate(path_user_py: str, task_name: str = "default", timeout: int = 3600) -> dict:
    # task_name and timeout belong to the fixed Famou interface. The limits that apply here are
    # BUILD_TIMEOUT and SCORE_TIMEOUT; the worker separately stops an evaluation that runs too long.
    started = time.time()
    metric = {}
    stage = "check"

    def result(validity, combined_score, error_info):
        if not validity:
            metric["failed_stage"] = stage
        return {
            "validity": float(validity),
            "combined_score": float(combined_score),
            "cost_time": round(time.time() - started, 3),
            "error_info": error_info[-4000:],
            "metric": metric,
        }

    try:
        manifest = fb.load_manifest(HERE)
        with open(path_user_py, encoding="utf-8", errors="replace") as handle:
            bundle = fb.parse(handle.read())
        fb.validate(bundle, manifest)  # 1. check - a rejected bundle never creates a temp workspace

        with fb.Workspace(manifest) as ws:  # 2. sandbox (hardlinks) & 6. cleanup on exit
            metric["changed_files"] = fb.format_changes(ws.apply(bundle))  # 3. apply
            try:
                stage = "build"
                build(ws)  # 4. build
                stage = "score"
                combined_score, extra = score(ws)  # 5. score
            except Reject as exc:
                return result(0, 0, str(exc) or "candidate rejected")
        metric.update(extra or {})
        if not isinstance(combined_score, (int, float)) or not math.isfinite(combined_score):
            return result(0, 0, "score() returned a non-finite combined_score: %r" % (combined_score,))
        return result(1, combined_score, "")
    except fb.BundleError as exc:
        return result(0, 0, str(exc))
    except Exception:
        return result(0, 0, "evaluator internal error:\n" + traceback.format_exc())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python3 evaluator.py <bundle file>")
    print(json.dumps(evaluate(sys.argv[1]), indent=2, ensure_ascii=False))
