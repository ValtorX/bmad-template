#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6.0.2,<7"]
# ///
"""Resolve BMad goal targets, customization, and Git preflight into one JSON payload.

Supports:
  - Epic number (e.g. `3`) or epic slug (e.g. `epic-user-auth`)
  - Single story/ticket ref (e.g. `3.1`)
  - Story range within an epic (e.g. `4.1-4.5`, `4.1..4.5`, `4.1-5`)
  - Standalone backlog or initiative leaf ticket (e.g. `bug-login-crash`, `story-fix-auth.md`)
  - Standalone markdown spec/bug file path (e.g. `_bmad-output/backlog/bug-foo.md`, `docs/spec.md`)
  - Any comma- or semicolon-separated list or combination of the above
  - `--mark-spec <path> --status <done|built>` to update YAML frontmatter on an untracked spec

Prints a single JSON object to stdout. Exit 0 when ok=true, 1 on any blocking error.
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import yaml

sys.dont_write_bytecode = True

FRONTMATTER_RE = re.compile(r"\A---\r?\n(?:(.*?)\r?\n)?---(?:\r?\n|\Z)", re.S)
RANGE_RE = re.compile(
    r"^([0-9A-Za-z]+)\.([0-9A-Za-z]+)\s*(?:-|\.\.)\s*(?:([0-9A-Za-z]+)\.)?([0-9A-Za-z]+)$"
)
CROSS_REF_RE = re.compile(r"^([0-9A-Za-z]+)\.([0-9A-Za-z]+)$")
HEADING_RE = re.compile(r"^#\s+(.+?)\s*$", re.M)
VERIFY_LINE_RE = re.compile(r"^[ \t]*Verify:[ \t]*(.+?)\s*$", re.M)
CONTAINER_DIR_RE = re.compile(r"^(?:program|initiative|epic)-[^/\\]+$")

SPEC_STATE_OF = {
    "": "planned",
    "draft": "planned",
    "ready-for-dev": "planned",
    "in-progress": "in-progress",
    "blocked": "in-progress",
    "in-review": "review",
    "built": "review",
    "review": "review",
    "done": "done",
    "dropped": "dropped",
}
SKIP_STATES = {"done", "dropped", "review"}
MET_STATES = {"done", "review"}
GATE_MET_STATES = {"done", "dropped"}
MARK_SPEC_STATUSES = ("done", "built")
DEFAULT_PROTECTED_BRANCHES = ["main", "master"]
DEFAULT_BUILD_REVIEW = "low"
VALID_BUILD_REVIEWS = ("none", "low", "medium", "high")
# Values project overrides may still hold from before v7.3.0.
LEGACY_BUILD_REVIEWS = {"quick": "medium", "auto": "medium", "thorough": "high"}


class ResolveError(Exception):
    def __init__(self, message: str, *, setup_required: bool = False) -> None:
        super().__init__(message)
        self.setup_required = setup_required


def skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


def find_project_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    cwd = Path.cwd().resolve()
    for p in (cwd, *cwd.parents):
        if (p / "_bmad").is_dir():
            return p
    return cwd


def _run_python_json(script: Path, args: list[str], label: str) -> dict[str, Any]:
    cmd = [sys.executable, str(script), *args]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    stdout = proc.stdout.strip()
    stderr = proc.stderr.strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"{label} exited with code {proc.returncode}"
        if stdout:
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict) and parsed.get("error"):
                    detail = str(parsed["error"])
            except json.JSONDecodeError:
                pass
        raise ResolveError(f"{label} failed: {detail}")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ResolveError(f"Failed to parse {label} JSON output: {exc}") from exc
    if not isinstance(data, dict):
        raise ResolveError(f"{label} returned non-object JSON")
    return data


def resolve_core_config(project_root: Path) -> tuple[Path, str | None]:
    script = project_root / "_bmad" / "scripts" / "resolve_config.py"
    if not script.is_file():
        raise ResolveError(
            f"BMad is not set up in {project_root} (missing _bmad/scripts/resolve_config.py). "
            "Run BMad setup via the bmad skill first.",
            setup_required=True,
        )
    data = _run_python_json(
        script,
        [
            "--project-root",
            str(project_root),
            "--key",
            "core.output_folder",
            "--key",
            "core.active_initiative",
        ],
        "resolve_config.py",
    )
    raw = data.get("core.output_folder")
    if not isinstance(raw, str) or not raw.strip():
        raise ResolveError("BMad config core.output_folder is missing or empty.")
    resolved_str = raw.strip().replace("{project-root}", str(project_root))
    path = Path(resolved_str)
    output_folder = path.resolve() if path.is_absolute() else (project_root / path).resolve()

    raw_init = data.get("core.active_initiative")
    if raw_init is None or raw_init == "":
        active_initiative: str | None = None
    elif isinstance(raw_init, str):
        active_initiative = raw_init.strip() or None
    else:
        raise ResolveError(f"BMad config core.active_initiative must be a string, got {type(raw_init).__name__}.")
    return output_folder, active_initiative


def _validate_str_list(wf: dict[str, Any], key: str, default: list[str]) -> list[str]:
    if key not in wf or wf[key] is None:
        return list(default)
    val = wf[key]
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ResolveError(
            f"Invalid customization for workflow.{key}: expected a list of strings, got {type(val).__name__}."
        )
    return list(val)


def _validate_str(wf: dict[str, Any], key: str, default: str) -> str:
    if key not in wf or wf[key] is None:
        return default
    val = wf[key]
    if not isinstance(val, str):
        raise ResolveError(
            f"Invalid customization for workflow.{key}: expected a string, got {type(val).__name__}."
        )
    return val


def resolve_workflow_customization(project_root: Path) -> dict[str, Any]:
    script = project_root / "_bmad" / "scripts" / "resolve_customization.py"
    if not script.is_file():
        raise ResolveError(
            f"BMad is not set up in {project_root} (missing _bmad/scripts/resolve_customization.py). "
            "Run BMad setup via the bmad skill first.",
            setup_required=True,
        )
    data = _run_python_json(
        script,
        [
            "--project-root",
            str(project_root),
            "--skill",
            str(skill_root()),
            "--key",
            "workflow",
        ],
        "resolve_customization.py",
    )
    wf = data.get("workflow") if isinstance(data.get("workflow"), dict) else data
    if not isinstance(wf, dict):
        raise ResolveError("Invalid customization: workflow must be a TOML table.")
    build_review = _validate_str(wf, "build_review", DEFAULT_BUILD_REVIEW).strip()
    build_review = LEGACY_BUILD_REVIEWS.get(build_review, build_review)
    if build_review not in VALID_BUILD_REVIEWS:
        allowed = ", ".join(VALID_BUILD_REVIEWS)
        raise ResolveError(
            f"Invalid customization for workflow.build_review: expected one of {allowed}, got {build_review!r}."
        )
    return {
        "protected_branches": _validate_str_list(wf, "protected_branches", DEFAULT_PROTECTED_BRANCHES),
        "build_review": build_review,
        "activation_steps_prepend": _validate_str_list(wf, "activation_steps_prepend", []),
        "activation_steps_append": _validate_str_list(wf, "activation_steps_append", []),
        "persistent_facts": _validate_str_list(wf, "persistent_facts", []),
        "on_complete": _validate_str(wf, "on_complete", ""),
    }


def run_git_preflight(project_root: Path, protected_branches: list[str]) -> dict[str, Any]:
    branch_proc = subprocess.run(
        ["git", "-C", str(project_root), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if branch_proc.returncode != 0:
        detail = branch_proc.stderr.strip() or branch_proc.stdout.strip() or "not a git repository"
        raise ResolveError(f"Git preflight failed: {detail}")
    branch = branch_proc.stdout.strip()

    status_proc = subprocess.run(
        ["git", "-C", str(project_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if status_proc.returncode != 0:
        detail = status_proc.stderr.strip() or status_proc.stdout.strip() or "git status failed"
        raise ResolveError(f"Git status failed: {detail}")

    dirty_files = [line.strip() for line in status_proc.stdout.splitlines() if line.strip()]
    protected_set = {b.lower() for b in protected_branches}
    return {
        "branch": branch,
        "is_protected": branch.lower() in protected_set,
        "dirty_files": dirty_files,
    }


def run_tickets_status(
    tickets_script: Path, project_root: Path, folder: str | None = None
) -> dict[str, Any]:
    args = ["--project-root", str(project_root), "status"]
    if folder:
        args.append(folder)
    return _run_python_json(tickets_script, args, "tickets.py")


def parse_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ResolveError(f"Cannot read {path}: {exc}") from exc
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    body_yaml = m.group(1) or ""
    try:
        data = yaml.safe_load(body_yaml)
    except yaml.YAMLError as exc:
        raise ResolveError(f"{path.name}: invalid YAML frontmatter: {exc}") from exc
    if data is None:
        return {}, text[m.end() :]
    if not isinstance(data, dict):
        raise ResolveError(f"{path.name}: YAML frontmatter must be a mapping")
    return data, text[m.end() :]


def mark_spec_frontmatter(project_root: Path, spec_arg: str, status: str) -> dict[str, Any]:
    if status not in MARK_SPEC_STATUSES:
        raise ResolveError(f"Invalid spec status {status!r}; expected one of {', '.join(MARK_SPEC_STATUSES)}.")
    raw_path = Path(spec_arg)
    path = raw_path.resolve() if raw_path.is_absolute() else (project_root / raw_path).resolve()
    if not path.is_file():
        raise ResolveError(f"Spec file not found: {path}")
    try:
        raw_bytes = path.read_bytes()
        has_bom = raw_bytes.startswith(codecs.BOM_UTF8)
        has_crlf = b"\r\n" in raw_bytes
        text = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise ResolveError(f"Cannot read {path}: {exc}") from exc
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {"ok": True, "spec_file": rel_posix(path, project_root), "updated": False, "reason": "no_frontmatter"}
    # Validate existing frontmatter before editing
    parse_frontmatter(path)
    block = m.group(1) or ""
    pat = re.compile(r"^status:.*$", re.M)
    if pat.search(block):
        new_block = pat.sub(f"status: {status}", block, count=1)
    else:
        new_block = f"{block}\nstatus: {status}" if block.strip() else f"status: {status}"
    closing = "---\n" if text[: m.end()].endswith("\n") else "---"
    new_text = f"---\n{new_block}\n{closing}" + text[m.end() :]
    # Verify result still parses cleanly
    try:
        parsed = yaml.safe_load(new_block)
    except yaml.YAMLError as exc:
        raise ResolveError(f"{path.name}: updated frontmatter is invalid YAML: {exc}") from exc
    if not isinstance(parsed, dict) or parsed.get("status") != status:
        raise ResolveError(f"{path.name}: failed to update status in frontmatter")
    out_bytes = new_text.encode("utf-8")
    if has_crlf:
        out_bytes = out_bytes.replace(b"\n", b"\r\n")
    if has_bom:
        out_bytes = codecs.BOM_UTF8 + out_bytes
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(out_bytes)
            tmp_path = Path(tmp.name)
        os.replace(tmp_path, path)
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise ResolveError(f"Cannot write {path}: {exc}") from exc
    return {
        "ok": True,
        "spec_file": rel_posix(path, project_root),
        "updated": True,
        "status": status,
        "state": SPEC_STATE_OF[status],
    }


def rel_posix(path: Path, project_root: Path) -> str:
    try:
        return path.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _validate_str_list_field(mapping: dict[str, Any], field: str, source_name: str) -> list[str]:
    if field not in mapping or mapping[field] in (None, ""):
        return []
    val = mapping[field]
    if not isinstance(val, list):
        raise ResolveError(
            f"{source_name}: invalid field {field!r}: expected a list of strings, got {type(val).__name__}."
        )
    out: list[str] = []
    for idx, item in enumerate(val):
        if not isinstance(item, str):
            raise ResolveError(
                f"{source_name}: invalid field {field!r}[{idx}]: expected a string, got {type(item).__name__}."
            )
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


def _override_str_list_field(
    fm: dict[str, Any], field: str, fallback: list[str], source_name: str
) -> list[str]:
    if field not in fm or fm[field] in (None, ""):
        return list(fallback)
    return _validate_str_list_field(fm, field, source_name)


def _norm_entry_id(raw: Any) -> str:
    key = str(raw).strip().lower()
    return str(int(key)) if key.isdigit() else key


def load_epic_entry_map(epic_dir: Path | None) -> tuple[dict[str, dict[str, Any]], str]:
    if not epic_dir:
        return {}, "tickets.toml"
    toml_path = epic_dir / "tickets" / "tickets.toml"
    if not toml_path.is_file():
        return {}, toml_path.name
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ResolveError(f"Failed to read {toml_path}: {exc}") from exc
    out: dict[str, dict[str, Any]] = {}
    for row in data.get("entry") or []:
        if isinstance(row, dict) and row.get("id") is not None:
            out[_norm_entry_id(row["id"])] = row
    return out, toml_path.name


def _resolve_context_paths(
    entries: list[str], bases: tuple[Path | None, ...], project_root: Path
) -> list[str]:
    resolved: list[str] = []
    for cand in entries:
        if cand.startswith(("http://", "https://")):
            resolved.append(cand)
            continue
        path_part, sep, frag = cand.partition("#")
        path_str = path_part.strip()
        if not path_str:
            resolved.append(cand)
            continue
        suffix = f"{sep}{frag}" if sep else ""
        if path_str.startswith("{project-root}"):
            rel_part = path_str.removeprefix("{project-root}").replace("\\", "/").lstrip("/")
            if rel_part:
                try:
                    p = (project_root / rel_part).resolve()
                    if p.exists():
                        resolved.append(rel_posix(p, project_root) + suffix)
                        continue
                except OSError:
                    pass
            resolved.append(cand)
            continue
        raw = Path(path_str)
        if raw.is_absolute():
            try:
                if raw.exists():
                    resolved.append(rel_posix(raw, project_root) + suffix)
                    continue
            except OSError:
                pass
            if raw.drive:
                resolved.append(cand)
                continue
        clean_rel = path_str.replace("\\", "/").lstrip("/")
        if not clean_rel:
            resolved.append(cand)
            continue
        for base in bases:
            if base is None:
                continue
            try:
                p = (base / clean_rel).resolve()
                if p.exists():
                    resolved.append(rel_posix(p, project_root) + suffix)
                    break
            except OSError:
                continue
        else:
            resolved.append(cand)
    return resolved


def extract_story_frontmatter_fields(
    fm: dict[str, Any],
    path: Path,
    *,
    bases: tuple[Path | None, ...],
    project_root: Path,
    fallbacks: dict[str, list[str]] | None = None,
) -> tuple[list[str], list[str], list[str], list[str]]:
    fb = fallbacks or {}
    raw_context = _override_str_list_field(fm, "context", fb.get("context", []), path.name)
    context = _resolve_context_paths(raw_context, bases, project_root)
    okrs = _override_str_list_field(fm, "okrs", fb.get("okrs", []), path.name)
    invariants = _override_str_list_field(fm, "invariants", fb.get("invariants", []), path.name)
    covers = _override_str_list_field(fm, "covers", fb.get("covers", []), path.name)
    return context, okrs, invariants, covers


def read_leaf_file_metadata(
    path: Path,
    *,
    bases: tuple[Path | None, ...],
    project_root: Path,
    fallbacks: dict[str, list[str]] | None = None,
) -> tuple[str, list[str], list[str], list[str], list[str]]:
    fm, body = parse_frontmatter(path)
    m = VERIFY_LINE_RE.search(body)
    verify = m.group(1).strip() if m else ""
    context, okrs, invariants, covers = extract_story_frontmatter_fields(
        fm, path, bases=bases, project_root=project_root, fallbacks=fallbacks
    )
    return verify, context, okrs, invariants, covers


def _hydrate_item(item: dict[str, Any], project_root: Path) -> None:
    """Populate verify, context, okrs, invariants, and covers for a queued item on demand."""
    source = item.get("_source")
    if source == "spec_file":
        spec_path: Path | None = item.get("_spec_path")
        fm: dict[str, Any] = item.get("_spec_fm") or {}
        if spec_path is not None:
            context, okrs, invariants, covers = extract_story_frontmatter_fields(
                fm, spec_path, bases=(project_root, spec_path.parent), project_root=project_root
            )
            item["context"] = context
            item["okrs"] = okrs
            item["invariants"] = invariants
            item["covers"] = covers
        return

    entry_row: dict[str, Any] = item.get("_entry_row") or {}
    entry_source: str = item.get("_entry_source") or "tickets.toml"
    ticket_raw: dict[str, Any] = item.get("_ticket_raw") or {}
    fallbacks: dict[str, list[str]] = {}
    for field in ("context", "okrs", "invariants", "covers"):
        if field in entry_row and entry_row[field] not in (None, ""):
            fallbacks[field] = _validate_str_list_field(entry_row, field, entry_source)
        elif field in ticket_raw and ticket_raw[field] not in (None, ""):
            fallbacks[field] = _validate_str_list_field(ticket_raw, field, f"ticket {item['ref']}")
        else:
            fallbacks[field] = []

    leaf_path: Path | None = item.get("_leaf_path")
    bases: tuple[Path | None, ...] = item.get("_context_bases") or (project_root,)
    if leaf_path is not None and leaf_path.is_file():
        verify, context, okrs, invariants, covers = read_leaf_file_metadata(
            leaf_path, bases=bases, project_root=project_root, fallbacks=fallbacks
        )
    else:
        verify = ""
        context = _resolve_context_paths(fallbacks["context"], bases, project_root)
        okrs = list(fallbacks["okrs"])
        invariants = list(fallbacks["invariants"])
        covers = list(fallbacks["covers"])

    if not verify and entry_row:
        verify = str(entry_row.get("verify") or "").strip()

    item["verify"] = verify
    item["context"] = context
    item["okrs"] = okrs
    item["invariants"] = invariants
    item["covers"] = covers


def find_sole_top_level_container(output_folder: Path) -> str | None:
    """Mirror BMad v7.2.1 tickets.py sole-container fallback when core.active_initiative is unset."""
    if not output_folder.is_dir():
        return None
    containers = [
        entry.name
        for entry in sorted(output_folder.iterdir(), key=lambda p: p.name)
        if entry.is_dir() and CONTAINER_DIR_RE.match(entry.name) and (entry / f"{entry.name}.md").is_file()
    ]
    return containers[0] if len(containers) == 1 else None


def resolve_epic_metadata(
    epic_slug: str, initiative_dir: Path | None, project_root: Path
) -> dict[str, Any]:
    if not initiative_dir:
        return {"epic_dir": None, "epic_file": None, "companions": [], "entry_map": {}, "toml_name": "tickets.toml"}
    epic_dir = (
        initiative_dir
        if (not epic_slug or initiative_dir.name == epic_slug)
        else (initiative_dir / "tickets" / epic_slug)
    )
    epic_file = epic_dir / f"{epic_dir.name}.md"
    entry_map, toml_name = load_epic_entry_map(epic_dir if epic_dir.is_dir() else None)
    if not epic_file.is_file():
        return {
            "epic_dir": epic_dir if epic_dir.is_dir() else None,
            "epic_file": None,
            "companions": [],
            "entry_map": entry_map,
            "toml_name": toml_name,
        }
    fm, _ = parse_frontmatter(epic_file)
    raw_companions = fm.get("companions") or []
    companions: list[str] = []
    if isinstance(raw_companions, list):
        for entry in raw_companions:
            if not isinstance(entry, str) or not entry.strip():
                continue
            cand = entry.strip()
            for base in (epic_dir, initiative_dir, project_root):
                p = (base / cand).resolve()
                if p.exists():
                    companions.append(rel_posix(p, project_root))
                    break
            else:
                companions.append(cand)
    return {
        "epic_dir": epic_dir,
        "epic_file": rel_posix(epic_file, project_root),
        "companions": companions,
        "entry_map": entry_map,
        "toml_name": toml_name,
    }


def split_raw_targets(raw_targets: list[str]) -> list[str]:
    tokens: list[str] = []
    for raw in raw_targets:
        for part in re.split(r"[,;]", raw):
            cleaned = part.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def resolve_existing_md_path(
    token: str, project_root: Path, output_folder: Path, backlog_dir: Path | None
) -> Path | None:
    raw = Path(token)
    candidates: list[Path] = []
    if raw.is_absolute():
        candidates.append(raw)
    else:
        candidates.append(project_root / raw)
        candidates.append(output_folder / raw)
        if backlog_dir:
            candidates.append(backlog_dir / raw)
    expanded: list[Path] = []
    for cand in candidates:
        expanded.append(cand)
        if cand.suffix.lower() != ".md":
            expanded.append(cand.with_suffix(".md"))
    for cand in expanded:
        try:
            if cand.is_file() and cand.suffix.lower() == ".md":
                return cand.resolve()
        except OSError:
            continue
    return None


def make_tracked_item(
    ticket: dict[str, Any],
    source: str,
    initiative_dir: Path | None,
    backlog_dir: Path | None,
    epic_meta_cache: dict[str, dict[str, Any]],
    project_root: Path,
) -> dict[str, Any]:
    if source == "initiative":
        epic_slug = str(ticket.get("epic") or (initiative_dir.name if initiative_dir else ""))
        if epic_slug not in epic_meta_cache:
            epic_meta_cache[epic_slug] = resolve_epic_metadata(epic_slug, initiative_dir, project_root)
        meta = epic_meta_cache[epic_slug]
        story_file = None
        leaf_path: Path | None = None
        if ticket.get("file") and meta["epic_dir"]:
            sf = meta["epic_dir"] / "tickets" / str(ticket["file"])
            if sf.is_file():
                story_file = rel_posix(sf, project_root)
                leaf_path = sf
        local_id = str(ticket["id"]) if ticket.get("id") is not None else str(ticket.get("file", ""))
        entry_row = meta["entry_map"].get(_norm_entry_id(local_id))
        tickets_sub = (meta["epic_dir"] / "tickets") if meta["epic_dir"] else None
        context_bases: tuple[Path | None, ...] = (
            (project_root, leaf_path.parent, meta["epic_dir"], initiative_dir)
            if leaf_path is not None
            else (project_root, meta["epic_dir"], tickets_sub, initiative_dir)
        )
        mark_args = [epic_slug, local_id]
        canon_key = ("initiative", epic_slug, local_id)
        return {
            "_key": canon_key,
            "_source": "initiative",
            "_epic": epic_slug,
            "_local_id": local_id,
            "_gated_by": list(ticket.get("gated_by") or []),
            "_leaf_path": leaf_path,
            "_context_bases": context_bases,
            "_entry_row": entry_row,
            "_entry_source": meta["toml_name"],
            "_ticket_raw": ticket,
            "ref": str(ticket.get("ref") or local_id),
            "kind": str(ticket.get("type") or "story"),
            "title": str(ticket.get("title") or ""),
            "verify": "",
            "state": str(ticket.get("state") or "planned"),
            "status": str(ticket.get("status") or ""),
            "hitl": bool(ticket.get("hitl", False)),
            "after": list(ticket.get("after") or []),
            "epic_folder": epic_slug,
            "epic_file": meta["epic_file"],
            "story_file": story_file,
            "spec_file": None,
            "companions": meta["companions"],
            "covers": [],
            "context": [],
            "okrs": [],
            "invariants": [],
            "mark_args": mark_args,
        }

    fname = str(ticket.get("file") or "")
    sf_path = (backlog_dir / fname) if (backlog_dir and fname) else None
    leaf_path = sf_path if (sf_path and sf_path.is_file()) else None
    story_file = rel_posix(leaf_path, project_root) if leaf_path is not None else None
    context_bases = (project_root, leaf_path.parent) if leaf_path is not None else (project_root, backlog_dir)
    ref = str(ticket.get("ref") or fname or ticket.get("id") or "")
    mark_ref = fname or ref
    canon_key = ("backlog", mark_ref)
    return {
        "_key": canon_key,
        "_source": "backlog",
        "_epic": "backlog",
        "_local_id": str(ticket.get("id") or fname),
        "_gated_by": list(ticket.get("gated_by") or []),
        "_leaf_path": leaf_path,
        "_context_bases": context_bases,
        "_entry_row": None,
        "_entry_source": "",
        "_ticket_raw": ticket,
        "ref": ref,
        "kind": str(ticket.get("type") or "story"),
        "title": str(ticket.get("title") or ""),
        "verify": "",
        "state": str(ticket.get("state") or "backlog"),
        "status": str(ticket.get("status") or ""),
        "hitl": bool(ticket.get("hitl", False)),
        "after": list(ticket.get("after") or []),
        "epic_folder": "backlog",
        "epic_file": None,
        "story_file": story_file,
        "spec_file": story_file,
        "companions": [],
        "covers": [],
        "context": [],
        "okrs": [],
        "invariants": [],
        "mark_args": ["backlog", mark_ref],
    }


def make_spec_file_item(path: Path, project_root: Path) -> dict[str, Any]:
    fm, body = parse_frontmatter(path)
    title = str(fm.get("title") or "").strip()
    if not title:
        m = HEADING_RE.search(body)
        title = m.group(1).strip() if m else path.stem
    raw_type = str(fm.get("type") or "").strip().lower()
    if raw_type in ("bug", "story", "spike", "spec"):
        kind = raw_type
    elif path.stem.lower().startswith("bug-"):
        kind = "bug"
    else:
        kind = "spec_file"
    raw_status = str(fm.get("status") or "").strip().lower()
    state = SPEC_STATE_OF.get(raw_status, "planned")
    hitl = str(fm.get("hitl", "")).lower() == "true" if fm.get("hitl") is not None else False
    m_ver = VERIFY_LINE_RE.search(body)
    verify = m_ver.group(1).strip() if m_ver else ""
    rel = rel_posix(path, project_root)
    return {
        "_key": ("spec_file", str(path.resolve()).lower()),
        "_source": "spec_file",
        "_epic": "",
        "_local_id": "",
        "_gated_by": [],
        "_spec_path": path,
        "_spec_fm": fm,
        "ref": rel,
        "kind": kind,
        "title": title,
        "verify": verify,
        "state": state,
        "status": raw_status,
        "hitl": hitl,
        "after": [],
        "epic_folder": None,
        "epic_file": None,
        "story_file": None,
        "spec_file": rel,
        "companions": [],
        "covers": [],
        "context": [],
        "okrs": [],
        "invariants": [],
        "mark_args": None,
    }


def strip_internal(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def resolve_targets(
    project_root: Path, raw_targets: list[str], *, check_git: bool = True
) -> dict[str, Any]:
    tokens = split_raw_targets(raw_targets)
    if not tokens:
        raise ResolveError(
            "No target supplied. Pass an epic number/slug, a story ref, a range (e.g. 4.1-4.5), "
            "a spec/bug name or file path, or a comma-separated list."
        )

    output_folder, configured_initiative = resolve_core_config(project_root)
    workflow = resolve_workflow_customization(project_root)
    git_info = run_git_preflight(project_root, workflow["protected_branches"]) if check_git else None

    backlog_dir = (output_folder / "backlog").resolve()
    if not backlog_dir.is_dir():
        backlog_dir = None

    tickets_script = (project_root / "_bmad" / "method" / "scripts" / "tickets.py").resolve()
    has_tickets_script = tickets_script.is_file()

    initiative_name: str | None = None
    initiative_dir: Path | None = None
    is_parent_container = False
    initiative_epics: list[dict[str, Any]] = []
    initiative_tickets: list[dict[str, Any]] = []
    backlog_tickets: list[dict[str, Any]] = []

    effective_initiative = configured_initiative or find_sole_top_level_container(output_folder)

    if has_tickets_script:
        if effective_initiative:
            status_data = run_tickets_status(tickets_script, project_root)
            if status_data.get("problems"):
                raise ResolveError(f"Ticket tree has problems: {status_data['problems']}")
            initiative_name = status_data.get("folder")
            if initiative_name:
                cand_init = (output_folder / initiative_name).resolve()
                if cand_init.is_dir():
                    initiative_dir = cand_init
            is_parent_container = isinstance(status_data.get("initiatives"), list)
            initiative_epics = list(status_data.get("epics") or [])
            initiative_tickets = list(status_data.get("tickets") or [])
            backlog_block = status_data.get("backlog")
            if isinstance(backlog_block, dict):
                if backlog_block.get("error"):
                    raise ResolveError(f"Backlog error: {backlog_block['error']}")
                if backlog_block.get("problems"):
                    raise ResolveError(f"Backlog has problems: {backlog_block['problems']}")
                if isinstance(backlog_block.get("tickets"), list):
                    backlog_tickets = list(backlog_block["tickets"])
        elif backlog_dir is not None:
            b_data = run_tickets_status(tickets_script, project_root, "backlog")
            if b_data.get("problems"):
                raise ResolveError(f"Backlog has problems: {b_data['problems']}")
            if isinstance(b_data.get("tickets"), list):
                backlog_tickets = list(b_data["tickets"])

    epic_meta_cache: dict[str, dict[str, Any]] = {}
    all_init_items = [
        make_tracked_item(t, "initiative", initiative_dir, backlog_dir, epic_meta_cache, project_root)
        for t in initiative_tickets
    ]
    all_backlog_items = [
        make_tracked_item(t, "backlog", initiative_dir, backlog_dir, epic_meta_cache, project_root)
        for t in backlog_tickets
    ]

    epic_id_to_slug: dict[str, str] = {}
    epic_slug_lower_to_slug: dict[str, str] = {}
    epic_status_by_slug: dict[str, str] = {}
    for ep in initiative_epics:
        slug = str(ep.get("slug") or "")
        if not slug:
            continue
        epic_slug_lower_to_slug[slug.lower()] = slug
        epic_status_by_slug[slug] = str(ep.get("status") or "").strip().lower()
        if ep.get("id") is not None:
            epic_id_to_slug[str(ep["id"]).lower()] = slug
    if not is_parent_container and not initiative_epics and initiative_name:
        epic_slug_lower_to_slug.setdefault(initiative_name.lower(), initiative_name)

    parent_container_md_abs: str | None = None
    if is_parent_container and initiative_dir is not None:
        parent_md = initiative_dir / f"{initiative_dir.name}.md"
        if parent_md.is_file():
            parent_container_md_abs = str(parent_md.resolve()).lower()

    items_by_epic: dict[str, list[dict[str, Any]]] = {}
    init_by_ref: dict[str, dict[str, Any]] = {}
    init_by_epic_local: dict[tuple[str, str], dict[str, Any]] = {}
    backlog_by_ref: dict[str, dict[str, Any]] = {}
    tracked_by_abs_file: dict[str, dict[str, Any]] = {}
    epic_by_abs_file: dict[str, str] = {}

    for slug in epic_slug_lower_to_slug.values():
        meta = epic_meta_cache.setdefault(slug, resolve_epic_metadata(slug, initiative_dir, project_root))
        if meta["epic_file"]:
            epic_by_abs_file[str((project_root / meta["epic_file"]).resolve()).lower()] = slug

    for item in all_init_items:
        items_by_epic.setdefault(item["_epic"], []).append(item)
        init_by_ref[item["ref"].lower()] = item
        init_by_epic_local[(item["_epic"], item["_local_id"].lower())] = item
        if item["story_file"]:
            tracked_by_abs_file[str((project_root / item["story_file"]).resolve()).lower()] = item

    for item in all_backlog_items:
        backlog_by_ref[item["ref"].lower()] = item
        if item["ref"].lower().endswith(".md"):
            backlog_by_ref[item["ref"][:-3].lower()] = item
        if item["story_file"]:
            tracked_by_abs_file[str((project_root / item["story_file"]).resolve()).lower()] = item

    def match_tracked_leaf(token: str) -> dict[str, Any] | None:
        low = token.lower()
        stem_low = low[:-3] if low.endswith(".md") else low
        pools = (
            (all_init_items, initiative_tickets),
            (all_backlog_items, backlog_tickets),
        )
        matches: list[dict[str, Any]] = []
        for items, raw_rows in pools:
            for item, raw in zip(items, raw_rows, strict=True):
                fname = str(raw.get("file") or "").lower()
                fstem = fname[:-3] if fname.endswith(".md") else fname
                tid = str(raw.get("tracker_id") or "").lower()
                title = str(raw.get("title") or "").lower()
                if low in (item["ref"].lower(), fname, tid, title) or (fstem and stem_low == fstem):
                    matches.append(item)
            if matches:
                break
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(m["ref"] for m in matches)
            raise ResolveError(f"Target {token!r} is ambiguous; matches: {names}")
        return None

    selected: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()

    def add_item(item: dict[str, Any]) -> None:
        if item["_key"] not in seen_keys:
            seen_keys.add(item["_key"])
            selected.append(item)

    for token in tokens:
        is_md_name = token.lower().endswith(".md")

        # 1. Story range: e.g. 4.1-4.5, 4.1..4.5, 4.1-5
        m_range = None if is_md_name else RANGE_RE.match(token)
        if m_range:
            if not has_tickets_script:
                raise ResolveError(
                    "Tracked story targets require _bmad/method/scripts/tickets.py; run BMad setup via the bmad skill.",
                    setup_required=True,
                )
            start_ep, start_id, end_ep, end_id = m_range.groups()
            if end_ep and end_ep.lower() != start_ep.lower():
                raise ResolveError(
                    f"Range {token!r} spans multiple epics ({start_ep} and {end_ep}); "
                    "use comma-separated ranges per epic instead."
                )
            slug = epic_id_to_slug.get(start_ep.lower())
            if not slug:
                raise ResolveError(f"Unknown epic {start_ep!r} in range {token!r}.")
            ep_items = items_by_epic.get(slug, [])
            start_idx = next((i for i, it in enumerate(ep_items) if it["_local_id"].lower() == start_id.lower()), None)
            end_idx = next((i for i, it in enumerate(ep_items) if it["_local_id"].lower() == end_id.lower()), None)
            if start_idx is None:
                raise ResolveError(f"Start ticket {start_ep}.{start_id} not found in {slug}.")
            if end_idx is None:
                raise ResolveError(f"End ticket {start_ep}.{end_id} not found in {slug}.")
            if start_idx > end_idx:
                raise ResolveError(f"Range {token!r} is reversed: {start_ep}.{start_id} comes after {start_ep}.{end_id}.")
            for it in ep_items[start_idx : end_idx + 1]:
                add_item(it)
            continue

        # 2. Cross-epic ref: e.g. 3.1, 4.2a (never treat *.md filenames as cross-refs)
        m_cross = None if is_md_name else CROSS_REF_RE.match(token)
        if m_cross:
            ep_id, t_id = m_cross.groups()
            slug = epic_id_to_slug.get(ep_id.lower())
            if slug:
                hit = init_by_epic_local.get((slug, t_id.lower()))
                if hit:
                    add_item(hit)
                    continue
                raise ResolveError(f"Story/ticket {token!r} not found in {slug}.")

        # 3. Epic number or epic slug
        ep_slug = None if is_md_name else (epic_id_to_slug.get(token.lower()) or epic_slug_lower_to_slug.get(token.lower()))
        if ep_slug:
            ep_items = items_by_epic.get(ep_slug, [])
            if not ep_items:
                raise ResolveError(f"Epic {ep_slug!r} has no stories/tickets in tickets.toml.")
            for it in ep_items:
                add_item(it)
            continue

        # 3b. Bare token (no path separator and no .md suffix): check tracked leaves
        # (active container before backlog) ahead of implicit backlog/*.md expansion.
        is_bare_token = not is_md_name and "/" not in token and "\\" not in token
        if is_bare_token:
            leaf = match_tracked_leaf(token)
            if leaf is not None:
                add_item(leaf)
                continue

        # 4. Existing markdown file path (tracked epic, tracked leaf, or standalone spec/bug)
        md_path = resolve_existing_md_path(token, project_root, output_folder, backlog_dir)
        if md_path is not None:
            abs_key = str(md_path.resolve()).lower()
            if parent_container_md_abs is not None and abs_key == parent_container_md_abs:
                raise ResolveError(
                    f"Target {token!r} is a program container ({initiative_name}); "
                    "set core.active_initiative to one of its child initiatives before running bmad-goal."
                )
            if abs_key in epic_by_abs_file:
                slug = epic_by_abs_file[abs_key]
                ep_items = items_by_epic.get(slug, [])
                if not ep_items:
                    raise ResolveError(f"Epic {slug!r} has no stories/tickets in tickets.toml.")
                for it in ep_items:
                    add_item(it)
                continue
            if abs_key in tracked_by_abs_file:
                add_item(tracked_by_abs_file[abs_key])
                continue
            if not has_tickets_script and is_under(md_path, output_folder):
                raise ResolveError(
                    f"Target {token!r} lies under {output_folder.name}/, but _bmad/method/scripts/tickets.py "
                    "is missing. Run BMad setup via the bmad skill first.",
                    setup_required=True,
                )
            add_item(make_spec_file_item(md_path, project_root))
            continue

        # 5. Tracked backlog or initiative leaf by filename, stem, tracker_id, or title
        leaf = match_tracked_leaf(token)
        if leaf is not None:
            add_item(leaf)
            continue

        if not has_tickets_script and (
            (m_cross and m_cross.group(1).isdigit()) or token.isdigit() or token.lower().startswith("epic-")
        ):
            raise ResolveError(
                f"Target {token!r} requires _bmad/method/scripts/tickets.py; run BMad setup via the bmad skill.",
                setup_required=True,
            )

        if is_parent_container and initiative_name and (
            token.lower() == initiative_name.lower() or (m_cross and m_cross.group(1).isdigit())
        ):
            raise ResolveError(
                f"Active container {initiative_name!r} is a program container; "
                "set core.active_initiative to one of its child initiatives before targeting its stories."
            )

        if m_cross and m_cross.group(1).isdigit():
            raise ResolveError(f"Story/ticket {token!r} not found in the active initiative.")

        hint = " (no core.active_initiative configured)" if not effective_initiative else ""
        raise ResolveError(
            f"Could not resolve target {token!r} to an epic, story ref, backlog ticket, or markdown spec file{hint}."
        )

    skipped: list[dict[str, Any]] = []
    queue: list[dict[str, Any]] = []
    for item in selected:
        if item["state"] in SKIP_STATES:
            skipped.append(
                {
                    "ref": item["ref"],
                    "kind": item["kind"],
                    "title": item["title"],
                    "state": item["state"],
                    "status": item["status"],
                }
            )
        else:
            _hydrate_item(item, project_root)
            queue.append(item)

    queue_pos = {item["_key"]: idx for idx, item in enumerate(queue)}
    unmet_prerequisites: list[dict[str, Any]] = []

    def check_epic_gate(item_ref: str, gate_key: str, item_idx: int) -> None:
        gate_slug = epic_slug_lower_to_slug.get(gate_key.lower()) or epic_id_to_slug.get(gate_key.lower())
        if gate_slug:
            if epic_status_by_slug.get(gate_slug) == "done":
                return
            gate_items = items_by_epic.get(gate_slug, [])
            if not gate_items:
                unmet_prerequisites.append(
                    {
                        "item": item_ref,
                        "requires": gate_slug,
                        "requires_state": "incomplete_epic",
                        "reason": "epic_gate_unmet",
                    }
                )
                return
            unfinished = [
                g
                for g in gate_items
                if g["state"] not in GATE_MET_STATES and (queue_pos.get(g["_key"], 10**9) >= item_idx)
            ]
            if unfinished:
                unmet_prerequisites.append(
                    {
                        "item": item_ref,
                        "requires": gate_slug,
                        "requires_state": "incomplete_epic",
                        "reason": "epic_gate_unmet",
                    }
                )
            return
        dep_ticket: dict[str, Any] | None = None
        if "/" in gate_key:
            ep_part, lid_part = gate_key.split("/", 1)
            ep_slug = epic_slug_lower_to_slug.get(ep_part.lower(), ep_part)
            dep_ticket = init_by_epic_local.get((ep_slug, lid_part.lower()))
            if dep_ticket is None and ep_part.lower() == "backlog":
                dep_ticket = backlog_by_ref.get(lid_part.lower())
        if dep_ticket is None:
            dep_ticket = init_by_ref.get(gate_key.lower()) or backlog_by_ref.get(gate_key.lower())
        if dep_ticket is not None:
            if dep_ticket["state"] in GATE_MET_STATES:
                return
            pos = queue_pos.get(dep_ticket["_key"])
            if pos is not None and pos < item_idx:
                return
            unmet_prerequisites.append(
                {
                    "item": item_ref,
                    "requires": dep_ticket["ref"],
                    "requires_title": dep_ticket["title"],
                    "requires_state": dep_ticket["state"],
                    "reason": "ordered_later_in_queue" if pos is not None else "epic_gate_unmet",
                }
            )
            return
        unmet_prerequisites.append(
            {
                "item": item_ref,
                "requires": gate_key,
                "requires_state": "unresolved",
                "reason": "unresolved_gate",
            }
        )

    for idx, item in enumerate(queue):
        if item["_source"] == "spec_file":
            continue
        for raw_dep in item["after"]:
            dep_str = str(raw_dep).strip()
            dep_item: dict[str, Any] | None = None
            dep_label = dep_str
            if item["_source"] == "initiative":
                if "/" in dep_str:
                    dep_folder, dep_local = dep_str.split("/", 1)
                    dep_item = init_by_epic_local.get((dep_folder, dep_local.lower()))
                    if dep_item:
                        dep_label = dep_item["ref"]
                elif isinstance(raw_dep, int) or ("." not in dep_str and not dep_str.lower().startswith("epic-")):
                    dep_item = init_by_epic_local.get((item["_epic"], dep_str.lower()))
                    if dep_item:
                        dep_label = dep_item["ref"]
                if dep_item is None:
                    dep_item = init_by_ref.get(dep_str.lower())
            if dep_item is None:
                dep_item = backlog_by_ref.get(dep_str.lower())
            if dep_item is None and dep_str.lower() in epic_slug_lower_to_slug:
                check_epic_gate(item["ref"], dep_str, idx)
                continue
            if dep_item is None:
                unmet_prerequisites.append(
                    {
                        "item": item["ref"],
                        "requires": dep_label,
                        "requires_state": "unresolved",
                        "reason": "unresolved_dependency",
                    }
                )
                continue
            if dep_item["state"] in MET_STATES:
                continue
            pos = queue_pos.get(dep_item["_key"])
            if pos is not None and pos < idx:
                continue
            reason = "ordered_later_in_queue" if pos is not None else "not_done_and_outside_queue"
            unmet_prerequisites.append(
                {
                    "item": item["ref"],
                    "requires": dep_label,
                    "requires_title": dep_item["title"],
                    "requires_state": dep_item["state"],
                    "reason": reason,
                }
            )
        for gate in item["_gated_by"]:
            check_epic_gate(item["ref"], str(gate), idx)

    blockers: list[str] = []
    if git_info and git_info["is_protected"]:
        blockers.append(
            f"Current branch '{git_info['branch']}' is protected; switch to a feature branch before running bmad-goal."
        )
    if unmet_prerequisites:
        blockers.append(f"{len(unmet_prerequisites)} unmet prerequisite(s) must be satisfied before running this queue.")

    payload: dict[str, Any] = {
        "ok": not blockers,
        "project_root": str(project_root),
        "initiative": initiative_name,
        "target": ", ".join(tokens),
        "workflow": workflow,
        "git": git_info,
        "skipped": skipped,
        "queue": [strip_internal(it) for it in queue],
        "unmet_prerequisites": unmet_prerequisites,
    }
    if blockers:
        payload["error"] = " ".join(blockers)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", help="Repository root containing _bmad/")
    parser.add_argument("--skip-git-check", action="store_true", help="Skip Git branch and working-tree preflight")
    parser.add_argument("--mark-spec", help="Update YAML frontmatter status on an untracked spec file")
    parser.add_argument("--status", choices=MARK_SPEC_STATUSES, help="Status to write with --mark-spec")
    parser.add_argument("targets", nargs="*", help="Target epic, story ref, range, spec/bug, or list")
    args = parser.parse_args(argv)

    project_root = find_project_root(args.project_root)
    try:
        if args.mark_spec:
            if not args.status:
                raise ResolveError("--status is required with --mark-spec")
            result = mark_spec_frontmatter(project_root, args.mark_spec, args.status)
        else:
            result = resolve_targets(project_root, args.targets, check_git=not args.skip_git_check)
    except ResolveError as exc:
        err_obj: dict[str, Any] = {"ok": False, "error": str(exc)}
        if exc.setup_required:
            err_obj["setup_required"] = True
        print(json.dumps(err_obj, indent=2))
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
