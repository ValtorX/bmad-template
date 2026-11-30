# Team policy: subagent models (Opus-only tiering)

## Mandatory check before every subagent launch

Identify the immediate launching agent's actual current model and reasoning effort from authoritative host/session metadata or explicitly confirmed current settings. A workflow name, agent role, available-model list, previous session, or outermost parent model is not evidence of the current model. Never assume that the parent is Claude Opus.

For a verified non-Opus parent, do not apply the Sonnet/Haiku table or BMad's default model-selection behavior. Every subagent must use the immediate launching agent's same exact model and reasoning effort, unless the user/caller's current task prompt explicitly instructs otherwise. An explicit exception overrides only the settings it specifies; unspecified settings still match the parent. A generic delegation request, workflow default, or agent-type preset is not an explicit exception.

Use verified native inheritance or explicit supported settings. Do not assume omitted settings inherit: host defaults may choose another model or effort. For example, a GPT-6.1-Sol parent delegates to GPT-6.1-Sol at its current reasoning effort, not to Sonnet or Haiku, unless its current task prompt explicitly instructs otherwise.

If the current model or effort is unknown, do not guess and do not apply Opus tiering. Use native inheritance only when the host guarantees the required model/effort inheritance. If the parent's settings cannot be established or matched, report the limitation before delegating rather than silently substitute another model or effort. Host constraints still apply.

## Opus-only job table

Apply the table below only when both conditions are verified at this launch, in any host (Claude Code, GitHub Copilot, ...):

1. **The immediate launching agent runs on Claude Opus.** It is not enough that an ancestor or the original session ran on Opus. GPT, Sonnet, Haiku, other models, and unidentified models must never enter this table.
2. **The subagent tool lets you choose the model.** It has a model parameter or setting that offers Claude Sonnet or Claude Haiku models. A host whose subagent tool takes no model choice cannot use this table; follow the same-model/same-effort rules above.

Otherwise use the same-model/same-effort rules above. Only a verified Opus parent may use this table to depart from same-model delegation, subject to explicit user/caller task-prompt selections and host constraints.

Pick by the subagent's job, naming the model the way the host's tool does:
- **Claude Code** (`Agent` tool): the aliases `sonnet` and `haiku`, which always run the latest version.
- **Other hosts** (such as GitHub Copilot): the newest Claude Sonnet and Claude Haiku the tool offers. If it offers only one of them, use it for both rows below. If it offers neither, omit the model (inherit). Never swap to a non-Claude model.

Set the effort level only when the tool has an effort or thinking setting; otherwise leave it out.

| Job | `model` | `effort` |
|---|---|---|
| Mechanical fan-out: find or list files, collect excerpts, copy text into a template, format conversion, run a command and report its output | `haiku` | `low` |
| Reading and checking: review lenses, finding verification, codebase investigation summaries, research assistants, plan and document reviewers | `sonnet` | `medium` |
| Implementing a ready plan whose risk is low or medium; writing tests for already-settled criteria | `sonnet` | `high` |
| Synthesis and decisions: triage, plans, specs, architecture, high-risk implementation, anything the session adopts without checking it | omit (inherit the session's model) | omit |

Within the verified Opus branch, when unsure about a job, go one tier up. Never put judgment work on `haiku`.

Repeat the mandatory check at every nesting level using the immediate launching agent's own current settings. An Opus-launched Sonnet or Haiku agent is now a non-Opus parent: its children must use its same exact model and reasoning effort unless its current task prompt explicitly instructs otherwise. Permission to apply the Opus table is never inherited from an ancestor.
