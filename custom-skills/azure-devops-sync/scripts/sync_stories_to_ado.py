#!/usr/bin/env python3
"""
Sync BMad work items (epic stories, standalone plans, forged briefs, and backlog items)
into Azure DevOps as child work items, and record ADO metadata back into local frontmatter.

Source of truth: the BMad v7 ticket tree under the store (default `_bmad-output/`).
  - Epic stories: `[[epic]]` in `initiative-*/tickets/tickets.toml` and `[[entry]]` tables
    in `<epic folder>/tickets/tickets.toml`, enriched by matching leaf, `*-plan.md`, and
    `*-result.md` files.
  - Standalone plans and specs: `initiative-*/plan-*.md` and `spec-*.md`, and (when `--initiative`
    is omitted) the same names directly under the store (grouped into `standalone` /
    `standalone-bugs`). `plan-<slug>.md` and `spec-<slug>.md` in one folder make one item, with
    the plan primary.
  - Unplanned forged briefs: `initiative-*/forge-<slug>/forge-<slug>.md` and (when `--initiative`
    is omitted) root-level `forge-<slug>/forge-<slug>.md` when no `plan-<slug>*.md` or
    `spec-<slug>*.md` exists at the same level (grouped into `forged`).
  - Backlog items: `backlog/*.md`, pairing `<stem>.md`, `<stem>-plan.md`, and `<stem>-result.md`
    into one item (grouped into `backlog-stories` / `backlog-bugs`).

Result files (`*-result.md`): a result file is the receipt of a ticket, not an item of its own,
when its `type` is not `story`, `spike`, or `bug` and it either names a known ticket in `ticket`
(epic folders) or has a matching `<stem>.md` beside it (backlog, `spec-*`, `plan-*`, `forge-*`).
The receipt sets the state. The ticket (or its `*-plan.md`, when one exists) stays the primary
file, so the description, acceptance criteria, source, and metadata write-back path do not change
when a receipt appears. `ado_*` keys are read from the primary file first, then the receipt.

Default discovery (`--discover` or sync without `--epic`/`--file`) finds items whose local
record is missing `ado_work_item_id` in YAML frontmatter, grouped logically so the user can
confirm parent work item ID(s) per group or item (`--parent-id` / `--parent-map`).

The sync is idempotent. Each created work item is tagged `bmad-sync-<hash>` where the
hash covers the rendered title/description/AC/state (unaffected by local `ado_*` metadata).
On live runs, `ado_work_item_id`, `ado_url`, and `ado_parent_id` are atomically written back
to each synced markdown file's YAML frontmatter (pass `--no-write-metadata` to skip).

Authentication (`--auth auto|entra|pat`, default `auto`): the signed-in Azure CLI account comes
first, via `az account get-access-token` (an Entra bearer token, never printed). When `az` is
missing or not signed in, `auto` falls back to a PAT. The PAT is read from an environment variable
or, on Windows, a generic Windows Credential Manager entry (never from argv, so it cannot leak
into shell history, `ps` output, or CI logs). `--auth entra` and `--auth pat` allow one method only.

Usage
-----
    az login                                      # preferred: no secret to create or store

    $env:AZDO_PAT = "<pat>"                       # fallback, PowerShell
    export AZDO_PAT="<pat>"                       # fallback, bash

    python sync_stories_to_ado.py --discover
    python sync_stories_to_ado.py --discover --json
    python sync_stories_to_ado.py --group standalone,standalone-bugs \\
        --parent-map standalone=4000,standalone-bugs=4001 --dry-run
    python sync_stories_to_ado.py --file _bmad-output/initiative-example/plan-example.md \\
        --parent-id 4000 --dry-run
    python sync_stories_to_ado.py --epic 16 --parent-id 34258 \\
        --points-default 0.5 --dry-run

Requires Python 3.11+ (tomllib). Standard library only — no pip install needed.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import email.utils
import hashlib
import html
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

# --------------------------------------------------------------------------------------
# Defaults (auto-detected from git remote / project root; override on the command line)
# --------------------------------------------------------------------------------------

sys.dont_write_bytecode = True

DEFAULT_ORG_URL = ""
DEFAULT_PROJECT = ""
DEFAULT_WORK_ITEM_TYPE = "User Story"
DEFAULT_WORK_ITEM_TYPE_ARG = "auto"
DEFAULT_PAT_ENV = "AZDO_PAT"
DEFAULT_CREDENTIAL_TARGET = "AzureDevOps"
AZURE_DEVOPS_RESOURCE_ID = "499b84ac-1321-427f-aa17-267ca6975798"  # Entra application id of Azure DevOps
API_VERSION = "7.1"


def find_project_root(start: Path | None = None) -> Path:
    """Nearest ancestor holding `_bmad/`, falling back to nearest `.git`, then `start`."""
    current = (start or Path.cwd()).resolve()
    git_root: Path | None = None
    while True:
        if (current / "_bmad").is_dir():
            return current
        if git_root is None and (current / ".git").exists():
            git_root = current
        if current.parent == current:
            return git_root or (start or Path.cwd()).resolve()
        current = current.parent


def resolve_default_store(project_root: Path) -> Path:
    """Resolve core.output_folder from BMad config layers, falling back to <project_root>/_bmad-output."""
    candidates = (
        project_root / "_bmad" / "custom" / "config.user.toml",
        project_root / "_bmad" / "custom" / "config.toml",
        project_root / "_bmad" / "config.toml",
    )
    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            data = tomllib.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        core = data.get("core")
        if isinstance(core, dict):
            raw = core.get("output_folder")
            if isinstance(raw, str) and raw.strip():
                resolved_str = raw.strip().replace("{project-root}", str(project_root))
                p = Path(resolved_str)
                return p.resolve() if p.is_absolute() else (project_root / p).resolve()
    return project_root / "_bmad-output"


def _parse_retry_after(headers: Any, default_delay: float) -> float:
    """Parse numeric seconds or HTTP-date Retry-After header safely, clamped to >= 0."""
    if headers is None:
        return default_delay
    raw = headers.get("Retry-After")
    if not raw:
        return default_delay
    raw_str = str(raw).strip()
    if not raw_str:
        return default_delay
    try:
        return max(0.0, float(raw_str))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        return max(0.0, (dt - now).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return default_delay


def parse_ado_remote_url(remote_url: str) -> tuple[str | None, str | None]:
    """Extract (org_url, project) from an Azure DevOps git remote URL."""
    url = remote_url.strip()
    if not url:
        return None, None

    # SSH: git@ssh.dev.azure.com:v3/{org}/{project}/{repo}
    ssh_match = re.match(
        r"^(?:ssh://)?[^@]+@ssh\.dev\.azure\.com(?::22)?[:/]v3/([^/]+)/([^/]+)/",
        url,
        re.IGNORECASE,
    )
    if ssh_match:
        org = urllib.parse.unquote(ssh_match.group(1))
        project = urllib.parse.unquote(ssh_match.group(2))
        return f"https://dev.azure.com/{org}", project

    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/") if p]

    # HTTPS: https://dev.azure.com/{org}/{project}/_git/{repo}
    #    or: https://dev.azure.com/{org}/_git/{project} (shorthand when repo == project)
    if host == "dev.azure.com" and "_git" in parts:
        git_idx = parts.index("_git")
        if git_idx >= 2:
            org = parts[0]
            project = parts[1]
            return f"https://dev.azure.com/{org}", project
        if git_idx == 1 and len(parts) > 2:
            org = parts[0]
            project = parts[2]
            return f"https://dev.azure.com/{org}", project

    # Legacy HTTPS: https://{org}.visualstudio.com/[DefaultCollection/][{project}/]_git/{repo}
    if host.endswith(".visualstudio.com") and "_git" in parts:
        git_idx = parts.index("_git")
        raw_host = parsed.netloc.rsplit("@", 1)[-1].split(":", 1)[0]
        org = raw_host.split(".", 1)[0]
        if git_idx >= 1:
            candidate = parts[git_idx - 1]
            if candidate.lower() != "defaultcollection":
                return f"https://dev.azure.com/{org}", candidate
            if len(parts) > git_idx + 1:
                return f"https://dev.azure.com/{org}", parts[git_idx + 1]
        elif git_idx == 0 and len(parts) > 1:
            return f"https://dev.azure.com/{org}", parts[1]

    return None, None


def detect_ado_from_git(project_root: Path) -> tuple[str | None, str | None]:
    """Inspect `git remote get-url origin` to infer Azure DevOps org URL and project."""
    git = shutil.which("git")
    if git is None:
        return None, None
    try:
        result = subprocess.run(
            [git, "-C", str(project_root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if result.returncode != 0:
        return None, None
    return parse_ado_remote_url(result.stdout)


REPO_ROOT = find_project_root()
DEFAULT_STORE = REPO_ROOT / "_bmad-output"
STORY_ID = r"[0-9a-z]+"  # entry ids: 3, 17b, p1, 11p
ITEM_TAG_PREFIX = "bmad-item-"

GROUP_ORDER = (
    "standalone",
    "standalone-bugs",
    "forged",
    "backlog-stories",
    "backlog-bugs",
)

FIELD_TITLE = "System.Title"
FIELD_DESCRIPTION = "System.Description"
FIELD_REPRO_STEPS = "Microsoft.VSTS.TCM.ReproSteps"
FIELD_STATE = "System.State"
FIELD_TAGS = "System.Tags"
FIELD_AREA = "System.AreaPath"
FIELD_ITERATION = "System.IterationPath"
FIELD_ASSIGNED_TO = "System.AssignedTo"
FIELD_ACCEPTANCE = "Microsoft.VSTS.Common.AcceptanceCriteria"

# BMad story status -> Azure DevOps state (Agile "User Story" / "Bug" process).
STATUS_TO_STATE = {
    "done": "Closed",
    "complete": "Closed",
    "completed": "Closed",
    "closed": "Closed",
    "released": "Closed",
    "built": "Resolved",
    "review": "Resolved",
    "in-review": "Resolved",
    "in review": "Resolved",
    "ready-for-review": "Resolved",
    "in-progress": "Active",
    "in progress": "Active",
    "inprogress": "Active",
    "wip": "Active",
    "active": "Active",
    "dev": "Active",
    "development": "Active",
    "approved": "New",
    "ready": "New",
    "ready-for-dev": "New",
    "draft": "New",
    "backlog": "New",
    "todo": "New",
    "resolved": "Resolved",
}
DEFAULT_STATE = "New"

SYNC_TAG_PREFIX = "bmad-sync-"

# Team story-point scale, calibrated on human (not AI) effort.
#   1  ->  4-6h    very small, minimal complexity
#   2  ->  6-12h   small, low complexity
#   3  -> 12-18h   medium, moderate complexity
#   5  -> 18-30h   large, high complexity
#   8+ -> must be split into smaller stories
POINT_BANDS: tuple[tuple[float, int], ...] = ((6.0, 1), (12.0, 2), (18.0, 3), (30.0, 5))
VALID_POINTS = {0.5, *(points for _, points in POINT_BANDS)}
MAX_ESTIMATE_HOURS = POINT_BANDS[-1][0]
DEFAULT_POINTS_FIELD = "Microsoft.VSTS.Scheduling.StoryPoints"  # Scrum process uses ...Scheduling.Effort

_HOURS = re.compile(r"^\s*([\d]+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\s*$", re.IGNORECASE)
_POINTS_HINT = re.compile(
    r"^\s*(?:\*\*)?(?:Story\s*Points|Estimated\s*Effort|Estimate|Effort)(?:\*\*)?\s*[:=]\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


class EstimateError(ValueError):
    """An estimate is unusable — bad format, or too large to be a single story."""


def points_from_hours(hours: float, where: str) -> int:
    if hours <= 0:
        raise EstimateError(f"{where}: estimate must be greater than zero (got {hours}h).")
    for upper, points in POINT_BANDS:
        if hours <= upper:
            return points
    raise EstimateError(
        f"{where}: {hours:g}h exceeds the {MAX_ESTIMATE_HOURS:g}h ceiling for a single story "
        "(that is an 8+) — split it into smaller stories rather than forcing a point value."
    )


def parse_points_value(raw: Any, where: str) -> int | float:
    """Accept a point value ('3') or a man-hour estimate ('14h', '20 hours')."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        text = f"{raw:g}"
    else:
        text = str(raw).strip()
    if not text:
        raise EstimateError(f"{where}: empty estimate.")

    hours_match = _HOURS.match(text)
    if hours_match:
        return points_from_hours(float(hours_match.group(1)), where)

    try:
        value = float(text)
    except ValueError:
        raise EstimateError(
            f"{where}: cannot read '{text}' as story points or hours. "
            "Use a point value (1, 2, 3, 5) or hours ('14h')."
        ) from None

    if value not in VALID_POINTS:
        allowed = ", ".join(f"{points:g}" for points in sorted(VALID_POINTS))
        if value > max(VALID_POINTS):
            raise EstimateError(
                f"{where}: {value:g} points is an 8+ — split it into smaller stories. "
                f"Allowed: {allowed}."
            )
        raise EstimateError(f"{where}: {value:g} is not on the scale. Allowed: {allowed}.")
    return int(value) if value.is_integer() else value


def _normalize_lookup_key(key: str) -> str:
    norm = key.strip().replace("\\", "/").lower()
    if norm.startswith("./"):
        norm = norm[2:]
    return norm


def parse_points_arg(spec: str) -> dict[str, str]:
    """Parse '--points 15.2=3,15.4=20h' into normalized lowercase keys."""
    mapping: dict[str, str] = {}
    for token in spec.split(","):
        token = token.strip()
        if not token:
            continue
        if "=" not in token:
            raise EstimateError(f"--points: expected 'story=value', got '{token}'.")
        key, value = token.split("=", 1)
        mapping[_normalize_lookup_key(key)] = value.strip()
    return mapping


def load_points_file(path: Path) -> dict[str, Any]:
    """Read a points map from JSON ({"15.2": 3}) or plain 'key = value' lines."""
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        mapping: dict[str, Any] = {}
        for number, line in enumerate(text.splitlines(), start=1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if "=" not in line and ":" not in line:
                raise EstimateError(f"{path}:{number}: expected 'story = value', got '{line}'.")
            separator = "=" if "=" in line else ":"
            key, value = line.split(separator, 1)
            mapping[_normalize_lookup_key(key)] = value.strip()
        return mapping
    if not isinstance(data, dict):
        raise EstimateError(f"{path}: expected a JSON object mapping story key -> points.")
    return {_normalize_lookup_key(str(key)): value for key, value in data.items()}


class AdoError(RuntimeError):
    """Azure DevOps REST call failed."""


# --------------------------------------------------------------------------------------
# Markdown -> HTML (Azure DevOps rich-text fields accept a safe HTML subset)
# --------------------------------------------------------------------------------------

_CODE_SPAN = re.compile(r"`([^`]+)`")
_LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_ITALIC = re.compile(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])")
_STRIKE = re.compile(r"~~(.+?)~~", re.DOTALL)
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^(\s*)\d+[.)]\s+(.*)$")
_HRULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_FENCE = re.compile(r"^\s*```")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")


def _split_table_row(line: str) -> list[str]:
    """Split a GFM 4.10 pipe-table row on unescaped `|` before inline parsing (`\\|` -> `|`)."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        bs = 0
        j = len(s) - 2
        while j >= 0 and s[j] == "\\":
            bs += 1
            j -= 1
        if bs % 2 == 0:
            s = s[:-1]
    cells: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\":
            bs_end = i
            while bs_end < len(s) and s[bs_end] == "\\":
                bs_end += 1
            bs_count = bs_end - i
            if bs_end < len(s) and s[bs_end] == "|":
                if bs_count % 2 == 1:
                    buf.append("\\" * (bs_count - 1))
                    buf.append("|")
                else:
                    buf.append("\\" * bs_count)
                    cells.append("".join(buf).strip())
                    buf.clear()
                i = bs_end + 1
                continue
            buf.append("\\" * bs_count)
            i = bs_end
            continue
        if ch == "|":
            cells.append("".join(buf).strip())
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _parse_table_header(header_line: str, sep_line: str) -> list[str] | None:
    """Return header cells if `header_line` + `sep_line` start a valid GFM pipe table."""
    if "|" not in header_line or "|" not in sep_line:
        return None
    if not _TABLE_SEP.match(sep_line):
        return None
    headers = _split_table_row(header_line)
    seps = _split_table_row(sep_line)
    if not headers or len(headers) != len(seps):
        return None
    return headers


def _render_inline(text: str) -> str:
    """Escape, then apply inline markdown. Code spans are masked so they stay literal."""
    spans: list[str] = []

    def _mask(match: re.Match[str]) -> str:
        spans.append(match.group(1))
        return f"\x00CODE{len(spans) - 1}\x00"

    masked = _CODE_SPAN.sub(_mask, text)
    out = html.escape(masked, quote=False)

    def _link(match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2)
        if target.startswith(("http://", "https://")):
            # `target` is already HTML-escaped with quote=False above; only escape attribute quotes.
            safe_target = target.replace('"', "&quot;").replace("'", "&#x27;")
            return f'<a href="{safe_target}">{label or target}</a>'
        # Relative repo paths are not resolvable from Azure DevOps; render as literal text.
        return f"<code>{label or target}</code>"

    out = _LINK.sub(_link, out)
    out = _STRIKE.sub(r"<s>\1</s>", out)
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    out = _ITALIC.sub(r"<em>\1</em>", out)

    for index, span in enumerate(spans):
        out = out.replace(f"\x00CODE{index}\x00", f"<code>{html.escape(span, quote=False)}</code>")
    return out


def markdown_to_html(markdown: str) -> str:
    """Convert a practical subset of markdown to the HTML Azure DevOps renders.

    Blank lines do NOT terminate a list (BMad stories use loose lists heavily); a list
    is closed only by a non-list block or end of input, so `<ol>` numbering stays
    continuous. Nested lists are emitted inside their parent `<li>`.
    """
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    parts: list[str] = []
    paragraph: list[str] = []
    # Open lists, outermost first: [indent, tag, li_open].
    stack: list[list[Any]] = []
    in_fence = False
    fence: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            parts.append("<p>" + "<br>".join(_render_inline(line) for line in paragraph) + "</p>")
            paragraph.clear()

    def pop_list() -> None:
        indent, tag, li_open = stack.pop()
        if li_open:
            parts.append("</li>")
        parts.append(f"</{tag}>")

    def close_lists() -> None:
        while stack:
            pop_list()
            if stack and stack[-1][2]:
                # The parent's <li> wrapped the nested list; close it too.
                stack[-1][2] = False
                parts.append("</li>")

    def emit_item(indent: int, tag: str, content: str) -> None:
        while stack and stack[-1][0] > indent:
            pop_list()
            if stack and stack[-1][2]:
                stack[-1][2] = False
                parts.append("</li>")
        if stack and stack[-1][0] == indent and stack[-1][1] != tag:
            pop_list()
        if not stack or stack[-1][0] < indent:
            parts.append(f"<{tag}>")
            stack.append([indent, tag, False])
        elif stack[-1][2]:
            parts.append("</li>")
            stack[-1][2] = False
        parts.append(f"<li>{content}")
        stack[-1][2] = True

    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        if _FENCE.match(raw):
            if in_fence:
                parts.append("<pre><code>" + html.escape("\n".join(fence), quote=False) + "</code></pre>")
                fence.clear()
                in_fence = False
            else:
                flush_paragraph()
                close_lists()
                in_fence = True
            idx += 1
            continue
        if in_fence:
            fence.append(raw)
            idx += 1
            continue

        if not raw.strip():
            flush_paragraph()
            idx += 1
            continue

        if _HRULE.match(raw):
            flush_paragraph()
            close_lists()
            parts.append("<hr>")
            idx += 1
            continue

        heading = _HEADING.match(raw)
        if heading:
            flush_paragraph()
            close_lists()
            level = min(len(heading.group(1)) + 2, 6)
            parts.append(f"<h{level}>{_render_inline(heading.group(2).strip())}</h{level}>")
            idx += 1
            continue

        bullet = _BULLET.match(raw)
        ordered = None if bullet else _ORDERED.match(raw)
        item = bullet or ordered
        if item:
            flush_paragraph()
            emit_item(
                len(item.group(1).expandtabs(4)),
                "ul" if bullet else "ol",
                _render_inline(item.group(2).strip()),
            )
            idx += 1
            continue

        if raw.lstrip().startswith(">"):
            flush_paragraph()
            close_lists()
            parts.append(f"<blockquote>{_render_inline(raw.lstrip()[1:].strip())}</blockquote>")
            idx += 1
            continue

        table_headers = _parse_table_header(raw, lines[idx + 1]) if idx + 1 < len(lines) else None
        if table_headers is not None:
            flush_paragraph()
            close_lists()
            col_count = len(table_headers)
            table_html = [
                "<table><thead><tr>",
                "".join(f"<th>{_render_inline(cell)}</th>" for cell in table_headers),
                "</tr></thead>",
            ]
            body_rows: list[str] = []
            j = idx + 2
            while j < len(lines):
                row_line = lines[j]
                if (
                    not row_line.strip()
                    or _FENCE.match(row_line)
                    or _HRULE.match(row_line)
                    or _HEADING.match(row_line)
                    or _BULLET.match(row_line)
                    or _ORDERED.match(row_line)
                    or row_line.lstrip().startswith(">")
                    or "|" not in row_line
                ):
                    break
                cells = _split_table_row(row_line)
                if len(cells) < col_count:
                    cells.extend([""] * (col_count - len(cells)))
                elif len(cells) > col_count:
                    cells = cells[:col_count]
                body_rows.append("<tr>" + "".join(f"<td>{_render_inline(cell)}</td>" for cell in cells) + "</tr>")
                j += 1
            if body_rows:
                table_html.append("<tbody>")
                table_html.extend(body_rows)
                table_html.append("</tbody>")
            table_html.append("</table>")
            parts.append("".join(table_html))
            idx = j
            continue

        indent = len(raw) - len(raw.lstrip())
        if stack and indent > stack[-1][0]:
            # Continuation text belonging to the current list item.
            parts.append("<br>" + _render_inline(raw.strip()))
            idx += 1
            continue

        close_lists()
        paragraph.append(raw.strip())
        idx += 1

    if in_fence and fence:
        parts.append("<pre><code>" + html.escape("\n".join(fence), quote=False) + "</code></pre>")
    flush_paragraph()
    close_lists()
    return "".join(parts)


# --------------------------------------------------------------------------------------
# Story model + markdown parsing + unified discovery + frontmatter metadata write-back
# --------------------------------------------------------------------------------------


@dataclass
class Story:
    epic: int | None
    number: str
    title: str
    status: str
    story_statement: str
    context: str
    acceptance_criteria: str
    source: str
    points_hint: str = ""
    points: int | float | None = None
    kind: str = "epic"
    group: str = ""
    record_type: str = ""
    record_path: Path | None = None
    ado_work_item_id: int | None = None
    ado_url: str = ""
    ado_parent_id: int | None = None
    ado_metadata_from_secondary: bool = False

    def __post_init__(self) -> None:
        if not self.group:
            if self.epic is not None:
                self.group = f"epic-{self.epic}"
            elif self.kind == "forged":
                self.group = "forged"
            elif self.kind == "backlog":
                self.group = "backlog-bugs" if self.is_bug else "backlog-stories"
            else:
                self.group = "standalone-bugs" if self.is_bug else "standalone"

    @property
    def is_epic(self) -> bool:
        return self.epic is not None

    @property
    def is_synced(self) -> bool:
        return self.ado_work_item_id is not None

    @property
    def is_bug(self) -> bool:
        if self.record_type.strip().lower() in {"bug", "bugfix"}:
            return True
        if self.group in {"standalone-bugs", "backlog-bugs"}:
            return True
        if self.record_path is not None and self.record_path.name.lower().startswith(("bug-", "plan-bug-")):
            return True
        return self.number.lower().startswith("bug-")

    @property
    def key(self) -> str:
        return f"{self.epic}.{self.number}" if self.epic is not None else self.number

    @property
    def item_tag(self) -> str:
        return f"story-{self.key}" if self.epic is not None else f"{ITEM_TAG_PREFIX}{self.key}"

    @property
    def legacy_item_tag(self) -> str | None:
        """The tag `--file spec-<slug>.md` gave a spec before specs were keyed `<slug>`."""
        if self.kind != "standalone" or self.record_path is None or not self.record_path.name.lower().startswith("spec-"):
            return None
        return f"{ITEM_TAG_PREFIX}{_normalize_slug(self.record_path.stem)}"

    @property
    def display_label(self) -> str:
        return f"Story {self.key}" if self.epic is not None else self.key

    @property
    def work_item_title(self) -> str:
        return f"Story {self.key} — {self.title}" if self.epic is not None else self.title

    def description_markdown(self, include_context: bool) -> str:
        blocks: list[str] = []
        if self.story_statement:
            blocks.append(self.story_statement)
        if include_context and self.context:
            blocks.append("### Context\n\n" + self.context)
        if self.epic is not None:
            blocks.append(f"---\n\n_Synced from `{self.source}` (BMad story {self.key})._")
        else:
            blocks.append(f"---\n\n_Synced from `{self.source}` (BMad {self.group} `{self.key}`)._")
        return "\n\n".join(blocks)


def resolve_work_item_type(story: Story, work_item_type_arg: str = DEFAULT_WORK_ITEM_TYPE_ARG) -> str:
    """Resolve ADO work item type: 'auto' maps bug/bugfix records to Bug and others to User Story."""
    override = (work_item_type_arg or "").strip()
    if override and override.lower() != "auto":
        return override
    return "Bug" if story.is_bug else DEFAULT_WORK_ITEM_TYPE


def build_ado_work_item_url(org_url: str, project: str, work_item_id: int) -> str:
    """Build the deterministic Azure DevOps web URL for a work item."""
    return f"{org_url.rstrip('/')}/{urllib.parse.quote(project)}/_workitems/edit/{work_item_id}"


def _relative_source(path: Path, store: Path | None = None) -> str:
    resolved = path.resolve()
    candidates = [REPO_ROOT]
    if store is not None:
        store_resolved = store.resolve()
        candidates.extend([store_resolved.parent, store_resolved])
    for root in candidates:
        try:
            return str(resolved.relative_to(root)).replace("\\", "/")
        except ValueError:
            continue
    return str(path).replace("\\", "/")


def _normalize_slug(raw: str) -> str:
    slug = re.sub(r"[^0-9a-zA-Z._-]+", "-", raw.strip().lower()).strip("-")
    return slug or "item"


def _parse_optional_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in {"null", "none", "~"}:
        return None
    try:
        value = int(cleaned)
    except ValueError:
        return None
    return value if value > 0 else None


def _split_frontmatter(text: str) -> tuple[str, str, str] | None:
    """Split text into (opening_delim, header, rest_from_closing_delim) using line-anchored `---`."""
    open_match = re.match(r"^---[ \t]*(\r?\n)", text)
    if open_match is None:
        return None
    close_match = re.search(r"^---[ \t]*(\r?\n|\Z)", text[open_match.end() :], re.MULTILINE)
    if close_match is None:
        return None
    opening = text[: open_match.end()]
    header = text[open_match.end() : open_match.end() + close_match.start()]
    rest = text[open_match.end() + close_match.start() :]
    return opening, header, rest


def _strip_frontmatter(text: str) -> str:
    parts = _split_frontmatter(text)
    if parts is None:
        return text
    _, _, rest = parts
    close_line = re.match(r"^---[ \t]*(\r?\n|\Z)", rest)
    return rest[close_line.end() :] if close_line is not None else rest


def _unescape_yaml_double_quoted(raw: str) -> str:
    escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "/": "/"}
    return re.sub(r"\\(.)", lambda m: escapes.get(m.group(1), m.group(1)), raw)


def _frontmatter_value(text: str, key: str) -> str:
    """Read a simple scalar frontmatter value without requiring a YAML dependency."""
    parts = _split_frontmatter(text.lstrip("\ufeff"))
    if parts is None:
        return ""

    _, header, _ = parts
    match = re.search(rf"^{re.escape(key)}:[ \t]*(.*)$", header, re.MULTILINE)
    if not match:
        return ""

    value = match.group(1).strip()
    if not value:
        return ""
    if value[0] == "'":
        sq_match = re.match(r"^'((?:''|[^'])*)'(?:[ \t]*(?:#.*)?)?$", value)
        if sq_match:
            return sq_match.group(1).replace("''", "'")
    elif value[0] == '"':
        dq_match = re.match(r'^"((?:\\.|[^"\\])*)"(?:[ \t]*(?:#.*)?)?$', value)
        if dq_match:
            return _unescape_yaml_double_quoted(dq_match.group(1))
    if value.startswith("#"):
        return ""
    return re.sub(r"[ \t]+#.*$", "", value).strip()


def _read_ado_frontmatter(raw_text: str) -> tuple[int | None, str, int | None]:
    work_item_id = _parse_optional_int(_frontmatter_value(raw_text, "ado_work_item_id"))
    ado_url = _frontmatter_value(raw_text, "ado_url").strip()
    parent_id = _parse_optional_int(_frontmatter_value(raw_text, "ado_parent_id"))
    return work_item_id, ado_url, parent_id


def write_ado_metadata(path: Path, work_item_id: int, ado_url: str, parent_id: int | None) -> bool:
    """Atomically record ado_work_item_id, ado_url, and optionally ado_parent_id in YAML frontmatter.

    Preserves UTF-8 BOM, CRLF/LF line endings, unrelated frontmatter keys, and the entire
    document body (including `<frozen-after-approval>`) verbatim. Prepends clean YAML
    frontmatter if the file does not have one. Returns True if the file was updated.
    """
    raw_bytes = path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes[3:].decode("utf-8") if has_bom else raw_bytes.decode("utf-8")
    eol = "\r\n" if "\r\n" in text else "\n"

    escaped_url = ado_url.replace("'", "''")
    meta_values: dict[str, str] = {
        "ado_work_item_id": str(work_item_id),
        "ado_url": f"'{escaped_url}'",
    }
    meta_order: list[str] = ["ado_work_item_id", "ado_url"]
    if parent_id is not None:
        meta_values["ado_parent_id"] = str(parent_id)
        meta_order.append("ado_parent_id")

    parts = _split_frontmatter(text)
    if parts is not None:
        opening, header, rest = parts
        target_pattern = re.compile(rf"^({'|'.join(meta_order)}):[ \t]*")

        seen: set[str] = set()
        updated_lines: list[str] = []
        skip_continuations = False
        pending_blanks: list[str] = []
        for line in header.splitlines(keepends=True):
            if skip_continuations:
                if line.strip() == "":
                    pending_blanks.append(line)
                    continue
                if re.match(r"^[ \t]+", line):
                    pending_blanks.clear()
                    continue
                if pending_blanks:
                    updated_lines.extend(pending_blanks)
                    pending_blanks.clear()
                skip_continuations = False
            key_match = target_pattern.match(line)
            if key_match:
                key = key_match.group(1)
                skip_continuations = True
                if key in seen:
                    continue
                seen.add(key)
                line_eol = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else eol)
                updated_lines.append(f"{key}: {meta_values[key]}{line_eol}")
            else:
                updated_lines.append(line)
        if pending_blanks:
            updated_lines.extend(pending_blanks)

        if updated_lines and not updated_lines[-1].endswith(("\n", "\r")):
            updated_lines[-1] = updated_lines[-1] + eol

        for key in meta_order:
            if key not in seen:
                updated_lines.append(f"{key}: {meta_values[key]}{eol}")

        new_text = opening + "".join(updated_lines) + rest
    else:
        meta_lines = "".join(f"{key}: {meta_values[key]}{eol}" for key in meta_order)
        frontmatter = f"---{eol}{meta_lines}---{eol}"
        separator = eol if text and not text.startswith(("\n", "\r\n")) else ""
        new_text = frontmatter + separator + text

    new_bytes = (b"\xef\xbb\xbf" if has_bom else b"") + new_text.encode("utf-8")
    if new_bytes == raw_bytes:
        return False

    orig_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        if orig_mode is not None:
            os.chmod(tmp_path, orig_mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return True


def _section(body: str, heading_pattern: str) -> str:
    """Return the body of the first `## <heading>` section matching the pattern."""
    match = re.search(
        rf"^##\s+{heading_pattern}[^\n]*\n(.*?)(?=^##\s|\Z)",
        body,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return ""
    cleaned = re.sub(r"<!--.*?-->", "", match.group(1), flags=re.DOTALL)
    cleaned = re.sub(r"</?(?:frozen-after-approval|intent-contract)\b[^>]*>", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _acceptance_criteria(text: str) -> str:
    direct = _section(text, r"Acceptance Criteria")
    if direct:
        return direct

    tasks = _section(text, r"Tasks\s*&\s*Acceptance")
    if tasks:
        match = re.search(
            r"^\*\*Acceptance Criteria:\*\*\s*\n(.*?)(?=^\*\*[^*\n]+:\*\*|\Z)",
            tasks,
            re.MULTILINE | re.DOTALL,
        )
        if match:
            extracted = match.group(1).strip()
            if extracted:
                return extracted

    requirements = _section(text, r"Requirements")
    verification = _section(text, r"Verification")
    if requirements and verification:
        return f"{requirements}\n\n### Verification\n\n{verification}"
    if requirements:
        return requirements
    return verification


def _context_sections(text: str) -> str:
    sections: list[str] = []
    for heading_name, heading_pattern in (
        ("Boundaries & Constraints", r"Boundaries\s*&\s*Constraints"),
        ("I/O & Edge-Case Matrix", r"I/O\s*&\s*Edge-Case Matrix"),
        ("Context", r"Context[^\n]*"),
        ("Invariants & Boundaries", r"Invariants\s*&\s*Boundaries"),
    ):
        section = _section(text, heading_pattern)
        if section:
            sections.append(f"### {heading_name}\n\n{section}")
    return "\n\n".join(sections)


def _story_from_text(
    raw_text: str, epic: int, number: str, source: str, fallback_title: str, status: str = ""
) -> Story:
    """Build a Story from one build record: a v7 plan, or a v6 story file folded into it."""
    text = _strip_frontmatter(raw_text)

    heading = re.search(
        rf"^#\s+Story\s+{epic}\.{re.escape(number)}\s*[:—-]\s*(.+)$",
        text,
        re.MULTILINE | re.IGNORECASE,
    )
    if heading:
        title = heading.group(1).strip().rstrip("#").strip()
    else:
        title = _frontmatter_value(raw_text, "title") or fallback_title

    title = re.sub(rf"^\s*Story\s+{epic}\.{re.escape(number)}\s*[:—-]\s*", "", title, flags=re.IGNORECASE)
    title = re.sub(r"[`*]", "", title).strip() or fallback_title

    if not status:
        status_match = re.search(r"^Status:\s*(.+)$", text, re.MULTILINE | re.IGNORECASE)
        status = (
            status_match.group(1).strip().strip("`*_ ").lower()
            if status_match
            else _frontmatter_value(raw_text, "status").strip().lower()
        )

    hint_match = _POINTS_HINT.search(text)
    story_statement = _section(text, r"Story") or _section(text, r"Intent") or _section(text, r"Description")
    record_type = _frontmatter_value(raw_text, "type").strip().lower()
    ado_id, ado_url, ado_parent_id = _read_ado_frontmatter(raw_text)

    return Story(
        epic=epic,
        number=number,
        title=title,
        status=status,
        story_statement=story_statement,
        context=_context_sections(text),
        acceptance_criteria=_acceptance_criteria(text),
        source=source,
        points_hint=hint_match.group(1).strip().strip("`*_") if hint_match else "",
        kind="epic",
        group=f"epic-{epic}",
        record_type=record_type,
        ado_work_item_id=ado_id,
        ado_url=ado_url,
        ado_parent_id=ado_parent_id,
    )


def _split_prior_builds(raw_text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split a plan into its own text and the earlier build records folded under `## Prior builds`.

    The migration wrote each record as `### <file name>`, its frontmatter in a ```yaml block,
    then its body. Each record comes back with its frontmatter restored as `---` YAML.
    """
    match = re.search(r"^## Prior builds\s*$", raw_text, re.MULTILINE)
    if not match:
        return raw_text, []
    parts = re.split(r"^### (\S+\.md)\s*$", raw_text[match.end() :], flags=re.MULTILINE)
    records: list[tuple[str, str]] = []
    for index in range(1, len(parts) - 1, 2):
        body = parts[index + 1].strip()
        fence = re.match(r"^```yaml\n(.*?)\n```\s*\n", body, re.DOTALL)
        if fence:
            body = f"---\n{fence.group(1)}\n---\n" + body[fence.end() :]
        records.append((parts[index], body))
    return raw_text[: match.start()], records


def _append_supplement(story: Story, raw_text: str, label: str, source: str) -> None:
    title = _frontmatter_value(raw_text, "title") or label
    intent = _section(raw_text, r"Intent") or _section(raw_text, r"Story") or _section(raw_text, r"Description")
    context = _context_sections(raw_text)
    acceptance = _acceptance_criteria(raw_text)

    sections = [f"### Supplemental spec: {title}"]
    if intent:
        sections.append(intent)
    if context:
        sections.append(context)
    sections.append(f"_Source: `{source}`._")
    story.context = "\n\n".join(filter(None, [story.context, "\n\n".join(sections)]))
    if acceptance:
        story.acceptance_criteria = "\n\n".join(
            filter(None, [story.acceptance_criteria, f"### Supplemental spec acceptance criteria\n\n{acceptance}"])
        )


_RESULT_SUFFIX = "-result.md"
_LEAF_TYPES = ("story", "spike", "bug")


def _read_record(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n").lstrip("\ufeff")


def _is_result_file(path: Path) -> bool:
    """A `*-result.md` record. One whose `type` is a ticket type is a ticket that happens to be named so."""
    if not path.name.lower().endswith(_RESULT_SUFFIX) or not path.is_file():
        return False
    return _frontmatter_value(_read_record(path), "type").strip().lower() not in _LEAF_TYPES


def _receipt_stem(path: Path) -> str | None:
    """The stem of the `<stem>.md` beside `path` that `path` is the result of, else None."""
    if not _is_result_file(path):
        return None
    stem = path.name[: -len(_RESULT_SUFFIX)]
    return stem if path.with_name(f"{stem}.md").is_file() else None


def _receipt_beside(ticket_path: Path) -> Path | None:
    """The result file of a standalone ticket, spec, plan, or forged brief."""
    candidate = ticket_path.with_name(f"{ticket_path.stem}{_RESULT_SUFFIX}")
    return candidate if _is_result_file(candidate) else None


def _fill_ado_from_companion(story: Story, companion_text: str) -> None:
    """Take `ado_*` keys the primary record lacks from a paired file, never mixing two work items."""
    work_item_id, ado_url, parent_id = _read_ado_frontmatter(companion_text)
    if story.ado_work_item_id is None and work_item_id is not None:
        story.ado_work_item_id = work_item_id
        story.ado_metadata_from_secondary = True
    if work_item_id is None or story.ado_work_item_id is None or work_item_id == story.ado_work_item_id:
        if not story.ado_url and ado_url:
            story.ado_url = ado_url
            story.ado_metadata_from_secondary = True
        if story.ado_parent_id is None and parent_id is not None:
            story.ado_parent_id = parent_id
            story.ado_metadata_from_secondary = True


def _apply_receipt(story: Story, receipt: Path) -> None:
    """The result file sets the state; a result without a status leaves the ticket's own."""
    text = _read_record(receipt)
    status = _frontmatter_value(text, "status").strip().lower()
    if status:
        story.status = status
    if receipt != story.record_path:
        _fill_ado_from_companion(story, text)


def parse_plan_file(path: Path, epic: int, number: str, fallback_title: str, store: Path | None = None) -> Story:
    raw_text = path.read_text(encoding="utf-8").replace("\r\n", "\n").lstrip("\ufeff")
    source = _relative_source(path, store)
    status = _frontmatter_value(raw_text, "status").strip().lower()  # the v7 plan owns status
    record_type = _frontmatter_value(raw_text, "type").strip().lower()
    ado_id, ado_url, ado_parent_id = _read_ado_frontmatter(raw_text)
    own_text, priors = _split_prior_builds(raw_text)
    if not priors:
        story = _story_from_text(own_text, epic, number, source, fallback_title, status)
        story.record_path = path
        story.record_type = record_type or story.record_type
        story.ado_work_item_id = ado_id
        story.ado_url = ado_url
        story.ado_parent_id = ado_parent_id
        return story

    # A plan with folded build records: the original story file (not a `spec-*` record) is the
    # story, as the v6 sync read it; the follow-up specs, oldest first, then this plan's own
    # text (the newest record) are supplements.
    story_index = next((i for i, (name, _) in enumerate(priors) if not name.startswith("spec-")), None)
    if story_index is None:
        story = _story_from_text(own_text, epic, number, source, fallback_title, status)
        supplements = [(name, text) for name, text in priors]
    else:
        name, text = priors[story_index]
        story = _story_from_text(text, epic, number, f"{source} (prior build {name})", fallback_title, status)
        supplements = [p for i, p in enumerate(priors) if i != story_index]
        supplements.sort(key=lambda p: p[0])
        supplements.append((path.name, own_text))
    for name, text in supplements:
        _append_supplement(story, text, name, f"{source}" if name == path.name else f"{source} (prior build {name})")
    story.source = source
    story.record_path = path
    story.record_type = record_type or story.record_type
    story.ado_work_item_id = ado_id
    story.ado_url = ado_url
    story.ado_parent_id = ado_parent_id
    return story


def _extract_heading_title(body: str) -> str:
    match = re.search(r"^#\s+(.+)$", body, re.MULTILINE)
    if not match:
        return ""
    title = match.group(1).strip().rstrip("#").strip()
    title = re.sub(r"^(?:Forged\s+Idea|Spec)\s*:\s*", "", title, flags=re.IGNORECASE)
    return re.sub(r"[`*]", "", title).strip()


def _extract_status(raw_text: str, body: str) -> str:
    status = _frontmatter_value(raw_text, "status").strip().lower()
    if status:
        return status
    status_match = re.search(r"^(?:\*\*)?Status(?:\*\*)?\s*:\s*(.+)$", body, re.MULTILINE | re.IGNORECASE)
    if status_match:
        return status_match.group(1).strip().strip("`*_ ").lower()
    return ""


def parse_standalone_file(
    path: Path,
    *,
    kind: str,
    slug: str,
    store: Path | None = None,
    secondary_path: Path | None = None,
    receipt_path: Path | None = None,
) -> Story:
    """Parse a standalone plan or spec, forged brief, or backlog item.

    `secondary_path` is a paired companion whose content fills gaps; `receipt_path` is a result
    file, which only sets the state and supplies `ado_*` keys the other files lack.
    """
    raw_text = path.read_text(encoding="utf-8").replace("\r\n", "\n").lstrip("\ufeff")
    body = _strip_frontmatter(raw_text).strip()

    sec_raw = ""
    sec_body = ""
    if secondary_path is not None and secondary_path.is_file():
        sec_raw = secondary_path.read_text(encoding="utf-8").replace("\r\n", "\n").lstrip("\ufeff")
        sec_body = _strip_frontmatter(sec_raw).strip()

    title = (
        _frontmatter_value(raw_text, "title")
        or _extract_heading_title(body)
        or (_frontmatter_value(sec_raw, "title") if sec_raw else "")
        or (_extract_heading_title(sec_body) if sec_body else "")
        or slug
    )
    title = re.sub(r"[`*]", "", title).strip() or slug

    status = _extract_status(raw_text, body) or (_extract_status(sec_raw, sec_body) if sec_raw else "")
    record_type = (
        _frontmatter_value(raw_text, "type").strip().lower()
        or (_frontmatter_value(sec_raw, "type").strip().lower() if sec_raw else "")
    )
    if not record_type and kind == "backlog":
        record_type = "bug" if slug.lower().startswith("bug-") else "story"

    ado_id, ado_url, ado_parent_id = _read_ado_frontmatter(raw_text)

    statement = (
        _section(body, r"Story")
        or _section(body, r"Intent")
        or _section(body, r"Description")
        or _section(body, r"Decisions")
        or (_section(sec_body, r"Story") if sec_body else "")
        or (_section(sec_body, r"Intent") if sec_body else "")
        or (_section(sec_body, r"Description") if sec_body else "")
    )
    if not statement:
        # Fallback for short docs without a standard Story/Intent heading (strip leading H1).
        statement = re.sub(r"^#\s+[^\n]*\n*", "", body, count=1).strip()

    context_parts: list[str] = []
    primary_context = _context_sections(body)
    if primary_context:
        context_parts.append(primary_context)
    if kind == "forged":
        for heading_name, pattern in (
            ("Rejected & Why", r"Rejected\s*&\s*Why"),
            ("Downstream Follow-up", r"Downstream\s+Follow-up[^\n]*"),
        ):
            section = _section(body, pattern)
            if section:
                context_parts.append(f"### {heading_name}\n\n{section}")
    if sec_body:
        if not primary_context:
            sec_context = _context_sections(sec_body)
            if sec_context:
                context_parts.append(sec_context)
        for heading_name, pattern in (
            ("Reproduction", r"Reproduction"),
            ("Cause Hypothesis", r"Cause\s+Hypothesis"),
        ):
            section = _section(sec_body, pattern)
            if section:
                context_parts.append(f"### {heading_name}\n\n{section}")

    acceptance = _acceptance_criteria(body)
    if not acceptance and sec_body:
        acceptance = _acceptance_criteria(sec_body)

    hint_match = _POINTS_HINT.search(body) or (_POINTS_HINT.search(sec_body) if sec_body else None)

    is_bug = (
        record_type in {"bug", "bugfix"}
        or path.name.lower().startswith(("bug-", "plan-bug-"))
        or slug.lower().startswith("bug-")
    )
    if kind == "forged":
        group = "forged"
    elif kind == "backlog":
        group = "backlog-bugs" if is_bug else "backlog-stories"
    else:
        group = "standalone-bugs" if is_bug else "standalone"

    story = Story(
        epic=None,
        number=_normalize_slug(slug),
        title=title,
        status=status,
        story_statement=statement,
        context="\n\n".join(filter(None, context_parts)),
        acceptance_criteria=acceptance,
        source=_relative_source(path, store),
        points_hint=hint_match.group(1).strip().strip("`*_") if hint_match else "",
        kind=kind,
        group=group,
        record_type=record_type,
        record_path=path,
        ado_work_item_id=ado_id,
        ado_url=ado_url,
        ado_parent_id=ado_parent_id,
    )
    if sec_raw:
        _fill_ado_from_companion(story, sec_raw)
    if receipt_path is not None:
        _apply_receipt(story, receipt_path)
    return story


def find_epic_folder(store: Path, epic: int, initiative: str = "") -> Path:
    """The folder of epic `epic`, from the `[[epic]]` tables of the store's initiatives."""
    hits: list[Path] = []
    pattern = f"{initiative}/tickets/tickets.toml" if initiative else "initiative-*/tickets/tickets.toml"
    for toml_path in sorted(store.glob(pattern)):
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        for table in data.get("epic", []):
            if str(table.get("id")) == str(epic):
                hits.append(toml_path.parent / table["slug"])
    if not hits:
        raise LookupError(f"No epic {epic} in {store}/{pattern}.")
    if len(hits) > 1:
        names = ", ".join(str(hit.relative_to(store)) for hit in hits)
        raise LookupError(f"Epic {epic} is in more than one initiative ({names}); pass --initiative.")
    return hits[0]


_EPIC_LEAF_PREFIXES = ("story-", "bug-", "spike-")


def _is_epic_leaf_file(path: Path) -> bool:
    low = path.name.lower()
    return low.endswith(".md") and not low.endswith("-plan.md") and low.startswith(_EPIC_LEAF_PREFIXES)


def _epic_leaves(tickets_dir: Path) -> dict[str, Path]:
    """Leaf ticket files of an epic folder, keyed by entry id."""
    leaves: dict[str, Path] = {}
    for path in sorted(p for p in tickets_dir.glob("*.md") if p.is_file() and _is_epic_leaf_file(p)):
        text = _read_record(path)
        if _is_result_file(path) and _frontmatter_value(text, "ticket").strip():
            continue
        leaf_id = _frontmatter_value(text, "id").strip().lower()
        if leaf_id:
            leaves[leaf_id] = path
    return leaves


def _epic_receipts(tickets_dir: Path, entry_ids: set[str], leaves: dict[str, Path]) -> dict[str, Path]:
    """Result files of an epic folder, keyed by the entry id their `ticket` names (an id or a leaf stem)."""
    stems = {path.stem.lower(): leaf_id for leaf_id, path in leaves.items()}
    receipts: dict[str, Path] = {}
    for path in sorted(tickets_dir.glob(f"*{_RESULT_SUFFIX}")):
        if not _is_result_file(path):
            continue
        ticket = _frontmatter_value(_read_record(path), "ticket").strip().lower()
        number = ticket if ticket in entry_ids else stems.get(ticket)
        if number in entry_ids:
            receipts[number] = path
    return receipts


def _story_from_entry_receipt(
    receipt: Path, epic: int, number: str, title: str, description: str, verify: str, source: str, record_type: str
) -> Story:
    """An entry with no leaf file: its content, unless the result file holds its own Intent or Requirements."""
    raw_text = _read_record(receipt)
    # The proof table records what was run; it is never the acceptance criteria.
    body = re.sub(
        r"^##\s+Verification\s*&\s*AC\s+Proof\b[^\n]*\n.*?(?=^##\s|\Z)",
        "",
        _strip_frontmatter(raw_text),
        flags=re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    intent = _section(body, r"Story") or _section(body, r"Intent") or _section(body, r"Description")
    has_criteria = any(
        _section(body, pattern) for pattern in (r"Requirements", r"Acceptance Criteria", r"Tasks\s*&\s*Acceptance")
    )
    acceptance = _acceptance_criteria(body) if has_criteria else ""
    ado_id, ado_url, ado_parent_id = _read_ado_frontmatter(raw_text)
    return Story(
        epic=epic,
        number=number,
        title=title or _frontmatter_value(raw_text, "title") or receipt.stem,
        status="",
        story_statement=intent or description,
        context=_context_sections(body) if intent or has_criteria else "",
        acceptance_criteria=acceptance or (f"Verify: {verify}" if verify else ""),
        source=source,
        kind="epic",
        group=f"epic-{epic}",
        record_type=record_type,
        record_path=receipt,
        ado_work_item_id=ado_id,
        ado_url=ado_url,
        ado_parent_id=ado_parent_id,
    )


def _collect_epic_folder_stories(folder: Path, epic: int, store: Path) -> list[Story]:
    tickets_dir = folder / "tickets"
    tickets_toml = tickets_dir / "tickets.toml"
    if not tickets_toml.is_file():
        return []
    entries = tomllib.loads(tickets_toml.read_text(encoding="utf-8")).get("entry", [])

    plans: dict[str, Path] = {}
    for path in sorted(tickets_dir.glob("*-plan.md")):
        ticket = _frontmatter_value(path.read_text(encoding="utf-8").lstrip("\ufeff"), "ticket").strip().lower()
        if ticket:
            plans[ticket] = path

    leaves = _epic_leaves(tickets_dir)
    receipts = _epic_receipts(tickets_dir, {str(entry["id"]).lower() for entry in entries}, leaves)

    stories: list[Story] = []
    for entry in entries:
        number = str(entry["id"]).lower()
        title = str(entry.get("title", "")).strip()
        plan = plans.get(number)
        leaf = leaves.get(number)
        receipt = receipts.get(number)
        description = str(entry.get("description", "")).strip()
        verify = str(entry.get("verify", "")).strip()
        entry_type = str(entry.get("type", "")).strip().lower()
        if plan is not None:
            story = parse_plan_file(plan, epic, number, title, store=store)
        elif leaf is not None:
            story = _story_from_text(_read_record(leaf), epic, number, _relative_source(leaf, store), title)
            story.record_path = leaf
        elif receipt is not None:
            story = _story_from_entry_receipt(
                receipt, epic, number, title, description, verify, _relative_source(tickets_toml, store), entry_type
            )
        else:
            story = Story(
                epic=epic,
                number=number,
                title=title,
                status="",
                story_statement=description,
                context="",
                acceptance_criteria=f"Verify: {verify}" if verify else "",
                source=_relative_source(tickets_toml, store),
                kind="epic",
                group=f"epic-{epic}",
                record_type=entry_type,
                record_path=None,
            )
        if receipt is not None:
            _apply_receipt(story, receipt)
        stories.append(story)
    return stories


def collect_stories(store: Path, epic: int, initiative: str = "") -> list[Story]:
    folder = find_epic_folder(store, epic, initiative)
    return _collect_epic_folder_stories(folder, epic, store)


def _initiative_dirs(store: Path, initiative: str = "") -> list[Path]:
    if initiative:
        candidate = store / initiative
        if not candidate.is_dir():
            raise LookupError(f"Initiative '{initiative}' not found under {store}.")
        return [candidate]
    return sorted(p for p in store.glob("initiative-*") if p.is_dir())


def _standalone_slug(stem: str) -> str:
    low = stem.lower()
    for prefix in ("plan-", "spec-"):
        if low.startswith(prefix):
            return stem[len(prefix) :]
    if low.endswith("-plan"):
        return stem[: -len("-plan")]
    return stem


def _markdown_files(directory: Path) -> dict[str, Path]:
    """Markdown files by lowercase name, so a pair whose names differ only in case still joins."""
    return {p.name.lower(): p for p in directory.glob("*.md") if p.is_file()}


def _plan_and_spec(path: Path) -> tuple[Path, Path | None]:
    """(`plan-<slug>.md`, `spec-<slug>.md`) when `path` is one of such a pair, else (`path`, None)."""
    prefix, rest = path.name[:5].lower(), path.name[5:].lower()
    if prefix in ("plan-", "spec-"):
        files = _markdown_files(path.parent)
        plan, spec = files.get(f"plan-{rest}"), files.get(f"spec-{rest}")
        if plan is not None and spec is not None:
            return plan, spec
    return path, None


def _standalone_item(path: Path, store: Path) -> Story:
    """One item from a standalone plan or spec, its paired spec, and its result file."""
    primary, spec = _plan_and_spec(path)
    story = parse_standalone_file(primary, kind="standalone", slug=_standalone_slug(primary.stem), store=store)
    receipt = _receipt_beside(primary)
    if spec is not None:
        # The plan keeps its content; the spec only supplies `ado_*` keys the plan lacks.
        _fill_ado_from_companion(story, _read_record(spec))
        receipt = receipt or _receipt_beside(spec)
    if receipt is not None:
        _apply_receipt(story, receipt)
    return story


def _backlog_stem(path: Path) -> str:
    """The ticket stem a backlog file belongs to."""
    stem = path.stem
    if _is_result_file(path):
        ticket = path.name[: -len(_RESULT_SUFFIX)]
        files = _markdown_files(path.parent)
        # A legacy plan with no ticket file beside it is the ticket the result belongs to.
        if any(f"{ticket}{suffix}".lower() in files for suffix in (".md", "-plan.md")):
            stem = ticket
    # A plan, and the result of a plan, belong to the plan's ticket.
    return stem[: -len("-plan")] if stem.lower().endswith("-plan") else stem


def _backlog_item(backlog_dir: Path, stem: str, store: Path) -> Story:
    """One item from `<stem>.md`, `<stem>-plan.md`, and `<stem>-result.md`, whichever exist."""
    files = _markdown_files(backlog_dir)
    base = files.get(f"{stem}.md".lower())
    plan = files.get(f"{stem}-plan.md".lower())
    results = [files.get(f"{name}{_RESULT_SUFFIX}".lower()) for name in (stem, f"{stem}-plan")]
    primary = plan or base
    if primary is None:
        raise ValueError(f"No Markdown record `{stem}.md` or `{stem}-plan.md` in {backlog_dir}; pass a `.md` file.")
    return parse_standalone_file(
        primary,
        kind="backlog",
        slug=stem,
        store=store,
        secondary_path=base if plan is not None else None,
        receipt_path=next((r for r in results if r is not None and r != primary and _is_result_file(r)), None),
    )


def discover_all_items(store: Path, initiative: str = "") -> list[Story]:
    """Discover all BMad items across epics, standalone plans, unplanned forged briefs, and backlog."""
    items: list[Story] = []
    initiatives = _initiative_dirs(store, initiative)

    # 1. Epics (in numeric epic order per initiative)
    epic_records: list[tuple[int, Path]] = []
    epics_by_id: dict[int, list[Path]] = {}
    for init_dir in initiatives:
        toml_path = init_dir / "tickets" / "tickets.toml"
        if not toml_path.is_file():
            continue
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        for table in data.get("epic", []):
            raw_id = table.get("id")
            slug = table.get("slug")
            if raw_id is None or not slug:
                continue
            try:
                epic_id = int(str(raw_id))
            except ValueError:
                continue
            folder = toml_path.parent / str(slug)
            epic_records.append((epic_id, folder))
            epics_by_id.setdefault(epic_id, []).append(folder)

    for epic_id, folders in sorted(epics_by_id.items()):
        if len(folders) > 1:
            names = ", ".join(str(hit.relative_to(store)) for hit in folders)
            raise LookupError(f"Epic {epic_id} is in more than one initiative ({names}); pass --initiative.")

    for epic_id, folder in sorted(epic_records, key=lambda pair: (pair[0], str(pair[1]))):
        items.extend(_collect_epic_folder_stories(folder, epic_id, store))

    # 2. Standalone plans and specs (initiative-* and root plan-*.md / spec-*.md) and 3. Unplanned forged briefs
    standalone_items: list[Story] = []
    forged_items: list[Story] = []
    precommitment_dirs = list(initiatives)
    if not initiative:
        precommitment_dirs.append(store)
    for scan_dir in precommitment_dirs:
        plan_paths = sorted(
            p for pattern in ("plan-*.md", "spec-*.md") for p in scan_dir.glob(pattern) if p.is_file()
        )
        plan_names_lower = [p.name.lower() for p in plan_paths]

        for plan_path in plan_paths:
            # A result file, or a spec listed through its plan, is not an item of its own.
            if _receipt_stem(plan_path) is not None or _plan_and_spec(plan_path)[0] != plan_path:
                continue
            standalone_items.append(_standalone_item(plan_path, store))

        for forge_path in sorted(p for p in scan_dir.glob("forge-*/forge-*.md") if p.is_file()):
            if _receipt_stem(forge_path) is not None:
                continue
            stem = forge_path.stem.lower()
            raw_slug = stem[len("forge-") :] if stem.startswith("forge-") else stem
            superseded = any(
                name == f"{prefix}{raw_slug}.md" or name.startswith(f"{prefix}{raw_slug}-")
                for prefix in ("plan-", "spec-")
                for name in plan_names_lower
            )
            if superseded:
                continue
            forged_items.append(
                parse_standalone_file(
                    forge_path,
                    kind="forged",
                    slug=f"forge-{raw_slug}",
                    store=store,
                    receipt_path=_receipt_beside(forge_path),
                )
            )

    # Order standalone before standalone-bugs for clean grouping
    items.extend(s for s in standalone_items if s.group == "standalone")
    items.extend(s for s in standalone_items if s.group == "standalone-bugs")
    items.extend(forged_items)

    # 4. Backlog items (<stem>.md, <stem>-plan.md, and <stem>-result.md -> single item)
    backlog_dir = store / "backlog"
    if not initiative and backlog_dir.is_dir():
        stems: dict[str, str] = {}
        for md_path in sorted(p for p in backlog_dir.glob("*.md") if p.is_file()):
            stem = _backlog_stem(md_path)
            stems.setdefault(stem.lower(), stem)

        backlog_items = [_backlog_item(backlog_dir, stems[key], store) for key in sorted(stems)]

        items.extend(s for s in backlog_items if s.group == "backlog-stories")
        items.extend(s for s in backlog_items if s.group == "backlog-bugs")

    return items


def _resolve_file_path(raw: str, store: Path) -> Path:
    candidate = Path(raw)
    if candidate.is_file():
        return candidate.resolve()
    for base in (REPO_ROOT, store, store.parent):
        alt = base / candidate
        if alt.is_file():
            return alt.resolve()
    raise FileNotFoundError(f"--file not found: {raw}")


def _try_load_epic_plan_file(path: Path, store: Path) -> Story | None:
    """If `path` is an epic ticket plan, result, or leaf file inside an initiative, load it with full epic metadata."""
    resolved = path.resolve()
    if resolved.parent.name != "tickets":
        return None
    is_plan = resolved.name.lower().endswith("-plan.md")
    is_result = _is_result_file(resolved) and bool(
        _frontmatter_value(_read_record(resolved), "ticket").strip()
    )
    is_leaf = not is_result and _is_epic_leaf_file(resolved)
    if not (is_plan or is_result or is_leaf):
        return None
    epic_folder = resolved.parent.parent
    tickets_root = epic_folder.parent
    init_toml = tickets_root / "tickets.toml"
    if not init_toml.is_file():
        return None
    data = tomllib.loads(init_toml.read_text(encoding="utf-8"))
    epic_id: int | None = None
    for table in data.get("epic", []):
        if table.get("slug") == epic_folder.name and table.get("id") is not None:
            try:
                epic_id = int(str(table["id"]))
            except ValueError:
                epic_id = None
            break
    if epic_id is None:
        return None
    raw_text = resolved.read_text(encoding="utf-8").replace("\r\n", "\n").lstrip("\ufeff")
    ticket = _frontmatter_value(raw_text, "ticket" if is_plan or is_result else "id").strip().lower()
    if not ticket:
        return None
    fallback_title = ""
    epic_toml = resolved.parent / "tickets.toml"
    if epic_toml.is_file():
        entries = tomllib.loads(epic_toml.read_text(encoding="utf-8")).get("entry", [])
        for entry in entries:
            if str(entry.get("id", "")).lower() == ticket:
                fallback_title = str(entry.get("title", "")).strip()
                break
        # A ticket with a result file is built from all its files, exactly as discovery builds it.
        leaves = _epic_leaves(resolved.parent)
        receipts = _epic_receipts(resolved.parent, {str(entry.get("id", "")).lower() for entry in entries}, leaves)
        number = next((n for n, p in receipts.items() if p == resolved), None) if is_result else ticket
        if number in receipts:
            stories = _collect_epic_folder_stories(epic_folder, epic_id, store)
            return next((story for story in stories if story.number == number), None)
    if is_result:
        return None  # names no known ticket, so it is an item of its own
    if is_plan:
        return parse_plan_file(resolved, epic_id, ticket, fallback_title or resolved.stem, store=store)
    for plan_cand in sorted(resolved.parent.glob("*-plan.md")):
        plan_ticket = _frontmatter_value(
            plan_cand.read_text(encoding="utf-8").lstrip("\ufeff"), "ticket"
        ).strip().lower()
        if plan_ticket == ticket:
            return parse_plan_file(plan_cand, epic_id, ticket, fallback_title or plan_cand.stem, store=store)
    story = _story_from_text(
        raw_text, epic_id, ticket, _relative_source(resolved, store), fallback_title or resolved.stem
    )
    story.record_path = resolved
    return story


def collect_file_items(file_args: Sequence[str], store: Path) -> list[Story]:
    """Load explicitly specified markdown file(s), preserving pairing, epic metadata, and forged briefs."""
    stories: list[Story] = []
    seen_paths: set[Path] = set()
    backlog_dir = (store / "backlog").resolve()

    for raw in file_args:
        resolved = _resolve_file_path(raw, store)

        # Backlog: any of <stem>.md, <stem>-plan.md, <stem>-result.md selects the whole item.
        if resolved.parent == backlog_dir:
            story = _backlog_item(backlog_dir, _backlog_stem(resolved), store)
            if story.record_path in seen_paths:
                continue
            seen_paths.add(story.record_path)
            stories.append(story)
            continue

        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)

        epic_story = _try_load_epic_plan_file(resolved, store)
        if epic_story is not None:
            if epic_story.record_path is not None and epic_story.record_path != resolved:
                if epic_story.record_path in seen_paths:
                    continue
                seen_paths.add(epic_story.record_path)
            stories.append(epic_story)
            continue

        forged = resolved.parent.name.lower().startswith("forge-") and resolved.name.lower().startswith("forge-")

        # The result file of a spec, plan, or forged brief selects that item.
        ticket_path = resolved
        ticket_stem = _receipt_stem(resolved)
        if ticket_stem is not None and (forged or ticket_stem.lower().startswith(("plan-", "spec-"))):
            ticket_path = resolved.with_name(f"{ticket_stem}.md")
        if not forged:
            ticket_path = _plan_and_spec(ticket_path)[0]
        if ticket_path != resolved:
            if ticket_path in seen_paths:
                continue
            seen_paths.add(ticket_path)

        if not forged:
            stories.append(_standalone_item(ticket_path, store))
            continue
        stem = ticket_path.stem.lower()
        stories.append(
            parse_standalone_file(
                ticket_path,
                kind="forged",
                slug=f"forge-{stem[len('forge-') :]}",
                store=store,
                receipt_path=_receipt_beside(ticket_path),
            )
        )

    return stories


def group_sort_key(group_name: str) -> tuple[int, int, str]:
    epic_match = re.fullmatch(r"epic-(\d+)", group_name.lower())
    if epic_match:
        return (0, int(epic_match.group(1)), group_name)
    try:
        return (1, GROUP_ORDER.index(group_name.lower()), group_name)
    except ValueError:
        return (2, 0, group_name)


def map_state(status: str) -> str:
    normalized = re.sub(r"\s+", " ", status.strip().lower())
    normalized = re.sub(r"^[^\w]+|[^\w)]+$", "", normalized)
    for token, state in STATUS_TO_STATE.items():
        if normalized == token or normalized.startswith(token + " "):
            return state
    return DEFAULT_STATE


# --------------------------------------------------------------------------------------
# Azure DevOps REST client
# --------------------------------------------------------------------------------------


class AdoClient:
    RETRY_STATUS = {429, 500, 502, 503, 504}

    def __init__(
        self,
        org_url: str,
        project: str,
        authorization: str,
        auth_method: str = "PAT",
        timeout: int = 60,
    ) -> None:
        self._org_url = org_url.rstrip("/")
        self._project = project
        self._auth = authorization
        self._auth_method = auth_method
        self._timeout = timeout

    def _request(
        self,
        method: str,
        url: str,
        payload: Any = None,
        content_type: str = "application/json",
    ) -> Any:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        last_error: Exception | None = None

        for attempt in range(5):
            request = urllib.request.Request(url, data=body, method=method)
            request.add_header("Authorization", self._auth)
            request.add_header("Accept", "application/json")
            if body is not None:
                request.add_header("Content-Type", content_type)
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    status = getattr(response, "status", None)
                    if status == 203:
                        if self._auth_method == "Entra":
                            hint = (
                                "Check `az account show` is the right account (run `az login` again if "
                                "the session expired) and that it can read and write work items in the project."
                            )
                        else:
                            hint = "Check the token is valid, not expired, and has Work Items (Read & Write) scope."
                        raise AdoError(
                            f"Azure DevOps rejected the {self._auth_method} credential (401/203). {hint}"
                        )
                    raw = response.read().decode("utf-8")
                    if not raw:
                        return {}
                    try:
                        return json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise AdoError(
                            f"{method} {url} -> HTTP {status or 'unknown'} returned non-JSON response: {raw[:500]}"
                        ) from exc
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if exc.code == 401 or exc.code == 203:
                    if self._auth_method == "Entra":
                        hint = (
                            "Check `az account show` is the right account (run `az login` again if "
                            "the session expired) and that it can read and write work items in the project."
                        )
                    else:
                        hint = "Check the token is valid, not expired, and has Work Items (Read & Write) scope."
                    raise AdoError(
                        f"Azure DevOps rejected the {self._auth_method} credential (401/203). {hint}"
                    ) from None
                if exc.code in self.RETRY_STATUS and attempt < 4:
                    delay = _parse_retry_after(exc.headers, float(2**attempt))
                    time.sleep(min(delay, 30.0))
                    last_error = AdoError(f"{method} {url} -> HTTP {exc.code}: {detail[:500]}")
                    continue
                raise AdoError(f"{method} {url} -> HTTP {exc.code}: {detail[:2000]}") from None
            except urllib.error.URLError as exc:
                if attempt < 4:
                    time.sleep(2**attempt)
                    last_error = AdoError(f"{method} {url} -> {exc.reason}")
                    continue
                raise AdoError(f"{method} {url} -> {exc.reason}") from None

        raise last_error or AdoError(f"{method} {url} failed")

    def get_work_item(self, work_item_id: int, expand: str | None = None) -> dict[str, Any]:
        query = {"api-version": API_VERSION}
        if expand:
            query["$expand"] = expand
        url = f"{self._org_url}/_apis/wit/workitems/{work_item_id}?{urllib.parse.urlencode(query)}"
        return self._request("GET", url)

    def get_work_items_batch(self, ids: Sequence[int], fields: Sequence[str]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        url = (
            f"{self._org_url}/{urllib.parse.quote(self._project)}"
            f"/_apis/wit/workitemsbatch?api-version={API_VERSION}"
        )
        for start in range(0, len(ids), 190):
            chunk = list(ids[start : start + 190])
            payload = {"ids": chunk, "fields": list(fields), "errorPolicy": "Omit"}
            raw_items = self._request("POST", url, payload).get("value") or []
            results.extend(
                item for item in raw_items if isinstance(item, dict) and item.get("id") is not None
            )
        return results

    def get_classification_nodes(self, structure: str, depth: int = 6) -> dict[str, Any]:
        query = {"api-version": API_VERSION, "$depth": str(depth)}
        url = (
            f"{self._org_url}/{urllib.parse.quote(self._project)}"
            f"/_apis/wit/classificationnodes/{structure}?{urllib.parse.urlencode(query)}"
        )
        return self._request("GET", url)

    def create_work_item(
        self,
        work_item_type: str,
        operations: list[dict[str, Any]],
        bypass_rules: bool = False,
    ) -> dict[str, Any]:
        query = {"api-version": API_VERSION}
        if bypass_rules:
            query["bypassRules"] = "true"
        url = (
            f"{self._org_url}/{urllib.parse.quote(self._project)}/_apis/wit/workitems/"
            f"${urllib.parse.quote(work_item_type)}?{urllib.parse.urlencode(query)}"
        )
        return self._request("POST", url, operations, content_type="application/json-patch+json")

    def update_work_item(
        self,
        work_item_id: int,
        operations: list[dict[str, Any]],
        bypass_rules: bool = False,
    ) -> dict[str, Any]:
        query = {"api-version": API_VERSION}
        if bypass_rules:
            query["bypassRules"] = "true"
        url = f"{self._org_url}/_apis/wit/workitems/{work_item_id}?{urllib.parse.urlencode(query)}"
        return self._request("PATCH", url, operations, content_type="application/json-patch+json")


# --------------------------------------------------------------------------------------
# Sync
# --------------------------------------------------------------------------------------


def parse_tags(value: str | None) -> list[str]:
    return [tag.strip() for tag in (value or "").split(";") if tag.strip()]


def identity_matches(current: Any, desired: str) -> bool:
    """System.AssignedTo comes back as an identity object, not the string we send."""
    if not desired:
        return True
    if current is None:
        return False
    if isinstance(current, str):
        candidates = [current]
    else:
        candidates = [
            str(current.get(key, ""))
            for key in ("uniqueName", "mailAddress", "displayName", "principalName")
        ]
    wanted = desired.strip().lower()
    return any(value.strip().lower() == wanted for value in candidates if value)


def _extract_identity_value(value: Any) -> str | None:
    """Resolve an Azure DevOps identity object or string to a clean assignee string, or None."""
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, dict):
        if value.get("inactive") is True:
            return None
        for key in ("uniqueName", "mailAddress", "principalName", "displayName"):
            raw = value.get(key)
            if isinstance(raw, str):
                stripped = raw.strip()
                if stripped:
                    return stripped
    return None


def _inspect_parent_create_defaults(
    parent: dict[str, Any] | None,
    target_project: str | None = None,
) -> tuple[dict[str, str], set[str]]:
    """Extract create-time defaults and cross-project skipped classification fields from a parent."""
    if not isinstance(parent, dict):
        return {}, set()
    fields = parent.get("fields")
    if not isinstance(fields, dict):
        return {}, set()

    defaults: dict[str, str] = {}
    skipped_cross_project: set[str] = set()
    raw_parent_project = fields.get("System.TeamProject")
    parent_project = raw_parent_project.strip() if isinstance(raw_parent_project, str) else ""
    expected_project = target_project.strip() if isinstance(target_project, str) else ""
    project_mismatch = bool(
        parent_project
        and expected_project
        and parent_project.lower() != expected_project.lower()
    )
    for field_name in (FIELD_AREA, FIELD_ITERATION):
        raw = fields.get(field_name)
        if not isinstance(raw, str):
            continue
        stripped = raw.strip()
        if not stripped:
            continue
        root_segment = stripped.split("\\", 1)[0].strip()
        root_mismatch = bool(
            expected_project and root_segment.lower() != expected_project.lower()
        )
        if project_mismatch or root_mismatch:
            skipped_cross_project.add(field_name)
        else:
            defaults[field_name] = stripped

    assignee = _extract_identity_value(fields.get(FIELD_ASSIGNED_TO))
    if assignee:
        defaults[FIELD_ASSIGNED_TO] = assignee
    return defaults, skipped_cross_project


def _parent_create_defaults(
    parent: dict[str, Any] | None,
    target_project: str | None = None,
) -> dict[str, str]:
    """Extract create-time default area, iteration, and assignee fields from a parent work item."""
    defaults, _ = _inspect_parent_create_defaults(parent, target_project=target_project)
    return defaults


def _resolve_create_fields(
    desired_fields: dict[str, Any],
    parent_defaults: dict[str, str],
) -> dict[str, Any]:
    """Return create-time fields with parent defaults applied for omitted CLI flags."""
    resolved = dict(desired_fields)
    for field_name in (FIELD_AREA, FIELD_ITERATION, FIELD_ASSIGNED_TO):
        existing = resolved.get(field_name)
        if isinstance(existing, str):
            stripped = existing.strip()
            if stripped:
                resolved[field_name] = stripped
                continue
            resolved.pop(field_name, None)
        elif existing is not None:
            continue
        if field_name in parent_defaults:
            resolved[field_name] = parent_defaults[field_name]
    return resolved


def _format_create_fields_summary(
    create_fields: dict[str, Any],
    desired_fields: dict[str, Any],
    offline: bool = False,
    skipped_cross_project: Iterable[str] = (),
) -> str:
    skipped_set = set(skipped_cross_project)
    parts: list[str] = []
    for label, field_name in (
        ("assignee", FIELD_ASSIGNED_TO),
        ("iteration", FIELD_ITERATION),
        ("area", FIELD_AREA),
    ):
        value = create_fields.get(field_name)
        if isinstance(value, str) and value.strip():
            raw_desired = desired_fields.get(field_name)
            is_override = isinstance(raw_desired, str) and bool(raw_desired.strip())
            source = "override" if is_override else "inherited"
            parts.append(f"{label}={value.strip()} ({source})")
        elif offline:
            parts.append(f"{label}=(parent unknown; offline)")
        elif field_name in skipped_set:
            parts.append(f"{label}=(skipped; cross-project parent)")
        else:
            parts.append(f"{label}=(unset)")
    return ", ".join(parts)


def build_desired(story: Story, args: argparse.Namespace, existing_type: str = "") -> dict[str, Any]:
    description = markdown_to_html(story.description_markdown(include_context=not args.no_context))
    acceptance = markdown_to_html(story.acceptance_criteria) if story.acceptance_criteria else ""
    state = map_state(story.status) if not args.no_state else None
    work_item_type = resolve_work_item_type(story, getattr(args, "work_item_type", DEFAULT_WORK_ITEM_TYPE_ARG))
    # An existing item keeps its type, so its description goes in the field that type shows.
    shown_type = (existing_type or work_item_type).strip().lower()
    description_field = FIELD_REPRO_STEPS if shown_type == "bug" else FIELD_DESCRIPTION

    if story.is_epic:
        tags = [args.tag_prefix, f"epic-{story.epic}", f"story-{story.key}"]
    else:
        tags = [args.tag_prefix, story.group, story.item_tag]
    tags.extend(args.extra_tag)

    payload: dict[str, Any] = {
        FIELD_TITLE: story.work_item_title,
        description_field: description,
        FIELD_ACCEPTANCE: acceptance,
    }
    if state:
        payload[FIELD_STATE] = state
    # Only sent when supplied (non-blank), so an unset flag never wipes a value set by hand in ADO.
    area_path = args.area_path.strip() if isinstance(args.area_path, str) else ""
    iteration_path = args.iteration_path.strip() if isinstance(args.iteration_path, str) else ""
    assigned_to = args.assigned_to.strip() if isinstance(args.assigned_to, str) else ""
    if area_path:
        payload[FIELD_AREA] = area_path
    if iteration_path:
        payload[FIELD_ITERATION] = iteration_path
    if assigned_to:
        payload[FIELD_ASSIGNED_TO] = assigned_to
    if story.points is not None:
        payload[args.points_field] = story.points

    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:12]
    tags.append(f"{SYNC_TAG_PREFIX}{digest}")

    return {"fields": payload, "tags": tags, "hash": digest, "state": state}


def _ado_record_from_item(item: dict[str, Any]) -> dict[str, Any]:
    fields = item.get("fields", {})
    tags = parse_tags(fields.get(FIELD_TAGS))
    lower_tags = {tag.lower() for tag in tags}
    sync_hash = next(
        (tag[len(SYNC_TAG_PREFIX) :] for tag in lower_tags if tag.startswith(SYNC_TAG_PREFIX)),
        None,
    )
    return {
        "id": item["id"],
        "fields": fields,
        "tags": tags,
        "hash": sync_hash,
    }


def _batch_fields(points_field: str) -> list[str]:
    return [
        FIELD_TITLE,
        FIELD_STATE,
        FIELD_TAGS,
        FIELD_AREA,
        FIELD_ITERATION,
        FIELD_ASSIGNED_TO,
        points_field,
        "System.WorkItemType",
        "System.TeamProject",
    ]


def find_existing_children(
    client: AdoClient, parent_id: int, points_field: str = DEFAULT_POINTS_FIELD
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fetch parent (with relations) and return (parent_work_item, normalized_child_records)."""
    parent = client.get_work_item(parent_id, expand="relations")
    child_ids: list[int] = []
    for relation in parent.get("relations") or []:
        if relation.get("rel") != "System.LinkTypes.Hierarchy-Forward":
            continue
        match = re.search(r"/workItems/(\d+)$", relation.get("url", ""), re.IGNORECASE)
        if match:
            child_ids.append(int(match.group(1)))

    if not child_ids:
        return parent, []

    items = client.get_work_items_batch(child_ids, _batch_fields(points_field))
    return parent, [_ado_record_from_item(item) for item in items]


def _index_children(records: Sequence[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    by_tag: dict[str, dict[str, Any]] = {}
    by_story_title: dict[str, dict[str, Any]] = {}
    for record in records:
        for tag in record["tags"]:
            lower = tag.lower()
            if lower.startswith(("story-", ITEM_TAG_PREFIX)):
                by_tag[lower] = record
        title_match = re.match(
            rf"^\s*Story\s+(\d+\.{STORY_ID})\s*[:—-]",
            record["fields"].get(FIELD_TITLE, ""),
            re.IGNORECASE,
        )
        if title_match:
            by_story_title[title_match.group(1).lower()] = record
    return {"by_tag": by_tag, "by_story_title": by_story_title}


def _match_by_tag(by_tag: dict[str, dict[str, Any]], story: Story) -> dict[str, Any] | None:
    current = by_tag.get(story.item_tag.lower())
    if current is None and story.legacy_item_tag:
        current = by_tag.get(story.legacy_item_tag.lower())
    return current


def find_existing(
    client: AdoClient, parent_id: int, epic: int, points_field: str = DEFAULT_POINTS_FIELD
) -> dict[str, dict[str, Any]]:
    """Backwards-compatible epic child lookup keyed by epic story number."""
    _, records = find_existing_children(client, parent_id, points_field)
    existing: dict[str, dict[str, Any]] = {}
    for record in records:
        tags = {tag.lower() for tag in record["tags"]}
        number: str | None = None

        for tag in tags:
            tag_match = re.fullmatch(rf"story-{epic}\.({STORY_ID})", tag)
            if tag_match:
                number = tag_match.group(1).lower()
                break
        if number is None:
            title_match = re.match(
                rf"^\s*Story\s+{epic}\.({STORY_ID})\s*[:—-]",
                record["fields"].get(FIELD_TITLE, ""),
                re.IGNORECASE,
            )
            if title_match:
                number = title_match.group(1).lower()
        if number is None:
            continue
        existing[number] = record
    return existing


def parse_parent_map(specs: Sequence[str]) -> dict[str, int]:
    """Parse repeatable '--parent-map group=id,item=id' values into a lowercase key -> parent_id dict."""
    mapping: dict[str, int] = {}
    for spec in specs:
        for token in spec.split(","):
            token = token.strip()
            if not token:
                continue
            if "=" not in token:
                raise ValueError(f"--parent-map: expected 'group_or_item=parent_id', got '{token}'.")
            key, raw_id = token.split("=", 1)
            key = key.strip().replace("\\", "/").lower()
            if key.startswith("./"):
                key = key[2:]
            raw_id = raw_id.strip()
            if not key:
                raise ValueError(f"--parent-map: empty key in '{token}'.")
            try:
                parent_id = int(raw_id)
            except ValueError:
                raise ValueError(
                    f"--parent-map: parent id for '{key}' must be a positive integer, got '{raw_id}'."
                ) from None
            if parent_id <= 0:
                raise ValueError(
                    f"--parent-map: parent id for '{key}' must be a positive integer, got '{raw_id}'."
                )
            mapping[key] = parent_id
    return mapping


def find_duplicate_item_tags(stories: Sequence[Story]) -> dict[str, list[Story]]:
    """Return any item_tag values claimed by more than one selected story."""
    by_tag: dict[str, list[Story]] = {}
    for story in stories:
        by_tag.setdefault(story.item_tag.lower(), []).append(story)
    return {tag: items for tag, items in by_tag.items() if len(items) > 1}


def find_duplicate_ado_ids(stories: Sequence[Story]) -> dict[int, list[Story]]:
    """Return any frontmatter ado_work_item_id values claimed by more than one selected story."""
    by_id: dict[int, list[Story]] = {}
    for story in stories:
        if story.ado_work_item_id is not None:
            by_id.setdefault(story.ado_work_item_id, []).append(story)
    return {work_item_id: items for work_item_id, items in by_id.items() if len(items) > 1}


def resolve_parent_ids(
    stories: Sequence[Story],
    default_parent_id: int | None,
    parent_map: dict[str, int],
) -> tuple[list[int], list[str]]:
    """Resolve a confirmed parent ID for every story. Returns (parent_ids, missing_groups)."""
    if default_parent_id is not None and default_parent_id <= 0:
        raise ValueError(f"--parent-id must be a positive integer, got {default_parent_id}.")

    resolved: list[int] = []
    missing_groups: list[str] = []

    for story in stories:
        candidates = [story.key.lower(), story.source.lower()]
        if story.record_path is not None:
            candidates.append(story.record_path.name.lower())
            candidates.append(story.record_path.stem.lower())
        candidates.append(story.group.lower())

        parent_id: int | None = None
        for key in candidates:
            if key in parent_map:
                parent_id = parent_map[key]
                break
        if parent_id is None:
            parent_id = default_parent_id

        if parent_id is None:
            if story.group not in missing_groups:
                missing_groups.append(story.group)
        else:
            resolved.append(parent_id)

    return resolved, missing_groups


def print_classification_tree(node: dict[str, Any], project: str, prefix: str = "") -> None:
    """Print the backslash paths accepted by --iteration-path / --area-path."""
    path = f"{prefix}\\{node['name']}" if prefix else project
    attributes = node.get("attributes") or {}
    window = ""
    if attributes.get("startDate") or attributes.get("finishDate"):
        window = f"   [{str(attributes.get('startDate'))[:10]} .. {str(attributes.get('finishDate'))[:10]}]"
    print(f"  {path}{window}")
    for child in node.get("children") or []:
        print_classification_tree(child, project, path)


def assign_points(stories: Sequence[Story], args: argparse.Namespace) -> list[str]:
    """Resolve story points. Precedence: --points > --points-file > story file > --points-default.

    Stories with no estimate keep `points = None`, so the field is never sent and an
    estimate already set by hand in Azure DevOps is left alone.
    """
    inline = parse_points_arg(args.points)
    from_file = load_points_file(args.points_file) if args.points_file else {}
    missing: list[str] = []

    for story in stories:
        lookup_keys = [_normalize_lookup_key(story.key)]
        if story.epic is not None:
            lookup_keys.append(_normalize_lookup_key(f"{story.epic}.{story.number}"))
        else:
            lookup_keys.append(_normalize_lookup_key(story.source))
            if story.record_path is not None:
                lookup_keys.append(_normalize_lookup_key(story.record_path.name))
                lookup_keys.append(_normalize_lookup_key(story.record_path.stem))

        for source, mapping in (("--points", inline), (str(args.points_file), from_file)):
            raw = None
            for key in lookup_keys:
                if key in mapping and mapping[key] not in (None, ""):
                    raw = mapping[key]
                    break
            if raw not in (None, ""):
                story.points = parse_points_value(raw, f"{source} [{story.key}]")
                break
        else:
            if story.points_hint:
                story.points = parse_points_value(story.points_hint, f"{story.source} [{story.key}]")
            elif args.points_default:
                story.points = parse_points_value(args.points_default, f"--points-default [{story.key}]")
            else:
                missing.append(story.key)
    return missing


def merge_tags(current: Iterable[str], desired: Iterable[str]) -> list[str]:
    """Keep manually-added tags; replace the bmad-sync-* hash tag."""
    kept = [tag for tag in current if not tag.lower().startswith(SYNC_TAG_PREFIX)]
    merged = list(kept)
    for tag in desired:
        if not any(existing.lower() == tag.lower() for existing in merged):
            merged.append(tag)
    return merged


def add(operations: list[dict[str, Any]], path: str, value: Any) -> None:
    operations.append({"op": "add", "path": path, "value": value})


def _maybe_record_metadata(
    story: Story,
    work_item_id: int,
    parent_id: int | None,
    args: argparse.Namespace,
    metadata_errors: list[str] | None = None,
) -> int:
    """Record or report ADO metadata write-back for one story. Returns 1 if written to disk, else 0."""
    if getattr(args, "no_write_metadata", False):
        return 0
    if story.record_path is None:
        print(f"    (no markdown plan file for {story.display_label}; skipping frontmatter metadata write-back)")
        return 0

    ado_url = build_ado_work_item_url(args.org_url, args.project, work_item_id)
    needs_update = (
        story.ado_metadata_from_secondary
        or story.ado_work_item_id != work_item_id
        or (parent_id is not None and story.ado_parent_id != parent_id)
        or story.ado_url != ado_url
    )
    if not needs_update:
        return 0

    parent_desc = f" ado_parent_id={parent_id}" if parent_id is not None else ""
    if args.dry_run:
        print(
            f"    [dry-run] METADATA {story.source} <- "
            f"ado_work_item_id={work_item_id}{parent_desc}"
        )
        return 0

    try:
        wrote = write_ado_metadata(story.record_path, work_item_id, ado_url, parent_id)
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Failed to write ADO metadata to {story.source} (work item #{work_item_id}): {exc}"
        print(f"ERROR: {msg}", file=sys.stderr)
        if metadata_errors is not None:
            metadata_errors.append(msg)
        return 0
    story.ado_work_item_id = work_item_id
    story.ado_url = ado_url
    if parent_id is not None:
        story.ado_parent_id = parent_id
    story.ado_metadata_from_secondary = False
    if wrote:
        print(f"    METADATA {story.source} <- ado_work_item_id={work_item_id}{parent_desc}")
        return 1
    return 0


def sync(
    client: AdoClient,
    stories: Sequence[Story],
    args: argparse.Namespace,
    parent_ids: Sequence[int] | None = None,
    prefetched_children: dict[int, list[dict[str, Any]]] | None = None,
    prefetched_parents: dict[int, dict[str, Any]] | None = None,
) -> int:
    if parent_ids is None:
        if args.parent_id is None:
            raise AdoError("No parent ID resolved for sync.")
        if args.parent_id <= 0:
            raise AdoError(f"--parent-id must be a positive integer, got {args.parent_id}.")
        resolved_parents = [args.parent_id for _ in stories]
    else:
        resolved_parents = list(parent_ids)
        if len(resolved_parents) != len(stories):
            raise AdoError(
                f"Resolved parent_ids count ({len(resolved_parents)}) does not match stories count ({len(stories)})."
            )
        if any(not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 for pid in resolved_parents):
            raise AdoError(f"All parent IDs must be positive integers, got {resolved_parents!r}.")

    duplicates = find_duplicate_item_tags(stories)
    if duplicates:
        details = "; ".join(
            f"'{tag}' ({', '.join(item.source for item in items)})"
            for tag, items in sorted(duplicates.items())
        )
        raise AdoError(f"Duplicate BMad item tag collision detected: {details}")

    dup_ado_ids = find_duplicate_ado_ids(stories)
    if dup_ado_ids:
        details = "; ".join(
            f"#{wid} ({', '.join(item.source for item in items)})"
            for wid, items in sorted(dup_ado_ids.items())
        )
        raise AdoError(f"Duplicate ado_work_item_id collision detected: {details}")

    children_index: dict[int, dict[str, dict[str, dict[str, Any]]]] = {}
    children_by_parent_id: dict[int, dict[int, dict[str, Any]]] = {}
    items_by_id: dict[int, dict[str, Any]] = {}
    parent_defaults_by_id: dict[int, dict[str, str]] = {}
    skipped_cross_project_by_id: dict[int, set[str]] = {}
    is_offline = bool(args.dry_run and getattr(args, "offline", False))
    target_project = (
        getattr(args, "project", None)
        or getattr(client, "_project", None)
        or getattr(client, "project", None)
    )

    if not is_offline:
        unique_parents = list(dict.fromkeys(resolved_parents))
        for pid in unique_parents:
            parent_item: dict[str, Any] | None = None
            if prefetched_children is not None and pid in prefetched_children:
                records = prefetched_children[pid]
                if prefetched_parents is not None:
                    parent_item = prefetched_parents.get(pid)
            else:
                parent_item, records = find_existing_children(client, pid, args.points_field)
            defaults, skipped_cp = _inspect_parent_create_defaults(
                parent_item, target_project=target_project
            )
            parent_defaults_by_id[pid] = defaults
            skipped_cross_project_by_id[pid] = skipped_cp
            children_index[pid] = _index_children(records)
            by_id = children_by_parent_id.setdefault(pid, {})
            for record in records:
                by_id[record["id"]] = record
                items_by_id[record["id"]] = record

        if not args.points_only:
            direct_ids = [
                story.ado_work_item_id
                for story in stories
                if story.ado_work_item_id is not None and story.ado_work_item_id not in items_by_id
            ]
            if direct_ids:
                unique_direct_ids = list(dict.fromkeys(direct_ids))
                fetched = client.get_work_items_batch(unique_direct_ids, _batch_fields(args.points_field))
                for raw_item in fetched:
                    record = _ado_record_from_item(raw_item)
                    items_by_id[record["id"]] = record

    created = updated = skipped = metadata_written = 0
    metadata_errors: list[str] = []

    for story, parent_id in zip(stories, resolved_parents, strict=True):
        current: dict[str, Any] | None = None
        matched_in_parent = False
        parent_children_by_id = children_by_parent_id.get(parent_id, {})

        if args.points_only:
            if story.ado_work_item_id is not None and story.ado_work_item_id in parent_children_by_id:
                current = parent_children_by_id[story.ado_work_item_id]
                matched_in_parent = True
            elif parent_id in children_index:
                idx = children_index[parent_id]
                current = _match_by_tag(idx["by_tag"], story)
                if current is None and story.is_epic:
                    current = idx["by_story_title"].get(story.key.lower())
                if current is not None:
                    matched_in_parent = True
        else:
            if story.ado_work_item_id is not None and story.ado_work_item_id in parent_children_by_id:
                current = parent_children_by_id[story.ado_work_item_id]
                matched_in_parent = True
            elif story.ado_work_item_id is not None and story.ado_work_item_id in items_by_id:
                candidate = items_by_id[story.ado_work_item_id]
                actual_project = str(candidate["fields"].get("System.TeamProject") or "").strip()
                if actual_project and actual_project.lower() != args.project.strip().lower():
                    raise AdoError(
                        f"{story.display_label} references ado_work_item_id={candidate['id']} in project "
                        f"'{actual_project}', expected '{args.project}'; refusing to overwrite."
                    )
                expected_wit = resolve_work_item_type(story, args.work_item_type)
                actual_wit = str(candidate["fields"].get("System.WorkItemType") or "").strip()
                allowed_wits = {
                    expected_wit.lower(),
                    "user story",
                    "bug",
                    "product backlog item",
                    "issue",
                }
                if actual_wit and actual_wit.lower() not in allowed_wits:
                    raise AdoError(
                        f"{story.display_label} references ado_work_item_id={candidate['id']} of type "
                        f"'{actual_wit}' (expected '{expected_wit}'); refusing to overwrite."
                    )
                current = candidate
                matched_in_parent = False
                print(
                    f"WARNING: {story.display_label} matched existing work item #{current['id']} "
                    f"directly via ado_work_item_id, which is not a direct child of parent #{parent_id}; "
                    "preserving existing ado_parent_id.",
                    file=sys.stderr,
                )
            else:
                if parent_id in children_index:
                    idx = children_index[parent_id]
                    current = _match_by_tag(idx["by_tag"], story)
                    if current is None and story.is_epic:
                        current = idx["by_story_title"].get(story.key.lower())
                    if current is not None:
                        matched_in_parent = True
                if (
                    current is None
                    and story.ado_work_item_id is not None
                    and not is_offline
                ):
                    print(
                        f"WARNING: {story.display_label} has ado_work_item_id={story.ado_work_item_id} "
                        "in frontmatter, but that work item was not found in Azure DevOps "
                        "(deleted or inaccessible); falling back to creating a replacement.",
                        file=sys.stderr,
                    )

        if args.points_only:
            if current is None:
                if story.ado_work_item_id is not None and not is_offline:
                    print(
                        f"WARNING: {story.display_label} has ado_work_item_id={story.ado_work_item_id}, "
                        f"which is not a child of parent #{parent_id}.",
                        file=sys.stderr,
                    )
                raise AdoError(
                    f"{story.display_label} is not an existing child of parent #{parent_id}; "
                    "points-only mode will not create work items."
                )
            if story.points is None:
                raise AdoError(f"{story.display_label} has no estimate for points-only mode.")

            current_points = current["fields"].get(args.points_field)
            if current_points == story.points:
                print(f"  unchanged #{current['id']}  {story.display_label}  ({story.points}pt)")
                metadata_written += _maybe_record_metadata(
                    story, current["id"], parent_id, args, metadata_errors
                )
                skipped += 1
                continue

            operations = [
                {
                    "op": "add",
                    "path": "/fields/" + args.points_field,
                    "value": story.points,
                }
            ]
            if args.dry_run:
                pts_label = "(unset)" if current_points is None else current_points
                print(
                    f"  [dry-run] UPDATE #{current['id']}  {story.display_label}  "
                    f"({args.points_field}: {pts_label} -> {story.points})"
                )
                _maybe_record_metadata(story, current["id"], parent_id, args, metadata_errors)
                updated += 1
                continue

            client.update_work_item(current["id"], operations, args.bypass_rules)
            print(f"  UPDATED #{current['id']}  {story.display_label}  ({story.points}pt)")
            metadata_written += _maybe_record_metadata(
                story, current["id"], parent_id, args, metadata_errors
            )
            updated += 1
            continue

        existing_type = ""
        legacy_plan = story.record_path is not None and story.record_path.name.lower().endswith("-plan.md")
        if current is not None and not legacy_plan:
            existing_type = str(current["fields"].get("System.WorkItemType") or "")
        desired = build_desired(story, args, existing_type)
        work_item_type = resolve_work_item_type(story, args.work_item_type)

        if current is None:
            parent_defaults = parent_defaults_by_id.get(parent_id, {})
            create_fields = _resolve_create_fields(desired["fields"], parent_defaults)
            fields_summary = _format_create_fields_summary(
                create_fields,
                desired["fields"],
                offline=is_offline,
                skipped_cross_project=skipped_cross_project_by_id.get(parent_id, ()),
            )
            operations = []
            for field_name, value in create_fields.items():
                # State is applied after creation so a New -> Closed transition cannot fail it.
                if field_name == FIELD_STATE or value == "":
                    continue
                add(operations, "/fields/" + field_name, value)
            # The sync digest claims the state too, so it waits for the call that applies a non-default state.
            # Otherwise a failed state change would read as "unchanged" on the next run.
            digest_waits = desired["state"] not in (None, "New")
            create_tags = [
                tag for tag in desired["tags"] if not (digest_waits and tag.startswith(SYNC_TAG_PREFIX))
            ]
            add(operations, "/fields/" + FIELD_TAGS, "; ".join(create_tags))
            relation_comment = (
                f"BMad Epic {story.epic} sync" if story.is_epic else f"BMad {story.group} sync"
            )
            add(
                operations,
                "/relations/-",
                {
                    "rel": "System.LinkTypes.Hierarchy-Reverse",
                    "url": f"{args.org_url.rstrip('/')}/_apis/wit/workItems/{parent_id}",
                    "attributes": {"comment": relation_comment},
                },
            )

            if args.dry_run:
                print(
                    f"  [dry-run] CREATE  [{work_item_type}] {story.work_item_title}  "
                    f"(parent #{parent_id}, state -> {desired['state'] or 'default'})"
                )
                print(f"    {fields_summary}")
                if not getattr(args, "no_write_metadata", False):
                    if story.record_path is not None:
                        print(
                            f"    [dry-run] METADATA {story.source} <- "
                            f"ado_work_item_id=<new> ado_parent_id={parent_id}"
                        )
                    else:
                        print(
                            f"    (no markdown plan file for {story.display_label}; "
                            "skipping frontmatter metadata write-back)"
                        )
                created += 1
                continue

            item = client.create_work_item(work_item_type, operations, args.bypass_rules)
            new_id = item["id"]
            # Record ADO metadata immediately so a failed follow-up state PATCH never orphans the created item locally.
            metadata_written += _maybe_record_metadata(story, new_id, parent_id, args, metadata_errors)
            created_record = _ado_record_from_item(item)
            if not created_record["tags"]:
                created_record["tags"] = create_tags
                created_record["hash"] = None if digest_waits else desired["hash"]
            items_by_id[new_id] = created_record
            children_by_parent_id.setdefault(parent_id, {})[new_id] = created_record
            parent_idx = children_index.setdefault(parent_id, {"by_tag": {}, "by_story_title": {}})
            parent_idx["by_tag"][story.item_tag.lower()] = created_record
            if story.is_epic:
                parent_idx["by_story_title"][story.key.lower()] = created_record
            # Set the state in a second call so a New -> Closed transition cannot fail the create.
            state_ops: list[dict[str, Any]] = []
            if desired["state"] and desired["state"] != item.get("fields", {}).get(FIELD_STATE):
                add(state_ops, "/fields/" + FIELD_STATE, desired["state"])
            if digest_waits:
                add(state_ops, "/fields/" + FIELD_TAGS, "; ".join(desired["tags"]))
            if state_ops:
                client.update_work_item(new_id, state_ops, args.bypass_rules)
            print(
                f"  CREATED #{new_id}  [{work_item_type}] {story.work_item_title}  "
                f"(parent #{parent_id}, state -> {desired['state'] or 'default'})"
            )
            print(f"    {fields_summary}")
            created += 1
            continue

        effective_parent_id = parent_id if matched_in_parent else story.ado_parent_id

        if current["hash"] == desired["hash"] and not args.force:
            print(f"  unchanged #{current['id']}  {story.display_label}")
            metadata_written += _maybe_record_metadata(
                story, current["id"], effective_parent_id, args, metadata_errors
            )
            skipped += 1
            continue

        operations = []
        for field_name, value in desired["fields"].items():
            if field_name == FIELD_STATE or value == "":
                continue
            if field_name == FIELD_ASSIGNED_TO:
                if not identity_matches(current["fields"].get(field_name), value):
                    add(operations, "/fields/" + field_name, value)
                continue
            if current["fields"].get(field_name) != value:
                add(operations, "/fields/" + field_name, value)

        merged_tags = merge_tags(current["tags"], desired["tags"])
        if merged_tags != current["tags"]:
            add(operations, "/fields/" + FIELD_TAGS, "; ".join(merged_tags))

        if desired["state"] and current["fields"].get(FIELD_STATE) != desired["state"]:
            add(operations, "/fields/" + FIELD_STATE, desired["state"])

        if not operations:
            print(f"  unchanged #{current['id']}  {story.display_label}")
            metadata_written += _maybe_record_metadata(
                story, current["id"], effective_parent_id, args, metadata_errors
            )
            skipped += 1
            continue

        if args.dry_run:
            changed = ", ".join(op["path"].rsplit("/", 1)[-1] for op in operations)
            print(f"  [dry-run] UPDATE #{current['id']}  {story.display_label}  ({changed})")
            _maybe_record_metadata(story, current["id"], effective_parent_id, args, metadata_errors)
            updated += 1
            continue

        client.update_work_item(current["id"], operations, args.bypass_rules)
        print(f"  UPDATED #{current['id']}  {story.display_label}")
        metadata_written += _maybe_record_metadata(
            story, current["id"], effective_parent_id, args, metadata_errors
        )
        updated += 1

    err_suffix = f" metadata_errors={len(metadata_errors)}" if metadata_errors else ""
    print(
        f"\nDone. created={created} updated={updated} unchanged={skipped} "
        f"metadata_written={metadata_written}{err_suffix}"
    )
    return 1 if metadata_errors else 0


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Discover and sync BMad work items (epic stories, standalone plans, forged briefs, "
            "and backlog stories/bugs) into Azure DevOps, recording ADO metadata in frontmatter."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--project-root",
        type=Path,
        default=None,
        help="Project root containing _bmad/ (auto-detected from cwd when omitted).",
    )
    parser.add_argument(
        "--org-url",
        default=None,
        help="Azure DevOps organisation URL (auto-detected from git remote, or pass --org-url).",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Azure DevOps project name (auto-detected from git remote origin when omitted).",
    )
    parser.add_argument(
        "--parent-id",
        type=int,
        default=None,
        help="Confirmed parent work item id for all selected items (no default; or use --parent-map).",
    )
    parser.add_argument(
        "--parent-map",
        action="append",
        default=[],
        help=(
            "Per-group or per-item parent work item IDs, e.g. "
            "'standalone=4000,standalone-bugs=4001' or 'epic-21=4010' (repeatable)."
        ),
    )
    parser.add_argument(
        "--epic",
        type=int,
        default=None,
        help="Optional epic number filter. Omit for unified discovery across epics, standalone plans, forged briefs, and backlog.",
    )
    parser.add_argument(
        "--group",
        action="append",
        default=[],
        help=(
            "Filter by group name(s), comma-separated or repeatable: "
            "epic-N, standalone, standalone-bugs, forged, backlog-stories, backlog-bugs."
        ),
    )
    parser.add_argument(
        "--file",
        action="append",
        default=[],
        help="Explicit markdown record file(s) to select (repeatable; includes synced or superseded files).",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="List discovered BMad items grouped cleanly with zero network calls and zero disk writes, then exit.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="With --discover, emit machine-readable JSON.",
    )
    parser.add_argument(
        "--include-synced",
        action="store_true",
        help="Include items that already have ado_work_item_id recorded in YAML frontmatter.",
    )
    parser.add_argument(
        "--unsynced-only",
        action="store_true",
        help="Restrict selection to items missing ado_work_item_id in YAML frontmatter.",
    )
    parser.add_argument(
        "--no-write-metadata",
        action="store_true",
        help="Do not write ado_work_item_id, ado_url, and ado_parent_id back to local markdown frontmatter.",
    )
    parser.add_argument(
        "--work-item-type",
        default=DEFAULT_WORK_ITEM_TYPE_ARG,
        help=(
            "Work item type to create. 'auto' maps bug/bugfix records to 'Bug' and everything else "
            "to 'User Story'; pass an explicit value (e.g. 'User Story' or 'Bug') to override all."
        ),
    )
    parser.add_argument(
        "--store",
        type=Path,
        default=None,
        help="BMad ticket store / output folder (defaults to <project-root>/_bmad-output).",
    )
    parser.add_argument(
        "--initiative",
        default="",
        help="Initiative folder name, when the epic id appears in more than one initiative.",
    )
    parser.add_argument(
        "--only",
        default="",
        help="Comma-separated story numbers/ranges or item slugs to sync, e.g. '2,4,11-16,17a'. Empty = all.",
    )
    parser.add_argument(
        "--area-path",
        default="",
        help=(
            "System.AreaPath, e.g. 'MyProject\\\\Platform'. When omitted, new child items "
            "inherit the confirmed parent's area path on creation (when in the same project) "
            "while existing items remain untouched on update. When supplied, overrides the "
            "parent value on create AND update."
        ),
    )
    parser.add_argument(
        "--iteration-path",
        default="",
        help=(
            "System.IterationPath, e.g. 'MyProject\\\\Sprint 42'. Must be the full backslash "
            "path starting with the project name. When omitted, new child items inherit the "
            "confirmed parent's sprint/iteration path on creation (when in the same project) "
            "while existing items remain untouched on update. When supplied, overrides the "
            "parent value on create AND update."
        ),
    )
    parser.add_argument(
        "--assigned-to",
        default="",
        help=(
            "System.AssignedTo — use the account UPN/email (e.g. user@example.com). "
            "When omitted, new child items inherit the confirmed parent's assignee on creation "
            "while existing items remain untouched on update. When supplied, overrides the "
            "parent value on create AND update."
        ),
    )
    parser.add_argument("--tag-prefix", default="bmad", help="Base tag applied to every synced item.")
    parser.add_argument("--extra-tag", action="append", default=[], help="Additional tag (repeatable).")
    parser.add_argument(
        "--auth",
        choices=("auto", "entra", "pat"),
        default="auto",
        help=(
            "Credential: 'entra' = the signed-in Azure CLI account (az login), 'pat' = a personal "
            "access token, 'auto' = Entra first, PAT when az is missing or not signed in."
        ),
    )
    parser.add_argument("--pat-env", default=DEFAULT_PAT_ENV, help="Env var holding the PAT (--auth pat or the auto fallback).")
    parser.add_argument(
        "--credential-target",
        default=None,
        help=(
            "Windows Credential Manager generic credential target used when the PAT environment "
            "variable is unset (defaults to '<project>-AzureDevOps')."
        ),
    )
    parser.add_argument("--no-state", action="store_true", help="Do not set System.State from story status.")
    parser.add_argument("--no-context", action="store_true", help="Omit the Context section from Description.")
    parser.add_argument("--force", action="store_true", help="Patch even when the sync hash is unchanged.")
    parser.add_argument(
        "--bypass-rules",
        action="store_true",
        help="Send bypassRules=true (needs Bypass Rules permission; useful for locked state transitions).",
    )
    parser.add_argument(
        "--points",
        default="",
        help=(
            "Inline estimates: '15.2=3,15.4=20h'. Accepts points (0.5|1|2|3|5) or man-hours "
            "('20h'), converted via the team scale: <=6h=1, <=12h=2, <=18h=3, <=30h=5, "
            ">30h is an 8+ and is rejected as needing a split."
        ),
    )
    parser.add_argument(
        "--points-file",
        type=Path,
        default=None,
        help="Estimates map: JSON object or plain 'story = value' lines. Overridden by --points.",
    )
    parser.add_argument(
        "--points-default",
        default="",
        help="Fallback estimate for stories absent from every other source. Omit to leave them unset.",
    )
    parser.add_argument(
        "--points-field",
        default=DEFAULT_POINTS_FIELD,
        help="Points field reference name. Scrum projects use Microsoft.VSTS.Scheduling.Effort.",
    )
    parser.add_argument(
        "--points-only",
        action="store_true",
        help="Update only the points field on existing child items; leave content, state, and tags untouched.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show what would happen; write nothing.")
    parser.add_argument(
        "--list-paths",
        action="store_true",
        help="Print the project's valid iteration and area paths, then exit.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="With --dry-run, skip all Azure DevOps calls (parse + render only).",
    )
    parser.add_argument("--print-html", action="store_true", help="Print rendered HTML for each story and exit.")
    return parser


def parse_only(spec: str) -> set[str] | None:
    if not spec.strip():
        return None
    wanted: set[str] = set()
    for token in spec.split(","):
        token = token.strip()
        if not token:
            continue
        range_match = re.fullmatch(r"(\d+)-(\d+)", token)
        if range_match:
            low, high = (int(value) for value in range_match.groups())
            if low > high:
                raise ValueError(f"--only: reversed range '{token}' (start > end).")
            wanted.update(str(number) for number in range(low, high + 1))
        elif re.fullmatch(r"[0-9a-z][0-9a-z._-]*", token, re.IGNORECASE):
            wanted.add(token.lower())
        else:
            raise ValueError(f"--only: invalid story number, range, or item key '{token}'.")
    return wanted


def parse_groups(specs: Sequence[str]) -> set[str] | None:
    wanted: set[str] = set()
    for spec in specs:
        for token in spec.split(","):
            token = token.strip().lower()
            if token:
                wanted.add(token)
    return wanted or None


class CredentialManagerError(RuntimeError):
    """Windows Credential Manager could not be queried."""


def read_windows_credential(target: str) -> str | None:
    """Read a generic credential's UTF-16LE secret without exposing it to stdout."""
    if os.name != "nt":
        return None

    import ctypes
    from ctypes import wintypes

    class Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", wintypes.LPBYTE),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    cred_read = advapi32.CredReadW
    cred_read.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(Credential)),
    ]
    cred_read.restype = wintypes.BOOL
    cred_free = advapi32.CredFree
    cred_free.argtypes = [ctypes.c_void_p]
    cred_free.restype = wintypes.BOOL

    credential = ctypes.POINTER(Credential)()
    if not cred_read(target, 1, 0, ctypes.byref(credential)):  # CRED_TYPE_GENERIC
        error_code = ctypes.get_last_error()
        if error_code == 1168:  # ERROR_NOT_FOUND
            return None
        raise CredentialManagerError(
            f"Windows Credential Manager lookup failed for target '{target}' "
            f"(error {error_code})."
        )

    try:
        record = credential.contents
        if not record.CredentialBlob or record.CredentialBlobSize == 0:
            return ""

        blob = ctypes.string_at(record.CredentialBlob, record.CredentialBlobSize)
        if blob.startswith(b"\xff\xfe") or (len(blob) % 2 == 0 and blob[1::2] and all(byte == 0 for byte in blob[1::2])):
            return blob.decode("utf-16-le").lstrip("\ufeff").rstrip("\x00")
        return blob.rstrip(b"\x00").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CredentialManagerError(
            f"Windows Credential Manager target '{target}' contains a non-text secret."
        ) from exc
    finally:
        cred_free(credential)


def basic_authorization(pat: str) -> str:
    token = base64.b64encode(f":{pat}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def read_az_token() -> tuple[str | None, str]:
    """Return (bearer token, "") from the signed-in Azure CLI account, or (None, reason). Never prints the token."""
    az = shutil.which("az")
    if az is None:
        return None, "the Azure CLI (az) is not installed or not on PATH"
    try:
        result = subprocess.run(
            [
                az,
                "account",
                "get-access-token",
                "--resource",
                AZURE_DEVOPS_RESOURCE_ID,
                "--query",
                "accessToken",
                "--output",
                "tsv",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"az could not be run ({exc.__class__.__name__})"
    token = result.stdout.strip()
    if result.returncode != 0 or not token:
        return None, "az is not signed in (run `az login`)"
    return token, ""


def resolve_auth(args: argparse.Namespace) -> tuple[str, str] | None:
    """Return (Authorization header value, method name), or None after printing guidance to stderr."""
    mode = args.auth
    if mode in ("auto", "entra"):
        token, reason = read_az_token()
        if token:
            return f"Bearer {token}", "Entra"
        if mode == "entra":
            print(f"ERROR: --auth entra needs a signed-in Azure CLI account, but {reason}.", file=sys.stderr)
            return None
        print(f"Note: Entra sign-in unavailable ({reason}); falling back to a PAT.", file=sys.stderr)
    pat = resolve_pat(args)
    if pat is None:
        return None
    return basic_authorization(pat), "PAT"


def resolve_pat(args: argparse.Namespace) -> str | None:
    pat = os.environ.get(args.pat_env, "").strip()
    if pat:
        return pat

    try:
        pat = (read_windows_credential(args.credential_target) or "").strip()
    except CredentialManagerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return None
    if pat:
        return pat

    print(
        f"ERROR: environment variable {args.pat_env} is empty and no usable "
        f"Windows Credential Manager entry was found for '{args.credential_target}'.\n"
        f"  PowerShell : $env:{args.pat_env} = '<pat>'\n"
        f"  bash       : export {args.pat_env}='<pat>'\n"
        f"  Credential Manager target: {args.credential_target}\n"
        "The PAT needs 'Work Items (Read, write & manage)' scope.\n"
        "Never pass the PAT as a command-line argument or store it in source code.",
        file=sys.stderr,
    )
    return None


def _render_discovery(stories: Sequence[Story], args: argparse.Namespace, include_synced: bool) -> int:
    grouped: dict[str, list[Story]] = {}
    for story in stories:
        grouped.setdefault(story.group, []).append(story)

    ordered_groups = sorted(grouped.keys(), key=group_sort_key)

    if args.json:
        payload = {
            "store": str(args.store).replace("\\", "/"),
            "include_synced": include_synced,
            "total": len(stories),
            "groups": {
                group: [
                    {
                        "key": story.key,
                        "group": story.group,
                        "kind": story.kind,
                        "epic": story.epic,
                        "number": story.number,
                        "title": story.title,
                        "work_item_title": story.work_item_title,
                        "work_item_type": resolve_work_item_type(story, args.work_item_type),
                        "record_type": story.record_type,
                        "status": story.status,
                        "ado_state": map_state(story.status) if not args.no_state else None,
                        "source": story.source,
                        "record_path": _relative_source(story.record_path, args.store)
                        if story.record_path is not None
                        else None,
                        "synced": story.is_synced,
                        "ado_work_item_id": story.ado_work_item_id,
                        "ado_url": story.ado_url or None,
                        "ado_parent_id": story.ado_parent_id,
                    }
                    for story in grouped[group]
                ]
                for group in ordered_groups
            },
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    scope = "all (including synced)" if include_synced else "unsynced only"
    print(f"Discovered {len(stories)} BMad item(s) across {len(ordered_groups)} group(s) ({scope}):\n")
    if not stories:
        print("  (none)")
        return 0

    for group in ordered_groups:
        group_items = grouped[group]
        print(f"[{group}] ({len(group_items)} item{'s' if len(group_items) != 1 else ''})")
        for story in group_items:
            wit = resolve_work_item_type(story, args.work_item_type)
            state = map_state(story.status) if not args.no_state else "(unset)"
            sync_badge = f"#{story.ado_work_item_id}" if story.is_synced else "unsynced"
            print(
                f"  {story.key:<38} {wit:<10} {state:<8} {sync_badge:<9} "
                f"{story.title}   <- {story.source}"
            )
        print()

    example_map = ",".join(f"{group}=<ID>" for group in ordered_groups[:3])
    print("Next step: confirm parent work item ID(s) with the user, then preview with --dry-run:")
    print(f"  --parent-id <ID>   (single parent for all selected items)")
    print(f"  --parent-map {example_map}   (per-group or per-item parent IDs)")
    return 0


def _select_stories(args: argparse.Namespace) -> tuple[list[Story], bool, int]:
    """Discover and filter BMad items according to CLI flags. Returns (stories, include_synced, matched_total)."""
    if args.include_synced and args.unsynced_only:
        raise ValueError("Cannot combine --include-synced and --unsynced-only.")
    if args.file and args.epic is not None:
        raise ValueError("Cannot combine --file and --epic.")

    if args.file:
        stories = collect_file_items(args.file, args.store)
    elif args.epic is not None:
        stories = collect_stories(args.store, args.epic, args.initiative)
    else:
        stories = discover_all_items(args.store, args.initiative)

    wanted_groups = parse_groups(args.group)
    if wanted_groups is not None:
        stories = [story for story in stories if story.group.lower() in wanted_groups]

    wanted = parse_only(args.only)
    if wanted is not None:
        stories = [
            story
            for story in stories
            if story.number.lower() in wanted or story.key.lower() in wanted
        ]

    matched_before_sync_filter = len(stories)

    if args.unsynced_only:
        include_synced = False
    elif args.include_synced:
        include_synced = True
    elif args.file or args.points_only or (args.epic is not None and not args.discover):
        include_synced = True
    else:
        include_synced = False

    if not include_synced:
        stories = [story for story in stories if not story.is_synced]

    return stories, include_synced, matched_before_sync_filter


def main(argv: Sequence[str] | None = None) -> int:
    global REPO_ROOT, DEFAULT_STORE
    args = build_parser().parse_args(argv)

    project_root = args.project_root.resolve() if args.project_root is not None else find_project_root()
    REPO_ROOT = project_root
    DEFAULT_STORE = resolve_default_store(project_root)
    if args.store is None:
        args.store = DEFAULT_STORE

    detected_org, detected_project = detect_ado_from_git(project_root)
    if not args.org_url:
        args.org_url = detected_org or DEFAULT_ORG_URL
    if not args.project:
        args.project = detected_project or DEFAULT_PROJECT
    if not args.credential_target:
        args.credential_target = f"{args.project}-AzureDevOps" if args.project else DEFAULT_CREDENTIAL_TARGET

    if args.list_paths:
        if not args.org_url:
            print(
                "ERROR: Could not infer Azure DevOps organization URL from git remote. Pass --org-url <url>.",
                file=sys.stderr,
            )
            return 2
        if not args.project:
            print(
                "ERROR: Could not infer Azure DevOps project from git remote. Pass --project <name>.",
                file=sys.stderr,
            )
            return 2
        auth = resolve_auth(args)
        if auth is None:
            return 2
        client = AdoClient(args.org_url, args.project, *auth)
        try:
            for structure, flag in (("iterations", "--iteration-path"), ("areas", "--area-path")):
                print(f"Valid values for {flag}:")
                print_classification_tree(client.get_classification_nodes(structure), args.project)
                print()
        except AdoError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        return 0

    try:
        stories, include_synced, matched_before_sync_filter = _select_stories(args)
    except (FileNotFoundError, LookupError, ValueError, OSError, tomllib.TOMLDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, (FileNotFoundError, ValueError)) else 1

    if args.discover:
        dup_tags = find_duplicate_item_tags(stories)
        if dup_tags:
            details = "; ".join(
                f"'{tag}' ({', '.join(item.source for item in items)})"
                for tag, items in sorted(dup_tags.items())
            )
            print(f"WARNING: Duplicate BMad item tag collision detected: {details}", file=sys.stderr)
        dup_ids = find_duplicate_ado_ids(stories)
        if dup_ids:
            details = "; ".join(
                f"#{wid} ({', '.join(item.source for item in items)})"
                for wid, items in sorted(dup_ids.items())
            )
            print(f"WARNING: Duplicate ado_work_item_id collision detected: {details}", file=sys.stderr)
        return _render_discovery(stories, args, include_synced)

    if not stories:
        if matched_before_sync_filter > 0 and not include_synced:
            print("All matching BMad items are already synced; pass --include-synced to reconcile.")
            return 0
        if args.epic is not None:
            print(f"No stories found for epic {args.epic}.", file=sys.stderr)
            return 1
        if args.group or args.only or args.file:
            print("No matching BMad items found.", file=sys.stderr)
            return 1
        print("No unsynced BMad items found. Pass --include-synced to re-reconcile synced items.")
        return 0

    duplicates = find_duplicate_item_tags(stories)
    if duplicates:
        details = "; ".join(
            f"'{tag}' ({', '.join(item.source for item in items)})"
            for tag, items in sorted(duplicates.items())
        )
        print(f"ERROR: Duplicate BMad item tag collision detected: {details}", file=sys.stderr)
        return 2

    dup_ado_ids = find_duplicate_ado_ids(stories)
    if dup_ado_ids:
        details = "; ".join(
            f"#{wid} ({', '.join(item.source for item in items)})"
            for wid, items in sorted(dup_ado_ids.items())
        )
        print(f"ERROR: Duplicate ado_work_item_id collision detected: {details}", file=sys.stderr)
        return 2

    try:
        missing_points = assign_points(stories, args)
    except (EstimateError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if not args.print_html:
        try:
            parent_map = parse_parent_map(args.parent_map)
            resolved_parents, missing_groups = resolve_parent_ids(stories, args.parent_id, parent_map)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

        if missing_groups:
            missing_list = ", ".join(missing_groups)
            example = ",".join(f"{group}=<ID>" for group in missing_groups)
            print(
                f"ERROR: Missing confirmed Azure DevOps parent work item ID for group(s): {missing_list}.\n"
                f"  Supply --parent-id <ID> (for all items) or --parent-map {example}\n"
                "  Run --discover first to inspect grouped unsynced items without calling Azure DevOps.",
                file=sys.stderr,
            )
            return 2
    else:
        resolved_parents = []

    if args.epic is not None and not args.file:
        print(f"Epic {args.epic}: {len(stories)} stor{'y' if len(stories) == 1 else 'ies'} resolved")
    else:
        groups = sorted({story.group for story in stories}, key=group_sort_key)
        print(f"Resolved {len(stories)} BMad item(s) across {len(groups)} group(s): {', '.join(groups)}")

    for index, story in enumerate(stories):
        state = map_state(story.status) if not args.no_state else "(unset)"
        points = str(story.points) if story.points is not None else "-"
        wit = resolve_work_item_type(story, args.work_item_type)
        parent_label = f" -> #{resolved_parents[index]}" if resolved_parents else ""
        print(
            f"  {story.key:<24} {wit:<10} {state:<9} {points:>3}pt{parent_label}  "
            f"{story.title}   <- {story.source}"
        )

    total = sum(story.points for story in stories if story.points is not None)
    iteration_arg = args.iteration_path.strip() if isinstance(args.iteration_path, str) else ""
    area_arg = args.area_path.strip() if isinstance(args.area_path, str) else ""
    assigned_arg = args.assigned_to.strip() if isinstance(args.assigned_to, str) else ""
    if args.points_only:
        iteration_banner = area_banner = assignee_banner = "(unchanged)"
    else:
        if args.print_html:
            default_field_label = "(unchanged)"
        elif args.dry_run and args.offline:
            default_field_label = "(parent unknown; offline)"
        else:
            default_field_label = "(inherit from parent on create; unchanged on update)"
        iteration_banner = iteration_arg or default_field_label
        area_banner = area_arg or default_field_label
        assignee_banner = assigned_arg or default_field_label
    print(
        f"\nIteration : {iteration_banner}"
        f"\nArea      : {area_banner}"
        f"\nAssignee  : {assignee_banner}"
        f"\nPoints    : {total} total across {len(stories) - len(missing_points)}/{len(stories)} items"
        f" -> {args.points_field}"
    )
    if missing_points:
        print(f"            no estimate for: {', '.join(missing_points)} (field left untouched)")
    print()

    if args.print_html:
        for story in stories:
            desired = build_desired(story, args)
            print(f"===== {story.display_label} :: {desired['fields'][FIELD_TITLE]} =====")
            if FIELD_REPRO_STEPS in desired["fields"]:
                print("--- Repro Steps ---")
                print(desired["fields"][FIELD_REPRO_STEPS])
            else:
                print("--- Description ---")
                print(desired["fields"][FIELD_DESCRIPTION])
            print("--- Acceptance Criteria ---")
            print(desired["fields"][FIELD_ACCEPTANCE])
            print()
        return 0

    if args.dry_run and args.offline:
        try:
            return sync(
                AdoClient(args.org_url, args.project, "offline", "offline"),
                stories,
                args,
                parent_ids=resolved_parents,
            )
        except (AdoError, OSError, UnicodeDecodeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if not args.org_url:
        print(
            "ERROR: Could not infer Azure DevOps organization URL from git remote. Pass --org-url <url>.",
            file=sys.stderr,
        )
        return 2

    if not args.project:
        print(
            "ERROR: Could not infer Azure DevOps project from git remote. Pass --project <name>.",
            file=sys.stderr,
        )
        return 2

    auth = resolve_auth(args)
    if auth is None:
        return 2

    client = AdoClient(args.org_url, args.project, *auth)
    try:
        prefetched_children: dict[int, list[dict[str, Any]]] = {}
        prefetched_parents: dict[int, dict[str, Any]] = {}
        for parent_id in dict.fromkeys(resolved_parents):
            parent, children = find_existing_children(client, parent_id, args.points_field)
            prefetched_parents[parent_id] = parent
            prefetched_children[parent_id] = children
            raw_parent_fields = parent.get("fields") if isinstance(parent, dict) else None
            parent_fields = raw_parent_fields if isinstance(raw_parent_fields, dict) else {}
            print(
                f"Parent #{parent_id}: [{parent_fields.get('System.WorkItemType')}] "
                f"{parent_fields.get(FIELD_TITLE)}  ({parent_fields.get('System.TeamProject')})"
            )
        print()
        return sync(
            client,
            stories,
            args,
            parent_ids=resolved_parents,
            prefetched_children=prefetched_children,
            prefetched_parents=prefetched_parents,
        )
    except (AdoError, OSError, UnicodeDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
