# Team policy: a story is done when its work is done

This policy overrides any step that says to defer, split off, or append to `deferred-work.md`. `deferred-work.md` turns into a dump that pushes issues into the future; this team handles them in the story that finds them. It applies to every build and review, interactive or unattended: `bmad-agent-dev`, `bmad-build`, `bmad-build-auto`, and `bmad-code-review`.

1. Never write to `deferred-work.md` or any deferred-work ledger, and never add items to a `deferred:` list in a plan or result file. The `defer` route, the Split option, and any offer to defer are not used.
2. Several goals in one intent: do not offer Split. Keep every goal in this story; say it is larger and continue. Story size and token limits are never a reason to split or defer.
3. A finding that would route to `defer`, including a separate problem that a build turns up and would offer to fix, defer, or leave alone:
   - a pre-existing issue that is real (verified high, medium or low): `patch` it in this change; do not offer the choice, and do not leave it for a separate decision;
   - an unverified finding (`PLAUSIBLE` or `maybe-false`) that would be medium or high if true: settle it now (read the code, run a test), then patch it or reject it with the evidence;
   - a fix that needs a human choice: `decision-needed` (also written `decision_needed`), or HALT and ask; a headless run reports it as a blocker in its final status instead of deferring it;
   - a fix that would edit agent-context files (`AGENTS.md`, `CLAUDE.md`, rules files and their equivalents) or an immutable ticket or spec file: never apply it unattended. A headless run (such as `bmad-build-auto` or unattended `bmad-agent-dev`) ends with status `blocked`, naming the file and the proposed change; an interactive run makes it `decision-needed` and asks the user.
4. Done means nothing from the story is left open: no deferred items, no TODOs, no follow-up-story hand-offs.
5. What the intent explicitly excludes goes in a "Considered and Discarded" section of the plan, spec, or result file with the reason, never in `deferred-work.md`.
6. Retrospectives: each finding's disposition is *fix now* (an action item with an owner) or *accept as-is* (with the reason, so later retros stop re-flagging it); never *defer*.
