"""Pointer-only workspace knowledge REPL-Tool.

Targets are file/range/symbol/directory/INDEX/short_text/external pointers. Tool
responses carry briefs, deterministic labels, score components, provenance and
freshness; they never carry file bodies. The caller reads the live file with
its ordinary file tool using the returned path and range.
"""

from __future__ import annotations

import ast
import hashlib
import itertools
import json
import math
import os
import re
import sqlite3
import time
import tomllib
from collections import deque
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Iterator

SCHEMA_VERSION = 1
INDEX_VERSION = 18
INDEX_DIR = Path(".replen") / "knowledge"
INDEX_NAME = "index.sqlite"
CONFIG_PATH = Path(".replen") / "knowledge" / "config.toml"
MAX_FILE_BYTES = 512_000
MAX_SHORT_TEXT = 512
MAX_TOKENS_PER_TARGET = 400
FINGERPRINT_TTL_S = 1.0
_FINGERPRINT_CACHE: dict[str, tuple[float, str]] = {}

SKIP_DIRS = {
    ".git",
    ".replen",
    ".ai",
    ".opencode",
    ".ruff_cache",
    ".pytest_cache",
    "__pycache__",
    "node_modules",
    "target",
    "mutants.out",
    "mutants.out.old",
    "dist",
    "build",
    ".venv",
    "venv",
    "worktrees",
    "bench",
    "artifacts",
}
TEXT_SUFFIXES = {
    ".rs",
    ".py",
    ".toml",
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".go",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".sh",
    ".txt",
    ".sql",
    ".wit",
    ".css",
    ".html",
    ".xml",
    ".cfg",
    ".ini",
    ".proto",
}
LOCKFILES = {
    "Cargo.lock",
    "uv.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
}
STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "how",
    "in",
    "into",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "with",
    "workspace",
    # Task-instruction and generic report words that would otherwise match
    # every function whose name or comment contains "diagnose", "report", etc.
    "answer",
    "block",
    "cause",
    "change",
    "changed",
    "component",
    "current",
    "description",
    "diagnose",
    "end",
    "explain",
    "fenced",
    "file",
    "files",
    "function",
    "functions",
    "give",
    "line",
    "lines",
    "list",
    "locate",
    "must",
    "path",
    "paths",
    "problem",
    "relative",
    "repo",
    "report",
    "reported",
    "return",
    "returns",
    "root",
    "should",
    "source",
    "symbol",
    "symbols",
    "task",
    "title",
    "trace",
    "tree",
    "work",
}
SYNONYMS: dict[str, list[str]] = {
    "closure": [
        "transitive",
        "dependency",
        "dependencies",
        "reach",
        "reverse",
        "impact",
    ],
    "reverse": ["inverse", "backward", "predecessor", "transitive"],
    "transitive": ["transitively", "reverse", "dependency"],
    "node": ["symbol", "vertex", "entity"],
    "compute": ["calculate", "derive", "walk", "query", "find"],
    "bound": ["limit", "budget", "cap", "depth"],
    "depth": ["level", "bound", "limit"],
    "parse": ["read", "load", "decode", "extract"],
    "validate": ["check", "verify", "ensure", "refuse"],
    "validation": ["validate", "check", "verify"],
    "check": ["validate", "verify"],
    "call": ["invoke", "request", "frame"],
    "frame": ["request", "message", "call"],
    "send": ["request", "dispatch", "call"],
    "answer": ["return", "result", "response", "reply"],
    "return": ["answer", "result", "response"],
    "host": ["runtime", "daemon", "system"],
    "bridge": ["client", "channel", "wire", "rpc"],
    "find": ["lookup", "search", "locate"],
    "search": ["lookup", "find"],
    "lookup": ["find", "search", "resolve"],
    "retrieve": ["answer", "query", "search", "read"],
    "query": ["search", "question", "request"],
    "manifest": ["package", "tool", "config"],
    "extension": ["plugin", "addon", "tool"],
    "crate": ["package", "library"],
    "permission": ["grant", "access", "allow"],
    "access": ["grant", "permission", "read", "write"],
    "sandbox": ["containment", "isolation"],
    "containment": ["sandbox", "boundary", "isolation"],
    "boundary": ["trust", "limit", "perimeter"],
    "policy": ["rule", "guard", "constraint"],
    "untrusted": ["trust", "reviewed"],
    "reviewed": ["trust", "untrusted"],
    "document": ["file", "record"],
    "issue": ["problem", "bug"],
}
LABEL_SKIP = {
    "crates",
    "replen",
    "src",
    "lib",
    "rs",
    "py",
    "python",
    "runtime",
    "fn",
    "pub",
    "const",
    "static",
    "struct",
    "enum",
    "trait",
    "impl",
    "type",
    "mod",
    "use",
    "let",
    "mut",
    "return",
    "derive",
    "clone",
    "debug",
    "partial",
    "eq",
    "ord",
    "hash",
    "copy",
    "must",
    "self",
    "new",
    "default",
    "fmt",
    "display",
    "error",
    "str",
    "string",
    "option",
    "result",
    "vec",
    "bool",
    "usize",
    "i64",
    "u64",
    "u32",
    "crate",
    "file",
    "files",
    "line",
    "lines",
    "test",
    "tests",
    "must_use",
}
RUST_KINDS = (
    ("fn", "function"),
    ("struct", "struct"),
    ("enum", "enum"),
    ("trait", "trait"),
    ("impl", "impl"),
    ("const", "const"),
    ("static", "static"),
    ("type", "type"),
    ("mod", "module"),
    ("macro_rules", "macro"),
)


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _root() -> Path:
    env = os.environ.get("REPLEN_WORKSPACE_ROOT")
    return Path(env).resolve() if bool(env) else Path.cwd().resolve()


def _db_path(root: Path | None = None) -> Path:
    return (root or _root()) / INDEX_DIR / INDEX_NAME


def _split_identifier(name: str) -> list[str]:
    parts = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    parts = re.sub(r"[^A-Za-z0-9]+", " ", parts)
    return [p.lower() for p in parts.split() if len(p) > 1 or p.isdigit()]


def _tokens(text: str, limit: int = 80) -> list[str]:
    out: list[str] = []
    for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+", text):
        split = _split_identifier(word)
        out.extend(
            token
            for token in (split or [word.lower()])
            if token not in STOPWORDS and len(token) > 1
        )
    # de-duplicate, preserve bounded order
    seen: set[str] = set()
    unique: list[str] = []
    for token in out:
        if token not in seen:
            seen.add(token)
            unique.append(token)
            if len(unique) >= limit:
                break
    return unique


def _variants(token: str) -> list[str]:
    out = [token]
    if len(token) <= 3:
        return out

    def add(value: str) -> None:
        if len(value) > 1 and value not in out:
            out.append(value)

    if token.endswith("ies") and len(token) > 4:
        add(token[:-3] + "y")
    if token.endswith("ated") and len(token) > 5:
        add(token[:-1])
    if token.endswith("ation") and len(token) > 6:
        add(token[:-5])
        add(token[:-3] + "e")
    if token.endswith("ed") and len(token) > 4:
        add(token[:-2])
        add(token[:-1])
    if token.endswith("ing") and len(token) > 5:
        add(token[:-3])
        if len(token) > 6 and token[-4] == token[-5]:
            add(token[:-4])
    if token.endswith("es") and len(token) > 4:
        add(token[:-2])
    if token.endswith("s") and not token.endswith("ss") and len(token) > 3:
        add(token[:-1])
    if token.endswith("er") and len(token) > 4:
        add(token[:-2])
    return out


def _expand_tokens(tokens: list[str], limit: int = 240) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        for variant in _variants(token):
            if variant not in seen:
                seen.add(variant)
                out.append(variant)
                if len(out) >= limit:
                    return out
    return out


def _is_test(rel: str, name: str) -> bool:
    parts = Path(rel).parts
    return (
        any(part in {"tests", "test"} for part in parts)
        or Path(rel).name.startswith("test_")
        or name.startswith("test_")
    )


def _has_test_attr(lines: list[str], start: int) -> bool:
    idx = start - 1
    scanned = 0
    while idx >= 0 and scanned < 12:
        raw = lines[idx].strip()
        if raw.startswith("#["):
            if "test" in raw:
                return True
            idx -= 1
            scanned += 1
            continue
        if raw == "":
            idx -= 1
            scanned += 1
            continue
        break
    return False


def _cap_tokens(tokens: list[str], limit: int = MAX_TOKENS_PER_TARGET) -> list[str]:
    return tokens[:limit]


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ignore_path(root: Path, path: Path) -> bool:
    rel = path.relative_to(root)
    if any(part in SKIP_DIRS for part in rel.parts[:-1]):
        return True
    if path.name in LOCKFILES:
        return True
    try:
        data = path.read_bytes()[:8192]
    except OSError:
        return True
    if b"\x00" in data:
        return True
    return path.suffix.lower() not in TEXT_SUFFIXES and path.name not in {
        "Makefile",
        "Dockerfile",
        "README",
        "LICENSE",
    }


def _file_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _is_code_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    return not stripped.startswith(("//!", "///", "/*", "*", "#", "//"))


def _brief_from_text(text: str) -> str:
    parts: list[str] = []
    for line in text.splitlines()[:30]:
        raw = line.strip()
        if not raw or "SPDX-License-Identifier" in raw or "Copyright" in raw:
            continue
        if raw.startswith(("//!", "///", "/*", "*", "#")) and not raw.startswith(
            ("#[", "#!")
        ):
            cleaned = raw.lstrip("/#* ").strip()
        else:
            continue
        if cleaned:
            parts.append(cleaned)
        if len(" ".join(parts)) >= 180:
            break
    return " ".join(parts)[:180]


def _doc_comment_before(lines: list[str], start: int) -> str:
    collected: list[str] = []
    idx = start - 1
    while idx >= 0:
        raw = lines[idx].strip()
        if raw.startswith(("#[", "@", "#!")):
            idx -= 1
            continue
        if raw.startswith(("///", "//!", "#")) and not raw.startswith("#["):
            collected.append(raw.lstrip("/#! ").strip())
            idx -= 1
        elif raw == "" and collected:
            break
        else:
            break
    return " ".join(reversed(collected))[:180]


def _labels_for(rel: str, name: str, brief: str, kind: str) -> list[str]:
    labels: list[str] = []
    for source in (name, brief, rel):
        for token in _tokens(source):
            if token in LABEL_SKIP:
                continue
            if token not in labels:
                labels.append(token)
            if len(labels) >= 12:
                return labels
    if kind not in labels and len(labels) < 12:
        labels.append(kind)
    return labels


def _brace_end(lines: list[str], start: int) -> int:
    depth = 0
    saw_open = False
    for idx in range(start, min(len(lines), start + 400)):
        line = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", lines[idx])
        for ch in line:
            if ch == "{":
                depth += 1
                saw_open = True
            elif ch == "}":
                depth -= 1
        if saw_open and depth <= 0:
            return idx + 1
        if not saw_open and idx > start and line.strip().endswith(";"):
            return idx + 1
        if not saw_open and idx > start and line.strip() == "":
            return idx
    return min(len(lines), start + 1)


def _paragraph(text: str) -> str:
    return " ".join(text.strip().split())[:180]


C_KEYWORDS = {
    "if",
    "for",
    "while",
    "switch",
    "return",
    "sizeof",
    "do",
    "else",
    "catch",
    "case",
    "typeof",
    "__typeof__",
    "defined",
    "asm",
    "asm_volatile_goto",
}


def _c_doc_before(lines: list[str], start: int) -> str:
    idx = start - 1
    while idx >= 0 and lines[idx].strip() == "":
        idx -= 1
    if idx < 0:
        return ""
    raw = lines[idx].strip()
    collected: list[str] = []
    if raw.endswith("*/"):
        while idx >= 0:
            part = lines[idx].strip()
            if "SPDX-License-Identifier" in part or "Copyright" in part:
                idx -= 1
                if "/*" in part:
                    break
                continue
            collected.append(part.strip("/* ").strip())
            if "/*" in part:
                break
            idx -= 1
        text = " ".join(reversed([item for item in collected if item]))
        return _paragraph(text)
    if raw.startswith("//"):
        while idx >= 0:
            part = lines[idx].strip()
            if not part.startswith("//"):
                break
            if "SPDX-License-Identifier" not in part and "Copyright" not in part:
                collected.append(part.lstrip("/ ").strip())
            idx -= 1
        return _paragraph(" ".join(reversed(collected)))
    return ""


def _c_brace_end(lines: list[str], open_idx: int) -> int:
    depth = 0
    started = False
    for idx in range(open_idx, min(len(lines), open_idx + 800)):
        line = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', "", lines[idx])
        line = re.sub(r"//.*", "", line)
        for ch in line:
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                depth -= 1
        if started and depth <= 0:
            return idx + 1
    return min(len(lines), open_idx + 1)


def _c_callees(lines: list[str], start_idx: int, end_idx: int) -> list[str]:
    text = "\n".join(lines[start_idx:end_idx])
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//.*", " ", text)
    text = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', " ", text)
    out: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", text):
        name = match.group(1)
        if (
            name in C_KEYWORDS
            or name in seen
            or name in {"__attribute__", "__aligned", "sizeof", "ARRAY_SIZE"}
        ):
            continue
        seen.add(name)
        out.append(name)
        if len(out) >= 160:
            break
    return out


def _c_signature(lines: list[str], idx: int, open_line: int | None = None) -> str:
    stop = idx + 1 if open_line is None else max(idx + 1, open_line + 1)
    parts: list[str] = []
    for line_idx in range(idx, min(len(lines), stop)):
        piece = lines[line_idx].strip()
        if not piece:
            continue
        parts.append(piece)
        if "{" in piece:
            break
    text = re.sub(r"\s+", " ", " ".join(parts)).split("{", 1)[0].strip()
    return text[:180]


def _c_includes(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        match = re.match(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', line)
        if match:
            value = match.group(1).strip()
            if value and value not in out:
                out.append(value)
            if len(out) >= 80:
                break
    return out


def _c_refs(
    lines: list[str], start_idx: int, end_idx: int, own_name: str
) -> dict[str, list[str]]:
    text = "\n".join(lines[start_idx:end_idx])
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//.*", " ", text)
    text = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', " ", text)
    types = sorted(
        {
            name
            for name in re.findall(
                r"\b(?:struct|enum|union)\s+([A-Za-z_][A-Za-z0-9_]*)", text
            )
            if name != own_name
        }
    )
    macros = sorted(
        {
            name
            for name in re.findall(r"\b([A-Z][A-Z0-9_]{2,})\b", text)
            if name != own_name
            and name
            not in {"NULL", "ERROR", "TRUE", "FALSE", "U64_MAX", "U32_MAX", "SIZE_MAX"}
        }
    )
    ops = sorted(
        {
            name
            for name in re.findall(r"\.\w+\s*=\s*([A-Za-z_][A-Za-z0-9_]*)", text)
            if name != own_name
        }
    )
    return {"type_refs": types[:50], "macro_refs": macros[:50], "ops_targets": ops[:50]}


def _extract_c(rel: str, text: str, content_hash: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    lines = text.splitlines()
    if len(lines) < 2:
        return rows
    func_re = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")
    structure_re = re.compile(
        r"^\s*(?:typedef\s+)?(struct|enum|union)\s+([A-Za-z_][A-Za-z0-9_]*)?\s*\{"
    )
    macro_re = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)")
    variable_re = re.compile(r"^([A-Za-z_][^=;{]*?)=\s*\{?\s*$")
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("#", "//", "/*", "*", "}")):
            continue
        macro = macro_re.match(line)
        if macro:
            name = macro.group(1)
            start = idx + 1
            end = start
            while lines[end - 1].rstrip().endswith("\\") and end < len(lines):
                end += 1
            body = "\n".join(lines[idx:end])
            signature = re.sub(r"\s+", " ", line.strip())[:180]
            brief = _c_doc_before(lines, idx) or signature or f"macro {name}"
            rows.append(
                _row(
                    rel=rel,
                    kind="symbol",
                    name=name,
                    start=start,
                    end=end,
                    brief=brief,
                    symbol_key=f"macro:{rel}:{name}",
                    content_hash=content_hash,
                    body=body,
                    extra={
                        "language": "c",
                        "symbol_kind": "macro",
                        "signature": signature,
                    },
                    context_labels=_tokens(line, 16),
                )
            )
            continue
        variable = (
            variable_re.match(line)
            if line[:1] not in {" ", "\t", "#", "/", "*", "}"}
            else None
        )
        if variable and "(" not in variable.group(1) and "," not in variable.group(1):
            lhs = variable.group(1).strip()
            lhs_clean = re.sub(r"\[[^\]]*\]\s*$", "", lhs)
            name_match = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", lhs_clean)
            if name_match:
                name = name_match.group(1)
                open_line = None
                for probe in range(idx, min(len(lines), idx + 5)):
                    if "{" in lines[probe]:
                        open_line = probe
                        break
                if name not in C_KEYWORDS and open_line is not None:
                    end = _c_brace_end(lines, open_line)
                    body = "\n".join(lines[idx:end])
                    signature = re.sub(
                        r"\s+", " ", line.strip().split("=", 1)[0].strip()
                    )[:180]
                    brief = (
                        _c_doc_before(lines, idx)
                        or signature
                        or f"global variable {name}"
                    )
                    rows.append(
                        _row(
                            rel=rel,
                            kind="symbol",
                            name=name,
                            start=idx + 1,
                            end=end,
                            brief=brief,
                            symbol_key=f"variable:{rel}:{name}",
                            content_hash=content_hash,
                            body=body,
                            extra={
                                "language": "c",
                                "symbol_kind": "global",
                                "signature": signature,
                            },
                            context_labels=_tokens(line, 16),
                        )
                    )
                    continue
        if line[:1] in {" ", "\t"} and not stripped.startswith("static inline"):
            # indented lines are statements/macros; skip except top-level-ish declarations
            pass
        structure = structure_re.match(line)
        if structure:
            kind, name = structure.group(1), structure.group(2)
            if not name:
                # look for closing `} name;`
                for probe in range(idx + 1, min(len(lines), idx + 60)):
                    close = re.search(
                        r"\}\s*([A-Za-z_][A-Za-z0-9_]*)\s*;", lines[probe]
                    )
                    if close:
                        name = close.group(1)
                        break
            if name:
                open_line = idx
                for probe in range(idx, min(len(lines), idx + 4)):
                    if "{" in lines[probe]:
                        open_line = probe
                        break
                end = _c_brace_end(lines, open_line)
                body = "\n".join(lines[idx:end])
                signature = _c_signature(lines, idx, open_line)
                brief = _c_doc_before(lines, idx) or signature or f"{kind} {name}"
                rows.append(
                    _row(
                        rel=rel,
                        kind="symbol",
                        name=name,
                        start=idx + 1,
                        end=end,
                        brief=brief,
                        symbol_key=f"{kind}:{rel}:{name}",
                        content_hash=content_hash,
                        body=body,
                        extra={
                            "language": "c",
                            "symbol_kind": kind,
                            "signature": signature,
                        },
                        context_labels=_tokens(line, 16),
                    )
                )
                continue
        # function definitions: a name( on a declaration line followed by { before ;
        match = func_re.search(line)
        if not match:
            continue
        name = match.group(1)
        if name in C_KEYWORDS:
            continue
        # skip lines that look like calls/statements (indented non-static lines or ending ; )
        if stripped.endswith(";"):
            continue
        if line[:1] in {" ", "\t"} and not re.match(
            r"^\s*(?:static|inline|extern|__\w+)", line
        ):
            continue
        open_line = None
        for probe in range(idx, min(len(lines), idx + 8)):
            probe_text = lines[probe].strip()
            if ";" in probe_text and "{" not in probe_text:
                break
            if "{" in probe_text:
                open_line = probe
                break
        if open_line is None:
            continue
        # avoid matching inside comments/strings prefixes
        if any(
            token in line
            for token in ("=", "return ", "if (", "for (", "while (", "sizeof")
        ):
            continue
        end = _c_brace_end(lines, open_line)
        body = "\n".join(lines[idx:end])
        signature = _c_signature(lines, idx, open_line)
        brief = _c_doc_before(lines, idx) or signature or f"function {name}"
        rows.append(
            _row(
                rel=rel,
                kind="symbol",
                name=name,
                start=idx + 1,
                end=end,
                brief=brief,
                symbol_key=f"function:{rel}:{name}",
                content_hash=content_hash,
                body=body,
                extra={
                    "language": "c",
                    "symbol_kind": "function",
                    "signature": signature,
                    "calls": _c_callees(lines, open_line + 1, end),
                },
                context_labels=_tokens(line, 16),
            )
        )
    for row in rows:
        start_idx = max(0, int(row.get("start_line", 1)) - 1)
        end_idx = max(start_idx + 1, int(row.get("end_line", start_idx + 1)))
        refs = _c_refs(lines, start_idx, end_idx, str(row.get("name", "")))
        extra = row.setdefault("extra", {})
        for key, values in refs.items():
            if values and key not in extra:
                extra[key] = values
    return rows


def _python_call_name(call: ast.Call) -> str | None:
    """Return the simple callee name of one Python call node."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _python_calls(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Collect unique callee names in source order, skipping nested definitions."""
    names: list[str] = []
    seen: set[str] = set()

    def visit(current: ast.AST) -> None:
        if current is not node and isinstance(
            current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return
        if isinstance(current, ast.Call):
            name = _python_call_name(current)
            if bool(name) and name not in seen:
                seen.add(name)
                names.append(name)
        for child in ast.iter_child_nodes(current):
            visit(child)

    visit(node)
    return names[:160]


def _python_decorator_leaf(decorator: ast.expr) -> str:
    """Return the final identifier of a decorator expression."""
    current = decorator
    while isinstance(current, ast.Call):
        current = current.func
    if isinstance(current, ast.Name):
        return current.id
    if isinstance(current, ast.Attribute):
        return current.attr
    return ""


def _python_test_metadata(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    is_class: bool,
) -> dict[str, Any]:
    """Classify tests and fixtures without trusting the file path alone."""
    if is_class:
        return {"is_test": False}
    if any(
        _python_decorator_leaf(decorator) == "fixture"
        for decorator in node.decorator_list
    ):
        return {"is_test": False, "test_kind": "fixture"}
    if node.name.startswith("test_"):
        return {"is_test": True, "test_kind": "test"}
    return {"is_test": False}


def _extract_python(rel: str, text: str, content_hash: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return rows
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = getattr(node, "lineno", 1)
            end = getattr(node, "end_lineno", start) or start
            name = node.name
            body = "\n".join(text.splitlines()[start - 1 : end])
            doc = ast.get_docstring(node) or ""
            brief = _paragraph(doc) if doc.strip() else name
            is_class = isinstance(node, ast.ClassDef)
            kind = "class" if is_class else "function"
            extra: dict[str, Any] = {
                "language": "python",
                "symbol_kind": kind,
                **_python_test_metadata(node, is_class),
            }
            if not is_class:
                extra["calls"] = _python_calls(node)
            rows.append(
                _row(
                    rel=rel,
                    kind="symbol",
                    name=name,
                    start=start,
                    end=end,
                    brief=brief,
                    symbol_key=f"{kind}:{rel}:{name}",
                    content_hash=content_hash,
                    body=body,
                    extra=extra,
                )
            )
    return rows


def _extract_regex(
    rel: str, text: str, content_hash: str, language: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    lines = text.splitlines()
    if language == "rust":
        pattern = re.compile(
            r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:default\s+)?(?:(?:const|async|unsafe|extern)\s+)*(fn|struct|enum|trait|impl|const|static|type|mod|macro_rules!)\s+([A-Za-z_][A-Za-z0-9_]*)"
        )
    elif language == "go":
        pattern = re.compile(
            r"^\s*(func|type|const|var)\s+(?:\([^)]*\)\s+)?([A-Za-z_][A-Za-z0-9_]*)"
        )
    elif language in {"ts", "js"}:
        pattern = re.compile(
            r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|interface|type|const|let|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
        )
    else:
        return rows
    for idx, line in enumerate(lines):
        match = pattern.search(line)
        if not match:
            continue
        if language in {"ts", "js"}:
            kind, name = "declaration", match.group(1)
        else:
            kind, name = match.group(1), match.group(2)
        if language == "rust" and kind == "impl":
            continue
        start = idx + 1
        end = _brace_end(lines, idx)
        body = "\n".join(lines[idx:end])
        brief = _doc_comment_before(lines, idx) or f"{kind} {name}"
        rows.append(
            _row(
                rel=rel,
                kind="symbol",
                name=name,
                start=start,
                end=end,
                brief=brief,
                symbol_key=f"{kind}:{rel}:{name}",
                content_hash=content_hash,
                body=body,
                extra={
                    "language": language,
                    "symbol_kind": kind,
                    "is_test": _is_test(rel, name)
                    or (language == "rust" and _has_test_attr(lines, idx)),
                },
                context_labels=_tokens(line, 16),
            )
        )
    return rows


def _extract_markdown(rel: str, text: str, content_hash: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    lines = text.splitlines()
    headings: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        if line.startswith("#"):
            level, _, title = line.partition(" ")
            if set(level) == {"#"} and title.strip():
                headings.append((idx, title.strip()))
    for pos, (idx, title) in enumerate(headings):
        end = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
        body = "\n".join(lines[idx + 1 : end])
        brief = title[:180]
        rows.append(
            _row(
                rel=rel,
                kind="range",
                name=title,
                start=idx + 1,
                end=max(idx + 1, end),
                brief=brief,
                symbol_key=f"heading:{rel}:{idx + 1}",
                content_hash=content_hash,
                body=body,
                extra={"language": "markdown", "block_kind": "heading"},
            )
        )
    return rows


def _file_target(rel: str, text: str, content_hash: str) -> dict[str, Any]:
    lines = text.splitlines()
    return _row(
        rel=rel,
        kind="file",
        name=Path(rel).name,
        start=1,
        end=max(1, len(lines)),
        brief=_brief_from_text(text)[:180],
        symbol_key=f"file:{rel}",
        content_hash=content_hash,
        body=text,
        extra={"language": Path(rel).suffix.lstrip(".") or "text", "lines": len(lines)},
        target_id=f"file:{rel}",
    )


def _row(
    *,
    rel: str,
    kind: str,
    name: str,
    start: int,
    end: int,
    brief: str,
    symbol_key: str,
    content_hash: str,
    body: str,
    extra: dict[str, Any] | None = None,
    labels: list[str] | None = None,
    context_labels: list[str] | None = None,
    target_id: str | None = None,
) -> dict[str, Any]:
    labels = (
        labels
        if labels is not None
        else _labels_for(rel, name, brief, str((extra or {}).get("symbol_kind", kind)))
    )
    if bool(context_labels):
        for token in context_labels:
            if (
                token
                and token not in LABEL_SKIP
                and token not in labels
                and len(labels) < 16
            ):
                labels.append(token)
    extra = dict(extra or {})
    if kind in {"symbol", "file", "range"}:
        extra.setdefault("is_test", _is_test(rel, name))
    tid = target_id or f"{kind}:{rel}:{start}:{name}"
    return {
        "id": tid,
        "unit": "self",
        "kind": kind,
        "path": rel,
        "start_line": start,
        "end_line": end,
        "name": name,
        "symbol_key": symbol_key,
        "brief": brief,
        "labels": labels,
        "name_tokens": _expand_tokens(_tokens(name)),
        "path_tokens": _expand_tokens(_tokens(rel)),
        "label_tokens": _expand_tokens(_tokens(" ".join(labels))),
        "brief_tokens": _expand_tokens(_tokens(brief)),
        "body_tokens": _cap_tokens(_expand_tokens(_tokens(body, 400), 800), 800),
        "content_hash": content_hash,
        "freshness": "fresh",
        "extra": extra or {},
    }


def _index_excludes(root: Path) -> list[str]:
    path = root / CONFIG_PATH
    if not path.is_file():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, tomllib.TOMLDecodeError:
        return []
    index = data.get("index", {})
    if not isinstance(index, dict):
        return []
    raw = index.get("exclude", [])
    return (
        [str(item) for item in raw if isinstance(item, str)]
        if isinstance(raw, list)
        else []
    )


def _iter_candidate_paths(root: Path) -> dict[str, Path]:
    """Walk indexable paths cheaply, without reading file bodies."""
    out: dict[str, Path] = {}
    excludes = _index_excludes(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_DIRS and not (Path(dirpath) / d).is_symlink()
        )
        for filename in sorted(filenames):
            path = Path(dirpath) / filename
            if path.is_symlink() or path.name in LOCKFILES:
                continue
            rel = path.relative_to(root).as_posix()
            if any(fnmatch(rel, pattern) for pattern in excludes):
                continue
            if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in {
                "Makefile",
                "Dockerfile",
                "README",
                "LICENSE",
            }:
                continue
            out[rel] = path
    return out


def _iter_indexable_entries(root: Path) -> Iterator[os.DirEntry[str]]:
    """Walk the indexable tree cheaply without reading file bodies."""
    excludes = _index_excludes(root)
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                path = Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP_DIRS:
                        stack.append(path)
                    continue
                if entry.name in LOCKFILES:
                    continue
                rel = path.relative_to(root).as_posix()
                if any(fnmatch(rel, pattern) for pattern in excludes):
                    continue
                if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in {
                    "Makefile",
                    "Dockerfile",
                    "README",
                    "LICENSE",
                }:
                    continue
                yield entry
            except OSError:
                continue


def _config_fingerprint(root: Path) -> str:
    """Hash the knowledge config file so config edits count as dirty."""
    path = root / CONFIG_PATH
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return _hash_bytes(data)


def _fingerprint(root: Path) -> dict[str, Any]:
    max_mtime = 0
    total_size = 0
    count = 0
    for entry in _iter_indexable_entries(root):
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        count += 1
        max_mtime = max(max_mtime, st.st_mtime_ns)
        total_size += st.st_size
    return {
        "count": count,
        "max_mtime_ns": max_mtime,
        "total_size": total_size,
        "config_hash": _config_fingerprint(root),
    }


def _fingerprint_cached(root: Path) -> str:
    # No TTL cache: a stale cached fingerprint would skip a file written within
    # the last second, and "any knowledge call refreshes" must hold immediately.
    return json.dumps(_fingerprint(root), sort_keys=True)


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS targets (
  id TEXT PRIMARY KEY, unit TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL,
  start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, name TEXT NOT NULL,
  symbol_key TEXT NOT NULL, brief TEXT NOT NULL, labels TEXT NOT NULL,
  name_tokens TEXT NOT NULL, path_tokens TEXT NOT NULL, label_tokens TEXT NOT NULL,
  brief_tokens TEXT NOT NULL, body_tokens TEXT NOT NULL,
  content_hash TEXT NOT NULL, freshness TEXT NOT NULL, extra TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS targets_kind ON targets(kind);
CREATE INDEX IF NOT EXISTS targets_path ON targets(path);
CREATE TABLE IF NOT EXISTS links (
  src TEXT NOT NULL, dst TEXT NOT NULL, kind TEXT NOT NULL,
  provenance TEXT NOT NULL, confidence REAL NOT NULL, PRIMARY KEY (src, dst, kind)
);
CREATE TABLE IF NOT EXISTS files (
  path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL DEFAULT 0, indexed_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS target_fts USING fts5(
  id UNINDEXED, name, path, labels, brief, body, tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS target_calls (
  caller_id TEXT NOT NULL, callee_name TEXT NOT NULL, path TEXT NOT NULL,
  caller_name TEXT NOT NULL, caller_line INTEGER NOT NULL,
  PRIMARY KEY (caller_id, callee_name)
);
CREATE INDEX IF NOT EXISTS target_calls_callee ON target_calls(callee_name);
CREATE TABLE IF NOT EXISTS target_edges (
  src_id TEXT NOT NULL, kind TEXT NOT NULL, dst_name TEXT NOT NULL,
  dst_path TEXT NOT NULL, confidence REAL NOT NULL,
  PRIMARY KEY (src_id, kind, dst_name)
);
CREATE INDEX IF NOT EXISTS target_edges_dst ON target_edges(kind, dst_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS target_edges_dst_name ON target_edges(dst_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS targets_name ON targets(name COLLATE NOCASE);
"""


def _connect(root: Path) -> sqlite3.Connection:
    db_path = _db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(files)").fetchall()
    }
    if "mtime_ns" not in columns:
        conn.execute("ALTER TABLE files ADD COLUMN mtime_ns INTEGER NOT NULL DEFAULT 0")
    _meta_set(conn, "schema_version", str(SCHEMA_VERSION))
    _meta_set(conn, "workspace_root", str(root))
    return conn


def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))


def _fts_rowids_for(
    conn: sqlite3.Connection, where_sql: str, params: tuple[object, ...]
) -> list[int]:
    return [
        int(row[0])
        for row in conn.execute(f"SELECT rowid FROM targets WHERE {where_sql}", params)
    ]


def _fts_delete_rowids(conn: sqlite3.Connection, rowids: list[int]) -> None:
    for start in range(0, len(rowids), 400):
        chunk = rowids[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        conn.execute(f"DELETE FROM target_fts WHERE rowid IN ({placeholders})", chunk)


def _delete_targets(
    conn: sqlite3.Connection, where_sql: str, params: tuple[object, ...]
) -> None:
    conn.execute(
        f"DELETE FROM target_calls WHERE caller_id IN (SELECT id FROM targets WHERE {where_sql})",
        params,
    )
    conn.execute(
        f"DELETE FROM target_edges WHERE src_id IN (SELECT id FROM targets WHERE {where_sql})",
        params,
    )
    _fts_delete_rowids(conn, _fts_rowids_for(conn, where_sql, params))
    conn.execute(f"DELETE FROM targets WHERE {where_sql}", params)


def _fts_upsert(conn: sqlite3.Connection, target_id: str) -> None:
    row = conn.execute(
        "SELECT rowid, id, name_tokens, path_tokens, label_tokens, brief_tokens, body_tokens FROM targets WHERE id = ?",
        (target_id,),
    ).fetchone()
    if row is None:
        return
    rid = int(row["rowid"])
    conn.execute("DELETE FROM target_fts WHERE rowid = ?", (rid,))
    conn.execute(
        "INSERT INTO target_fts(rowid, id, name, path, labels, brief, body) VALUES(?,?,?,?,?,?,?)",
        (
            rid,
            row["id"],
            row["name_tokens"],
            row["path_tokens"],
            row["label_tokens"],
            row["brief_tokens"],
            row["body_tokens"],
        ),
    )


def _insert_row(conn: sqlite3.Connection, row: dict[str, Any], layer: int = 0) -> None:
    extra = dict(row.get("extra") or {})
    extra.setdefault("layer", layer)
    cursor = conn.execute(
        "INSERT OR REPLACE INTO targets(id, unit, kind, path, start_line, end_line, name, symbol_key, brief, labels, name_tokens, path_tokens, label_tokens, brief_tokens, body_tokens, content_hash, freshness, extra) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING rowid",
        (
            row["id"],
            row["unit"],
            row["kind"],
            row["path"],
            row["start_line"],
            row["end_line"],
            row["name"],
            row["symbol_key"],
            row["brief"],
            json.dumps(row["labels"], sort_keys=True),
            " ".join(row["name_tokens"]),
            " ".join(row["path_tokens"]),
            " ".join(row["label_tokens"]),
            " ".join(row["brief_tokens"]),
            " ".join(row["body_tokens"]),
            row["content_hash"],
            row["freshness"],
            json.dumps(extra, sort_keys=True),
        ),
    )
    rid = int(cursor.fetchone()[0])
    conn.execute(
        "INSERT INTO target_fts(rowid, id, name, path, labels, brief, body) VALUES(?,?,?,?,?,?,?)",
        (
            rid,
            row["id"],
            " ".join(row["name_tokens"]),
            " ".join(row["path_tokens"]),
            " ".join(row["label_tokens"]),
            " ".join(row["brief_tokens"]),
            " ".join(row["body_tokens"]),
        ),
    )
    conn.execute("DELETE FROM target_calls WHERE caller_id = ?", (str(row["id"]),))
    callees = extra.get("calls")
    if isinstance(callees, list) and callees:
        conn.executemany(
            "INSERT OR REPLACE INTO target_calls(caller_id, callee_name, path, caller_name, caller_line) VALUES(?,?,?,?,?)",
            [
                (
                    str(row["id"]),
                    str(callee),
                    str(row["path"]),
                    str(row["name"]),
                    int(row["start_line"]),
                )
                for callee in callees[:160]
                if isinstance(callee, str) and callee
            ],
        )
    conn.execute("DELETE FROM target_edges WHERE src_id = ?", (str(row["id"]),))
    edge_values: list[tuple[str, str, str, str, float]] = []
    for kind, key, confidence in (
        ("calls", "calls", 0.9),
        ("type_ref", "type_refs", 0.8),
        ("macro_ref", "macro_refs", 0.75),
        ("ops_table", "ops_targets", 1.0),
        ("includes", "includes", 0.6),
    ):
        values = extra.get(key)
        if not isinstance(values, list):
            continue
        for value in values[:100]:
            if not isinstance(value, str) or not value or value == str(row["name"]):
                continue
            dst_path = value if kind == "includes" else ""
            edge_values.append((str(row["id"]), kind, value, dst_path, confidence))
    if edge_values:
        conn.executemany(
            "INSERT OR REPLACE INTO target_edges(src_id, kind, dst_name, dst_path, confidence) VALUES(?,?,?,?,?)",
            edge_values,
        )


def _update_labels(
    conn: sqlite3.Connection,
    target_id: str,
    brief: str,
    extra_labels: list[str],
    alias: str = "",
) -> None:
    row = conn.execute(
        "SELECT brief, labels, name, extra FROM targets WHERE id = ?", (target_id,)
    ).fetchone()
    if row is None:
        return
    labels = _json_or(row["labels"], [])
    for label in extra_labels:
        if label and label not in labels and len(labels) < 24:
            labels.append(label)
    new_brief = row["brief"]
    if brief:
        new_brief = brief[:180]
    extra = _json_or(row["extra"], {})
    extra["configured"] = True
    prior_aliases = (
        [str(item) for item in extra.get("config_aliases", [])]
        if isinstance(extra.get("config_aliases"), list)
        else []
    )
    aliases = prior_aliases + (
        [alias.strip().lower()] if alias and alias.strip() else []
    )
    extra["config_aliases"] = list(dict.fromkeys(aliases))
    prior_labels = (
        [str(item) for item in extra.get("config_labels", [])]
        if isinstance(extra.get("config_labels"), list)
        else []
    )
    extra["config_labels"] = list(
        dict.fromkeys(
            prior_labels + [str(label) for label in extra_labels if str(label).strip()]
        )
    )
    conn.execute(
        "UPDATE targets SET brief = ?, labels = ?, label_tokens = ?, brief_tokens = ?, extra = ? WHERE id = ?",
        (
            new_brief,
            json.dumps(labels, sort_keys=True),
            " ".join(_expand_tokens(_tokens(" ".join(labels)))),
            " ".join(_expand_tokens(_tokens(new_brief))),
            json.dumps(extra, sort_keys=True),
            target_id,
        ),
    )
    _fts_upsert(conn, target_id)


def _read_config(root: Path) -> list[dict[str, Any]]:
    path = root / CONFIG_PATH
    if not path.is_file():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, tomllib.TOMLDecodeError:
        return []
    targets = data.get("target", [])
    if isinstance(targets, dict):
        targets = [targets]
    return [item for item in targets if isinstance(item, dict)]


def _insert_short_text(
    conn: sqlite3.Connection, root: Path, item: dict[str, Any], index: int
) -> None:
    entry_id = str(item.get("id") or f"short-{index}")
    text = str(item.get("text") or item.get("content") or "")
    brief = str(item.get("brief") or _paragraph(text))
    labels = [str(label) for label in item.get("labels", []) if str(label).strip()]
    if not labels:
        labels = _labels_for(f"inline/{entry_id}", entry_id, brief, "short_text")
    row = _row(
        rel=f"inline/{entry_id}",
        kind="short_text",
        name=entry_id,
        start=1,
        end=max(1, len(text.splitlines())),
        brief=brief,
        symbol_key=f"short:{entry_id}",
        content_hash=_hash_bytes(text.encode("utf-8")),
        body=text,
        extra={"text": text[:MAX_SHORT_TEXT], "truncated": len(text) > MAX_SHORT_TEXT},
        labels=labels,
        target_id=f"short:{entry_id}",
    )
    _insert_row(conn, row, layer=int(item.get("layer", 0)))
    links = item.get("links", [])
    if isinstance(links, list):
        for linked in links:
            conn.execute(
                "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
                (row["id"], str(linked), "see_also", "config", 1.0),
            )


def _insert_external(
    conn: sqlite3.Connection, item: dict[str, Any], index: int
) -> None:
    entry_id = str(item.get("id") or f"external-{index}")
    source = str(item.get("source") or item.get("url") or "")
    url = source.split("url:", 1)[1] if source.startswith("url:") else source
    brief = str(item.get("brief") or url)[:180]
    labels = [str(label) for label in item.get("labels", []) if str(label).strip()]
    if not labels:
        labels = _labels_for(f"external/{entry_id}", entry_id, brief, "external")
    row = _row(
        rel=url,
        kind="external",
        name=entry_id,
        start=1,
        end=1,
        brief=brief,
        symbol_key=f"external:{url}",
        content_hash=_hash_bytes(url.encode("utf-8")),
        body="",
        extra={"url": url, "fetch": str(item.get("fetch", "none"))},
        labels=labels,
        target_id=f"external:{entry_id}",
    )
    _insert_row(conn, row, layer=int(item.get("layer", 0)))
    links = item.get("links", [])
    if isinstance(links, list):
        for linked in links:
            conn.execute(
                "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
                (row["id"], str(linked), "see_also", "config", 1.0),
            )


def _apply_config(conn: sqlite3.Connection, root: Path) -> int:
    items = _read_config(root)
    _delete_targets(conn, "id LIKE 'short:%' OR id LIKE 'external:%'", ())
    # remove links sourced from config-created targets so stale config cannot persist
    conn.execute("DELETE FROM links WHERE provenance = 'config'")
    applied = 0
    for index, item in enumerate(items):
        source = str(item.get("source") or item.get("path") or "")
        brief = str(item.get("brief") or "")
        labels = [str(label) for label in item.get("labels", []) if str(label).strip()]
        if (
            source.startswith("inline:")
            or source == "inline"
            or (not source and item.get("text"))
        ):
            _insert_short_text(conn, root, item, index)
            applied += 1
            continue
        if source.startswith(("url:", "http://", "https://")):
            _insert_external(conn, item, index)
            applied += 1
            continue
        if source.startswith("dir:"):
            pattern = source.split(":", 1)[1].rstrip("/")
            rows = conn.execute(
                "SELECT id FROM targets WHERE kind = 'directory' AND path = ?",
                (pattern,),
            ).fetchall()
        elif source.startswith("glob:"):
            pattern = source.split(":", 1)[1]
            rows = conn.execute(
                "SELECT id, path FROM targets WHERE kind = 'file'"
            ).fetchall()
            rows = [r for r in rows if fnmatch(str(r["path"]), pattern)]
        else:
            rel = source.split("path:", 1)[1] if source.startswith("path:") else source
            rel = rel.lstrip("./")
            rows = conn.execute(
                "SELECT id FROM targets WHERE id = ?", (f"file:{rel}",)
            ).fetchall()
        entry_id = str(item.get("id") or "")
        alias = str(
            item.get("alias")
            or (entry_id.rsplit("/", 1)[-1] if entry_id else "")
            or (labels[0] if labels else "")
        )
        for row in rows:
            _update_labels(conn, str(row["id"]), brief, labels, alias)
        if item.get("links"):
            for row in rows:
                for linked in item.get("links", []):
                    conn.execute(
                        "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
                        (str(row["id"]), str(linked), "see_also", "config", 1.0),
                    )
        applied += 1
    return applied


def _rebuild_structure(conn: sqlite3.Connection, root: Path) -> None:
    _delete_targets(conn, "kind IN ('directory', 'index')", ())
    conn.execute("DELETE FROM links WHERE provenance = 'indexer'")
    files = conn.execute(
        "SELECT path, name, brief, labels, id FROM targets WHERE kind = 'file' ORDER BY path"
    ).fetchall()
    dirs: dict[str, list[str]] = {}
    for row in files:
        rel = str(row["path"])
        parent = Path(rel).parent.as_posix()
        dirs.setdefault(parent, []).append(rel)
        if parent != ".":
            parts = Path(parent).parts
            for depth in range(1, len(parts) + 1):
                dirs.setdefault("/".join(parts[:depth]), [])
    for directory in sorted(dirs, key=lambda p: (p == ".", p.count("/"), p)):
        rel = "." if directory == "." else directory
        file_names = [Path(p).name for p in dirs.get(directory, [])]
        brief = f"Directory {rel}: {len(file_names)} file(s)" + (
            f" ({', '.join(file_names[:8])})" if file_names else ""
        )
        labels = _labels_for(rel, directory, brief, "directory")
        row = _row(
            rel=rel if rel != "." else ".",
            kind="directory",
            name=Path(rel).name if rel != "." else root.name,
            start=1,
            end=1,
            brief=brief[:180],
            symbol_key=f"directory:{rel}",
            content_hash=_hash_bytes(rel.encode("utf-8")),
            body=" ".join(file_names[:60]),
            extra={"block_kind": "directory"},
            labels=labels,
            target_id=f"dir:{rel}",
        )
        _insert_row(conn, row)
    # links directory -> direct files/dirs
    all_dirs = set(dirs) | {"."}
    for directory in all_dirs:
        if directory == ".":
            continue
        parent = Path(directory).parent.as_posix()
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            (f"dir:{parent}", f"dir:{directory}", "contains", "indexer", 1.0),
        )
    for row in files:
        rel = str(row["path"])
        parent = Path(rel).parent.as_posix()
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            (f"dir:{parent}", str(row["id"]), "contains", "indexer", 1.0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            (str(row["id"]), f"dir:{parent}", "contained_by", "indexer", 1.0),
        )
    # index targets: workspace root + top-level dirs
    top_dirs = sorted(d for d in all_dirs if d != "." and "/" not in d)
    overall = f"Workspace {root.name}: {len(files)} files across {len(top_dirs)} top-level directories"
    for directory in top_dirs:
        count = sum(1 for p in dirs if p == directory or p.startswith(directory + "/"))
        names = sorted(Path(p).name for p in dirs.get(directory, []))[:10]
        brief = f"{directory}: {count} files" + (
            f" — {', '.join(names)}" if names else ""
        )
        labels = _labels_for(directory, directory, brief, "index")
        row = _row(
            rel=directory,
            kind="index",
            name=f"index:{directory}",
            start=1,
            end=1,
            brief=brief[:180],
            symbol_key=f"index:{directory}",
            content_hash=_hash_bytes(brief.encode("utf-8")),
            body=" ".join(names),
            extra={"scope": directory},
            labels=labels,
            target_id=f"index:{directory}",
        )
        _insert_row(conn, row)
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            ("index:workspace", f"index:{directory}", "contains", "indexer", 1.0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            (f"index:{directory}", f"dir:{directory}", "contains", "indexer", 1.0),
        )
        for child in dirs.get(directory, [])[:12]:
            conn.execute(
                "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
                (f"index:{directory}", f"file:{child}", "contains", "indexer", 1.0),
            )
    root_brief = overall + ". " + ", ".join(top_dirs)
    root_labels = _labels_for(root.name, root.name, root_brief, "index")
    root_row = _row(
        rel=".",
        kind="index",
        name=f"index:{root.name}",
        start=1,
        end=1,
        brief=root_brief[:180],
        symbol_key="index:workspace",
        content_hash=_hash_bytes(root_brief.encode("utf-8")),
        body=" ".join(top_dirs),
        extra={"scope": "."},
        labels=root_labels,
        target_id="index:workspace",
    )
    _insert_row(conn, root_row)
    for directory in top_dirs:
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            ("index:workspace", f"dir:{directory}", "contains", "indexer", 1.0),
        )
    if not top_dirs:
        for row in files[:12]:
            conn.execute(
                "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
                ("index:workspace", str(row["id"]), "contains", "indexer", 1.0),
            )
    # crate/project-level INDEX targets for orientation queries
    crate_dirs = sorted(
        d for d in all_dirs if d.startswith("crates/") and d.count("/") == 1
    )
    for crate_dir in crate_dirs:
        child_rows = [r for r in files if str(r["path"]).startswith(crate_dir + "/")]
        child_paths = [str(r["path"]) for r in child_rows]
        briefs = [
            str(r["brief"])
            for r in child_rows
            if not (isinstance(r["brief"], str) and r["brief"].startswith("[test]"))
        ][:3]
        child_file_labels = []
        child_file_briefs = []
        for frow in conn.execute(
            "SELECT brief, labels FROM targets WHERE kind = 'file' AND path LIKE ? LIMIT 80",
            (crate_dir + "/%",),
        ):
            child_file_labels.append(str(frow["labels"]))
            if frow["brief"]:
                child_file_briefs.append(str(frow["brief"]))
        sym_rows = conn.execute(
            "SELECT name, brief FROM targets WHERE kind = 'symbol' AND path LIKE ? ORDER BY path, start_line LIMIT 120",
            (crate_dir + "/%",),
        ).fetchall()
        sym_names = [str(r["name"]) for r in sym_rows]
        sym_briefs = [str(r["brief"]) for r in sym_rows if r["brief"]][:40]
        cname = Path(crate_dir).name
        brief = (f"crate {cname}: " + " | ".join(briefs[:2]))[:180]
        body = " ".join(
            [Path(p).name for p in child_paths[:60]]
            + briefs[:8]
            + child_file_briefs[:20]
            + child_file_labels[:20]
            + sym_names
            + sym_briefs
        )
        labels = _labels_for(crate_dir, cname, brief, "index")
        crow = _row(
            rel=crate_dir,
            kind="index",
            name=f"index:{cname}",
            start=1,
            end=1,
            brief=brief,
            symbol_key=f"index:{crate_dir}",
            content_hash=_hash_bytes(brief.encode("utf-8")),
            body=body,
            extra={"scope": crate_dir, "project": cname},
            labels=labels,
            target_id=f"index:{crate_dir}",
        )
        _insert_row(conn, crow)
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            ("index:workspace", f"index:{crate_dir}", "contains", "indexer", 1.0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            (f"index:{crate_dir}", f"dir:{crate_dir}", "contains", "indexer", 1.0),
        )
    # file -> symbol links
    symbols = conn.execute(
        "SELECT id, path FROM targets WHERE kind = 'symbol'"
    ).fetchall()
    for row in symbols:
        conn.execute(
            "INSERT OR REPLACE INTO links(src, dst, kind, provenance, confidence) VALUES(?,?,?,?,?)",
            (f"file:{row['path']}", str(row["id"]), "contains", "indexer", 1.0),
        )


def _extract_file_rows(
    root: Path, rel: str, text: str, content_hash: str
) -> list[dict[str, Any]]:
    rows = [_file_target(rel, text, content_hash)]
    suffix = Path(rel).suffix.lower()
    if suffix in {".c", ".h"}:
        includes = _c_includes(text.splitlines())
        if includes:
            rows[0].setdefault("extra", {})["includes"] = includes
    if suffix == ".py":
        rows.extend(_extract_python(rel, text, content_hash))
    elif suffix == ".md":
        rows.extend(_extract_markdown(rel, text, content_hash))
    elif suffix in {".c", ".h"}:
        rows.extend(_extract_c(rel, text, content_hash))
    elif suffix == ".rs":
        rows.extend(_extract_regex(rel, text, content_hash, "rust"))
    elif suffix == ".go":
        rows.extend(_extract_regex(rel, text, content_hash, "go"))
    elif suffix in {".ts", ".tsx"}:
        rows.extend(_extract_regex(rel, text, content_hash, "ts"))
    elif suffix in {".js", ".jsx"}:
        rows.extend(_extract_regex(rel, text, content_hash, "js"))
    offsets = [0]
    total = 0
    for line in text.splitlines(keepends=True):
        total += len(line.encode("utf-8"))
        offsets.append(total)
    total_bytes = len(text.encode("utf-8"))
    for row in rows:
        start_line = int(row.get("start_line", 1))
        end_line = int(row.get("end_line", start_line))
        start_byte = (
            offsets[start_line - 1] if 0 <= start_line - 1 < len(offsets) else 0
        )
        end_byte = offsets[end_line] if 0 <= end_line < len(offsets) else total_bytes
        extra = row.get("extra")
        if not isinstance(extra, dict):
            extra = {}
            row["extra"] = extra
        extra["byte_range"] = [start_byte, max(start_byte, end_byte)]
    return rows


def refresh(scope: Any = None, paths: list[str] | None = None) -> dict[str, Any]:
    """Incrementally refresh the workspace knowledge index and graph edges.

    Unchanged files are skipped by size and mtime without reading their bytes;
    a touched file is read and hashed, and its rows are re-extracted only when
    the content hash changed. Directory/index structure and config links are
    rebuilt only when something actually changed.
    """
    root = _root()
    conn = _connect(root)
    try:
        reset = _meta_get(conn, "index_version") != str(INDEX_VERSION)
        if reset:
            conn.execute("DELETE FROM target_fts")
            conn.execute("DELETE FROM target_calls")
            conn.execute("DELETE FROM target_edges")
            conn.execute("DELETE FROM targets")
            conn.execute("DELETE FROM links")
            conn.execute("DELETE FROM files")
        current = _iter_candidate_paths(root)
        existing = {
            str(r["path"]): (
                str(r["content_hash"]),
                int(r["size"]),
                int(r["mtime_ns"] or 0),
            )
            for r in conn.execute(
                "SELECT path, content_hash, size, mtime_ns FROM files"
            )
        }
        selected = (
            set(current)
            if not bool(paths)
            else {str(p).lstrip("./") for p in paths if str(p).lstrip("./") in current}
        )
        config_hash = _config_fingerprint(root)
        old_config_hash = _meta_get(conn, "config_fingerprint")
        config_changed = reset or old_config_hash != config_hash
        updated: list[str] = []
        removed: list[str] = []
        kept: set[str] = set()
        unchanged = 0
        for rel in sorted(selected):
            path = current[rel]
            try:
                st = path.stat()
            except OSError:
                continue
            prev = existing.get(rel)
            file_target_exists = (
                conn.execute(
                    "SELECT 1 FROM targets WHERE id = ?", (f"file:{rel}",)
                ).fetchone()
                is not None
            )
            if (
                prev is not None
                and prev[1] == st.st_size
                and prev[2] == st.st_mtime_ns
                and file_target_exists
            ):
                kept.add(rel)
                unchanged += 1
                continue
            if _ignore_path(root, path):
                continue
            text = _file_text(path)
            if text is None:
                continue
            digest = _hash_bytes(text.encode("utf-8"))
            if prev is not None and prev[0] == digest and file_target_exists:
                conn.execute(
                    "UPDATE files SET size = ?, mtime_ns = ? WHERE path = ?",
                    (st.st_size, st.st_mtime_ns, rel),
                )
                kept.add(rel)
                unchanged += 1
                continue
            _delete_targets(conn, "path = ?", (rel,))
            for row in _extract_file_rows(root, rel, text, digest):
                _insert_row(conn, row)
            conn.execute(
                "INSERT OR REPLACE INTO files(path, content_hash, size, mtime_ns, indexed_at) VALUES(?,?,?,?,?)",
                (rel, digest, st.st_size, st.st_mtime_ns, _now()),
            )
            kept.add(rel)
            updated.append(rel)
        if not bool(paths):
            for rel in sorted(set(existing) - kept):
                _delete_targets(conn, "path = ?", (rel,))
                conn.execute("DELETE FROM files WHERE path = ?", (rel,))
                removed.append(rel)
        changed = reset or bool(updated) or bool(removed)
        if changed:
            _rebuild_structure(conn, root)
        config_count = int(_meta_get(conn, "config_targets") or "0")
        if changed or config_changed:
            config_count = _apply_config(conn, root)
        revision = int(_meta_get(conn, "revision") or "0")
        if changed or config_changed:
            revision += 1
        _meta_set(conn, "revision", str(revision))
        _meta_set(conn, "index_version", str(INDEX_VERSION))
        fingerprint_json = json.dumps(_fingerprint(root), sort_keys=True)
        _FINGERPRINT_CACHE[str(root)] = (time.monotonic(), fingerprint_json)
        _meta_set(conn, "fingerprint", fingerprint_json)
        _meta_set(conn, "config_fingerprint", config_hash)
        _meta_set(conn, "refreshed_at", _now())
        _meta_set(conn, "config_targets", str(config_count))
        conn.commit()
        counts = {
            "updated_files": len(updated),
            "removed_files": len(removed),
            "unchanged_files": unchanged,
            "config_targets": config_count,
            "revision": revision,
        }
        return {
            "ok": True,
            **counts,
            "indexed_files": conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
            "targets": conn.execute("SELECT COUNT(*) FROM targets").fetchone()[0],
        }
    finally:
        conn.close()


def _json_answer(value: Any) -> dict[str, Any]:
    return value


def _json_or(raw: object, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    try:
        value = json.loads(str(raw or ""))
    except TypeError, ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def _aspects(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = [str(item) for item in value if str(item).strip()]
    else:
        raise ValueError("aspects must be a string or a list of strings")
    out: list[str] = []
    for item in items:
        for piece in re.split(r"[\n;]+|(?<=[.!?])\s+", item):
            cleaned = piece.strip()
            if cleaned:
                out.append(cleaned)
    return out[:8]


_REPORT_CPU_KEYS = re.compile(
    r"^\s*(processor|vendor_id|cpu family|model|model name|stepping|cpu MHz|cache size|physical id|"
    r"siblings|fdiv_bug|hlt_bug|f00f_bug|coma_bug|fpu|fpu_exception|cpuid level|wp|flags|bogomips)\s*:",
    re.IGNORECASE,
)
_REPORT_SKIP_PREFIXES = (
    "lspci",
    "Subsystem:",
    "Flags:",
    "Capabilities:",
    "Kernel driver in use:",
    "Memory at",
    "I/O ports",
    "Region ",
    "# cat /proc",
    "# lspci",
    "Software Environment:",
    "Reported kernel:",
    "Component:",
    "Distribution:",
    "Hardware Environment:",
    "Hardware name:",
    "Modules linked in:",
    "CPU:",
    "Code:",
    "Created attachment",
    "Use one line",
    "```",
)


def _is_cpu_flag_continuation(line: str) -> bool:
    parts = line.split()
    return (
        len(parts) >= 3
        and not re.search(r"[.!?,;:()\[\]{}=]", line)
        and all(re.fullmatch(r"[a-z0-9][a-z0-9_.+/-]*", part) for part in parts)
    )


def _is_stack_address_line(line: str) -> bool:
    parts = line.split()
    return len(parts) >= 3 and all(
        re.fullmatch(r"(?:0x)?[0-9a-fA-F]{8,16}", part) for part in parts
    )


def _clean_report(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("report must be a non-empty string")
    kept: list[str] = []
    skip_environment = False
    in_cpu_flags = False
    for raw_line in text.splitlines():
        if not raw_line.strip():
            in_cpu_flags = False
            continue
        line = re.sub(r"^\s*\[[^\]]+\]\s*", "", raw_line).strip()
        if not line:
            in_cpu_flags = False
            continue
        if "When finished" in line or "End with a fenced" in line:
            break
        if "Software Environment:" in line:
            skip_environment = True
            in_cpu_flags = False
            continue
        if skip_environment:
            if line.startswith(("Description:", "Title:")):
                skip_environment = False
            else:
                continue
        if line.lower().startswith(("# cat /proc/cpuinfo", "cat /proc/cpuinfo")):
            in_cpu_flags = False
            continue
        if _REPORT_CPU_KEYS.match(line):
            in_cpu_flags = bool(re.match(r"^\s*flags\s*:", line, re.IGNORECASE))
            continue
        if in_cpu_flags:
            if _is_cpu_flag_continuation(line):
                continue
            in_cpu_flags = False
        if _is_stack_address_line(line):
            continue
        if re.match(r"^[a-z0-9_-]+ [0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.\d+:", line):
            continue
        if line.startswith(_REPORT_SKIP_PREFIXES):
            continue
        if re.match(r"^[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.", line) or "(rev " in line:
            continue
        kept.append(line)
    cleaned = re.sub(r"\s+", " ", " ".join(kept)).strip()
    if cleaned:
        return cleaned
    return re.sub(r"\s+", " ", text).strip()


def _report_aspects(text: str) -> list[str]:
    cleaned = _clean_report(text)
    aspects = _aspects(cleaned)
    if aspects:
        return aspects
    raw = re.sub(r"\s+", " ", text).strip()
    aspects = _aspects(raw)
    if aspects:
        return aspects
    return [raw[:500]] if raw else []


def _scope_include(scope: Any) -> tuple[list[str], int]:
    if scope is None:
        return ["current"], 0
    if isinstance(scope, str):
        parts = [scope]
        depth = 0
    elif isinstance(scope, (list, tuple)):
        parts = [str(p) for p in scope]
        depth = 0
    elif isinstance(scope, dict):
        raw = scope.get("include") or ["current"]
        parts = [raw] if isinstance(raw, str) else [str(p) for p in raw]
        depth = int(scope.get("parent_depth") or scope.get("parent_indexes") or 0)
    else:
        raise ValueError("scope must be a string, list or object")
    normalized: list[str] = []
    for part in parts:
        if not part:
            continue
        normalized.append(part)
        match = re.match(r"parent@(\d+)$", part)
        if part in {"parents", "parent"}:
            depth = max(depth, 5)
        elif match:
            depth = max(depth, int(match.group(1)))
        elif part in {"parent_index", "parent_indexes"}:
            depth = max(depth, 1)
    return normalized or ["current"], depth


def _parent_indexes(
    root: Path, depth: int
) -> list[tuple[sqlite3.Connection, str, Path]]:
    layers: list[tuple[sqlite3.Connection, str, Path]] = []
    if depth <= 0:
        return layers
    for level, ancestor in enumerate(root.parents, start=1):
        if level > depth:
            break
        db = ancestor / INDEX_DIR / INDEX_NAME
        if db.is_file():
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            layers.append((conn, f"parent@{level}", ancestor))
    return layers


def _maybe_refresh(conn: sqlite3.Connection, root: Path) -> bool:
    if _meta_get(conn, "index_version") != str(INDEX_VERSION):
        return True
    stored = _meta_get(conn, "fingerprint")
    if stored is None:
        return True
    current = _fingerprint_cached(root)
    return current != stored


def _target_ref(
    row: sqlite3.Row | dict[str, Any],
    unit: str = "self",
    layer: int = 0,
    compact: bool = False,
) -> dict[str, Any]:
    extra = _json_or(row["extra"], {})
    ref: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "path": row["path"],
        "range": [row["start_line"], row["end_line"]],
    }
    signature = extra.get("signature")
    if isinstance(signature, str) and signature:
        ref["signature"] = signature
    if compact:
        if row["kind"] == "symbol":
            ref["name"] = row["name"]
    else:
        byte_range = extra.get("byte_range")
        if isinstance(byte_range, list) and len(byte_range) == 2:
            ref["byte_range"] = [int(byte_range[0]), int(byte_range[1])]
        ref.update(
            {
                "unit": unit,
                "layer": layer,
                "name": row["name"],
                "symbol_key": row["symbol_key"],
            }
        )
    if row["kind"] == "short_text":
        ref["text"] = extra.get("text", "")
        if extra.get("truncated"):
            ref["text_truncated"] = True
    elif row["kind"] == "external":
        ref["url"] = extra.get("url", row["path"])
    return ref


def _query_terms(query_text: str) -> tuple[list[tuple[str, list[str], float]], float]:
    base_terms = _tokens(query_text)
    entries: list[tuple[str, list[str], float]] = []
    seen: set[str] = set()
    total_weight = 0.0
    for base in base_terms:
        if base in seen:
            continue
        seen.add(base)
        variants = [v for v in _variants(base) if len(v) > 1]
        if base not in variants:
            variants.insert(0, base)
        entries.append((base, variants, 1.0))
        total_weight += 1.0
    for base in list(dict.fromkeys(base_terms)):
        for syn in SYNONYMS.get(base, []):
            if syn in seen:
                continue
            seen.add(syn)
            variants = [v for v in _variants(syn) if len(v) > 1]
            if syn not in variants:
                variants.insert(0, syn)
            entries.append((syn, variants, 0.38))
    # Join adjacent query words: "tx power" matches the kernel identifier
    # `txpower` and "rx ring" matches `rxring`; splitting only goes the other
    # direction, so a natural-language report needs this compound variant.
    for left, right in itertools.pairwise(base_terms):
        pair = left + right
        if len(pair) > 4 and pair not in seen and pair not in STOPWORDS:
            seen.add(pair)
            entries.append((pair, [pair], 0.55))
    return entries, total_weight


def _candidate_rows(
    conn: sqlite3.Connection,
    q_terms: list[tuple[str, list[str], float]],
    query_text: str = "",
    limit: int = 6000,
) -> list[sqlite3.Row]:
    terms: list[str] = []
    seen: set[str] = set()
    for base, variants, _weight in q_terms:
        for term in [base, *variants]:
            if len(term) > 1 and term not in seen:
                seen.add(term)
                terms.append(term)
    if not terms:
        return []
    match = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms[:60])
    try:
        ids = [
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM target_fts WHERE target_fts MATCH ? ORDER BY bm25(target_fts, 0.0, 8.0, 2.0, 7.0, 5.0, 1.0) LIMIT ?",
                (match, limit),
            )
        ]
    except sqlite3.OperationalError:
        return cast(
            "list[sqlite3.Row]", conn.execute("SELECT * FROM targets").fetchall()
        )
    seen_ids = set(ids)
    # exact-name and tiny configured/external target sets must never be
    # crowded out of the candidate window by huge corpora of common terms.
    q_lower = query_text.strip().lower()
    extra_queries: list[tuple[str, tuple[object, ...]]] = [
        ("SELECT id FROM targets WHERE name = ? COLLATE NOCASE", (q_lower,)),
        (
            "SELECT id FROM targets WHERE kind IN ('external', 'short_text') OR extra LIKE '%\"configured\": true%'",
            (),
        ),
    ]
    for sql, params in extra_queries:
        if (
            sql.startswith("SELECT id FROM targets WHERE name = ? COLLATE NOCASE")
            and not q_lower
        ):
            continue
        for row in conn.execute(sql, params):
            tid = str(row[0])
            if tid not in seen_ids:
                seen_ids.add(tid)
                ids.append(tid)
    # A long bug report often names one or two identifiers explicitly. Pull
    # those exact target names into the candidate set; otherwise a 200k-target
    # FTS window of generic report words can omit the one named symbol.
    for ident in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", query_text):
        if len(ident) <= 4 or (
            "_" not in ident and not any(ch.isupper() for ch in ident[1:])
        ):
            continue
        for row in conn.execute(
            "SELECT id FROM targets WHERE name = ? COLLATE NOCASE", (ident,)
        ):
            tid = str(row[0])
            if tid not in seen_ids:
                seen_ids.add(tid)
                ids.append(tid)
    if not ids:
        return []
    rows: list[sqlite3.Row] = []
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows.extend(
            conn.execute(
                f"SELECT * FROM targets WHERE id IN ({placeholders})", chunk
            ).fetchall()
        )
    return rows


_CALLER_MARKER = re.compile(
    r"\b(callers?|called\s+by|who\s+calls|(?:which|what)\s+(?:functions?|methods?|symbols?)?\s*(?:directly\s+)?calls?|directly\s+calls?|references?\s+(?:to\s+)?|refs?\s+(?:of|to)?)\b",
    re.IGNORECASE,
)
_CALLER_NOISE = {
    "callers",
    "caller",
    "calls",
    "call",
    "called",
    "by",
    "who",
    "which",
    "what",
    "functions",
    "function",
    "methods",
    "method",
    "directly",
    "references",
    "reference",
    "refs",
    "symbol",
    "source",
    "path",
    "file",
    "line",
    "kernel",
    "linux",
    "modules",
    "list",
    "return",
    "give",
    "points",
    "that",
    "with",
    "from",
    "into",
    "the",
    "and",
}


def _caller_targets(aspects: list[str]) -> list[str]:
    text = " ".join(aspects)
    if not _CALLER_MARKER.search(text):
        return []
    names: list[str] = []
    for match in re.finditer(
        r"`([A-Za-z_][A-Za-z0-9_]*)`|\b([A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]*)\b|\b([a-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*)\b",
        text,
    ):
        value = next((part for part in match.groups() if part), "")
        if value and value.lower() not in _CALLER_NOISE and value not in names:
            names.append(value)
    return names[:3]


def _caller_rows(
    conn: sqlite3.Connection, aspects: list[str], limit: int
) -> list[sqlite3.Row]:
    targets = _caller_targets(aspects)
    if not targets:
        return []
    out: list[sqlite3.Row] = []
    seen: set[str] = set()
    for name in targets:
        rows = conn.execute(
            "SELECT t.* FROM target_calls c JOIN targets t ON t.id = c.caller_id "
            "WHERE c.callee_name = ? COLLATE NOCASE ORDER BY t.path, t.start_line LIMIT ?",
            (name, max(4, limit * 3)),
        ).fetchall()
        for row in rows:
            tid = str(row["id"])
            if tid not in seen:
                seen.add(tid)
                out.append(row)
    return out[: max(4, limit * 3)]


RELATION_WEIGHTS = {
    "calls": 1.0,
    "ops_table": 1.2,
    "type_ref": 0.75,
    "macro_ref": 0.6,
    "includes": 0.35,
}


def _doc_for_row(row: sqlite3.Row, forced: bool = False) -> dict[str, Any]:
    labels = _json_or(row["labels"], [])
    extra_text = str(row["extra"])
    extra = _json_or(extra_text, {})
    return {
        "row": row,
        "name": set(str(row["name_tokens"]).split()),
        "path": set(str(row["path_tokens"]).split()),
        "labels": set(str(row["label_tokens"]).split()),
        "brief": set(str(row["brief_tokens"]).split()),
        "body": set(str(row["body_tokens"]).split()),
        "labels_list": labels,
        "is_test": bool(extra.get("is_test", False))
        if isinstance(extra, dict)
        else '"is_test": true' in extra_text,
        "configured": bool(extra.get("configured", False))
        if isinstance(extra, dict)
        else '"configured": true' in extra_text,
        "is_function": any(
            mark in extra_text
            for mark in (
                '"symbol_kind": "fn"',
                '"symbol_kind": "function"',
                '"symbol_kind": "method"',
            )
        ),
        "is_global": '"symbol_kind": "global"' in extra_text,
        "is_project_index": '"project":' in extra_text,
        "config_aliases": {
            str(item).lower()
            for item in (
                extra.get("config_aliases", []) if isinstance(extra, dict) else []
            )
        },
        "extra": extra if isinstance(extra, dict) else {},
        "forced": forced,
    }


def _graph_activation(
    conn: sqlite3.Connection, seed_hits: list[dict[str, Any]], max_nodes: int = 120
) -> tuple[dict[str, float], dict[str, list[str]]]:
    activation: dict[str, float] = {}
    via: dict[str, list[str]] = {}
    if not seed_hits:
        return activation, via
    top_score = max((float(hit["score"]) for hit in seed_hits), default=1.0) or 1.0
    for hit in seed_hits[:12]:
        row = hit["doc"]["row"]
        rid = str(row["id"])
        strength = min(1.0, 0.35 + 0.65 * (max(float(hit["score"]), 0.0) / top_score))
        activation[rid] = max(activation.get(rid, 0.0), round(strength, 4))
    seed_ids = set(activation)
    frontier = dict(activation)
    for _hop in range(1, 3):
        nxt: dict[str, float] = {}
        for node_id, act in frontier.items():
            row = _row_by_id(conn, node_id)
            if row is None:
                continue
            name = str(row["name"])
            path = str(row["path"])
            for edge in conn.execute(
                "SELECT kind, dst_name, dst_path, confidence FROM target_edges WHERE src_id = ? ORDER BY confidence DESC LIMIT 14",
                (node_id,),
            ).fetchall():
                kind = str(edge["kind"])
                dst_name = str(edge["dst_name"])
                if kind == "includes":
                    nrow = conn.execute(
                        "SELECT * FROM targets WHERE kind = 'file' AND path = ? LIMIT 1",
                        (dst_name,),
                    ).fetchone()
                else:
                    nrow = conn.execute(
                        "SELECT * FROM targets WHERE kind = 'symbol' AND name = ? COLLATE NOCASE "
                        "ORDER BY CASE WHEN path = ? THEN 0 ELSE 1 END, path, start_line LIMIT 1",
                        (dst_name, path),
                    ).fetchone()
                if nrow is None:
                    continue
                nid = str(nrow["id"])
                if nid == node_id:
                    continue
                weight = RELATION_WEIGHTS.get(kind, 0.5) * float(
                    edge["confidence"] or 1.0
                )
                value = act * weight * 0.45
                if value > nxt.get(nid, 0.0):
                    nxt[nid] = value
                    via.setdefault(nid, []).append(f"{kind}:{name}")
            for erow in conn.execute(
                "SELECT e.kind, e.confidence, t.* FROM target_edges e JOIN targets t ON t.id = e.src_id "
                "WHERE e.dst_name = ? COLLATE NOCASE ORDER BY e.confidence DESC LIMIT 14",
                (name,),
            ).fetchall():
                nid = str(erow["id"])
                if nid == node_id:
                    continue
                kind = str(erow["kind"])
                weight = RELATION_WEIGHTS.get(kind, 0.5) * float(
                    erow["confidence"] or 1.0
                )
                value = act * weight * 0.40
                if value > nxt.get(nid, 0.0):
                    nxt[nid] = value
                    via.setdefault(nid, []).append(f"{kind}_by:{name}")
            if str(row["kind"]) == "symbol":
                for edge in conn.execute(
                    "SELECT dst_name FROM target_edges WHERE src_id = ? AND kind = 'includes' LIMIT 8",
                    (f"file:{path}",),
                ).fetchall():
                    nrow = conn.execute(
                        "SELECT * FROM targets WHERE kind = 'file' AND path = ? LIMIT 1",
                        (str(edge["dst_name"]),),
                    ).fetchone()
                    if nrow is None:
                        continue
                    nid = str(nrow["id"])
                    if nid == node_id or nid in seed_ids:
                        continue
                    value = act * 0.12
                    if value > nxt.get(nid, 0.0):
                        nxt[nid] = value
                        via.setdefault(nid, []).append(f"includes:{path}")
        added = False
        for nid, value in sorted(nxt.items(), key=lambda item: -item[1]):
            if value <= 0.04:
                continue
            if value > activation.get(nid, 0.0):
                activation[nid] = round(value, 4)
                added = True
                if len(activation) >= max_nodes:
                    break
        if not added or len(activation) >= max_nodes:
            break
        frontier = {
            nid: activation[nid]
            for nid in nxt
            if nid in activation and activation[nid] >= nxt.get(nid, 0.0) - 1e-9
        }
        if not frontier:
            break
    return activation, via


def _classify_match(
    row: sqlite3.Row, doc: dict[str, Any], aspects: list[str], scores: dict[str, Any]
) -> dict[str, Any]:
    name_lower = str(row["name"]).lower()
    path_lower = str(row["path"]).lower()
    name_compact = re.sub(r"[^a-z0-9_]", "", name_lower)
    path_compact = re.sub(r"[^a-z0-9]", "", path_lower)
    row_kind = str(row["kind"])
    for aspect in aspects:
        a_lower = aspect.strip().lower()
        a_name = re.sub(r"[^a-z0-9_]", "", a_lower)
        a_path = re.sub(r"[^a-z0-9]", "", a_lower)
        if row_kind == "symbol" and a_name and a_name == name_compact:
            return {"kind": "exact_symbol", "aspect": aspect, "matched_terms": [aspect]}
        if (
            row_kind in {"file", "directory", "index"}
            and a_path
            and (a_path == path_compact or a_lower == path_lower)
        ):
            return {"kind": "exact_path", "aspect": aspect, "matched_terms": [aspect]}
    if doc.get("forced"):
        return {
            "kind": "caller",
            "aspect": aspects[0] if len(aspects) == 1 else None,
            "matched_terms": [],
        }
    doc_union = doc["name"] | doc["path"] | doc["labels"] | doc["brief"] | doc["body"]
    explicit: list[tuple[str, set[str]]] = []
    for aspect in aspects:
        for ident in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", aspect):
            if len(ident) > 4 and (
                "_" in ident or any(ch.isupper() for ch in ident[1:])
            ):
                toks = set(_tokens(ident))
                if toks:
                    explicit.append((aspect, toks))
    for aspect, toks in explicit:
        if toks.issubset(doc_union):
            return {
                "kind": "identifier_mentioned",
                "aspect": aspect,
                "matched_terms": sorted(toks)[:5],
            }
    if float(scores.get("graph", 0.0) or 0.0) > 0.15:
        return {
            "kind": "graph",
            "aspect": aspects[0] if len(aspects) == 1 else None,
            "matched_terms": [],
        }
    return {
        "kind": "lexical",
        "aspect": aspects[0] if len(aspects) == 1 else None,
        "matched_terms": [],
    }


def _confidence(closeness: float, match_kind: str, gap: float) -> tuple[str, str]:
    if match_kind in {"exact_symbol", "exact_path", "caller"} and closeness >= 0.90:
        return "high", "answer"
    # A keyword/identifier mention is evidence to inspect, not an answer: a
    # report can name a helper symbol that is not the root cause.
    if match_kind != "identifier_mentioned" and closeness >= 0.95 and gap >= 0.05:
        return "high", "answer"
    if closeness >= 0.70:
        return "medium", "inspect_top"
    if closeness >= 0.35:
        return "low", "refine_query"
    return "none", "abstain"


def _basis_for(match_kind: str, scores: dict[str, Any]) -> str:
    if match_kind in {"exact_symbol", "exact_path"}:
        return "exact"
    if match_kind == "caller":
        return "graph"
    if match_kind == "identifier_mentioned":
        return "identifier"
    if match_kind == "graph":
        return "graph"
    if float(scores.get("graph", 0.0) or 0.0) > 0.0:
        return "lexical+graph"
    return "lexical"


def _search_layer(
    conn: sqlite3.Connection,
    unit: str,
    layer: int,
    aspects: list[str],
    kinds: list[str] | None,
    labels_filter: list[str] | None,
    context_only: bool,
    limit: int,
) -> list[dict[str, Any]]:
    query_text = " ".join(aspects)
    q_terms, total_weight = _query_terms(query_text)
    if not q_terms:
        return []
    rows = _candidate_rows(conn, q_terms, query_text)
    forced_ids: set[str] = set()
    existing_ids = {str(row["id"]) for row in rows}
    for caller_row in _caller_rows(conn, aspects, limit):
        caller_id = str(caller_row["id"])
        forced_ids.add(caller_id)
        if caller_id not in existing_ids:
            rows.append(caller_row)
            existing_ids.add(caller_id)
    docs: list[dict[str, Any]] = []
    for row in rows:
        kind = str(row["kind"])
        if context_only and kind != "index":
            continue
        if bool(kinds) and kind not in kinds:
            continue
        labels = _json_or(row["labels"], [])
        if bool(labels_filter) and not set(labels_filter).issubset(set(labels)):
            continue
        docs.append(_doc_for_row(row, str(row["id"]) in forced_ids))
    if not docs:
        return []
    total = len(docs)
    df: dict[str, int] = {}
    for base, variants, _weight in q_terms:
        count = 0
        for doc in docs:
            union = (
                doc["name"] | doc["path"] | doc["labels"] | doc["brief"] | doc["body"]
            )
            if any(variant in union for variant in variants):
                count += 1
        df[base] = count
    locator_query = any(
        marker in query_text.lower()
        for marker in (
            "where ",
            "which ",
            " crate",
            "directory",
            "folder",
            "project",
            " lives",
            " owns",
        )
    )
    crate_query = any(
        marker in query_text.lower()
        for marker in ("which crate", "what crate", "crate owns")
    )
    location_query = any(
        marker in query_text.lower()
        for marker in ("where ", "which crate", "what crate", "owns ")
    )
    kind_prior = {
        "symbol": 1.25,
        "file": 1.0,
        "range": 1.08,
        "short_text": 1.05,
        "index": 0.85,
        "directory": 0.85,
        "external": 0.9,
    }
    q_lower = query_text.lower()
    base_for_action = _tokens(query_text)
    action_words = {
        "parse",
        "read",
        "send",
        "validate",
        "compute",
        "find",
        "call",
        "wrap",
        "open",
        "load",
        "run",
        "check",
        "create",
        "build",
        "write",
        "search",
        "retrieve",
        "answer",
        "walk",
    }
    action_query = any(term in action_words for term in base_for_action)
    first_term = base_for_action[0] if base_for_action else ""
    query_mentions_test = "test" in _tokens(query_text) or "tests" in _tokens(
        query_text
    )
    wants_table = any(
        word in q_lower
        for word in (
            "variable",
            "table",
            "ops",
            "bound",
            "assigned",
            "implementation",
            "implemented",
        )
    )
    query_symbols = [
        set(_tokens(ident))
        for ident in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", query_text)
        if ("_" in ident or any(ch.isupper() for ch in ident)) and len(ident) > 4
    ]
    explicit_ids: list[set[str]] = []
    explicit_names: set[str] = set()
    for ident in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", query_text):
        if ("_" in ident or any(ch.isupper() for ch in ident[1:])) and len(ident) > 4:
            toks = set(_tokens(ident))
            if toks and toks not in explicit_ids:
                explicit_ids.append(toks)
                explicit_names.add(re.sub(r"[^a-z0-9]", "", ident.lower()))
    explicit_ids = explicit_ids[:16]
    explicit_names = {name for name in explicit_names if name}
    scored: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
    for doc in docs:
        row = doc["row"]
        union = doc["name"] | doc["path"] | doc["labels"] | doc["brief"] | doc["body"]
        matched_weight = 0.0
        for _base, variants, weight in q_terms:
            if any(variant in union for variant in variants):
                matched_weight += weight
        if matched_weight <= 0 and not doc["forced"]:
            continue
        if doc["forced"]:
            matched_weight = max(matched_weight, total_weight)
        coverage = min(1.0, matched_weight / total_weight) if total_weight else 0.0
        lexical = 0.0
        symbol_score = 0.0
        label_score = 0.0
        path_score = 0.0
        term_contribs: list[float] = []
        for base, variants, weight in q_terms:
            count = df[base]
            idf = (
                math.log(1.0 + (total - count + 0.5) / (count + 0.5)) if count else 0.0
            )
            nf = 1.0 if any(v in doc["name"] for v in variants) else 0.0
            lf = 1.0 if any(v in doc["labels"] for v in variants) else 0.0
            bf = 1.0 if any(v in doc["brief"] for v in variants) else 0.0
            pf = 1.0 if any(v in doc["path"] for v in variants) else 0.0
            bof = 1.0 if any(v in doc["body"] for v in variants) else 0.0
            tf = 5.0 * nf + 3.5 * lf + 2.5 * bf + 0.8 * pf + 0.5 * bof
            term_contribs.append(weight * idf * (tf / (tf + 1.8)))
            if nf:
                symbol_score += weight * idf * 1.6
            if lf:
                label_score += weight * idf * 1.15
            if pf:
                path_score += weight * idf * 0.45
        if len(q_terms) > 20:
            lexical = sum(sorted(term_contribs, reverse=True)[:10])
        else:
            lexical = sum(term_contribs)
        kind = str(row["kind"])
        name_lower = str(row["name"]).lower()
        path_lower = str(row["path"]).lower()
        brief_lower = str(row["brief"]).lower()
        q_compact = re.sub(r"[^a-z0-9]", "", q_lower)
        name_compact = re.sub(r"[^a-z0-9]", "", name_lower)
        path_compact = re.sub(r"[^a-z0-9]", "", path_lower)
        exact_compact = bool(q_compact) and (q_compact in (name_compact, path_compact))
        exact_name = exact_compact or q_lower in (name_lower, path_lower)
        exact_match = exact_name
        if exact_compact:
            symbol_score += 8.0
        elif q_lower in (name_lower, path_lower):
            symbol_score += 6.0
        elif (
            kind not in {"directory", "index"}
            and name_lower
            and len(name_lower) > 4
            and name_lower in q_lower
        ):
            symbol_score += 4.0
        elif (
            kind not in {"directory", "index"}
            and q_lower
            and len(q_lower) > 3
            and q_lower in name_lower
        ):
            symbol_score += 3.0
        if explicit_ids and kind not in {"file", "directory", "index"}:
            doc_all = doc["name"] | doc["body"] | doc["brief"] | doc["path"]
            for id_tokens in explicit_ids:
                if id_tokens.issubset(doc_all):
                    lexical += 4.0
                    symbol_score += 3.0
            if explicit_names:
                doc_name_compact = re.sub(r"[^a-z0-9]", "", name_lower)
                if any(
                    doc_name_compact == ident
                    or (ident.endswith(doc_name_compact) and len(doc_name_compact) > 5)
                    for ident in explicit_names
                ):
                    lexical += 10.0
                    symbol_score += 35.0
                    exact_match = True
        if q_lower and q_lower in brief_lower:
            lexical += 10.0 if len(q_lower.split()) >= 3 else 1.5
        if q_lower and q_lower in path_lower and len(q_terms) > 1:
            path_score += 0.8
        if first_term and any(v in doc["name"] for v in _variants(first_term)):
            symbol_score += 5.0 if name_lower.startswith(first_term) else 2.5
        if action_query and doc["is_function"]:
            symbol_score += 1.8
        if (
            doc["is_global"]
            and wants_table
            and any(tokens and tokens.issubset(doc["body"]) for tokens in query_symbols)
        ):
            symbol_score += 30.0
            lexical += 8.0
        if doc["forced"]:
            symbol_score += 70.0
            lexical += 30.0
            coverage = 1.0
        min_coverage = 0.05 if len(q_terms) > 20 else 0.28
        if not exact_name and not doc["forced"] and coverage < min_coverage:
            continue
        length_norm = 1.0 / (1.0 + 0.04 * math.log(1.0 + len(doc["body"]) / 20.0))
        prior = kind_prior.get(kind, 1.0)
        if kind in {"directory", "index"} and locator_query:
            prior *= 3.0
        if doc["is_project_index"] and crate_query:
            prior *= 5.5
        if kind == "directory" and location_query:
            prior *= 4.0
        if kind == "file" and location_query:
            prior *= 0.85
        if kind in {"file", "directory", "index"} and (
            len(query_text) > 400 or len(base_for_action) > 35
        ):
            prior *= 0.02
        if doc["is_test"] and not query_mentions_test:
            prior *= 0.22
        if doc["configured"] and any(
            any(v in doc["config_aliases"] for v in variants)
            for _base, variants, _weight in q_terms
        ):
            prior *= 5.0
        fused = prior * (
            lexical * length_norm
            + symbol_score
            + label_score
            + 0.6 * path_score
            + coverage * 1.5
        )
        if fused <= 0:
            continue
        scored.append(
            (
                fused,
                doc,
                {
                    "lexical": round(lexical, 4),
                    "symbol": round(symbol_score, 4),
                    "label": round(label_score, 4),
                    "path": round(path_score, 4),
                    "semantic": None,
                    "exact": exact_match,
                    "fused": round(fused, 4),
                },
            )
        )
    scored.sort(key=lambda item: (-item[0], str(item[1]["row"]["id"])))
    seed_hits: list[dict[str, Any]] = [
        {"score": fused, "doc": doc, "scores": scores}
        for fused, doc, scores in scored[:12]
    ]
    seed_ids = {str(hit["doc"]["row"]["id"]) for hit in seed_hits}
    activation, via = _graph_activation(conn, seed_hits)
    if activation:
        existing_ids = {str(doc["row"]["id"]) for _f, doc, _s in scored}
        graph_items: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
        for fused, doc, scores in scored:
            rid = str(doc["row"]["id"])
            act = float(activation.get(rid, 0.0))
            fused_score = fused
            if act > 0.0 and (rid not in seed_ids or bool(via.get(rid))):
                scores["graph"] = round(act, 4)
                fused_score = fused + 10.0 * act
                scores["fused"] = round(fused_score, 4)
                if bool(via.get(rid)):
                    scores["via"] = via[rid][:3]
            graph_items.append((fused_score, doc, scores))
        for nid, act in activation.items():
            if nid in existing_ids:
                continue
            row = _row_by_id(conn, nid)
            if row is None:
                continue
            kind = str(row["kind"])
            if context_only and kind != "index":
                continue
            if bool(kinds) and kind not in kinds:
                continue
            labels = _json_or(row["labels"], [])
            if bool(labels_filter) and not set(labels_filter).issubset(set(labels)):
                continue
            doc = _doc_for_row(row, False)
            graph_score = 10.0 * float(act)
            scores = {
                "lexical": 0.0,
                "symbol": 0.0,
                "label": 0.0,
                "path": 0.0,
                "semantic": None,
                "graph": round(float(act), 4),
                "fused": round(graph_score, 4),
            }
            if bool(via.get(nid)):
                scores["via"] = via[nid][:3]
            graph_items.append((graph_score, doc, scores))
        scored = graph_items
        scored.sort(key=lambda item: (-item[0], str(item[1]["row"]["id"])))
    return [
        {"score": fused, "doc": doc, "scores": scores, "unit": unit, "layer": layer}
        for fused, doc, scores in scored[: limit * 4]
    ]


def search(
    aspects: Any = None,
    scope: Any = None,
    kinds: list[str] | None = None,
    labels: list[str] | None = None,
    limit: int = 5,
    budget_tokens: int | None = None,
    detail: bool = False,
    report: str | None = None,
) -> dict[str, Any]:
    """Find pointer targets for a natural-language query, report or explicit aspects.

    WHEN TO USE
      Use first for any symbol, bug-report, callers, definition, ops-table or
      architecture lookup in an indexed workspace. Search is pointer-only: use
      the returned path/range/signature and read the file only when a task asks
      about behavior. Use resolve_many for a list of exact symbol names and node
      for one-hop callers/callees/type/include expansion.

    WHEN NOT TO USE
      Do not use bash grep/rg for symbols in this indexed workspace; do not call
      ai.knowledge or ai.search (separate unbuilt indexes). Do not fetch or paste
      file bodies through this tool. For a known target id use node; for bulk
      exact names use resolve_many.

    OUTPUT AND DECISION CONTRACT
      Default output is compact (about 300-600 tokens for limit 5, budget 700):
        results: target (id/kind/path/range/signature/name), match.kind (plus
          match.aspect only for multi-aspect searches), closeness 0-1,
          confidence high|medium|low|none, suggested_action answer|inspect_top|
          refine_query|abstain, and a brief only when it differs from signature.
        answers: answer-ready pointers {name, path, range}; guidance names the
          answer target(s), including every high-confidence caller on a caller
          query. A caller query is complete: do not verify with bash or follow
          with node when answers are present.
        matched/truncated/score_gap/score_gap_k/aspect_results (compact).
      detail=True returns the full target (byte_range, unit, layer, name,
        symbol_key), full match (aspect, matched_terms), brief, labels, raw
        scores (including graph activation/via), basis, provenance, freshness,
        query/scope/layers, budget and full aspect_results.
      closeness = 1 - exp(-fused/25); confidence is high only for genuine
      exact_symbol/exact_path/caller matches or a strong non-identifier margin;
      identifier_mentioned is an inspect_top candidate, never an automatic
      answer. Decision: answer -> emit the answer block now; inspect_top ->
      inspect only the top 2-3 pointers once; refine_query -> reformulate;
      abstain -> report abstention.

    Args:
      aspects: string or list of query aspects/identifiers (max 8 clauses; use
        exact symbol names for lookup and a caller question for callers).
      report: optional raw bug/crash report text; noise is stripped and title,
        symptom, stack and path mentions are searched (path mentions get a
        report-mode ranking preference). Use with a crash/bug localization task.
      kinds: optional target kinds (symbol, file, range, directory, index,
        short_text, external).
      labels: optional required labels.
      scope: current (default) or parent INDEX selectors (parents, parent@N).
      limit: result cap (default 5).
      budget_tokens: compact result budget (default 700 when detail=False,
        2000 when detail=True); results[0] is always emitted.
      detail: include full target, match, score, provenance and freshness
        fields instead of the compact answer-oriented shape.

    """
    items = _aspects(aspects)
    report_paths: set[str] = set()
    if report is not None:
        report_items = _report_aspects(report)
        for item in report_items:
            if item not in items:
                items.append(item)
        report_paths = {
            re.sub(r":\d+$", "", path.rstrip(".,);"))
            for path in re.findall(
                r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:c|cc|cpp|rs|py|go)(?::\d+)?",
                report,
            )
        }
        report_paths = {path for path in report_paths if path}
    if not items:
        raise ValueError("search requires non-empty aspects or report text")
    limit = max(1, min(int(limit), 100))
    if budget_tokens is None:
        budget_tokens = 2000 if detail else 700
    budget_tokens = max(64, int(budget_tokens))
    items = items[:8]
    include, parent_depth = _scope_include(scope)
    explicit_parent = any(
        part in {"parents", "parent", "parent_index", "parent_indexes"}
        or re.match(r"parent@\d+$", part)
        for part in include
    )
    explicit_full_parent = any(
        part in {"parents", "parent"} or re.match(r"parent@\d+$", part)
        for part in include
    )
    context_only = (
        "parent_index" in include or "parent_indexes" in include
    ) and not explicit_full_parent
    include_current = "current" in include or "self" in include or not explicit_parent
    root = _root()
    conn = _connect(root)
    try:
        if (
            _maybe_refresh(conn, root)
            or conn.execute("SELECT 1 FROM meta WHERE key = 'revision'").fetchone()
            is None
        ):
            conn.close()
            refresh()
            conn = _connect(root)
        layers: list[tuple[sqlite3.Connection, str, int, bool]] = []
        if include_current:
            layers.append((conn, "self", 0, False))
        parents = _parent_indexes(root, parent_depth)
        for pconn, plabel, _p_root in parents:
            layers.append((pconn, plabel, len(layers), context_only))
        candidates: list[dict[str, Any]] = []
        layer_report: list[dict[str, Any]] = []
        try:
            for lconn, unit, layer, layer_context in layers:
                hits = _search_layer(
                    lconn, unit, layer, items, kinds, labels, layer_context, limit
                )
                candidates.extend(hits)
                layer_report.append(
                    {
                        "unit": unit,
                        "layer": layer,
                        "context_only": layer_context,
                        "matched": len(hits),
                    }
                )
        finally:
            for pconn, _plabel, _p_root in parents:
                pconn.close()
        for hit in candidates:
            row = hit["doc"]["row"]
            match = _classify_match(row, hit["doc"], items, hit["scores"])
            hit["match"] = match
            raw = 1.0 - math.exp(-max(0.0, float(hit["score"])) / 25.0)
            if match["kind"] in {"exact_symbol", "exact_path", "caller"}:
                raw = max(raw, 0.95)
            hit["closeness"] = round(raw, 4)
            hit["scores"]["closeness"] = hit["closeness"]
            hit["scores"]["score_100"] = round(raw * 100.0, 1)

        def candidate_key(hit: dict[str, Any]) -> tuple[int, int, float, float, str]:
            row = hit["doc"]["row"]
            path_rank = 0 if str(row["path"]) in report_paths else 1
            return (
                0 if hit["unit"] == "self" else 1,
                path_rank,
                -float(hit["closeness"]),
                -float(hit["score"]),
                str(row["id"]),
            )

        candidates.sort(key=candidate_key)
        top_closeness = float(candidates[0]["closeness"]) if candidates else 0.0
        second_closeness = (
            float(candidates[1]["closeness"]) if len(candidates) > 1 else 0.0
        )
        score_gap = round(top_closeness - second_closeness, 4)
        kth = (
            candidates[min(4, len(candidates) - 1)]["closeness"]
            if len(candidates) > 1
            else top_closeness
        )
        score_gap_k = round(top_closeness - float(kth), 4)
        for hit in candidates:
            conf, action = _confidence(
                float(hit["closeness"]), str(hit["match"]["kind"]), score_gap
            )
            hit["confidence"] = conf
            hit["suggested_action"] = action
        results: list[dict[str, Any]] = []
        used = 0
        truncated = False
        for hit in candidates:
            if len(results) >= limit:
                truncated = True
                break
            row = hit["doc"]["row"]
            unit = hit["unit"]
            layer = hit["layer"]
            scores = dict(hit["scores"])
            scores["score_100"] = round(float(hit["closeness"]) * 100.0, 1)
            if detail:
                result = {
                    "target": _target_ref(row, unit, layer),
                    "brief": str(row["brief"]),
                    "match": hit["match"],
                    "closeness": hit["closeness"],
                    "score": scores["score_100"],
                    "basis": _basis_for(
                        str(hit["match"].get("kind", "lexical")), scores
                    ),
                    "confidence": hit["confidence"],
                    "suggested_action": hit["suggested_action"],
                    "labels": hit["doc"]["labels_list"][:8],
                    "scores": scores,
                    "provenance": {
                        "source": "index",
                        "generator": "deterministic",
                        "content_hash": str(row["content_hash"]),
                    },
                    "freshness": {
                        "state": str(row["freshness"]),
                        "stale": str(row["freshness"]) != "fresh",
                    },
                }
            else:
                compact_match: dict[str, Any] = {"kind": hit["match"]["kind"]}
                if len(items) > 1 and hit["match"].get("aspect") is not None:
                    compact_match["aspect"] = hit["match"]["aspect"]
                result = {
                    "target": _target_ref(row, unit, layer, compact=True),
                    "match": compact_match,
                    "closeness": hit["closeness"],
                    "confidence": hit["confidence"],
                    "suggested_action": hit["suggested_action"],
                }
                brief = str(row["brief"])
                signature = str(result["target"].get("signature", ""))
                if brief and brief.strip() != signature.strip():
                    result["brief"] = brief[:180]
            cost = len(json.dumps(result, sort_keys=True, separators=(",", ":"))) // 4
            if results and used + cost > budget_tokens:
                truncated = True
                break
            results.append(result)
            used += cost
        aspect_results: dict[str, Any] = {}
        if len(items) > 1:
            for aspect in items[:8]:
                found = next(
                    (r for r in results if r.get("match", {}).get("aspect") == aspect),
                    None,
                )
                if not bool(found):
                    aspect_results[aspect] = None
                    continue
                if detail:
                    aspect_results[aspect] = {
                        "target": found["target"],
                        "match": found["match"],
                        "closeness": found["closeness"],
                        "confidence": found["confidence"],
                    }
                else:
                    tgt = found["target"]
                    aspect_results[aspect] = {
                        "name": tgt.get("name") or tgt.get("path"),
                        "path": tgt.get("path"),
                        "range": tgt.get("range"),
                        "confidence": found["confidence"],
                    }
        total_candidates = len(candidates)
        top_action = results[0]["suggested_action"] if results else "abstain"
        caller_intent = _CALLER_MARKER.search(" ".join(items)) is not None
        answers: list[dict[str, Any]] = []
        if top_action == "answer" and results:
            if caller_intent:
                answer_rows = [
                    r
                    for r in results
                    if r["suggested_action"] == "answer"
                    and r["match"].get("kind") == "caller"
                ] or [results[0]]
            else:
                answer_rows = [results[0]]
            for answer_row in answer_rows:
                tgt = answer_row["target"]
                answers.append(
                    {
                        "name": tgt.get("name") or tgt.get("path"),
                        "path": tgt.get("path"),
                        "range": tgt.get("range"),
                    }
                )
        guidance = {
            "inspect_top": "inspect only the top 2-3 returned pointers/ranges",
            "refine_query": "refine the query with a named symbol or another aspect",
            "abstain": "no close match; reformulate the query or report abstention",
        }.get(top_action, "")
        if top_action == "answer" and answers:
            if caller_intent and len(answers) > 1:
                guidance = (
                    "answer now: "
                    + ", ".join(f"{item['name']}|{item['path']}" for item in answers)
                    + "; do not verify with bash"
                )
            else:
                top_answer = answers[0]
                guidance = (
                    f"answer now: results[0] is {top_answer['name']} at {top_answer['path']}:{top_answer['range'][0]}; "
                    "do not verify with bash"
                )
        truncated_all = truncated or len(results) < total_candidates
        if detail:
            return {
                "query": {"aspects": items},
                "scope": {"include": include, "parent_depth": parent_depth},
                "layers": layer_report,
                "provenance": {
                    "source": "index",
                    "generator": "deterministic",
                    "revision": int(_meta_get(conn, "revision") or 0),
                },
                "freshness": {"state": "fresh", "stale": False},
                "results": results,
                "aspect_results": aspect_results if len(items) > 1 else None,
                "score_gap": score_gap,
                "score_gap_k": score_gap_k,
                "suggested_action": top_action,
                "guidance": guidance,
                "answers": answers,
                "budget": {
                    "budget_tokens": budget_tokens,
                    "used": used,
                    "truncated": truncated,
                },
                "returned": len(results),
                "matched": total_candidates,
                "truncated": truncated_all,
            }
        return {
            "results": results,
            "suggested_action": top_action,
            "guidance": guidance,
            "answers": answers,
            "score_gap": score_gap,
            "score_gap_k": score_gap_k,
            "aspect_results": aspect_results if len(items) > 1 else None,
            "matched": total_candidates,
            "truncated": truncated_all,
        }
    finally:
        conn.close()


def resolve_many(symbols: Any = None, limit_per: int = 1) -> dict[str, Any]:
    """Resolve exact symbol names to compact pointer targets in one call.

    WHEN TO USE: call-chain, batch symbol lookup, or repeated definition queries
    where names are known. Returns one high-confidence match per name by default
    (limit_per=1), preferring source implementations over headers and sibling
    directories. WHEN NOT TO USE: natural-language/bug-report lookup (use
    search/report mode); one-hop graph exploration (use node). OUTPUT: each
    result carries query, matched, and matches of compact target pointers with
    confidence/suggested_action; unmatched names have matched=false. It does
    not rank relevance: a multi-name query returns inspect_top and directs
    bug-report ranking to search; do not verify pointers with bash.
    """
    if symbols is None:
        raise ValueError("symbols must be a list of names")
    if isinstance(symbols, str):
        names = [symbols]
    elif isinstance(symbols, (list, tuple)):
        names = [str(item).strip() for item in symbols if str(item).strip()]
    else:
        raise ValueError("symbols must be a list of names")
    if not names:
        raise ValueError("symbols must contain at least one name")
    names = names[:100]
    limit_per = max(1, min(int(limit_per), 10))
    root = _root()
    conn = _connect(root)
    try:
        if _maybe_refresh(conn, root):
            conn.close()
            refresh()
            conn = _connect(root)
        raw_rows: list[tuple[str, list[sqlite3.Row]]] = []
        source_dirs: dict[str, int] = {}
        source_suffixes = {
            ".c",
            ".cc",
            ".cpp",
            ".rs",
            ".py",
            ".go",
            ".ts",
            ".tsx",
            ".js",
            ".jsx",
        }
        for name in names:
            rows = conn.execute(
                "SELECT * FROM targets WHERE name = ? COLLATE NOCASE AND kind != 'short_text' "
                "ORDER BY CASE kind WHEN 'symbol' THEN 0 WHEN 'file' THEN 1 ELSE 2 END, path, start_line LIMIT ?",
                (name, max(limit_per, 5)),
            ).fetchall()
            raw_rows.append((name, rows))
            for row in rows[:1]:
                path = str(row["path"])
                if Path(path).suffix.lower() in source_suffixes and not path.startswith(
                    "include/"
                ):
                    directory = str(Path(path).parent)
                    source_dirs[directory] = source_dirs.get(directory, 0) + 1

        def rank(row: sqlite3.Row) -> tuple[int, int, int, int, str, int]:
            path = str(row["path"])
            directory = str(Path(path).parent)
            is_source = Path(
                path
            ).suffix.lower() in source_suffixes and not path.startswith("include/")
            return (
                0 if is_source else 1,
                0 if directory in source_dirs else 1,
                -source_dirs.get(directory, 0),
                0 if str(row["kind"]) == "symbol" else 1,
                path,
                int(row["start_line"]),
            )

        results: list[dict[str, Any]] = []
        matched = 0
        multi = len(names) > 1 or limit_per > 1
        for name, rows in raw_rows:
            ordered = sorted(rows, key=rank)[:limit_per]
            matches = [
                {
                    "target": _target_ref(row, compact=True),
                    "confidence": "high",
                    "suggested_action": "inspect_top" if multi else "answer",
                }
                for row in ordered
            ]
            if matches:
                matched += 1
            results.append(
                {"query": name, "matched": bool(matches), "matches": matches}
            )
        guidance = (
            "exact pointers resolved; use search(...) for relevance ranking on fault reports; do not verify with bash"
            if multi
            else "answer now from matches[0] pointer; do not verify with bash"
        )
        return {
            "returned": len(results),
            "matched": matched,
            "suggested_action": "inspect_top" if multi else "answer",
            "guidance": guidance,
            "results": results,
        }
    finally:
        conn.close()


def _row_by_id(conn: sqlite3.Connection, target_id: str) -> sqlite3.Row | None:
    return cast(
        "sqlite3.Row | None",
        conn.execute("SELECT * FROM targets WHERE id = ?", (target_id,)).fetchone(),
    )


def _link_refs(
    conn: sqlite3.Connection, target_id: str, limit: int = 40
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT l.kind AS link_kind, l.dst AS dst_id, l.provenance, l.confidence, t.* FROM links l LEFT JOIN targets t ON t.id = l.dst WHERE l.src = ? ORDER BY l.kind, l.dst LIMIT ?",
        (target_id, limit),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        if row["id"] is None:
            out.append(
                {"kind": str(row["link_kind"]), "to": None, "id": str(row["dst_id"])}
            )
            continue
        out.append(
            {
                "kind": str(row["link_kind"]),
                "provenance": str(row["provenance"]),
                "confidence": float(row["confidence"]),
                "target": _target_ref(row),
            }
        )
    return out


def _call_link_refs(
    conn: sqlite3.Connection, row: sqlite3.Row, limit: int = 16
) -> list[dict[str, Any]]:
    if str(row["kind"]) != "symbol":
        return []
    out: list[dict[str, Any]] = []
    name = str(row["name"])
    callers = conn.execute(
        "SELECT DISTINCT t.* FROM target_calls c JOIN targets t ON t.id = c.caller_id "
        "WHERE c.callee_name = ? COLLATE NOCASE ORDER BY t.path, t.start_line LIMIT ?",
        (name, limit),
    ).fetchall()
    out.extend(
        {
            "kind": "called_by",
            "provenance": "indexer",
            "confidence": 1.0,
            "target": _target_ref(caller),
        }
        for caller in callers
    )
    extra = _json_or(row["extra"], {})
    calls = extra.get("calls") if isinstance(extra, dict) else None
    if isinstance(calls, list):
        for callee in calls[:limit]:
            if not isinstance(callee, str) or not callee:
                continue
            crow = conn.execute(
                "SELECT * FROM targets WHERE kind = 'symbol' AND name = ? COLLATE NOCASE "
                "ORDER BY CASE WHEN path = ? THEN 0 ELSE 1 END, path, start_line LIMIT 1",
                (callee, str(row["path"])),
            ).fetchone()
            if crow is not None:
                out.append(
                    {
                        "kind": "calls",
                        "provenance": "indexer",
                        "confidence": 1.0,
                        "target": _target_ref(crow),
                    }
                )
            else:
                out.append(
                    {
                        "kind": "calls",
                        "provenance": "indexer",
                        "confidence": 1.0,
                        "to": None,
                        "name": callee,
                    }
                )
    return out


def _graph_edge_refs(
    conn: sqlite3.Connection, row: sqlite3.Row, limit: int = 16
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    name = str(row["name"])
    for edge in conn.execute(
        "SELECT kind, dst_name, dst_path, confidence FROM target_edges WHERE src_id = ? AND kind != 'calls' ORDER BY confidence DESC LIMIT ?",
        (str(row["id"]), limit),
    ).fetchall():
        kind = str(edge["kind"])
        dst_name = str(edge["dst_name"])
        if kind == "includes":
            target_row = conn.execute(
                "SELECT * FROM targets WHERE kind = 'file' AND path = ? LIMIT 1",
                (dst_name,),
            ).fetchone()
        else:
            target_row = conn.execute(
                "SELECT * FROM targets WHERE kind = 'symbol' AND name = ? COLLATE NOCASE "
                "ORDER BY CASE WHEN path = ? THEN 0 ELSE 1 END, path, start_line LIMIT 1",
                (dst_name, str(row["path"])),
            ).fetchone()
        if target_row is not None:
            out.append(
                {
                    "kind": kind,
                    "provenance": "indexer",
                    "confidence": float(edge["confidence"] or 1.0),
                    "target": _target_ref(target_row),
                }
            )
        else:
            out.append(
                {
                    "kind": kind,
                    "provenance": "indexer",
                    "confidence": float(edge["confidence"] or 1.0),
                    "to": None,
                    "name": dst_name,
                }
            )
    edge_rows = conn.execute(
        "SELECT e.kind, e.confidence, t.* FROM target_edges e JOIN targets t ON t.id = e.src_id "
        "WHERE e.dst_name = ? COLLATE NOCASE AND e.kind != 'calls' ORDER BY e.confidence DESC LIMIT ?",
        (name, limit),
    ).fetchall()
    out.extend(
        {
            "kind": str(erow["kind"]) + "_of",
            "provenance": "indexer",
            "confidence": float(erow["confidence"] or 1.0),
            "target": _target_ref(erow),
        }
        for erow in edge_rows
    )
    return out


def _compact_link(link: dict[str, Any]) -> dict[str, Any]:
    kind = str(link.get("kind", "link"))
    target = link.get("target")
    if isinstance(target, dict):
        entry: dict[str, Any] = {
            "kind": kind,
            "id": target.get("id"),
            "name": target.get("name") or target.get("path"),
            "path": target.get("path"),
            "range": target.get("range"),
        }
        if target.get("url"):
            entry["url"] = target.get("url")
        return {key: value for key, value in entry.items() if value is not None}
    entry = {"kind": kind}
    if link.get("id") is not None:
        entry["id"] = link.get("id")
    if link.get("name") is not None:
        entry["name"] = link.get("name")
    return entry


def _find_any_layer(
    root: Path, target_id: str
) -> tuple[
    sqlite3.Connection, sqlite3.Row, str, list[tuple[sqlite3.Connection, str, Path]]
]:
    conn = _connect(root)
    if _maybe_refresh(conn, root):
        conn.close()
        refresh()
        conn = _connect(root)
    row = _row_by_id(conn, target_id)
    if row is not None:
        return conn, row, "self", []
    conn.close()
    parents = _parent_indexes(root, 5)
    for pconn, plabel, _p_root in parents:
        row = _row_by_id(pconn, target_id)
        if row is not None:
            for other, _ol, _ in parents:
                if other is not pconn:
                    other.close()
            return pconn, row, plabel, []
        pconn.close()
    raise ValueError(f"unknown target id {target_id!r}")


def node(
    target_id: str,
    depth: int = 0,
    budget_tokens: int | None = 600,
    detail: bool = False,
) -> dict[str, Any]:
    """Return target metadata, brief, labels and graph links (no file bodies).

    WHEN TO USE: after search when you have one target id and need one-hop
    context: called_by/calls, type_ref/macro_ref/ops_table/includes links and
    bounded child pointers. WHEN NOT TO USE: searching by keyword (search),
    bulk exact resolution (resolve_many), or caller tasks whose search already
    returned answers. Default output is compact (budget 600): target pointer,
    brief only when distinct, labels and flat link entries {kind,id,name,path,
    range}; detail=True returns full link objects, provenance, freshness,
    budget and children. target text is never returned.
    """
    if not isinstance(target_id, str) or not target_id.strip():
        raise ValueError("target_id must be a non-empty string")
    if budget_tokens is None:
        budget_tokens = 600
    budget_tokens = max(64, int(budget_tokens))
    depth = max(0, min(int(depth), 3))
    root = _root()
    conn, row, unit, _ = _find_any_layer(root, target_id)
    try:
        if detail:
            result: dict[str, Any] = {
                "target": _target_ref(row, unit),
                "brief": str(row["brief"]),
                "labels": _json_or(row["labels"], []),
                "provenance": {
                    "source": "index",
                    "generator": "deterministic",
                    "content_hash": str(row["content_hash"]),
                },
                "freshness": {
                    "state": str(row["freshness"]),
                    "stale": str(row["freshness"]) != "fresh",
                },
                "links": [],
                "children": [],
                "budget": {
                    "budget_tokens": budget_tokens,
                    "used": 0,
                    "truncated": False,
                },
            }
            used = len(json.dumps(result)) // 4
            raw_links = (
                _link_refs(conn, target_id, 24)
                + _call_link_refs(conn, row, 16)
                + _graph_edge_refs(conn, row, 16)
            )
            for link in raw_links:
                if used + len(json.dumps(link)) // 4 > budget_tokens:
                    result["budget"]["truncated"] = True
                    break
                result["links"].append(link)
                used += len(json.dumps(link)) // 4
            if depth > 0 and row["kind"] in {"index", "directory"}:
                for link in result["links"]:
                    if link.get("kind") != "contains" or "target" not in link:
                        continue
                    child = dict(link["target"])
                    if used + len(json.dumps(child)) // 4 > budget_tokens:
                        result["budget"]["truncated"] = True
                        break
                    result["children"].append(child)
                    used += len(json.dumps(child)) // 4
            result["budget"]["used"] = used
            return result
        result = {
            "target": _target_ref(row, unit, compact=True),
            "labels": _json_or(row["labels"], [])[:8],
            "links": [],
        }
        brief = str(row["brief"])
        signature = str(result["target"].get("signature", ""))
        if brief and brief.strip() != signature.strip():
            result["brief"] = brief[:180]
        used = len(json.dumps(result, separators=(",", ":"))) // 4
        raw_links = (
            _link_refs(conn, target_id, 8)
            + _call_link_refs(conn, row, 8)
            + _graph_edge_refs(conn, row, 8)
        )
        for link in raw_links:
            compact_link = _compact_link(link)
            cost = len(json.dumps(compact_link, separators=(",", ":"))) // 4
            if result["links"] and used + cost > budget_tokens:
                result["truncated"] = True
                break
            result["links"].append(compact_link)
            used += cost
        if depth > 0 and row["kind"] in {"index", "directory"}:
            children: list[dict[str, Any]] = []
            for link in result["links"]:
                if link.get("kind") != "contains" or not link.get("id"):
                    continue
                child_row = _row_by_id(conn, str(link["id"]))
                if child_row is None:
                    continue
                child = _target_ref(child_row, compact=True)
                cost = len(json.dumps(child, separators=(",", ":"))) // 4
                if used + cost > budget_tokens:
                    result["truncated"] = True
                    break
                children.append(child)
                used += cost
            result["children"] = children
        return result
    finally:
        conn.close()


def _outline_children(
    conn: sqlite3.Connection, target_id: str, depth: int, remaining: list[int]
) -> list[dict[str, Any]]:
    if depth <= 0 or remaining[0] <= 0:
        return []
    out: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT t.*, l.kind AS link_kind FROM links l JOIN targets t ON t.id = l.dst WHERE l.src = ? AND l.kind = 'contains' ORDER BY CASE t.kind WHEN 'index' THEN 0 WHEN 'directory' THEN 1 ELSE 2 END, t.path LIMIT 20",
        (target_id,),
    ).fetchall()
    for row in rows:
        if remaining[0] <= 0:
            break
        remaining[0] -= 1
        entry: dict[str, Any] = {"target": _target_ref(row), "brief": str(row["brief"])}
        if row["kind"] in {"index", "directory"} and depth > 1:
            entry["children"] = _outline_children(
                conn, str(row["id"]), depth - 1, remaining
            )
        out.append(entry)
    return out


def outline(
    target: str | None = None, depth: int = 2, budget_tokens: int = 1200
) -> dict[str, Any]:
    """List bounded INDEX/directory/file child pointers for orientation.

    WHEN TO USE: mapping a repository/module/INDEX hierarchy before targeted
    search. WHEN NOT TO USE: symbol or bug-report lookup (use search).
    """
    root = _root()
    requested = target or "index:workspace"
    if requested != "index:workspace" and not requested.startswith(
        ("index:", "dir:", "file:")
    ):
        candidate = f"index:{requested}"
        requested = candidate
    conn, row, unit, _ = _find_any_layer(root, requested)
    try:
        remaining = [max(1, min(int(depth), 4) * 12)]
        children = _outline_children(
            conn, requested, max(1, min(int(depth), 4)), remaining
        )
        return {
            "target": _target_ref(row, unit),
            "brief": str(row["brief"]),
            "labels": _json_or(row["labels"], []),
            "children": children,
            "returned": len(children),
            "truncated": remaining[0] <= 0,
            "budget": {
                "budget_tokens": max(64, int(budget_tokens)),
                "used": len(json.dumps(children)) // 4,
            },
        }
    finally:
        conn.close()


AFFECTED_CLAIM = "A subset for iteration; the merge gate runs the full suite."
DEFAULT_AFFECTED_DEPTH = 3
MAX_AFFECTED_DEPTH = 8
DEFAULT_MAX_TESTS = 500
AFFECTED_CODE_SUFFIXES = {
    ".py",
    ".pyi",
    ".rs",
    ".go",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
    ".hpp",
    ".hh",
    ".hxx",
    ".luau",
    ".sh",
}
AFFECTED_LANGUAGES_WITH_CALLS = {"python", "c"}


def _affected_path(value: object, *, label: str = "path") -> str:
    """Validate and normalize one repo-relative changed path."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"affected_tests: {label} must be a non-empty path")
    normalized = value.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.startswith("/"):
        raise ValueError(f"affected_tests: {label} must be repo-relative")
    parts = Path(normalized).parts
    if ".." in parts or not parts:
        raise ValueError(f"affected_tests: {label} must stay inside the workspace")
    return Path(*parts).as_posix()


def _affected_ranges(value: object, *, label: str) -> list[list[int]]:
    """Validate inclusive changed line ranges."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"affected_tests: {label} must be a list of ranges")
    out: list[list[int]] = []
    for item in value:
        if (
            not isinstance(item, (list, tuple))
            or len(item) != 2
            or isinstance(item[0], bool)
            or isinstance(item[1], bool)
            or not isinstance(item[0], int)
            or not isinstance(item[1], int)
            or item[0] < 1
            or item[1] < item[0]
        ):
            raise ValueError(
                f"affected_tests: {label} entries must be [start, end] with 1 <= start <= end"
            )
        out.append([item[0], item[1]])
    return out


def _normalize_change(raw: object) -> dict[str, Any]:
    """Validate one structured change record."""
    if not isinstance(raw, dict):
        raise ValueError("affected_tests: each change must be an object")
    status = raw.get("status", "modified")
    if status not in {"added", "deleted", "modified", "renamed", "copied"}:
        raise ValueError(f"affected_tests: unsupported change status {status!r}")
    binary = raw.get("binary", False)
    if not isinstance(binary, bool):
        raise ValueError("affected_tests: binary must be a boolean")
    old_path = raw.get("old_path")
    normalized_old = (
        _affected_path(old_path, label="old_path") if old_path is not None else None
    )
    whole = raw.get("whole_file", False)
    if not isinstance(whole, bool):
        raise ValueError("affected_tests: whole_file must be a boolean")
    return {
        "path": _affected_path(raw.get("path"), label="path"),
        "old_path": normalized_old,
        "status": status,
        "binary": binary,
        "old_ranges": _affected_ranges(raw.get("old_ranges"), label="old_ranges"),
        "new_ranges": _affected_ranges(raw.get("new_ranges"), label="new_ranges"),
        "whole_file": whole,
    }


def _diff_git_path(raw: str) -> str | None:
    """Read a patch path; /dev/null means no path on that side."""
    value = raw.split("\t", 1)[0].strip()
    if value == "/dev/null":
        return None
    if value.startswith('"') and value.endswith('"') and len(value) >= 2:
        try:
            value = bytes(value[1:-1], "utf-8").decode("unicode_escape")
        except UnicodeDecodeError:
            value = value[1:-1]
    for prefix in ("a/", "b/"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    return value


def _parse_unified_diff(text: str) -> list[dict[str, Any]]:
    """Parse a unified diff into validated change records."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    hunk_lines = 0

    def flush() -> None:
        nonlocal current
        if current is not None and current.get("path"):
            entries.append(_normalize_change(current))
        current = None

    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if line.startswith("diff --git "):
            flush()
            rest = line[len("diff --git ") :]
            old_part, sep, new_part = rest.partition(" b/")
            old_path = old_part.removeprefix("a/")
            new_path = new_part if sep else old_path
            current = {
                "path": new_path,
                "old_path": old_path or None,
                "status": "modified",
                "binary": False,
                "old_ranges": [],
                "new_ranges": [],
            }
            hunk_lines = 0
            continue
        if line.startswith("@@ "):
            if current is not None:
                match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
                if match is not None:
                    old_start = int(match.group(1))
                    old_count = int(match.group(2)) if match.group(2) is not None else 1
                    new_start = int(match.group(3))
                    new_count = int(match.group(4)) if match.group(4) is not None else 1
                    hunk_lines = old_count + new_count
                    if old_count > 0:
                        current["old_ranges"].append(
                            [old_start, old_start + old_count - 1]
                        )
                    if new_count > 0:
                        current["new_ranges"].append(
                            [new_start, new_start + new_count - 1]
                        )
            continue
        if hunk_lines > 0:
            if line.startswith(("-", "+", " ")):
                hunk_lines -= 1
            continue
        if line.startswith("--- "):
            if current is None:
                current = {
                    "path": "",
                    "old_path": None,
                    "status": "modified",
                    "binary": False,
                    "old_ranges": [],
                    "new_ranges": [],
                }
            else:
                has_content = current.get("new_ranges") or current.get("old_ranges")
                if has_content and current.get("path"):
                    flush()
                    current = {
                        "path": "",
                        "old_path": None,
                        "status": "modified",
                        "binary": False,
                        "old_ranges": [],
                        "new_ranges": [],
                    }
            if current is None:
                raise RuntimeError("diff header without current entry")
            old = _diff_git_path(line[4:])
            if old is None:
                current["status"] = "added"
            elif not current.get("old_path"):
                current["old_path"] = old
            continue
        if current is None:
            continue
        if line.startswith("new file mode "):
            current["status"] = "added"
        elif line.startswith("deleted file mode "):
            current["status"] = "deleted"
        elif line.startswith("rename from "):
            current["status"] = "renamed"
            current["old_path"] = _diff_git_path(line[len("rename from ") :])
        elif line.startswith("rename to "):
            current["status"] = "renamed"
            current["path"] = _diff_git_path(line[len("rename to ") :]) or ""
        elif line.startswith("copy from "):
            current["status"] = "copied"
            current["old_path"] = _diff_git_path(line[len("copy from ") :])
        elif line.startswith("copy to "):
            current["status"] = "copied"
            current["path"] = _diff_git_path(line[len("copy to ") :]) or ""
        elif line.startswith("+++ "):
            new = _diff_git_path(line[4:])
            if new is None:
                current["status"] = "deleted"
            else:
                current["path"] = new
        elif line.startswith("Binary files ") or line == "GIT binary patch":
            current["binary"] = True
    flush()
    if not entries:
        raise ValueError("affected_tests: diff contains no file changes")
    for entry in entries:
        if entry["old_path"] == entry["path"]:
            entry["old_path"] = None
    return entries


def _affected_changes(
    changes: object,
    diff: object,
    paths: object,
) -> list[dict[str, Any]]:
    """Validate exactly one change source and return normalized changes."""
    supplied = sum(item is not None for item in (changes, diff, paths))
    if supplied != 1:
        raise ValueError(
            "affected_tests requires exactly one of changes, diff, or paths"
        )
    if changes is not None:
        if not isinstance(changes, list) or not changes:
            raise ValueError("affected_tests: changes must be a non-empty list")
        return [_normalize_change(item) for item in changes]
    if diff is not None:
        if not isinstance(diff, str) or not diff.strip():
            raise ValueError("affected_tests: diff must be a non-empty string")
        return _parse_unified_diff(diff)
    if (
        not isinstance(paths, list)
        or not paths
        or not all(isinstance(item, str) for item in paths)
    ):
        raise ValueError("affected_tests: paths must be a non-empty list of strings")
    return [
        {
            "path": _affected_path(item, label="path"),
            "old_path": None,
            "status": "modified",
            "binary": False,
            "old_ranges": [],
            "new_ranges": [],
            "whole_file": True,
        }
        for item in paths
    ]


def _affected_runner(path: str) -> str:
    """Name the test runner implied by a path."""
    suffix = Path(path).suffix.lower()
    if suffix in {".py", ".pyi"}:
        return "pytest"
    if suffix == ".rs":
        return "cargo"
    if suffix in {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx"}:
        return "node"
    return "unknown"


def _affected_is_test(symbol: dict[str, Any]) -> bool:
    return symbol["extra"].get("is_test") is True


def _affected_looks_like_test_path(path: str) -> bool:
    parts = Path(path).parts
    name = Path(path).name.lower()
    if any(part.lower() in {"tests", "test"} for part in parts[:-1]):
        return True
    return name.startswith("test_") or "_test." in name or name.endswith(".test.ts")


def _affected_symbol(row: sqlite3.Row) -> dict[str, Any]:
    extra = _json_or(row["extra"], {})
    return {
        "id": str(row["id"]),
        "kind": str(row["kind"]),
        "path": str(row["path"]),
        "range": [int(row["start_line"]), int(row["end_line"])],
        "name": str(row["name"]),
        "symbol_key": str(row["symbol_key"]),
        "extra": extra if isinstance(extra, dict) else {},
    }


def _affected_symbol_ref(
    symbol: dict[str, Any],
    *,
    status: str | None = None,
    side: str | None = None,
) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "id": symbol["id"],
        "kind": "symbol",
        "path": symbol["path"],
        "range": symbol["range"],
        "name": symbol["name"],
        "symbol_key": symbol["symbol_key"],
    }
    if status is not None:
        ref["status"] = status
    if side is not None:
        ref["side"] = side
    return ref


def _affected_test_row(
    symbol: dict[str, Any], via: str, hops: int, confidence: float
) -> dict[str, Any]:
    row = _affected_symbol_ref(symbol)
    row.update(
        {
            "via": via,
            "hops": hops,
            "confidence": round(float(confidence), 3),
            "runner": _affected_runner(str(symbol["path"])),
        }
    )
    return row


def _affected_graph(
    conn: sqlite3.Connection,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, list[str]],
    dict[str, set[str]],
    dict[str, int],
]:
    rows = conn.execute(
        "SELECT id, kind, path, start_line, end_line, name, symbol_key, extra "
        "FROM targets WHERE kind = 'symbol' ORDER BY path, start_line, name, id"
    ).fetchall()
    symbols: dict[str, dict[str, Any]] = {}
    for row in rows:
        symbol = _affected_symbol(row)
        symbols[symbol["id"]] = symbol
    calls_by_caller: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT caller_id, callee_name FROM target_calls ORDER BY caller_id, callee_name"
    ).fetchall():
        caller = str(row["caller_id"])
        callee = str(row["callee_name"])
        if caller in symbols and callee:
            values = calls_by_caller.setdefault(caller, [])
            if callee not in values:
                values.append(callee)
    for row in conn.execute(
        "SELECT src_id, dst_name FROM target_edges WHERE kind = 'calls' "
        "ORDER BY src_id, dst_name"
    ).fetchall():
        caller = str(row["src_id"])
        callee = str(row["dst_name"])
        if caller in symbols and callee:
            values = calls_by_caller.setdefault(caller, [])
            if callee not in values:
                values.append(callee)
    callers_by_name: dict[str, set[str]] = {}
    for caller, callees in calls_by_caller.items():
        for callee in callees:
            callers_by_name.setdefault(callee, set()).add(caller)
    name_counts: dict[str, int] = {}
    for symbol in symbols.values():
        name = symbol["name"]
        name_counts[name] = name_counts.get(name, 0) + 1
    return symbols, calls_by_caller, callers_by_name, name_counts


def _affected_mapping(
    conn: sqlite3.Connection,
    changes: list[dict[str, Any]],
    symbols: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    by_path: dict[str, list[dict[str, Any]]] = {}
    for symbol in symbols.values():
        by_path.setdefault(symbol["path"], []).append(symbol)
    for values in by_path.values():
        values.sort(
            key=lambda item: (
                item["range"][0],
                item["range"][1],
                item["name"],
                item["id"],
            )
        )
    indexed_files = {
        str(row["path"]) for row in conn.execute("SELECT path FROM files").fetchall()
    }
    state: dict[str, Any] = {
        "seeds": set(),
        "changed_symbols": {},
        "changed_tests": set(),
        "added_tests": set(),
        "unknown": [],
        "fallback": set(),
    }

    def add_unknown(kind: str, subject: str, detail: str) -> None:
        state["unknown"].append({"kind": kind, "subject": subject, "detail": detail})

    def add_fallback(reason: str) -> None:
        state["fallback"].add(reason)

    for change in changes:
        path = change["path"]
        status = change["status"]
        if status == "deleted":
            add_fallback("deleted_path_unmapped")
            add_unknown(
                "deleted_path_unmapped",
                path,
                "deleted symbols need a base snapshot; run the full suite",
            )
            continue
        if status in {"renamed", "copied"}:
            add_fallback("renamed_path_unmapped")
            add_unknown(
                "renamed_path_unmapped",
                path,
                f"{status} path needs a base snapshot; run the full suite",
            )
            continue
        if change["binary"]:
            add_fallback("binary_file")
            add_unknown("binary_file", path, "binary change has no symbol ranges")
            continue
        if path not in indexed_files:
            add_fallback("unindexed_path")
            add_unknown(
                "unindexed_path",
                path,
                "the path is not in the current index; refresh or run the full suite",
            )
            continue
        if Path(path).suffix.lower() not in AFFECTED_CODE_SUFFIXES:
            add_fallback("data_file")
            add_unknown(
                "data_file",
                path,
                "data, config or documentation changes have no static test edge",
            )
            continue
        path_symbols = by_path.get(path, [])
        if not path_symbols:
            add_fallback("no_symbols")
            add_unknown(
                "no_symbols",
                path,
                "no indexed symbols in this file; run the full suite",
            )
            continue
        test_symbols = [item for item in path_symbols if _affected_is_test(item)]
        if _affected_looks_like_test_path(path):
            if not test_symbols:
                add_fallback("test_marker_unavailable")
                add_unknown(
                    "test_marker_unavailable",
                    path,
                    "test path has no recognized test units; run the full suite",
                )
            elif status == "added":
                state["added_tests"].update(item["id"] for item in test_symbols)
            else:
                state["changed_tests"].update(item["id"] for item in test_symbols)

        ranges = change["new_ranges"]
        old_ranges = change["old_ranges"]
        matched: list[dict[str, Any]] = []
        if change["whole_file"] or status == "added" or (not ranges and not old_ranges):
            matched = list(path_symbols)
            if not change["whole_file"] and status != "added":
                add_fallback("no_changed_lines")
                add_unknown(
                    "no_changed_lines",
                    path,
                    "change carried no line ranges; widened to every symbol in the file",
                )
        elif not ranges and old_ranges:
            add_fallback("old_side_unmapped")
            add_unknown(
                "old_side_unmapped",
                path,
                "only old-side lines changed and no base snapshot exists; run the full suite",
            )
            matched = list(path_symbols)
        else:
            for symbol in path_symbols:
                start, end = symbol["range"]
                if any(
                    changed_start <= end and changed_end >= start
                    for changed_start, changed_end in ranges
                ):
                    matched.append(symbol)
            if not matched:
                matched = list(path_symbols)
                add_unknown(
                    "outside_symbol",
                    path,
                    "changed lines lie outside indexed symbols; widened to all symbols in the file",
                )
        if not matched:
            add_fallback("no_symbols")
            add_unknown(
                "no_symbols",
                path,
                "no indexed symbols in this file; run the full suite",
            )
            continue
        side = "new" if ranges or status == "added" or change["whole_file"] else "file"
        for symbol in matched:
            state["seeds"].add(symbol["id"])
            state["changed_symbols"][symbol["id"]] = _affected_symbol_ref(
                symbol, status=status, side=side
            )
        languages = {
            str(symbol["extra"].get("language", ""))
            for symbol in matched
            if symbol["extra"].get("language")
        }
        if languages and any(
            language not in AFFECTED_LANGUAGES_WITH_CALLS for language in languages
        ):
            add_fallback("partial_call_graph")
            add_unknown(
                "partial_call_graph",
                path,
                "call edges are only extracted for Python and C; run the full suite for other languages",
            )
    state["unknown"] = sorted(
        {
            (row["kind"], row["subject"], row["detail"]): row
            for row in state["unknown"]
        }.values(),
        key=lambda row: (row["kind"], row["subject"], row["detail"]),
    )
    return state


def _affected_walk(
    symbols: dict[str, dict[str, Any]],
    callers_by_name: dict[str, set[str]],
    name_counts: dict[str, int],
    seeds: set[str],
    depth: int,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, tuple[int, float]],
]:
    test_ids = {
        symbol_id for symbol_id, symbol in symbols.items() if _affected_is_test(symbol)
    }
    best: dict[str, tuple[int, float]] = {}
    affected: dict[str, tuple[int, float]] = {}
    queue: deque[str] = deque()
    for symbol_id in sorted(seeds):
        symbol = symbols.get(symbol_id)
        if symbol is None or symbol_id in test_ids:
            continue
        best[symbol_id] = (0, 1.0)
        queue.append(symbol_id)
    rows_by_test: dict[str, dict[str, Any]] = {}
    while queue:
        symbol_id = queue.popleft()
        symbol = symbols.get(symbol_id)
        if symbol is None:
            continue
        hops, confidence = best[symbol_id]
        if hops >= depth:
            continue
        name = str(symbol["name"])
        edge_confidence = 0.9 if name_counts.get(name, 0) == 1 else 0.6
        path_confidence = min(confidence, edge_confidence)
        next_hops = hops + 1
        for caller_id in sorted(callers_by_name.get(name, set())):
            if caller_id == symbol_id:
                continue
            caller = symbols.get(caller_id)
            if caller is None:
                continue
            if caller_id in test_ids:
                existing = rows_by_test.get(caller_id)
                candidate = (next_hops, -path_confidence)
                if existing is None or candidate < (
                    existing["hops"],
                    -float(existing["confidence"]),
                ):
                    rows_by_test[caller_id] = _affected_test_row(
                        caller, "calls", next_hops, path_confidence
                    )
                continue
            existing = best.get(caller_id)
            candidate = (next_hops, -path_confidence)
            if existing is None or candidate < (existing[0], -existing[1]):
                best[caller_id] = (next_hops, path_confidence)
                affected[caller_id] = (next_hops, path_confidence)
                queue.append(caller_id)
    rows = sorted(
        rows_by_test.values(),
        key=lambda row: (
            row["hops"],
            row["path"],
            row["name"],
            row["range"][0],
        ),
    )
    direct = [row for row in rows if row["hops"] == 1]
    transitive = [row for row in rows if row["hops"] > 1]
    return direct, transitive, affected


def _affected_test_rows(
    symbols: dict[str, dict[str, Any]],
    ids: set[str],
    via: str,
) -> list[dict[str, Any]]:
    rows = [
        _affected_test_row(symbols[symbol_id], via, 0, 1.0)
        for symbol_id in sorted(ids)
        if symbol_id in symbols
    ]
    rows.sort(key=lambda row: (row["path"], row["name"], row["range"][0]))
    return rows


def affected_tests(
    changes: Any = None,
    diff: Any = None,
    paths: Any = None,
    depth: int = DEFAULT_AFFECTED_DEPTH,
    max_tests: int = DEFAULT_MAX_TESTS,
    explain: bool = False,
) -> dict[str, Any]:
    """Select tests that can reach the changed symbols in a diff.

    WHEN TO USE: after getting a branch or working-tree diff from the git
    tool (`git.changes`) or passing unified diff text, to narrow the next test
    run to likely affected tests. WHEN NOT TO USE: as a merge gate or for
    completeness claims; run the full suite at the gate.

    PASS exactly one of `changes` (structured change objects from
    `git.changes`), `diff` (unified diff text), or `paths` (coarse
    workspace-relative paths mapped to whole-file symbols). Optional:
    `depth` 0..8 clamped to 1..8 (default 3), `max_tests` 1..10000 caps
    attributed direct/transitive rows with a named cut (default 500), and
    `explain=True` adds affected intermediate symbols to the answer.

    ANSWER: changed_symbols, direct and transitive tests (hops, via,
    confidence), changed_tests, added_tests, unattributed tests, named unknown
    blind spots, fallback {full_suite, reasons}, and envelope {suite,
    selected, depth, clamped, max_tests, cut, revision, claim}. Changed, added
    and unattributed tests always run; fallback.full_suite means run the full
    suite. Deleted/renamed paths without a base snapshot, binary/config/data/
    unindexed paths, and languages without call extraction set the fallback.
    Claim: A subset for iteration; the merge gate runs the full suite.
    """
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise ValueError("affected_tests: depth must be a non-negative integer")
    if (
        isinstance(max_tests, bool)
        or not isinstance(max_tests, int)
        or not 1 <= max_tests <= 10000
    ):
        raise ValueError(
            "affected_tests: max_tests must be an integer between 1 and 10000"
        )
    if not isinstance(explain, bool):
        raise ValueError("affected_tests: explain must be a boolean")
    depth_used = min(max(depth, 1), MAX_AFFECTED_DEPTH)
    clamped = depth_used != depth
    normalized = _affected_changes(changes, diff, paths)
    root = _root()
    conn = _connect(root)
    try:
        if (
            _maybe_refresh(conn, root)
            or conn.execute("SELECT 1 FROM meta WHERE key = 'revision'").fetchone()
            is None
        ):
            conn.close()
            refresh()
            conn = _connect(root)
        symbols, calls_by_caller, callers_by_name, name_counts = _affected_graph(conn)
        mapping = _affected_mapping(conn, normalized, symbols)
        direct, transitive, affected = _affected_walk(
            symbols, callers_by_name, name_counts, mapping["seeds"], depth_used
        )
        attributed = sorted(
            direct + transitive,
            key=lambda row: (
                row["hops"],
                row["path"],
                row["name"],
                row["range"][0],
            ),
        )
        cut: dict[str, Any] | None = None
        if len(attributed) > max_tests:
            dropped = len(attributed) - max_tests
            attributed = attributed[:max_tests]
            cut = {"reason": "max_tests", "kept": max_tests, "dropped": dropped}
        direct = [row for row in attributed if int(row["hops"]) == 1]
        transitive = [row for row in attributed if int(row["hops"]) > 1]
        selected_ids = {str(row["id"]) for row in direct + transitive}
        test_ids = {
            symbol_id
            for symbol_id, symbol in symbols.items()
            if _affected_is_test(symbol)
        }
        changed_tests = set(mapping["changed_tests"])
        added_tests = set(mapping["added_tests"])
        selected_ids.update(changed_tests)
        selected_ids.update(added_tests)
        changed_rows = sorted(
            mapping["changed_symbols"].values(),
            key=lambda row: (row["path"], row["range"][0], row["name"], row["id"]),
        )
        changed_test_rows = _affected_test_rows(symbols, changed_tests, "changed_test")
        added_test_rows = _affected_test_rows(symbols, added_tests, "added_test")
        unattributed_ids = {
            symbol_id
            for symbol_id in test_ids
            if not bool(calls_by_caller.get(symbol_id))
            and symbol_id not in selected_ids
        }
        unattributed_rows = _affected_test_rows(
            symbols, unattributed_ids, "unattributed"
        )
        selected_ids.update(unattributed_ids)
        unknown = list(mapping["unknown"])
        for symbol_id in sorted(mapping["seeds"]):
            symbol = symbols.get(symbol_id)
            if symbol is None or _affected_is_test(symbol):
                continue
            if name_counts.get(str(symbol["name"]), 0) > 1:
                unknown.append(
                    {
                        "kind": "ambiguous_name",
                        "subject": str(symbol["name"]),
                        "detail": "multiple symbols share this name; callers are matched by name",
                    }
                )
        unknown_by_key = {
            (row["kind"], row["subject"], row["detail"]): row for row in unknown
        }
        unknown_rows = sorted(
            unknown_by_key.values(),
            key=lambda row: (row["kind"], row["subject"], row["detail"]),
        )
        reasons = sorted(set(mapping["fallback"]))
        result: dict[str, Any] = {
            "ok": True,
            "changed_symbols": changed_rows,
            "direct": direct,
            "transitive": transitive,
            "changed_tests": changed_test_rows,
            "added_tests": added_test_rows,
            "unattributed": unattributed_rows,
            "unknown": unknown_rows,
            "fallback": {"full_suite": bool(reasons), "reasons": reasons},
            "claim": AFFECTED_CLAIM,
            "envelope": {
                "suite": len(test_ids),
                "selected": len(selected_ids),
                "depth": depth_used,
                "clamped": clamped,
                "max_tests": max_tests,
                "cut": cut,
                "revision": int(_meta_get(conn, "revision") or 0),
                "claim": AFFECTED_CLAIM,
            },
        }
        if explain:
            affected_rows = []
            for symbol_id, (hops, confidence) in sorted(affected.items()):
                symbol = symbols.get(symbol_id)
                if symbol is None:
                    continue
                row = _affected_symbol_ref(symbol)
                row["hops"] = hops
                row["confidence"] = round(confidence, 3)
                affected_rows.append(row)
            affected_rows.sort(
                key=lambda row: (
                    row["hops"],
                    row["path"],
                    row["name"],
                    row["range"][0],
                )
            )
            result["affected_symbols"] = affected_rows
        return result
    finally:
        conn.close()


def status(scope: Any = None) -> dict[str, Any]:
    """Report index coverage, freshness, target kinds, graph edge counts and revision.

    WHEN TO USE: once to verify the index is present/fresh or after a refresh.
    WHEN NOT TO USE: repeated polling inside exploration; search already
    refreshes stale indexes automatically.
    """
    root = _root()
    conn = _connect(root)
    try:
        if (
            _maybe_refresh(conn, root)
            or conn.execute("SELECT 1 FROM meta WHERE key = 'revision'").fetchone()
            is None
        ):
            conn.close()
            refresh()
            conn = _connect(root)
        kinds = {
            str(row["kind"]): int(row["count"])
            for row in conn.execute(
                "SELECT kind, COUNT(*) AS count FROM targets GROUP BY kind ORDER BY kind"
            )
        }
        files = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        targets = int(conn.execute("SELECT COUNT(*) FROM targets").fetchone()[0])
        links = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
        edges = {
            str(row["kind"]): int(row["count"])
            for row in conn.execute(
                "SELECT kind, COUNT(*) AS count FROM target_edges GROUP BY kind ORDER BY kind"
            )
        }
        stored = _meta_get(conn, "fingerprint")
        current = json.dumps(_fingerprint(root), sort_keys=True)
        parent_indexes = []
        for level, ancestor in enumerate(root.parents, start=1):
            if level > 5:
                break
            if (ancestor / INDEX_DIR / INDEX_NAME).is_file():
                parent_indexes.append(
                    {"unit": f"parent@{level}", "root": str(ancestor)}
                )
        return {
            "ok": True,
            "schema_version": int(_meta_get(conn, "schema_version") or SCHEMA_VERSION),
            "workspace_root": str(root),
            "revision": int(_meta_get(conn, "revision") or 0),
            "indexed_files": files,
            "targets": targets,
            "kinds": kinds,
            "links": links,
            "edges": edges,
            "closeness_model": "lexical+graph",
            "fresh": stored == current,
            "refreshed_at": _meta_get(conn, "refreshed_at"),
            "config_targets": int(_meta_get(conn, "config_targets") or 0),
            "parent_indexes": parent_indexes,
            "embeddings": "disabled",
        }
    finally:
        conn.close()
