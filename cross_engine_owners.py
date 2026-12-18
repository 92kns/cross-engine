"""Resolve repository review, component and contributor evidence for one source file."""

import ast
import fnmatch
import glob
import json
import re
from pathlib import PurePosixPath
from urllib.parse import quote

from cross_engine_common import REPOS, PublicNote, RemoteFileNotFound
from cross_engine_core import BACKEND_ERRORS, Backend, EngineResult, Query, Row

MAX_READS = 12


def _safe(path):
    return (
        bool(path)
        and not path.startswith("/")
        and ".." not in path.split("/")
        and "\\" not in path
        and "\x00" not in path
    )


def _resolve(backend: Backend, raw: str, result: EngineResult) -> tuple[str, list[str]]:
    if not _safe(raw):
        raise ValueError("expected a feature or repository-relative path")
    if "/" in raw:
        if (
            getattr(backend, "user_path", None)
            and isinstance(backend.user_path, str)
            and not raw.startswith(backend.user_path.strip("/") + "/")
        ):
            raise ValueError("ownership target outside requested path")
        backend.read(raw)
        return raw, []
    stem = PurePosixPath(raw).stem
    token = (
        re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", stem).lower()
        if backend.engine in ("blink", "chromium")
        else stem
    )
    compact = re.sub(r"[^a-z0-9]", "", stem.lower())
    # A terminal acronym is often fused to its prefix (WebGPU -> webgpu).
    variants = [token, compact]
    if re.search("[A-Z]{2,}$", stem):
        variants.reverse()

    def normalized(value):
        return re.sub("[^a-z0-9]", "", value.lower())

    def rank(path):
        file = PurePosixPath(path)
        return (
            file.name != raw,
            normalized(file.stem) != normalized(stem),
            "renderer/" not in path and backend.engine == "blink",
            file.suffix not in (".cpp", ".cc", ".rs", ".js", ".mm"),
            len(path),
            path,
        )

    def choose(response):
        if not response.complete:
            result.incomplete("Incomplete ownership candidate search")
        return sorted(
            (
                r.path
                for r in response.rows
                if _safe(r.path)
                and re.search(
                    r"\.(?:cpp|cc|h|hpp|rs|mm|js|mjs|idl|webidl|c|java|py)$", r.path
                )
                and not re.search(
                    r"(?i)(?:/tests?/|/testing/|/LayoutTests/|/web_tests/|[_-]?test\.)",
                    r.path,
                )
            ),
            key=rank,
        )

    choices = []
    if not compact:
        raise ValueError("expected an implementation name")
    for candidate in dict.fromkeys(variants):
        if not candidate:
            continue
        found = backend.find(candidate, 50, show_all=False)
        choices = choose(found)
        if choices:
            break
    if not choices:
        matches = backend.search(Query(stem, "term"), 25, show_all=False)
        choices = choose(matches)
        if not choices:
            raise RuntimeError(
                matches.error or found.error or "no implementation file found"
            )
    return choices[0], list(dict.fromkeys(choices))[1:5]


class _Evidence:
    def __init__(self, backend: Backend, target: str, result: EngineResult):
        self.backend = backend
        self.target = PurePosixPath(target)
        self.result = result
        self.files = {}

    def read(self, path):
        if path not in self.files:
            if not _safe(path) or len(self.files) >= MAX_READS:
                self.result.data["partial"] = True
                return None
            try:
                self.files[path] = self.backend.read(path)
            except (RemoteFileNotFound, FileNotFoundError):
                self.files[path] = None
            except BACKEND_ERRORS as exc:
                self.result.notes.append(f"{path} unavailable: {exc}")
                self.result.data["partial"] = True
                self.files[path] = None
        return self.files[path]

    def add(self, path, line, kind, text, **fields):
        url = f"https://github.com/{REPOS[self.backend.engine]}/blob/main/{quote(path)}#L{line}"
        self.result.rows.append(
            Row(
                self.backend.engine,
                path,
                line,
                text,
                url,
                "github",
                kind,
                extra=dict(target=str(self.target), **fields),
            )
        )


def _chromium(evidence):
    visited = set()

    def visit(path, relative, included=False):
        if path in visited:
            return False
        visited.add(path)
        directives = []
        lines = evidence.read(path)
        if included and lines is None:
            evidence.result.data["partial"] = True
        for i, line in enumerate(lines or [], 1):
            value = line.partition("#")[0].strip()
            if not value:
                continue
            rule = re.fullmatch(r"per-file\s+(.+?)\s*=\s*(.+)", value)
            if rule:
                if included or not fnmatch.fnmatchcase(relative, rule[1]):
                    continue
                value = rule[2]
            directives.append((i, value, rule is not None))
        stop = any(v == "set noparent" for _, v, _ in directives)
        per_file_only = any(v == "set noparent" and per for _, v, per in directives)
        for i, value, per in directives:
            if per_file_only and not per:
                continue
            if value.startswith("file://"):
                visit(value[7:], relative, True)
            elif value == "*" or re.fullmatch(r"[^\s@]+@[^\s@]+", value):
                evidence.add(path, i, "owner", f"owner: {value}", owner=value)
        return stop

    for parent in evidence.target.parents:
        if visit(str(parent / "OWNERS"), str(evidence.target.relative_to(parent))):
            break


def _match(pattern, path):
    return (
        re.fullmatch(
            glob.translate(pattern, recursive=True, include_hidden=True, seps="/"), path
        )
        is not None
    )


def _component(evidence):
    # Parse literal Files blocks only. Never execute a checkout's build scripts.
    best = None
    final = False
    for parent in reversed(evidence.target.parents):
        path = str(parent / "moz.build")
        lines = evidence.read(path)
        if not lines:
            continue
        relative = str(evidence.target.relative_to(parent))
        try:
            module = ast.parse("\n".join(lines))
        except SyntaxError:
            evidence.result.data["partial"] = True
            continue
        for node in module.body:
            if not isinstance(node, ast.With):
                continue
            call = node.items[0].context_expr
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "Files"
                and call.args
            ):
                continue
            pattern = call.args[0]
            if not isinstance(pattern, ast.Constant) or not isinstance(
                pattern.value, str
            ):
                continue
            pattern = pattern.value
            if not _match(pattern, relative) and not (
                pattern.endswith("*") and _match(pattern + "/**", relative)
            ):
                continue
            for statement in node.body:
                if not isinstance(statement, ast.Assign) or not isinstance(
                    statement.targets[0], ast.Name
                ):
                    continue
                name = statement.targets[0].id
                if name not in ("FINAL", "BUG_COMPONENT"):
                    continue
                try:
                    value = ast.literal_eval(statement.value)
                except ValueError:
                    continue
                if name == "FINAL":
                    final = value is True
                elif isinstance(value, tuple) and len(value) == 2:
                    best = (path, statement.lineno, *value)
            if final:
                break
        if final:
            break
    if best:
        path, line, product, component = best
        evidence.add(
            path,
            line,
            "component",
            f"Bugzilla: {product} :: {component}",
            product=product,
            component=component,
        )


def _codeowners(evidence):
    for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
        lines = evidence.read(path)
        if lines is not None:
            break
    else:
        return
    target = str(evidence.target)
    for i in reversed(range(len(lines))):
        fields = lines[i].partition("#")[0].split()
        if not fields or fields[0].startswith("!"):
            continue
        directory = fields[0].endswith("/")
        pattern = fields[0].rstrip("/")
        if "/" not in pattern:
            pattern = "**/" + pattern
        pattern = pattern.lstrip("/")
        direct = not directory and _match(pattern, target)
        inherited = (directory or not pattern.endswith("*")) and _match(
            pattern + "/**", target
        )
        if not direct and not inherited:
            continue
        reviewers = fields[1:]
        if not reviewers:
            return
        details = {}
        if evidence.backend.engine == "webkit":
            meta = "metadata/contributors.json"
            data = evidence.read(meta)
            if data:
                try:
                    people = json.loads("\n".join(data))
                    for person in people:
                        handle = "@" + person.get("github", "")
                        if handle in reviewers:
                            details[handle] = {
                                "name": person.get("name"),
                                "status": person.get("status"),
                                "path": meta,
                            }
                except (ValueError, TypeError, AttributeError):
                    evidence.result.data["partial"] = True
        names = [
            r + " (" + details[r]["name"] + ")" if details.get(r, {}).get("name") else r
            for r in reviewers
        ]
        evidence.add(
            path,
            i + 1,
            "reviewer",
            "reviewers: " + ", ".join(names),
            reviewers=reviewers,
            metadata=details,
        )
        return


def _contributors(evidence, limit):
    result = evidence.result
    try:
        commits = evidence.backend.history(str(evidence.target), "", min(2 * limit, 10))
    except BACKEND_ERRORS as exc:
        result.notes.append(f"Recent history unavailable: {exc}")
        result.data["partial"] = True
        return
    seen = set()
    for commit in commits:
        info = commit.extra or {}
        author = info.get("author")
        if not author or author in seen:
            continue
        seen.add(author)
        result.rows.append(
            Row(
                result.engine,
                str(evidence.target),
                0,
                f"recent contributor: {author} {info.get('date', '')}",
                commit.url,
                commit.source,
                "contributor",
                extra=dict(info, formal=False, commit_url=commit.url),
            )
        )


def owners(backend: Backend, raw: str, limit: int) -> EngineResult:
    result = EngineResult(backend.engine)
    target, alternatives = _resolve(backend, raw.strip(), result)
    evidence = _Evidence(backend, target, result)
    result.summary = target
    result.data.update(
        target=target,
        selection="exact" if "/" in raw else "heuristic",
        alternatives=alternatives,
    )
    if alternatives:
        evidence.result.notes.append("Other candidates: " + ", ".join(alternatives))
    if backend.engine in ("blink", "chromium"):
        _chromium(evidence)
    else:
        if backend.engine == "gecko":
            _component(evidence)
        _codeowners(evidence)
    if not any(row.kind in ("owner", "reviewer") for row in result.rows):
        result.notes.append(PublicNote.NO_OWNER)
        _contributors(evidence, limit)
    if result.data.get("partial"):
        result.notes.append(PublicNote.OWNERS_PARTIAL)
    result.rows = result.rows[:limit]
    return result
