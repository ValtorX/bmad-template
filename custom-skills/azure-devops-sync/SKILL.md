---
name: azure-devops-sync
description: Discover and sync BMad epics, standalone plans and specs, forged briefs, and backlog stories/bugs with Human Touch Hours Story Points to Azure DevOps under explicitly confirmed parent work item(s), recording ADO metadata back in local frontmatter.
---

# Azure DevOps Work Item Sync

Use this skill when the user asks to discover unsynced BMad work items or sync BMad stories,
standalone plans, forged briefs, backlog stories/bugs, or estimates to Azure DevOps.
The bundled sync utility is
[`scripts/sync_stories_to_ado.py`](scripts/sync_stories_to_ado.py).

## Non-negotiable safety rules

- Start with `--discover` (zero network calls, zero disk writes) to show the user every unsynced
  BMad item grouped by category (`epic-N`, `standalone`, `standalone-bugs`, `forged`,
  `backlog-stories`, `backlog-bugs`) and its inferred ADO work item type (`Bug` or `User Story`).
- Always use the parent ID(s) supplied or confirmed in the current request (`--parent-id` for one
  shared parent, or `--parent-map group=ID,item=ID` per group/item). The utility has no default
  parent ID and refuses to run if any selected group or item lacks a confirmed parent.
- Reconcile with a live `--dry-run` before writing. Confirm every printed parent ID, parent title,
  project, work item type (`Bug` vs `User Story`), resolved create-time assignee/sprint/area path,
  and planned metadata write-back.
- Sign in with `az login` first: the utility's default `--auth auto` uses that Entra token (read
  with `az account get-access-token`, never printed) and needs no PAT. Use `--auth entra` to
  require it. Only when `az` is missing or not signed in does it fall back to a PAT (`--auth pat`
  forces one).
- Never pass a PAT on the command line, print it, or store it in a file. For the fallback, set
  `AZDO_PAT` in the process environment, or store it as a generic Windows Credential Manager entry
  and pass its non-secret target name with `--credential-target`.
- When creating work items with a full sync, pass `--points-default 0.5` unless an item-specific
  estimate or points file is intentionally supplied. This fallback applies the default at creation
  time; explicit estimates still take precedence.
- Use `--points-only` when the user only asks to estimate or change Story Points. This mode
  refuses to create missing children and patches only the points field.
- Never write local record files during `--discover`, `--dry-run`, `--print-html`, or
  `--list-paths`. On live runs, metadata write-back records `ado_work_item_id`, `ado_url`, and
  `ado_parent_id` atomically in YAML frontmatter (pass `--no-write-metadata` to opt out).
- Do not stage or commit changes automatically.

## Project & Azure DevOps auto-detection

When run from inside a project repository:
- `--project-root` defaults to the nearest ancestor containing `_bmad/` (or `.git`, or cwd).
- `--store` defaults to `<project-root>/_bmad-output`.
- `--org-url` and `--project` are auto-detected from `git remote get-url origin` when it points to
  Azure DevOps (`https://dev.azure.com/{org}/{project}/_git/{repo}` or
  `https://{org}.visualstudio.com/{project}/_git/{repo}`). Pass `--org-url` / `--project`
  explicitly whenever auto-detection does not match the target ADO project.
- `--credential-target` defaults to `<project>-AzureDevOps` (or `AzureDevOps` if no project is set).

## Source discovery & grouping

The utility reads the BMad v7 ticket tree under `_bmad-output/` (`--store` to point elsewhere).
`--epic` is optional; default discovery (`--discover` or unified sync) scans all four sources and
defaults to items missing `ado_work_item_id` in YAML frontmatter (`--include-synced` shows synced
items too; `--unsynced-only` forces unsynced filtering):

1. **Epics (`epic-N`):** `[[epic]]` tables in `_bmad-output/initiative-*/tickets/tickets.toml`
   (pass `--initiative <folder>` if an id appears in two initiatives) and `[[entry]]` tables in
   `<epic folder>/tickets/tickets.toml`, enriched by matching leaf, `*-plan.md`, and
   `*-result.md` files (a result or plan `status` is authoritative; entries with none of these
   files use `title`, `description`, and `verify`, and skip markdown metadata write-back cleanly).
   Preserves `Story N.x — Title` titles,
   `epic-N` / `story-N.x` tags, lettered IDs (`16.17b`, `10.p1`, `12.11p`), and `## Prior builds`
   supplement merging.
2. **Standalone plans and specs (`standalone`, `standalone-bugs`):** `initiative-*/plan-*.md` and
   `initiative-*/spec-*.md`, and (when `--initiative` is omitted) the same names at the output root
   (`_bmad-output/plan-*.md`, `_bmad-output/spec-*.md`). `spec-<slug>.md` is item `<slug>`.
   `plan-<slug>.md` and `spec-<slug>.md` in one folder make one item: the plan supplies the content,
   the state comes from `plan-<slug>-result.md` or else `spec-<slug>-result.md`, and `ado_*` keys
   the plan lacks are read from the spec. `--file` with any of these selects that item.
   Plans with `type: bugfix` / `type: bug` or `bug-*` naming group into `standalone-bugs`; all
   other plans group into `standalone`.
3. **Unplanned forged briefs (`forged`):** `initiative-*/forge-<slug>/forge-<slug>.md` and (when
   `--initiative` is omitted) v7.2.0 root-level `_bmad-output/forge-<slug>/forge-<slug>.md`.
   Excluded from default discovery when `plan-<slug>*.md` or `spec-<slug>*.md` already exists at
   the same level so planned work is not duplicated (still selectable explicitly via `--file`).
4. **Backlog stories & bugs (`backlog-stories`, `backlog-bugs`):** `_bmad-output/backlog/*.md`.
   `<stem>.md`, `<stem>-plan.md`, and `<stem>-result.md` make a single work item. `<stem>-plan.md`
   is primary when it exists, otherwise `<stem>.md`.

### Result files (`*-result.md`)

BMad v7.3.0 builds record their work in `*-result.md`. A result file is the receipt of a ticket,
never a second item, when its `type` is not `story`, `spike`, or `bug` and it either names a known
ticket in `ticket` (epic folders) or has a matching `<stem>.md` beside it (backlog, `spec-*`,
`plan-*`, `forge-*`). Any other `*-result.md` is judged by its own name like any other file.

- **State** comes from the result's `status`. A result without one leaves the ticket's status.
  A result also wins over a legacy plan's status.
- **Content** (title, description, acceptance criteria, `Synced from` source) comes from the
  ticket, or from its legacy `*-plan.md`. An entry with no leaf file uses the entry's `title`,
  `description`, and `verify`, unless the result holds its own Intent or Requirements.
- **Metadata:** `ado_*` keys are read from the primary file first, then the result, and written back
  to the primary file, so an item synced before its build keeps its work item. The primary file is
  the legacy `*-plan.md` when one exists, otherwise the ticket. Keys missing from a backlog plan are
  also read from `<stem>.md`; for an epic entry with a plan, the leaf ticket is not read. An entry
  with neither plan nor leaf file records them in the result.
- `--file` accepts the ticket, the result, or both, and selects the same single item as discovery.

Both v7.0/v7.1 sections (`## Story` / `## Intent`, `## Acceptance Criteria`, `## Tasks & Acceptance`)
and v7.2.0 sections (`## Description`, EARS `## Requirements` with optional `## Verification` GFM
pipe tables, and optional `## Invariants & Boundaries`) are rendered cleanly into Azure DevOps HTML
without altering v7.0/v7.1 sync digests.

Optional selection filters:
- `--epic N` — focus on epic `N` (backwards-compatible: includes synced stories on sync unless
  `--unsynced-only` is passed).
- `--group <name>` — filter to one or more groups (comma-separated or repeatable).
- `--file <path>` — select explicit markdown file(s), even if already synced or a superseded
  `forge-*.md` brief.
- `--only <list>` — comma-separated story numbers/ranges (`2,4,11-16,17a`) or item slugs.

### Work item type mapping, parent field inheritance & metadata write-back

- **Work item types:** Default `--work-item-type auto` creates `"Bug"` for `type: bugfix` /
  `type: bug` / `bug-*` records and `"User Story"` for all other items. Pass an explicit
  `--work-item-type "User Story"` (or `"Bug"`) to override all selected items.
- **Parent field inheritance (creation defaults):** When creating new child work items,
  `System.AssignedTo`, `System.IterationPath` (sprint), and `System.AreaPath` automatically
  inherit from each item's confirmed parent work item whenever `--assigned-to`,
  `--iteration-path`, or `--area-path` is omitted (missing, blank, or inactive parent assignees
  are omitted rather than sent; for cross-project parents, only `System.AssignedTo` inherits
  while project-scoped area and iteration paths are skipped unless explicitly passed). Passing
  `--assigned-to`, `--iteration-path`, or `--area-path` explicitly overrides the parent value on
  creation and applies on update. On subsequent re-syncs with those flags omitted, existing work
  items' assignee, sprint, and area path are never overwritten, and items created via default
  inheritance with no content changes still report `unchanged`.
- **Metadata write-back:** On live runs (unless `--no-write-metadata`), the utility atomically
  writes `ado_work_item_id`, `ado_url`, and `ado_parent_id` into each synced markdown file's YAML
  frontmatter (prepending clean frontmatter if absent; preserving UTF-8 BOM, CRLF/LF endings,
  existing keys, and the body/`<frozen-after-approval>` byte-for-byte). Writing `ado_*` keys does
  not change the `bmad-sync-<hash>` digest.
- **Backfill & direct matching:** If a local record lacks `ado_work_item_id` but a matching child
  already exists under the parent (`story-N.x` or `bmad-item-<slug>` tag), live sync matches it
  without creating a duplicate and backfills its frontmatter metadata. Subsequent runs with
  `--include-synced` or `--file` match directly via `ado_work_item_id`.

## Human Touch Hours and Story Points

The current estimation convention measures active human involvement in an AI-assisted BMAD
workflow, not elapsed wall time, AI runtime, or claimed historical time.

Start with the prior build-and-normal-test baseline and apply:

- `0.20x` for ADR/documentation-only work
- `0.30x` for standard implementation work
- `0.40x` for external integrations, cross-repository changes, deployment evidence, or high-risk
  operational work

Store the resulting touch hours in `_bmad-output/ops/epic-N-estimates.txt`. Keep the prior
baseline and ratio in an inline comment, and replace the estimate with observed touch time when
it becomes available. The current conversion bands are:

| Human Touch Hours | Story Points |
|---:|---:|
| `<= 6h` | 1 |
| `<= 12h` | 2 |
| `<= 18h` | 3 |
| `<= 30h` | 5 |

Anything above 30 hours should trigger story splitting rather than an 8+ point value under this
team scale. If the team intentionally changes the bands, document that change in the estimate
file and apply it consistently to later epics.

When Azure DevOps stories do not have a story-specific estimate, use `--points-default 0.5`
for the full creation sync and omit `--points-file`. This fixed ADO value is separate from the
human-touch-hour estimates retained for planning and calibration. A `--points-file`, inline
`--points`, or estimate embedded in the story takes precedence over the default.

## Standard workflow

Run commands from the repository root with `uv`:

```powershell
$script = ".agents\skills\azure-devops-sync\scripts\sync_stories_to_ado.py"

# 1. Discover unsynced BMad items grouped cleanly (zero network calls, zero disk writes).
uv run --no-project python $script --discover
# Machine-readable variant:
uv run --no-project python $script --discover --json

# 2. Ask the user to confirm the target ADO parent work item ID(s) per group or item,
#    then preview against live ADO without writing to ADO or local files.
uv run --no-project python $script `
  --group standalone,standalone-bugs `
  --parent-map "standalone=<ID1>,standalone-bugs=<ID2>" `
  --points-default 0.5 --dry-run

# 3. Apply the sync (creates/updates Bug & User Story items and records ado_* frontmatter).
uv run --no-project python $script `
  --group standalone,standalone-bugs `
  --parent-map "standalone=<ID1>,standalone-bugs=<ID2>" `
  --points-default 0.5

# 4. Sync a single explicit file (works even if already synced or a superseded forge brief).
uv run --no-project python $script `
  --file _bmad-output\initiative-<slug>\plan-<name>.md `
  --parent-id <ID> --points-default 0.5 --dry-run

# 5. Backwards-compatible epic sync (preserves Story N.x titles, tags, --only, --points-only).
$epic   = 1
$parent = 0   # confirmed ADO parent work item id
uv run --no-project python $script `
  --epic $epic --parent-id $parent `
  --points-default 0.5 --dry-run

# 6. Points-only preview and apply on existing children.
uv run --no-project python $script `
  --epic $epic --parent-id $parent `
  --points-default 0.5 --points-only --dry-run

uv run --no-project python $script `
  --epic $epic --parent-id $parent `
  --points-default 0.5 --points-only

# 7. Verify idempotence: expect unchanged=N and zero metadata writes.
uv run --no-project python $script `
  --group standalone --include-synced `
  --parent-id <ID1> --points-default 0.5 --dry-run
```

For a full content sync, omit `--points-only` only when the user wants descriptions,
acceptance criteria, state, and tags reconciled as well. The default points field is
`Microsoft.VSTS.Scheduling.StoryPoints`; use
`--points-field Microsoft.VSTS.Scheduling.Effort` for a Scrum process.

## Verification checklist

- `--discover` listed the expected unsynced groups and inferred `Bug` / `User Story` types with
  zero network calls.
- The live `--dry-run` printed every confirmed parent ID, parent title, project, work item type,
  resolved assignee/sprint/area path for created items, and planned metadata write without
  modifying local files.
- Supplemental specs, paired backlog files (`<stem>.md` + `<stem>-plan.md` /
  `<stem>-result.md`), result files, and superseded `forge-*.md` briefs did not produce duplicate
  work items.
- Live apply recorded `ado_work_item_id`, `ado_url`, and `ado_parent_id` in local YAML
  frontmatter without altering `<frozen-after-approval>` or file line endings.
- A follow-up dry-run with `--include-synced` (or `--epic N`) reports `unchanged` for every item
  and zero pending metadata updates.
- `git diff --check` passes and no generated `__pycache__` directory remains.
