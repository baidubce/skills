# Workflow — Repo

Use this workflow when the user chose to evolve a codebase: several source files of an existing repository evolve together and are scored by building or running the repository.

It runs the same three components as the single-program workflow, with the same confirmations and the same artifacts (`problem.md`, `evaluator.py`, `init.py`, `prompt.md`). `components/repo.md` holds everything that differs, which comes down to how `init.py` is made and how `evaluator.py` scores a candidate.

## Composition

1. Read `components/repo.md` in full
2. Read `components/default-problem-definition.md` and follow it together with Section 1 of `components/repo.md`
3. After explicit user confirmation on `problem.md`, read `components/adapter.md` and follow it together with Section 2 of `components/repo.md`
4. After explicit user confirmation on the adapter artifacts (`famou_repo.json`, `init.py`, `evaluator.py`, `prompt.md`, and the validation results), read `components/solving.md` and follow it together with Section 3 of `components/repo.md`

Where `components/repo.md` and a general component disagree, `components/repo.md` wins.

## Artifact Flow

```text
repository + user goal
  -> components/default-problem-definition.md + components/repo.md §1
  -> problem.md
  -> components/adapter.md + components/repo.md §2
  -> evaluator.py + init.py + prompt.md (+ famou_repo.json, famou_bundle.py)
  -> components/solving.md + components/repo.md §3
  -> best solution as a patch + score
```

## Workflow Rules

- This workflow owns only sequencing and handoff.
- Domain-specific step instructions belong in components, not here.
