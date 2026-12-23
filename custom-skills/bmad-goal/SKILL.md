---
name: bmad-goal
description: 'Drive planned BMad work items to verified local commits. Use when the user asks to "run epic", "execute stories", "run this story range", "batch these specs or bugs", or invokes bmad-goal with an epic, story, range, or spec/bug list. Not for interactive single-item builds without per-item review and local commits (bmad-agent-dev).'
---
# BMad Goal

Drive planned BMad work items to verified local commits on the current feature branch for review before pushing: one atomic, attribution-free commit per item, all checks green after review fixes, tracked status updated in the same commit, and never commit on a protected branch or push.

Customize `protected_branches`, `build_review`, `persistent_facts`, `activation_steps_*`, or `on_complete` via `bmad-customize` (put project-specific overrides in `_bmad/custom/project/bmad-goal.toml` and re-run `bmad-sync`).

## Preparation

Read `{project-root}/AGENTS.md` when present for repo build, architecture, and commit rules, and forward the user's target to:

```bash
uv run "{skill-root}/scripts/resolve_targets.py" --project-root "{project-root}" "<target>"
```

Stop and report if `setup_required` is `true` (offer BMad setup via `bmad`) or `ok` is `false` (protected branch, invalid target, or `unmet_prerequisites`). When `core.active_initiative` is unset, `resolve_targets.py` mirrors BMad v7.2.1 `tickets.py`'s automatic sole-container fallback when `{output_folder}` holds exactly one top-level `program-*`, `initiative-*`, or `epic-*` container. It also resolves v7.2.0 story/entry `context`, `okrs`, `invariants`, and `covers` lists onto each queued item (defaulting to `[]` when absent on legacy or inline items and halting with a clear error if a queued item has a malformed list field).

Next, run `workflow.activation_steps_prepend` and load `workflow.persistent_facts` (`file:<path>` from `{project-root}`). Stop before editing if `git.dirty_files` has unexpected changes that could mix into the first commit, `git.branch` clearly names another epic than `queue` (confirm first), or `queue` is empty (list `skipped`). If the dirty files belong to an item an earlier run built but did not commit (its record says `built`, and a ticket is then in `skipped`), name that item and ask the user to let you finish its steps 2 to 4 before the queue starts. Once clear, run `workflow.activation_steps_append`.

## Per-item loop

For each item in `queue`, in order. The item's **record** is the `*-result.md` file Amelia writes, or the legacy `*-plan.md` she updates instead:

1. **Build.** Invoke `bmad-agent-dev` to build this one item, with `--set workflow.commit=none` and `--set workflow.review=<level>`, where `<level>` is the `workflow.build_review` value that `resolve_targets.py` printed (default `low`), passing `ref`, `epic_file`, `story_file` or `spec_file`, `verify`, `companions`, and any non-empty story-level `covers`, `context`, `okrs`, and `invariants`. Verify `verify` (or the spec) and `AGENTS.md` checks. If the item ends blocked (Amelia says so, or its record has `status: blocked`) or waits on a question about this item that only the user can answer, stop the run here: do not review, mark, or commit the item, and report the reason and any uncommitted files. A closing question about a separate issue does not stop the run: finish the item and put the question in the closing report.
2. **Review and fix.** Invoke `bmad-code-review` on the uncommitted diff. Fix actionable findings and re-run all applicable checks until green. When the review ends with its next-steps menu, take `Done` without asking and continue with step 3; its questions about findings still go to the user.
3. **Update status.** Use `done` if `hitl` is `false` or `built` if `hitl` is `true` (leaving it in `review`). Set it here even if the review already changed it, so an `hitl` item never stays `done`:
   - When `mark_args` is non-null: `uv run "{project-root}/_bmad/method/scripts/tickets.py" --project-root "{project-root}" mark <mark_args...> <status>`.
   - When `mark_args` is `null`, run this for the item's record first and then for `spec_file` (if it has YAML frontmatter), so both hold the same status and a failure never hides the item from a rerun: `uv run "{skill-root}/scripts/resolve_targets.py" --project-root "{project-root}" --mark-spec "<file>" --status <status>`.
4. **Commit locally.** Make exactly one commit for the item in the project repository. Stage only its changed code, tests, spec, and record by explicit path so unrelated or untracked files stay out, and use a concise, factual message. When the project repository ignores the record or spec, never force-add it: if its folder is a Git repository of its own, commit it there on its current branch with the same message (`protected_branches` covers the project repository only); otherwise leave it uncommitted and say so in the closing report. If a status write or a commit fails, stop and report exactly what is left; on resume, finish only that, without a second project commit.
5. **Check human gate.** If `hitl` is `true`, stop after committing and report the human verification steps needed before resuming.

## When to stop

Halt and ask the user — rather than guessing or bypassing checks — on spec or design ambiguity not settled by the epic, spec, or companions, a missing local prerequisite, or a failing check or review blocker you cannot safely fix.

## Closing

When all queued items finish cleanly, run any `workflow.on_complete` instruction. Close every run (completed or paused) with skipped items, committed items with commit hashes, open questions about separate issues, and the user's next action. If the run stopped on an item that is already marked `built` but not committed, say that its review, status, and commit (steps 2 to 4) must be finished before a rerun: a rerun skips a ticket marked `built`, and builds a standalone spec again when only its result file says `built`.
