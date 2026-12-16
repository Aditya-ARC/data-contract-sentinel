"""Read-only tools the investigation agent may call.

Everything here is sandboxed: paths must stay inside the repository and inside
an allowlist, git is invoked without a shell, outputs are size-capped, and
sensitive sample values are masked before they are returned.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from contractsentinel.agent.mask import mask_value, mask_violations
from contractsentinel.contract import Contract
from contractsentinel.llm.base import ToolSpec

READABLE_PREFIXES = ("src/", "tests/", "contracts/", "docs/", ".github/", "vendors/")
READABLE_FILES = ("README.md", "pyproject.toml")
MAX_READ_LINES = 120
MAX_SEARCH_MATCHES = 30
MAX_SEARCH_LINE_CHARS = 160
MAX_SEARCH_FILE_BYTES = 200_000
SEARCHABLE_SUFFIXES = (".py", ".yaml", ".yml", ".md", ".toml", ".txt", ".json", ".cfg", ".ini")
MAX_OUTPUT_CHARS = 3500
MAX_DIFF_CHARS = 6000
MAX_VIOLATIONS_CHARS = 6000
GIT_TIMEOUT_SECONDS = 20
MAX_PREVIEW_ROWS = 8
MAX_HISTORY_ROWS = 10
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class ToolError(Exception):
    """A tool call that cannot be completed. The message is shown to the model."""


def clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated {len(text) - limit} characters]"


def _int_arg(arguments: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"'{key}' must be an integer")
    return max(low, min(high, value))


class ToolBox:
    def __init__(self, repo_root: str | Path, batch_dir: str | Path, contract: Contract) -> None:
        self.root = Path(repo_root).resolve()
        self.batch_dir = Path(batch_dir)
        self.contract = contract
        summary_path = self.batch_dir / "summary.json"
        self._summary: dict[str, Any] = (
            json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
        )

    # ---- vendor context -------------------------------------------------------------

    @property
    def vendor_mode(self) -> bool:
        return "vendor" in self._summary or "group" in self._summary

    def _run_dir(self) -> Path | None:
        for base in (self.batch_dir, *self.batch_dir.parents):
            candidate = base / "_run"
            if (candidate / "correlation.json").is_file():
                return candidate
            if base.name == "_run" and (base / "correlation.json").is_file():
                return base
        return None

    def _members(self) -> dict[str, str]:
        """vendor_id -> source file for the vendors this incident is about."""
        if "group" in self._summary:
            return {m["vendor_id"]: m["source_file"] for m in self._summary["group"].get("members", [])}
        vendor = self._summary.get("vendor") or {}
        if vendor.get("vendor_id"):
            return {vendor["vendor_id"]: self._summary.get("source_file", "")}
        return {}

    def _vendor_arg(self, arguments: dict[str, Any]) -> str:
        members = self._members()
        vid = arguments.get("vendor_id") or (next(iter(members)) if len(members) == 1 else None)
        if not vid:
            raise ToolError(f"'vendor_id' is required; choose one of {sorted(members)[:20]}")
        if vid not in members:
            raise ToolError(f"vendor {vid!r} is not part of this incident; choose one of {sorted(members)[:20]}")
        return vid

    # ---- specs ----------------------------------------------------------------------

    def specs(self) -> list[ToolSpec]:
        no_args = {"type": "object", "properties": {}}
        return [
            ToolSpec(
                "get_run_summary",
                "Pipeline decision, row counts and contract version for this batch.",
                no_args,
            ),
            ToolSpec(
                "get_violations",
                "Every failed contract rule with counts and a few sample rows. "
                "Sensitive columns are masked.",
                no_args,
            ),
            ToolSpec(
                "read_file",
                "Read a repository file (src/, tests/, contracts/, docs/, .github/, README.md, "
                "pyproject.toml). Returns numbered lines, at most 120 per call.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer", "description": "1-based, default 1"},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            ),
            ToolSpec(
                "search_code",
                "Find where a text appears in src/, tests/, contracts/, docs/, .github/ and the "
                "top-level README and pyproject. Case-insensitive literal match, up to 30 results "
                "as path:line: text. Use it to find tests and code that mention a value you plan "
                "to change, such as an allowed value or a column name.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "2 to 200 characters"},
                        "path_prefix": {"type": "string", "description": "e.g. tests/ (optional)"},
                    },
                    "required": ["query"],
                },
            ),
            ToolSpec(
                "git_log",
                "Recent commits (hash, date, author, subject), optionally for one path.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_count": {"type": "integer", "description": "1 to 20, default 10"},
                    },
                },
            ),
            ToolSpec(
                "git_show",
                "The diff for one commit, optionally limited to one path.",
                {
                    "type": "object",
                    "properties": {"commit": {"type": "string"}, "path": {"type": "string"}},
                    "required": ["commit"],
                },
            ),
        ] + (self._vendor_specs() if self.vendor_mode else [])

    def _vendor_specs(self) -> list[ToolSpec]:
        vendor_arg = {
            "type": "object",
            "properties": {"vendor_id": {"type": "string", "description": "Optional when the incident has one vendor."}},
        }
        return [
            ToolSpec(
                "get_vendor_config",
                "The vendor's registry row and its effective mapping: template, source columns, "
                "conversions (date formats, units, code lists), constants, and any override file.",
                vendor_arg,
            ),
            ToolSpec(
                "get_cross_vendor_impact",
                "How many vendors failed each of this incident's rules in the same run, across which "
                "templates, and whether that is isolated, clustered, template_wide or widespread.",
                {"type": "object", "properties": {}},
            ),
            ToolSpec(
                "get_vendor_history",
                "This vendor's recent runs: status, row counts, failed rules and drift.",
                vendor_arg,
            ),
            ToolSpec(
                "preview_source_file",
                "The first rows of the vendor's original file as received, read with its template. "
                "Sensitive columns are masked. Use it to see real headers and value formats.",
                {
                    "type": "object",
                    "properties": {
                        "vendor_id": {"type": "string"},
                        "rows": {"type": "integer", "description": "1 to 8, default 5"},
                    },
                },
            ),
        ]

    # ---- dispatch -------------------------------------------------------------------

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Run a tool and return text for the model. Errors are returned, not raised."""
        handlers = {
            "get_run_summary": self._get_run_summary,
            "get_violations": self._get_violations,
            "read_file": self._read_file,
            "search_code": self._search_code,
            "git_log": self._git_log,
            "git_show": self._git_show,
        }
        if self.vendor_mode:
            handlers.update(
                {
                    "get_vendor_config": self._get_vendor_config,
                    "get_cross_vendor_impact": self._get_cross_vendor_impact,
                    "get_vendor_history": self._get_vendor_history,
                    "preview_source_file": self._preview_source_file,
                }
            )
        handler = handlers.get(name)
        if handler is None:
            return f"error: unknown tool '{name}'. Available: {', '.join(handlers)}"
        try:
            return handler(arguments)
        except ToolError as exc:
            return f"error: {exc}"

    # ---- helpers --------------------------------------------------------------------

    def _safe_path(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw:
            raise ToolError("'path' must be a non-empty string")
        rel = PurePosixPath(raw)
        if rel.is_absolute() or ".." in rel.parts:
            raise ToolError("path must be relative and stay inside the repository")
        text = rel.as_posix()
        if text not in READABLE_FILES and not text.startswith(READABLE_PREFIXES):
            allowed = ", ".join(READABLE_PREFIXES + READABLE_FILES)
            raise ToolError(f"path not readable. Allowed: {allowed}")
        full = (self.root / rel).resolve()
        if not full.is_relative_to(self.root):
            raise ToolError("path escapes the repository")
        return full

    def _git(self, *args: str) -> str:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=self.root,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ToolError(f"git failed: {exc}") from exc
        if result.returncode != 0:
            raise ToolError(f"git failed: {clip(result.stderr.strip(), 400)}")
        return result.stdout

    # ---- tools ----------------------------------------------------------------------

    def _get_run_summary(self, _: dict[str, Any]) -> str:
        path = self.batch_dir / "summary.json"
        if not path.is_file():
            raise ToolError("summary.json not found for this batch")
        data = json.loads(path.read_text(encoding="utf-8"))
        keep = ("batch_id", "status", "decision", "counts", "contract", "destination", "needs_agent", "vendor", "group")
        return json.dumps({k: data[k] for k in keep if k in data}, separators=(",", ":"))

    def _registry(self):
        from contractsentinel.vendors.registry import load_registry
        from contractsentinel.vendors.templates import TemplateError, load_templates

        try:
            templates = load_templates(self.root / "vendors" / "templates")
            return templates, load_registry(self.root / "vendors" / "registry.csv", templates)
        except (TemplateError, OSError, ValueError) as exc:
            raise ToolError(f"could not load the vendor registry: {exc}") from exc

    def _get_vendor_config(self, arguments: dict[str, Any]) -> str:
        vid = self._vendor_arg(arguments)
        _, vendors = self._registry()
        vendor = vendors.get(vid)
        if vendor is None:
            raise ToolError(f"{vid} is not in vendors/registry.csv (a new, unregistered vendor)")
        override_path = f"vendors/overrides/{vid}.yaml"
        doc = {
            "vendor_id": vid,
            "template_id": vendor.template_id,
            "template_file": f"vendors/templates/{vendor.template_id}.yaml",
            "tier": vendor.tier,
            "owner": vendor.owner,
            "max_violation_rate": vendor.max_violation_rate,
            "typical_rows": vendor.typical_rows,
            "format": vendor.template.format,
            "reader": vendor.template.reader,
            "columns": vendor.template.columns,
            "conversions": vendor.template.conversions,
            "constants": {
                k: (mask_value(v) if k in {f.name for f in self.contract.fields if f.sensitive} else v)
                for k, v in vendor.template.constants.items()
            },
            "override_file": override_path if (self.root / override_path).is_file() else None,
            "override_file_hint": f"Per-vendor fixes go in {override_path} (create it if missing).",
        }
        return clip(json.dumps(doc, separators=(",", ":")))

    def _get_cross_vendor_impact(self, _: dict[str, Any]) -> str:
        run_dir = self._run_dir()
        if run_dir is None:
            raise ToolError("no cross-vendor correlation is available for this run")
        corr = json.loads((run_dir / "correlation.json").read_text(encoding="utf-8"))
        violations = json.loads((self.batch_dir / "violations.json").read_text(encoding="utf-8"))
        mine = {v["rule_id"] for v in violations.get("violations", []) if v.get("severity") == "error"}
        rules = [r for r in corr.get("rules", []) if r["rule_id"] in mine]
        doc = {
            "vendors_run": corr.get("vendors_run"),
            "widespread_threshold": corr.get("widespread_threshold"),
            "rules": [{k: r[k] for k in ("rule_id", "vendors_failing", "signal", "templates")} for r in rules],
            "rules_failing_only_here": sorted(mine - {r["rule_id"] for r in rules}),
        }
        return clip(json.dumps(doc, separators=(",", ":")))

    def _get_vendor_history(self, arguments: dict[str, Any]) -> str:
        vid = self._vendor_arg(arguments)
        run_dir = self._run_dir()
        history = run_dir / "run_history.csv" if run_dir else None
        if history is None or not history.is_file():
            raise ToolError("no run history is available")
        import csv

        with history.open(encoding="utf-8") as handle:
            rows = [r for r in csv.DictReader(handle) if r["vendor_id"] == vid]
        keep = ("run_id", "period", "status", "rows_total", "rows_quarantined", "error_rules", "drift_detected")
        rows = [{k: r[k] for k in keep} for r in rows[-MAX_HISTORY_ROWS:]]
        return clip(json.dumps(rows, separators=(",", ":"))) if rows else f"no history for {vid}"

    def _preview_source_file(self, arguments: dict[str, Any]) -> str:
        from contractsentinel.vendors.readers import ReaderError, read_file

        vid = self._vendor_arg(arguments)
        count = _int_arg(arguments, "rows", 5, 1, MAX_PREVIEW_ROWS)
        path = Path(self._members()[vid])
        if not path.is_file():
            raise ToolError(f"source file for {vid} is not available: {path.name}")
        _, vendors = self._registry()
        sensitive = {f.name for f in self.contract.fields if f.sensitive}
        vendor = vendors.get(vid)
        if vendor is None:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[: count + 1]
            return clip(f"{path.name} (unregistered vendor, raw text)\n" + "\n".join(lines))
        try:
            frame = read_file(path, vendor.template).head(count)
        except ReaderError as exc:
            raise ToolError(f"could not read {path.name}: {exc}") from exc
        masked_cols = {vendor.template.columns[f] for f in sensitive if f in vendor.template.columns}
        for col in frame.columns:
            if col in masked_cols:
                frame[col] = frame[col].map(mask_value)
        return clip(f"{path.name} read as {vendor.template.format} with template {vendor.template_id}\n"
                    + frame.to_csv(index=False))

    def _get_violations(self, _: dict[str, Any]) -> str:
        path = self.batch_dir / "violations.json"
        if not path.is_file():
            raise ToolError("violations.json not found for this batch")
        doc = mask_violations(json.loads(path.read_text(encoding="utf-8")), self.contract)
        return clip(json.dumps(doc, separators=(",", ":")), MAX_VIOLATIONS_CHARS)

    def _read_file(self, arguments: dict[str, Any]) -> str:
        full = self._safe_path(arguments.get("path"))
        if not full.is_file():
            raise ToolError(f"file not found: {arguments['path']}")
        lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
        start = _int_arg(arguments, "start_line", 1, 1, max(1, len(lines)))
        end_default = start + MAX_READ_LINES - 1
        end = _int_arg(arguments, "end_line", end_default, start, start + MAX_READ_LINES - 1)
        end = min(end, len(lines))
        body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
        header = f"{arguments['path']} lines {start}-{end} of {len(lines)}"
        return clip(f"{header}\n{body}")

    def _search_code(self, arguments: dict[str, Any]) -> str:
        query = arguments.get("query")
        if not isinstance(query, str) or not 2 <= len(query) <= 200:
            raise ToolError("'query' must be a string of 2 to 200 characters")
        prefix = arguments.get("path_prefix") or ""
        if not isinstance(prefix, str):
            raise ToolError("'path_prefix' must be a string")
        if prefix:
            start = self._safe_path(prefix.rstrip("/") + "/x").parent
            if not start.is_dir():
                raise ToolError(f"directory not found: {prefix}")
            roots = [start]
        else:
            roots = [self.root / p.rstrip("/") for p in READABLE_PREFIXES] + [
                self.root / f for f in READABLE_FILES
            ]

        needle = query.lower()
        hits: list[str] = []
        truncated = False
        for base in roots:
            files = [base] if base.is_file() else sorted(base.rglob("*")) if base.is_dir() else []
            for path in files:
                if truncated:
                    break
                if path.is_symlink() or not path.is_file() or "__pycache__" in path.parts:
                    continue
                if path.suffix not in SEARCHABLE_SUFFIXES or path.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    continue
                if not path.resolve().is_relative_to(self.root):
                    continue
                rel = path.relative_to(self.root).as_posix()
                try:
                    text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                for number, line in enumerate(text.splitlines(), 1):
                    if needle in line.lower():
                        if len(hits) >= MAX_SEARCH_MATCHES:
                            truncated = True
                            break
                        hits.append(f"{rel}:{number}: {line.strip()[:MAX_SEARCH_LINE_CHARS]}")
        if not hits:
            return f"no matches for {query!r}"
        out = "\n".join(hits)
        if truncated:
            out += f"\n(stopped after {MAX_SEARCH_MATCHES} matches; narrow the query or path_prefix)"
        return clip(out)

    def _git_log(self, arguments: dict[str, Any]) -> str:
        count = _int_arg(arguments, "max_count", 10, 1, 20)
        args = ["log", f"--max-count={count}", "--date=short", "--format=%h %ad %an: %s"]
        if arguments.get("path"):
            rel = self._safe_path(arguments["path"]).relative_to(self.root).as_posix()
            args += ["--", rel]
        out = self._git(*args).strip() or "(no commits found)"
        shallow = self._git("rev-parse", "--is-shallow-repository").strip() == "true"
        if shallow:
            out += "\n(note: shallow clone, older history is not available)"
        return clip(out)

    def _git_show(self, arguments: dict[str, Any]) -> str:
        commit = arguments.get("commit")
        if not isinstance(commit, str) or not _COMMIT_RE.match(commit):
            raise ToolError("'commit' must be a 7 to 40 character hex hash")
        args = ["show", "--no-color", "--stat", "--patch", "--format=%h %an %ad%n%s%n%b", commit]
        if arguments.get("path"):
            rel = self._safe_path(arguments["path"]).relative_to(self.root).as_posix()
            args += ["--", rel]
        return clip(self._git(*args), MAX_DIFF_CHARS)
