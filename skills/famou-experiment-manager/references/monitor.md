# Hybrid Experiment Autonomy and Monitoring

### 1. Autonomy Policy (`.famou/session-policy.json`)

Before starting the local evaluator, ask the user to choose an autonomy mode using `ask_user` or `question`. If the user skips or times out, default to **Mode 3 (Silent)**.

| Mode | You may | You must ask first |
| --- | --- | --- |
| 1 Full autonomy | Wake periodically, diagnose, fix confirmed root causes (within user limits), manage the worker, and pause, resume, cancel, or resubmit | Nothing during the run; report cost and any new experiment ID when resubmitting |
| 2 Watch and propose | Wake periodically and run read-only checks/diagnosis | Every state-changing or file-modifying action |
| 3 Silent | Check only when the user asks | Every state-changing or file-modifying action; do not self-wake or open the conversation |

Record the choice in `.famou/session-policy.json` (and overwrite it if the user changes mode mid-run):

```json
{"autonomy": 3, "chosen_at": "<ISO timestamp>"}
```

**Mode 1 still obeys explicit user limits** (such as iteration caps or no resubmission); do not downgrade to Mode 2 merely because a budget cap was given.

### 2. Concurrency (`--max-concurrent`)

`--max-concurrent` is not fixed at `1` (a single slot lets one hung candidate block the whole run while heartbeats renew the cloud deadline). Choose concurrency based on the task's actual CPU, memory, GPU, runtime, and shared-resource constraints (for repo experiments, see `references/hybrid-submit.md#4-start-the-local-evaluator`).

### 3. Validate and Monitor

Poll status (e.g. every 30 seconds) until online validation finishes; if it fails, show details and stop. Once evolution starts, follow `.famou/session-policy.json`:

- **Mode 1:** load `famou-experiment-diagnosis` and monitor without blocking the main session. When subagents are supported, hand the periodic watch, diagnosis, and maintenance loop to a dedicated monitoring subagent (it checks, diagnoses, and handles fixes/actions itself, reporting back to notify the user when appropriate); otherwise wake yourself periodically. Run `famou-experiment-diagnosis` after completion too.
- **Mode 2:** same non-blocking watch (prefer a monitoring subagent when supported) and read-only diagnosis, reporting proposals back to ask the user before any state-changing or file-modifying action.
- **Mode 3:** answer when the user asks; do not self-wake or initiate messages.

On each check, inspect the tail of `.famou/eval_trace`, verify `.famou/evaluator.pid` is alive and only one evaluator process is running for this experiment, and review recent evaluation outcomes rather than relying only on cloud `status` or stale leaderboard history. Before treating a quiet trace as hung, check whether the evaluator child process is still actively computing (CPU/memory active) rather than idle. When anomalies appear, trace the real cause and invoke read-only `famou-experiment-diagnosis`. Do not interrupt normal slow progress (such as active training) or varied failed mutations while the baseline/evaluator remains healthy; pause or cancel only with clear evidence of a systemic blocker that continuing would harm or waste the run. Under **Mode 1**, once diagnosis confirms a fixable root cause within user limits, fix it and resume or resubmit; under **Mode 2/3**, ask first. If the evaluator or local environment has a root problem that cannot be fixed, stop retrying under Mode 1 and notify the user. Save each check round under `.famou/diagnostics/<experiment-id>/` for trend tracking.

Do not start a second evaluator worker for the same experiment.

### 4. Stop the Local Evaluator

Every terminal action (`cancel` or `delete`) must stop the cloud side first, then the local worker, so heartbeats do not lapse while the cloud still considers the run active. Confirm no evaluator process remains for this experiment and keep `.famou/eval_trace` intact:

Confirm the cloud operation succeeded before signaling anything. On the worker host, set EXPERIMENT_ID to the confirmed cloud ID and run this from the experiment directory. A PID file alone is insufficient because process IDs can be reused.

```bash
(
  : "${EXPERIMENT_ID:?missing confirmed experiment ID}"
  pid=$(cat .famou/evaluator.pid) || exit 1
  [[ "$pid" =~ ^[1-9][0-9]*$ && "$pid" != 1 ]] || exit 1
  command_line=$(ps -ww -p "$pid" -o command=) || exit 1
  awk -v id="$EXPERIMENT_ID" '
    { for (i=1; i+4<=NF; i++)
        if ((i==1 || (i==2 && $1 ~ /(^|\/)python[0-9.]*$/)) && $i ~ /(^|\/)famou-ctl$/ && $(i+1)=="evaluator" &&
            $(i+2)=="start" && $(i+3)=="--experiment-id" &&
            $(i+4)==id) found=1 }
    END { exit !found }
  ' <<< "$command_line" || exit 1
  kill -TERM "$pid" || exit 1
  sleep 2
  if kill -0 "$pid" 2>/dev/null; then exit 1; fi
  [[ "$(cat .famou/evaluator.pid)" == "$pid" ]] && rm .famou/evaluator.pid
)
```

Check for surviving workers and child processes. If identity is uncertain, the check fails, or a process remains, report incomplete cleanup and inspect the process tree before taking further action. Never force-kill a process based only on a saved PID.
