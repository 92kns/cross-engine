"""Read-only working-tree backend. No implicit remote operations."""

import argparse
import heapq
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from urllib.parse import quote

import chromium
import webkit
from cross_engine_common import (
    ENGINES,
    PublicNote,
    RemoteFileNotFound,
    mark_partial,
    positive_limit,
)
from cross_engine_core import EngineResult, Query, Row, is_vendored, run_engine
from cross_engine_output import write_json
from cross_engine_parsers import IDL_DEF, WPT_ROOTS

SKIP = (
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "node_modules",
    "out",
    "build-output",
    "__pycache__",
    "DerivedData",
    "WebKitBuild",
    "target",
)


def add_roots(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--local", action="store_true")
    for e in ENGINES:
        parser.add_argument(f"--{e}-root")


def root_for(opts, engine: str) -> str | None:
    key = "chromium" if engine == "blink" else engine
    return (
        getattr(opts, f"{engine}_root")
        or getattr(opts, f"{key}_root")
        or os.environ.get(f"CROSS_ENGINE_{key.upper()}_ROOT")
    )


def excluded(name: str) -> bool:
    return name in SKIP or name.startswith(("obj-", ".env"))


@dataclass(frozen=True)
class LocalBackend:
    engine: str
    root: str | None
    path: str = ""
    user_path: str | None = None
    capabilities = frozenset(
        {"search", "find", "read", "list_dir", "history", "defs", "local"}
    )

    @cached_property
    def base(self) -> Path:
        if not self.root:
            raise RuntimeError(f"no local checkout configured for {self.engine}")
        root = Path(self.root).expanduser().resolve()
        if not root.is_dir() or root == root.parent:
            raise RuntimeError(f"invalid checkout for {self.engine}")
        return root

    def resolve(self, path: str, ref: str | None = None) -> Path:
        if ref is not None:
            raise ValueError("--local reads the working tree only, without --ref")
        if Path(path).is_absolute() or "\\" in path or "\0" in path:
            raise ValueError("expected a repository-relative path")
        target = self.base
        for part in Path(path).parts:
            target /= part
            if part == ".." or excluded(part) or target.is_symlink():
                raise ValueError("path is excluded or outside the checkout")
        if not target.resolve().is_relative_to(self.base):
            raise ValueError("path outside the checkout")
        return target

    def _git(self, *args: str) -> str:
        if not (self.base / ".git").exists() or not shutil.which("git"):
            raise RuntimeError("local Git history unavailable")
        result = subprocess.run(
            [
                "git",
                "--no-pager",
                "--literal-pathspecs",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            cwd=self.base,
            env={
                **os.environ,
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ALLOW_PROTOCOL": "",
            },
            capture_output=True,
            encoding="utf8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if result.returncode:
            raise RuntimeError("local Git history unavailable")
        return result.stdout.strip()

    @cached_property
    def revision(self) -> str | None:
        try:
            return self._git("rev-parse", "--verify", "HEAD")
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            return None

    def annotate(self, result: EngineResult) -> EngineResult:
        if result.error:
            return result
        result.notes.insert(
            0,
            f"local working tree (HEAD {self.revision[:12]})"
            if self.revision
            else PublicNote.LOCAL,
        )
        for row in result.rows:
            row.source = "local"
            row.extra = {
                **(row.extra or {}),
                "revision": self.revision,
                "working_tree": row.kind != "commit",
            }
            if row.path:
                row.url = f"local://{self.engine}/{quote(row.path)}" + (
                    f"#L{row.line}" if row.line else ""
                )
        return result

    def read(self, path: str, ref: str | None = None) -> list[str]:
        target = self.resolve(path, ref)
        if not target.exists():
            raise RemoteFileNotFound(f"file not found: {path}")
        if not target.is_file():
            raise ValueError("expected a regular file")
        with target.open("rb") as stream:
            return webkit.decode_text(webkit._read_capped(stream, path), path)

    def list_dir(self, path: str, ref: str | None = None) -> list[tuple[str, str]]:
        return sorted(
            (entry.name, "dir" if entry.is_dir() else "file")
            for entry in self.resolve(path, ref).iterdir()
            if not entry.is_symlink()
            and not excluded(entry.name)
            and (entry.is_file() or entry.is_dir())
        )

    def files(
        self,
        literal: str = "",
        case: bool = False,
        regex: bool = False,
        suffix: str = "",
        filename: str = "",
    ):
        base = self.resolve(self.path)
        if not base.is_dir():
            raise ValueError(f"no local directory: {self.path}")
        rg = shutil.which("rg")
        if rg:
            args = [
                rg,
                "--no-config",
                "--no-ignore",
                "--hidden",
                "-0",
                "--threads",
                "6",
                "--max-filesize",
                str(webkit.MAX_FILE_BYTES),
            ]
            if filename and re.fullmatch(r"[\w. -]+", filename):
                args.extend(
                    ["--iglob", f"*{filename}*", "--iglob", f"**/*{filename}*/**"]
                )
            if suffix:
                args.extend(["-g", "*" + suffix])
            for name in (*SKIP, "obj-*", ".env*"):
                args.extend(["-g", f"!{name}"])
            if literal:
                args.extend(
                    [
                        "-l",
                        *([] if regex else ["-F"]),
                        "-s" if case else "-i",
                        "-e",
                        literal,
                    ]
                )
            else:
                args.append("--files")
            # Consume hits as they arrive. Close the pipe on early return so
            # a small result limit does not wait for a full checkout scan.
            with subprocess.Popen(
                [*args, "."],
                cwd=base,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process:
                pending = b""
                try:
                    while chunk := process.stdout.read1(65536):
                        *paths, pending = (pending + chunk).split(b"\0")
                        for raw in paths:
                            yield (
                                (base / os.fsdecode(raw))
                                .relative_to(self.base)
                                .as_posix()
                            )
                    if process.wait() in (0, 1):
                        return
                    mark_partial("ripgrep failed, falling back to filesystem traversal")
                finally:
                    if process.poll() is None:
                        process.terminate()
        for parent, dirs, files in base.walk():
            dirs[:] = sorted(
                d for d in dirs if not excluded(d) and not (parent / d).is_symlink()
            )
            for name in sorted(files):
                if not name.endswith(suffix):
                    continue
                f = parent / name
                if not excluded(name) and not f.is_symlink() and f.is_file():
                    yield f.relative_to(self.base).as_posix()

    def matches(
        self,
        q: Query,
        limit: int,
        defs: bool = False,
        show_all: bool = True,
        suffix: str = "",
    ) -> EngineResult:
        res = EngineResult(self.engine)
        pattern = (
            chromium._definition_regex(q.text)
            if defs
            else q.text
            if q.mode == "regex"
            else re.escape(q.text)
        )
        try:
            rx = re.compile(pattern, 0 if q.case or defs else re.I)
        except re.error as exc:
            raise ValueError(f"invalid regex: {exc}") from exc
        if defs:
            res.notes.append(PublicNote.LOCAL_DEFS)
        # Accelerate the portable regex subset used for normalized feature names.
        portable = q.mode == "regex" and bool(
            re.fullmatch(r"[a-zA-Z0-9]+(?:\[-_\]\?[a-zA-Z0-9]+)*", q.text)
        )
        # Only pass known-compatible patterns to ripgrep.
        portable |= q.portable
        for path in self.files(
            q.text if q.mode != "regex" or portable else "",
            q.case or defs,
            portable,
            suffix,
        ):
            if not path.endswith(suffix) or (not show_all and is_vendored(path)):
                continue
            try:
                lines = self.read(path)
            except (RuntimeError, OSError):
                continue
            for i, line in enumerate(lines, 1):
                if rx.search(line):
                    res.rows.append(
                        Row(
                            self.engine,
                            path,
                            i,
                            line.strip(),
                            "",
                            "local",
                            "definition" if defs else None,
                        )
                    )
                    if len(res.rows) >= limit:
                        return res
        return res

    def scoped(self, path: str):
        return replace(self, path=path)

    def search(
        self, q: Query, limit: int, defs: bool = False, show_all: bool = True
    ) -> EngineResult:
        return run_engine(
            lambda: self.matches(q, limit, defs, show_all), self.engine, limit, True
        )

    def find(self, name: str, limit: int, show_all: bool = True) -> EngineResult:
        def job():
            def candidates():
                seen_dirs = set()
                folded = name.casefold()
                for path in self.files(filename=name):
                    if folded not in path.casefold() or (
                        not show_all and is_vendored(path)
                    ):
                        continue
                    yield Row(self.engine, path, 0, "", "", "local", "file")
                    for parent in Path(path).parents:
                        directory = parent.as_posix()
                        if folded not in directory.casefold() or directory in seen_dirs:
                            break
                        seen_dirs.add(directory)
                        yield Row(
                            self.engine, directory + "/", 0, "", "", "local", "dir"
                        )

            def rank(row):
                p = Path(row.path)
                return (
                    p.name.casefold() != name.casefold(),
                    p.stem.casefold() != name.casefold(),
                    name.casefold() not in p.name.casefold(),
                    p.suffix not in (".cpp", ".cc", ".rs", ".mm", ".js"),
                    len(row.path),
                    row.path,
                )

            return EngineResult(
                self.engine, heapq.nsmallest(limit, candidates(), key=rank)
            )

        return run_engine(job, self.engine, limit, True)

    def idl_hits(self, name: str, limit: int) -> EngineResult:
        q = Query(IDL_DEF.format(name=name), "regex", True, portable=True)
        suffix = ".webidl" if self.engine == "gecko" else ".idl"
        hits = self.matches(q, limit, suffix=suffix)
        if self.engine == "gecko" and not self.user_path:
            root = WPT_ROOTS["gecko"] + "interfaces"
            if self.resolve(root).is_dir():
                hits.rows += self.scoped(root).matches(q, limit, suffix=".idl").rows
        return hits

    def history(self, path: str, since: str, limit: int, term: str = "") -> list[Row]:
        self.resolve(path)
        args = [
            "log",
            "--no-show-signature",
            "--format=%H%x09%cs%x09%an%x09%s",
            f"-n{limit}",
        ]
        if term:
            args.extend(["--fixed-strings", "--regexp-ignore-case", "--grep=" + term])
        if since:
            args.append("--since=" + since + "T00:00:00Z")
        try:
            lines = self._git(*args, "--", path or ".").splitlines()
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError from exc
        rows = []
        for line in lines:
            fields = line.split("\t", 3)
            if len(fields) == 4:
                sha, day, author, subject = fields
                rows.append(
                    Row(
                        self.engine,
                        "",
                        0,
                        subject,
                        f"local://{self.engine}/commit/{sha}",
                        "local",
                        "commit",
                        extra={
                            "sha": sha,
                            "date": day,
                            "author": author,
                            "subject": subject,
                        },
                    )
                )
        return rows


def single_local(engine: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"cross-engine {engine} --local")
    add_roots(parser)
    parser.add_argument("--root")
    parser.add_argument(
        "--path", default="third_party/blink" if engine == "blink" else ""
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("-n", "--number", action="store_true")
    parser.add_argument("-L", "--limit", type=positive_limit, default=30)
    parser.add_argument("args", nargs="+")
    opts = parser.parse_intermixed_args(argv)
    backend = LocalBackend(engine, opts.root or root_for(opts, engine), opts.path)
    sub = opts.args[0]
    if sub in (
        "log",
        "repos",
        "define",
        "sym",
        "sf",
        "history",
        "calls-to",
        "calls-from",
    ):
        raise ValueError(f"{sub} is unavailable locally")
    arg = " ".join(
        opts.args[1:] if sub in ("cat", "ls", "search", "find") else opts.args
    )
    if not arg and sub != "ls":
        raise ValueError("missing local path or query")
    if sub == "cat":
        lines = backend.read(arg)
        if opts.json:
            write_json(
                {
                    "path": arg,
                    "source": "local",
                    "revision": backend.revision,
                    "working_tree": True,
                    "content": "\n".join(lines),
                }
            )
        else:
            for i, line in enumerate(lines, 1):
                print(f"{i:6}\t{line}" if opts.number else line)
    elif sub == "ls":
        entries = backend.list_dir(arg)
        if opts.json:
            write_json(
                [
                    {
                        "name": n,
                        "type": t,
                        "source": "local",
                        "revision": backend.revision,
                        "working_tree": True,
                    }
                    for n, t in entries
                ]
            )
        else:
            for n, t in entries:
                print(n + ("/" if t == "dir" else ""))
    else:
        regex = len(arg) > 2 and arg.startswith("/") and arg.endswith("/")
        q = Query(arg[1:-1], "regex") if regex else Query(arg, "term")
        res = (
            backend.find(arg, opts.limit)
            if sub == "find"
            else backend.search(q, opts.limit)
        )
        if res.error:
            raise RuntimeError(res.error)
        if opts.json:
            write_json([r.as_dict() for r in backend.annotate(res).rows])
        else:
            for r in res.rows:
                print(r.location() + (": " + r.text if r.text else ""))
    return 0
