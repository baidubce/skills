# Component — Repo

Additions to the general components when Famou evolves a codebase instead of a single program. Each section names the general component it goes with. Everything a section does not mention stays as the general component says; where the two disagree, this file wins.

Resolve `<skill-path>` to the absolute path of the `famou-artifact-generator` skill directory.

## How It Works

Famou evolves one file. For a codebase, the core files of the repository are packed into that one file, a **bundle**:

```python
FILES = {}

FILES["src/solver.cpp"] = r'''
<complete content of src/solver.cpp>
'''

FILES["include/solver.h"] = r'''
<complete content of include/solver.h>
'''
```

`init.py` is the bundle of the unmodified core files. It is a valid Python file whatever language the core files are written in, and it is never run. Every candidate Famou generates must carry the same list of files (using repository-relative paths as keys). The evaluator scores a candidate with a fixed flow:

1. **Check** — validate the bundle syntax and verify `FILES` keys match the repository manifest and backup
2. **Sandbox** — create an ephemeral temporary directory under `.famou/work/`: non-core files are hardlinked to the read-only `.famou/backup/` (zero copy overhead; `copy_paths` entries are copied instead)
3. **Apply** — write the candidate's `FILES` entries directly to their relative paths inside the temporary directory
4. **Build** — if the project needs building
5. **Score** — run the tests and the measurement; return the score and details
6. **Cleanup** — terminate any leftover child processes and remove the temporary directory (lock-free, enabling concurrent evaluations)

`scripts/famou_bundle.py` implements the bundle format and steps 1 to 3 and 6. It is a fixed layer: copy it, never edit it, never re-implement the format. `assets/repo_evaluator.py` is an evaluator with the whole flow wired; only the build command and step 5 are task-specific.

## 1. Problem Definition — with `default-problem-definition.md`

The loop is the same as for a single program: understand the task from what is there, ask only about what is missing, write `problem.md`, have the user confirm it. For a codebase, most of what is needed can be found in the repository, so find it instead of asking.

**Decide these yourself. Do not ask the user about them:**

- the experiment directory: a new directory outside the repository, by default `<repository-name>-famou` next to it. Create it first; `problem.md` and everything else goes there. If the user named a path, use that.
- the core files
- the build command, the test commands, and the measurement command
- how to check what must stay true (see Phase B)

Write each decision into `problem.md`. The user sees them when confirming it and can correct any of them there.

**Phase A — explore, not only scan:**

- Read how the repository is built and tested and how the quality in question can be measured: build files, CI configuration, README, existing tests and benchmarks.
- Try the commands you find. Never run them in the user's repository: copy its contents, without `.git`, into `build/scratch/` in the experiment directory (for example `rsync -a --exclude .git <repo>/ build/scratch/`) and run them there.
- Trace which files implement the behavior the user wants improved.
- In the Workspace Scan report, list the commands you found and what they printed under "Existing code".

**Phase B — clarify only what the evaluation goal is missing.** The evaluation goal has three parts:

1. what should get better: the metric and its direction
2. how it is measured: a command that produces the metric
3. what must stay true: what a candidate has to do correctly to count at all

Fill each part from the user's request and from what Phase A found:

- Where the request and the repository leave one plausible reading, take it and record it in `problem.md` as a decision. Do not ask.
- Ask the user only where a part has no answer, or several plausible ones. Typical gaps: nothing in the repository measures what they asked for; several metrics fit the request; the existing tests would let a candidate score well without doing the real work.
- Ask about the goal, not about the mechanism. If the tests are too weak, ask what must stay true; how to check it is yours to design, and you describe the check in `problem.md`.
- Ask one question at a time. If all three parts are settled, ask nothing.

This is how the general component's rule against guessing applies here: do not guess what the user wants, and do not ask what the repository already answers. The general checklist still says what `problem.md` has to cover; its "I/O" and "Data-path contract" items are answered by the commands you found, and "Initial solution direction" by the core files.

**Choosing the core files.** Pick the files that implement the behavior to optimize. One rule limits the choice: together they hold at most 100000 characters. Every candidate rewrites all of them in full, and that is what a model with a 64k-token output can produce with room to grow. Use 200000 only if the user has said the generation model outputs 128k tokens.

```bash
python3 <skill-path>/scripts/famou_bundle.py size --repo <repo-path> <file> <file> ...
```

Add `--max-chars 200000` for the larger limit. `size` prints a `PROBLEM` line when the files are over the limit, or when the format cannot carry one of them as it is (binary content, CRLF line endings, and the like): choose differently.

What follows from how candidates work, to choose well:

- A candidate can change the core files and nothing else, and it cannot add, remove, or rename files. Whatever has to change for the improvement must be in the list.
- A file left out stays exactly as it is. Leaving out public headers and other interface files keeps the interface fixed with no further check; include one only if the improvement has to change it.
- Leave out the files that decide the score: tests, benchmarks, build scripts. As core files they could be rewritten by a candidate to score better without being better.
- Fewer and smaller files leave more of the model's output for real changes.

**Phase C — `problem.md`.** Use this template in place of the general one, keeping the Objective comment as it is. Confirmation works as in the general component.

```markdown
## Objective
<!-- READONLY: Prepare init.py, evaluator.py, and prompt.md for a Famou codebase evolution task -->

## 1. Task Definition
- What the repository does, and which behavior is being optimized
- Evaluation goal: the metric, its direction, and the command that measures it
- What a candidate must still do correctly to count at all

## 2. Data Description
- Data the measurement and the tests read, and where it lives; "none" if they need none

## 3. Constraints and Evaluation Basis
- Build command
- Correctness checks: the commands, and what any extra check verifies
- Limits on what a candidate may do inside the core files, if any (for example: keep a signature, add no dependency)

## 4. Initial Solution Files
- Repository path
- Core files: path — characters — what the file does
- Why these files, and what was deliberately left out

## 5. Supplementary Information (optional)
- Experiment directory
- Decisions made without asking, and assumptions
- Ideas worth trying, references
```

## 2. Adapter — with `adapter.md`

Work in the experiment directory. Order: setup and `init.py`, `evaluator.py`, `prompt.md`, validation, cleanup. Where `adapter.md` speaks of `init.py` as a runnable program that is tried in several versions, read it as the generated bundle described here.

### Setup and `init.py` — replaces adapter Section 2

```bash
cp <skill-path>/scripts/famou_bundle.py ./famou_bundle.py
cp <skill-path>/assets/repo_evaluator.py ./evaluator.py
```

Write `famou_repo.json` from Section 4 of `problem.md`:

```json
{
  "repo_root": "/abs/path/to/repo",
  "files": ["src/solver.cpp", "include/solver.h"],
  "copy_exclude": [".git", "build"]
}
```

- `files`: the core files, relative to `repo_root`, in the order the LLM should read them.
- `copy_exclude`: what to leave out of the backup: `.git`, build outputs, other heavy directories. A name matches at any depth; an entry containing `/` is a path from the repository root.
- `copy_paths` (optional): non-core files or directories that tests or builds must modify in place (copied with write permission instead of hardlinked to the read-only backup).
- Add `"max_chars": 200000` only if the core files were chosen under the 128k limit.

```bash
python3 famou_bundle.py pack
```

`pack` copies the repository to `.famou/backup/`, writes `init.py` from the core files, and rewrites `famou_repo.json` to add a `baseline` entry: the commit it copied, whether there were uncommitted changes, and the time. The backup is the baseline for the whole experiment: the user can keep working in the repository, and nothing they change reaches the experiment. Running `pack` again reuses the backup; `pack --refresh` copies the repository again, which makes earlier scores incomparable.

If `pack` prints `plus uncommitted changes` or `not a git repository`, tell the user: the experiment works all the same, but the result can then only be handed over as a patch file, not applied for them (Section 3). If they prefer, they commit and you run `pack --refresh`.

`init.py` is generated. Never edit it by hand. The adapter's requirement to try two versions of `init.py` is met by the variants in Validation below.

### `evaluator.py` — replaces the execution flow and path rules of adapter Section 1

The interface and the return fields are unchanged and already implemented. Fill in the task-specific part of the file:

- `BUILD_CMD`: the repository's own build command, or `""` if nothing needs building
- `BUILD_TIMEOUT`, `SCORE_TIMEOUT`: keep the template's values for now; Validation sets them
- `score(ws)`: step 5. A comment above it in the template describes `ws` and what stays in the copy between evaluations.

You may add imports, constants, and helper functions to that part. Leave `evaluate()` and the rest alone.

Rules for `score(ws)`:

- Run every command with `ws.run(cmd, timeout=...)`. It runs inside the copy, captures the output, and kills the whole process tree on timeout. This replaces the adapter's rules about `subprocess`, working directories, and passing a data path to `init.py`. Never run anything in the user's repository.
- Correctness first. Run the checks named in `problem.md` and raise `Reject` saying what failed. Only then measure.
- If the existing tests are too weak, add the extra check from `problem.md` here. `score()` may write helper files under `ws.path`, outside the core files.
- Enforce the limits from Section 3 of `problem.md` with whatever fits: a check on the files under `ws.path`, a command, or a test of behavior. Raise `Reject` when one is broken.
- Return `combined_score` as the adapter defines it: numeric, higher-is-better, above 0 for every valid candidate. Make sure the formula is defined when the metric is 0.
- For a time-based metric, repeat the measurement and combine the runs, for example with the minimum.

A failed evaluation reports where it stopped in `metric["failed_stage"]`: `check`, `build`, or `score`.

### `prompt.md` — adds to adapter Section 3

Item 4, the reference feasible solution, becomes the candidate format. Paste the output of this command, changing nothing except filling the Role column of its table with one line per file:

```bash
python3 famou_bundle.py prompt
```

- Do not describe the bundle format in your own words, and do not copy file contents into `prompt.md`: the platform shows the current bundle to the LLM with every mutation.
- Also include the hard rules (what must stay correct, and the limits from Section 3 of `problem.md` exactly as `score()` enforces them) and the signatures of read-only code the core files depend on.
- The 100-line limit applies to what you write, not to the pasted section.

### Validation — replaces adapter Section 4

Variants are bundles. Copy `init.py` to `build/variants/` and edit the file contents inside the strings.

```bash
python3 evaluator.py init.py
python3 evaluator.py build/variants/<variant>.py
```

Passing requires all of:

- baseline: `validity == 1`, `error_info == ""`, and `changed_files` is `none (identical to baseline)`
- a deliberately worse but correct variant: `validity == 1` with a lower score
- a variant that breaks a correctness check: `validity == 0`, `failed_stage` is `score`, and `error_info` names the failing check
- if there is a build step, a variant that does not compile: `failed_stage` is `build`, and `error_info` carries the compiler output
- for each limit and each extra check in `score()`: a variant that violates it is rejected
- noise: three baseline evaluations in a row give scores closer together than the improvement the user hopes for
- concurrency safety: if `score()` or tests bind fixed ports or write to fixed global paths, parameterize them per workspace or warn the user to keep `--max-concurrent=1`
- time: set `BUILD_TIMEOUT` and `SCORE_TIMEOUT` to about 3x the measured times (each evaluation builds in a fresh temporary directory), and to at least 30 seconds each. If the build timeout plus the timeouts of all scoring commands exceed 240 seconds, tell the user: the evaluator worker stops an evaluation after 300 seconds unless the platform sends a longer timeout, and that must be confirmed before submission.

Failure check order: `famou_repo.json` (wrong files, something the build needs is in `copy_exclude`, or a non-core file needs to be writable via `copy_paths`), build command, correctness checks missing or too weak, hidden invalidity, score mapping or direction, noise.

### Cleanup — adds to adapter Section 7

Also keep `famou_bundle.py` and `famou_repo.json` in the experiment directory root. Never move or delete `.famou/`.

## 3. Solving — with `solving.md`

Submission is unchanged. `famou-experiment-manager` recognizes the experiment by `famou_repo.json` and uses Hybrid mode, because the repository never leaves the user's machine.

**Result — replaces "Best solution: init.py".** The best solution is a bundle named `strategy_rank01.py`. Never copy it over `init.py` or into the repository. After downloading rank 1 into `./results`:

```bash
python3 famou_bundle.py check results/strategy_rank01.py
python3 evaluator.py results/strategy_rank01.py
python3 famou_bundle.py diff results/strategy_rank01.py -o results/best.patch
```

- Each evaluation uses its own temporary directory, so re-evaluating while a worker is running is safe. Report the platform score and the reproduced score separately. If they differ by more than the noise measured in Validation, stop and report the mismatch.
- Read the patch against the constraints in `problem.md` before presenting it.
- In the Result Report, show `Best solution: results/best.patch` and the changed files.

Apply the patch only after the user confirms, and only if all of these hold now:

- `repo_root` is a git repository and `baseline.dirty` in `famou_repo.json` is `false`
- `git -C <repo_root> rev-parse HEAD` equals `baseline.commit`
- `git -C <repo_root> status --porcelain --untracked-files=no` prints nothing
- the branch `famou/<experiment_name>` does not exist yet, where `<experiment_name>` is the name the experiment was submitted under

Run the two steps as one command, so that the patch is never applied when the branch could not be created:

```bash
git -C <repo_root> checkout -b famou/<experiment_name> && git -C <repo_root> apply <abs-experiment-dir>/results/best.patch
```

Do not commit or push. If a condition fails, do not work around it: leave `results/best.patch`, say which condition failed, and give the manual command (`git apply <path>` from the repository root at the baseline commit).
