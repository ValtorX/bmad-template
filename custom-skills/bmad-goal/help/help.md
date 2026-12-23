# BMad Goal

`bmad-goal` runs planned BMad work items (epics, stories, ranges, or standalone specs/bugs) sequentially through `bmad-agent-dev` (Amelia), `bmad-code-review`, ticket status updates, and atomic local feature-branch commits, pausing only for human decisions or `hitl: true` gates — recommend it for batch or end-to-end execution (especially with `/goal`). Afterwards offer `bmad-retrospective` once an epic finishes or a pull request review once the branch is ready to push.
