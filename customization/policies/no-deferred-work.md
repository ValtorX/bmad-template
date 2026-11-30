# Team policy: a story is done when its work is done

This policy overrides any step that says to defer, split off, or append to `deferred-work.md`. `deferred-work.md` turns into a dump that pushes issues into the future; this team handles them in the story that finds them.

1. Never write to `deferred-work.md` or any deferred-work ledger, and never add items to a plan's `deferred:` list. The `defer` route and the Split option are not used.
2. Several goals in one intent: do not offer Split. Keep every goal in this story; say it is larger and continue. Story size and token limits are never a reason to split or defer.
3. A review finding that would route to `defer`:
   - a pre-existing issue that is real (verified high, medium or low): `patch` it in this change;
   - an unverified (`maybe-false`) finding that would be medium or high if true: settle it now (read the code, run a test), then patch it or reject it with the evidence;
   - a fix that needs a human choice: `decision_needed`, or HALT and ask; a headless run reports it as a blocker in its final status instead of deferring it;
   - a fix that would edit agent-context files (`AGENTS.md`, `CLAUDE.md`, rules files and their equivalents): never apply it unattended. A headless run (such as `bmad-build-auto`) ends with status `blocked`, naming the file and the proposed change; an interactive run makes it `decision_needed` and asks the user.
4. Done means nothing from the story is left open: no deferred items, no TODOs, no follow-up-story hand-offs.
5. What the intent explicitly excludes goes in the plan's or spec's "Considered and Discarded" section with the reason, never in `deferred-work.md`.
6. Retrospectives: each finding's disposition is *fix now* (an action item with an owner) or *accept as-is* (with the reason, so later retros stop re-flagging it); never *defer*.
