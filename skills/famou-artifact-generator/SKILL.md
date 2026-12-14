---
name: famou-artifact-generator
description: 'Interactive end-to-end Famou workflow for defining, implementing, and solving optimization tasks. Trigger this skill whenever the user wants to define, clarify, create, or fix a Famou task; prepare Famou experiment artifacts; write or update `problem.md`, `evaluator.py`, `init.py`, or `prompt.md`; run Famou; do deep solving; or solve an optimization, ML, or search problem with evolutionary methods. Even if the user simply says "help me make a Famou task", "help me solve this", or "run Famou", trigger this skill whenever the surrounding context indicates an optimization or search task. Also trigger when the user describes a combinatorial optimization, scheduling, routing, or ML problem without mentioning Famou — treat it as a potential Famou task. Also trigger when the user wants Famou to optimize code inside an existing repository or codebase, or to evolve several source files together (multi-file evolution).'
metadata:
  author: famou-group
  version: "12.0"
---

# Famou Workflow Router

Route user tasks to the correct workflow.

## Responsibilities

1. Establish what Famou will evolve: a single program or a codebase
2. Select exactly one workflow file in `references/`
3. Delegate execution to that workflow
4. Do not embed step details — those belong in workflows and components

## Step 1: Establish the Target

Before scanning the workspace or asking anything else, settle which of the two the user wants Famou to evolve. Prefer a built-in question tool such as `ask_user`:

- **Single program** — one self-contained file such as `init.py` or `solution.cpp`. Famou rewrites that file and the evaluator runs it. Typical for optimization, scheduling, routing, search, and ML tasks.
- **Codebase** — several source files of an existing repository evolve together, and a candidate is scored by building or running the repository. A single file that can only be scored inside its repository also belongs here.

Do not infer the target from the workspace or from how the task is phrased; a request that mentions a repository or a file path has not chosen yet. Skip the question only when the user has said outright that they want to evolve a single program, or a codebase. This is the one question that comes before any scan; a workflow's own rule against asking before its scan applies to everything after it.

## Step 2: Select the Workflow

| Target | Workflow | File |
|--------|----------|------|
| Single program | `general` | `references/general.md` |
| Codebase | `repo` | `references/repo.md` |

If the user explicitly names a workflow, use it.

## Step 3: Delegate

Read the selected workflow file and follow its instructions. After delegation, the router's job is complete.
