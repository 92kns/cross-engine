"""Human-readable and schema-versioned comparison output."""

import json
import os
import sys
from dataclasses import dataclass

import cross_engine_diff
from cross_engine_core import SCHEMA_VERSION, EngineResult, Query, Request
from cross_engine_parsers import FLAG_FILES

_color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
_CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "cyan": "36"}


def paint(text: str, *names: str) -> str:
    if not _color or not names:
        return text
    codes = ";".join(_CODES[n] for n in names)
    return f"\033[{codes}m{text}\033[0m"


def note(msg: str) -> None:
    sys.stderr.write(f"note: {msg}\n")


def write_json(data: object) -> None:
    sys.stdout.write(json.dumps(data, indent=2) + "\n")


def print_flags(results: list[EngineResult], paths: dict[str, str]) -> None:
    for i, res in enumerate(results):
        if i:
            sys.stdout.write("\n")
        path = paths[res.engine]
        head = paint("== " + res.engine, "bold", "cyan") + " " + paint(path, "dim")
        if res.error:
            sys.stdout.write(f"{head}  {paint('error: ' + res.error, 'red')}\n")
            continue
        sys.stdout.write(head + "\n")
        for msg in res.notes:
            sys.stdout.write(paint(f"   note: {msg}", "dim") + "\n")
        width = max((len(r.text) for r in res.rows), default=0)
        for r in res.rows:
            name = paint(r.text.ljust(width), "green")
            status = r.extra["status"]
            if r.kind == "setting":
                status = paint("(setting) ", "dim") + status
            sys.stdout.write(f"{name}  {status}  {paint(':' + str(r.line), 'dim')}\n")


def _marks(results, spec, name):
    marks = []
    if spec:
        partial = any(
            r.data.get("reference") and r.data.get("spec_partial") for r in results
        )
        marks.append("yes" if name in spec else "?" if partial else "-")
    for r in results:
        marks.append(
            "yes"
            if name in r.data.get("members", [])
            else "?"
            if r.data.get("partial") or not r.rows
            else "-"
        )
    return marks


def print_idl(results: list[EngineResult], spec_path: str, spec: list[str]) -> None:
    for res in results:
        head = paint("== " + res.engine, "bold", "cyan")
        if res.error:
            sys.stdout.write(f"{head}  {paint('error: ' + res.error, 'red')}\n")
            continue
        sys.stdout.write(f"{head}  {paint(res.summary, 'dim')}\n")
        for msg in res.notes:
            print("   note: " + msg)
        for r in res.rows:
            sys.stdout.write(f"{paint(r.location(), 'green')}: {r.text}\n")
    engines = [r for r in results if not r.error]
    names: list[str] = list(spec)
    for res in engines:
        names += [m for m in res.data.get("members", []) if m not in names]
    if not names:
        return
    cols = (["spec"] if spec else []) + [r.engine for r in engines]
    width = max(len(n) for n in names)
    sys.stdout.write("\n" + paint("member".ljust(width), "bold"))
    sys.stdout.write("  " + "  ".join(c.ljust(6) for c in cols) + "\n")
    for n in names:
        marks = _marks(engines, spec, n)
        differs = len(set(marks)) > 1
        cells = "  ".join(
            paint(m.ljust(6), "green" if m == "yes" else "red")
            if differs
            else m.ljust(6)
            for m in marks
        )
        sys.stdout.write(f"{n.ljust(width)}  {cells}\n")
    if spec:
        sys.stdout.write(paint(f"\nspec column: {spec_path}", "dim") + "\n")


def print_brief(
    term: str, parts: dict[str, dict], spec_path: str, spec: list[str]
) -> None:
    out = [f"# {term} across engines", ""]
    for engine, sections in parts.items():
        out.append(f"## {engine}")
        for part, res in sections.items():
            label = part.capitalize()
            if res.error:
                out.append(f"- **{label}:** error: {res.error}")
                continue
            for msg in res.notes:
                out.append(f"  - {label} note: {msg}")
            if part == "flags":
                items = [
                    f"`{r.text}` {r.extra['status']} ([source]({r.url}))"
                    for r in res.rows[:5]
                ]
                out.append("- **Flags:** " + ("; ".join(items) or "no matching flag"))
            elif part == "idl":
                out.append(f"- **IDL:** {res.summary}")
                out += [f"  - [`{r.location()}`]({r.url}) `{r.text}`" for r in res.rows]
            else:
                out.append(f"- **{label}:**" + ("" if res.rows else " none found"))
                out += [
                    f"  - [`{r.location()}`]({r.url})"
                    + (f" `{r.text[:80]}`" if r.text else "")
                    for r in res.rows[:5]
                ]
        out.append("")
    idl_res = [p["idl"] for p in parts.values() if "idl" in p and not p["idl"].error]
    names = list(spec)
    for res in idl_res:
        names += [m for m in res.data.get("members", []) if m not in names]
    if names:
        cols = (["spec"] if spec else []) + [r.engine for r in idl_res]
        out += ["## IDL members", "", "| member | " + " | ".join(cols) + " |"]
        out.append("|---" * (len(cols) + 1) + "|")
        for n in names:
            marks = _marks(idl_res, spec, n)
            out.append(f"| `{n}` | " + " | ".join(marks) + " |")
        if spec_path:
            out += ["", f"Spec column from `{spec_path}` (WPT's copy of the spec IDL)."]
    sys.stdout.write("\n".join(out).rstrip() + "\n")


def brief_json(
    term: str, parts: dict[str, dict], spec_path: str, spec: list[str]
) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "query": {"text": term, "type": "brief"},
        "spec_idl": {"path": spec_path, "members": spec} if spec_path else None,
        "engines": {
            e: {
                part: {
                    "results": [r.as_dict() for r in res.rows],
                    "error": res.error,
                    "notes": res.notes,
                    "summary": res.summary,
                    **(
                        {"members": res.data.get("members", [])}
                        if part == "idl"
                        else {}
                    ),
                }
                for part, res in sections.items()
            }
            for e, sections in parts.items()
        },
    }


def comparison_json(
    mode: str,
    raw: str,
    q: Query,
    results: list[EngineResult],
    spec_path: str,
    spec: list[str],
) -> dict:
    out = {
        "schema_version": SCHEMA_VERSION,
        "query": {"text": q.text if mode != "spec" else raw, "type": mode},
        "results": [r.as_dict() for res in results for r in res.rows],
        "errors": {res.engine: res.error for res in results if res.error},
        "notes": {res.engine: res.notes for res in results if res.notes},
    }
    if mode in ("search", "defs"):
        out["query"].update(mode=q.mode, case=q.case)
        out["start"] = {res.engine: res.start for res in results if res.start}
    partial = [r.engine for r in results if r.data.get("partial")]
    if partial:
        out["partial"] = partial
    if mode in ("interop", "owners", "bugs", "timeline", "perf", "news"):
        out[mode] = {res.engine: res.data for res in results if res.data}
    if mode == "spec":
        out["query"]["regex"] = q.text
    if any(res.summary for res in results):
        out["summary"] = {res.engine: res.summary for res in results if res.summary}
    if mode == "idl":
        out["members"] = {res.engine: res.data.get("members", []) for res in results}
        if spec_path:
            out["members"]["spec"] = spec
            out["spec_idl"] = spec_path
    return out


def print_compare(results: list[EngineResult], paths: dict[str, str]) -> None:
    for i, res in enumerate(results):
        if i:
            sys.stdout.write("\n")
        scope = paths.get(res.engine, "")
        scope = f" {paint(scope + '/', 'dim')}" if scope else ""
        if res.error:
            status = paint(f"error: {res.error}", "red")
        elif res.summary:
            status = paint(res.summary, "dim")
        else:
            n = len(res.rows)
            status = paint(f"{n} result{'s' if n != 1 else ''}", "dim")
        sys.stdout.write(
            f"{paint('== ' + res.engine, 'bold', 'cyan')}{scope}  {status}\n"
        )
        for msg in res.notes:
            sys.stdout.write(paint(f"   note: {msg}", "dim") + "\n")
        if res.start:
            sys.stdout.write(
                paint("   start here: ", "dim") + ", ".join(res.start) + "\n"
            )
        for r in res.rows:
            if r.extra and "category" in r.extra:
                sys.stdout.write(f"[{r.extra['category']}] ")
            if r.kind in ("commit", "first", "latest"):
                tag = f"{r.kind:<7}" if r.kind != "commit" else ""
                sha = paint(r.extra["sha"][:10], "green")
                who = paint(f"({r.extra['author']})", "dim")
                sys.stdout.write(f"{tag}{r.extra['date']} {sha} {r.text} {who}\n")
                continue
            loc = paint(r.location(), "green")
            sys.stdout.write(f"{loc}: {r.text}\n" if r.text else f"{loc}\n")


@dataclass
class Report:
    request: Request
    results: list[EngineResult]
    spec_path: str
    spec: list[str]
    parts: dict | None = None

    @property
    def ok(self) -> bool:
        return any(not r.error for r in self.results)

    def as_dict(self) -> dict:
        req = self.request
        if self.parts is not None:
            payload = brief_json(req.raw, self.parts, self.spec_path, self.spec)
        else:
            payload = comparison_json(
                req.mode, req.raw, req.query, self.results, self.spec_path, self.spec
            )
        for result in self.results:
            if result.data.get("reference"):
                payload["spec_sources"] = dict(
                    engine=result.engine,
                    paths=result.data["spec_paths"],
                    partial=result.data["spec_partial"],
                )
        if req.mode == "diff":
            payload["diff"] = cross_engine_diff.matrix(
                self.results, self.spec_path, self.spec
            )
            if self.spec_path:
                payload["spec_idl"] = self.spec_path
        return payload


def display_report(report: Report, paths: dict[str, str]) -> None:
    mode = report.request.mode
    results, spec_path, spec = report.results, report.spec_path, report.spec
    for r in results:
        if r.data.get("reference"):
            spec_path = ", ".join(r.data["spec_paths"])
    if report.parts is not None:
        print_brief(report.request.raw, report.parts, spec_path, spec)
        return
    if mode == "diff":
        print_compare(results, {})
        cross_engine_diff.print_matrix(
            cross_engine_diff.matrix(results, spec_path, spec)
        )
        if spec_path:
            print(f"Spec IDL: {spec_path}")
    elif mode == "flag":
        print_flags(results, FLAG_FILES)
    elif mode == "idl":
        print_idl(results, spec_path, spec)
    else:
        print_compare(
            results, paths if mode in ("search", "defs", "find", "spec") else {}
        )
