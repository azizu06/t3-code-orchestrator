# Parallel planning with `agent-plan`

`agent-route` picks one model for one task. `agent-plan` splits a brief into pieces that run at the same time and picks a model for each. It is opt-in: nothing in this repository calls it for you.

| Layer | What it does | File |
| --- | --- | --- |
| Planner | One model call with no tools. It returns JSON and exits. | `planner.py`, `data/plan.schema.json` |
| Rule checker | Code that rejects, delays or re-ranks the plan. It never adds permission. | `plan_rules.py`, `plan_seats.py`, `plan_capacity.py`, `data/planner.json` |

```sh
agent-plan plan brief.md --dir ~/code/project   # plan and check; launches nothing
agent-plan next <run>                           # launch calls for every ready piece
agent-plan done <run> T1 --result pass          # record a result, then the next calls
agent-plan show <run>
agent-plan models                               # live models, prices, scores, our results
agent-plan learn                                # import finished T3 tasks into the results log
```

`next` prints exact T3 `delegate_task` arguments, or a `plan-worker` command for a plan T3 cannot launch. The calling agent sends them all in one turn and stays the owner. `next` marks those pieces as running, and each call has a fixed `clientRequestId`, so sending it twice starts one worker.

## When the planner is skipped

- A brief of 80 words or fewer with no list of parts, or `--single`, goes straight to model choice.
- `--split plan.json` takes your own split. The checker validates it and fills in models. Required fields per piece: `id`, `title`, `task`, `kind`, `difficulty`, `writes`, `after`, `verify`.
- A brief longer than `brief_chars` is refused. Send a compact brief, never a whole thread.

## What the checker enforces

- **One writer.** Two pieces that write one file, or a folder and a file in it, run in sequence. This also covers one browser tab and pieces of other active runs.
- **Waits need a cause.** Allowed causes are the same file, the same tab, a named result, and review before a release. A same-file or same-tab wait without a shared file or tab is dropped.
- **Splits must pay.** A split that would not finish sooner, counting 2 minutes to start and check each piece, becomes one piece.
- **Approvals.** A piece that sends, submits, posts, publishes, spends, deletes, merges or deploys is held unless the brief contains the approving words in quotation marks. Clear a hold later with `agent-plan approve <run> T1 --action delete --quote "<exact words>"`.
- **Plans.** Each plan runs only its own vendor. Devin runs any vendor. Desktop and form work runs only on the plans in `host_only`.
- **Quota.** Every `next` reads `quota-axi` again. Spent, stale, ended and nearly spent plans are skipped, so a plan that returns early is used on the next call. Work is spread by `spendPriority`, which favors quota that would go unused before its reset.
- **Capacity.** Launches stop below 25% free memory or when a plan's slots are full.
- **Models.** Only the newest version in each line, with a cited score that reaches the difficulty, within a cost cap. The planner's pick stays when it passes. A model that failed or refused at least 15% of recent similar work loses to others.
- **Review.** Hard pieces, and pieces without a direct check, go to a reviewer from another model family.

A failed piece is retried on another model, up to three attempts. A worker that reports its piece is much larger than described (`--result bigger`) gets that piece split once more, inside the same files.

If no planner answers with a valid plan inside `planner_seconds`, the whole brief goes to the plan `agent-route` ranks first.

## Settings

Defaults are in `data/planner.json`. Put only your changes in `~/.config/t3-orchestrator/planner.json`. Planning through Devin needs `devin_planner_dir`, a folder you have already trusted in Devin. An empty one is best. The call uses a temporary Devin config that denies every tool.

`planners` is an ordered list. The first entry with quota runs, so its order is your preference.

## Model table

`agent-plan models` rebuilds once a day from T3's `orchestrator_capabilities` and `devin models`. Prices are the list prices Devin prints. Devin's docs say [quota use can differ from those rates](https://docs.devin.ai/desktop/models) and that [free models do not count against quota](https://docs.devin.ai/desktop/accounts/quota). Scores come from `data/model-evidence.json`, which names each source and the day it was read. A model with no cited score is listed and never picked.

The results log is `~/.local/state/t3-orchestrator/model-outcomes.jsonl`. `completed` means a worker finished. `pass` means its result was checked.
