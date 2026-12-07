---
name: bmad-goal
description: 'Drive planned BMad work items to verified local commits. Use when the user asks to "run epic", "execute stories", "run this story range", "batch these specs or bugs", or invokes bmad-goal with an epic, story, range, or spec/bug list. Not for interactive single-item builds without per-item review and local commits (bmad-build).'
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

Next, run `workflow.activation_steps_prepend` and load `workflow.persistent_facts` (`file:<path>` from `{project-root}`). Stop before editing if `git.dirty_files` has unexpected changes that could mix into the first commit, `git.branch` clearly names another epic than `queue` (confirm first), or `queue` is empty (list `skipped`). Once clear, run `workflow.activation_steps_append`.

## Per-item loop

For each item in `queue`, in order:

1. **Build.** Invoke `bmad-build` with `--set workflow.review=<workflow.build_review>` (default `quick`) and without committing, passing `ref`, `epic_file`, `story_file` or `spec_file`, `verify`, `companions`, and any non-empty story-level `covers`, `context`, `okrs`, and `invariants`. Verify `verify` (or the spec) and `AGENTS.md` checks.
2. **Review and fix.** Invoke `bmad-code-review` on the uncommitted diff. Fix actionable findings and re-run all applicable checks until green.
3. **Update status.** Use `done` if `hitl` is `false` or `built` if `hitl` is `true` (leaving it in `review`):
   - When `mark_args` is non-null: `uv run "{project-root}/_bmad/method/scripts/tickets.py" --project-root "{project-root}" mark <mark_args...> <status>`.
   - When `mark_args` is `null` and `spec_file` has YAML frontmatter: `uv run "{skill-root}/scripts/resolve_targets.py" --project-root "{project-root}" --mark-spec "<spec_file>" --status <status>`.
4. **Commit locally.** Stage only this item's changed code, tests, and plan/spec files by explicit path so unrelated or untracked files stay out, and commit with a concise, factual message.
5. **Check human gate.** If `hitl` is `true`, stop after committing and report the human verification steps needed before resuming.

## When to stop

Halt and ask the user — rather than guessing or bypassing checks — on spec or design ambiguity not settled by the epic, spec, or companions, a missing local prerequisite, or a failing check or review blocker you cannot safely fix.

## Closing

When all queued items finish cleanly, run any `workflow.on_complete` instruction. Close every run (completed or paused) with skipped items, committed items with commit hashes, and the user's next action.
