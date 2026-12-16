"""Pure parsers for browser source files and comparison queries."""

import re
import urllib.parse

from cross_engine_core import Query

_CASE = re.compile(r"(^|\s)case:yes(?=\s|$)")


def split_case(raw: str) -> tuple[str, bool]:
    stripped = _CASE.sub(" ", raw)
    return stripped.strip(), stripped != raw


def parse_query(raw: str) -> Query:
    q, case = split_case(raw.strip())
    if len(q) >= 2 and q.startswith("/") and q.endswith("/"):
        return Query(q[1:-1], "regex", case)
    if len(q) >= 2 and q.startswith('"') and q.endswith('"') and '"' not in q[1:-1]:
        return Query(q[1:-1], "phrase", case)
    if q and not re.search(r"\s", q) and ":" not in q.replace("::", ""):
        return Query(q, "term", case)
    raise ValueError(
        'compare takes one term, a "phrase" or a /regex/, plus optional case:yes.\n'
        "For other queries, search one engine: "
        "cross-engine gecko|chromium|webkit '<query>'.\n"
        "To compare file names instead, use: cross-engine compare --find <name>"
    )


def query_for_webkit(q: Query, path: str) -> str:
    parts = ["case:yes"] if q.case else []
    if path:
        parts.append(f"file:^{path.strip('/')}/")
    if q.mode == "regex":
        parts.append(f"/{q.text}/")
    elif q.mode == "phrase":
        parts.append(f'"{q.text}"')
    else:
        parts.append(q.text)
    return " ".join(parts)


def query_for_chromium(q: Query) -> str:
    # Grimoire treats bare text as a regex, so escape literal terms.
    if q.mode == "regex":
        body = q.text
    elif q.mode == "phrase":
        body = f'"{q.text}"'
    else:
        body = re.escape(q.text)
    return f"case:yes {body}" if q.case else body


FLAG_FILES = {
    "gecko": "modules/libpref/init/StaticPrefList.yaml",
    "blink": "third_party/blink/renderer/platform/runtime_enabled_features.json5",
    "webkit": "Source/WTF/Scripts/Preferences/UnifiedWebPreferences.yaml",
}
FLAG_FILES["chromium"] = FLAG_FILES["blink"]

# What each engine's status values mean, for the summary column.
GECKO_VALUES = {
    "true": "on",
    "false": "off",
    "@IS_NIGHTLY_BUILD@": "Nightly only",
    "@IS_NOT_NIGHTLY_BUILD@": "off in Nightly",
    "@IS_EARLY_BETA_OR_EARLIER@": "Nightly and early Beta",
    "@IS_NOT_RELEASE_OR_BETA@": "Nightly and Dev Edition",
    "@IS_NIGHTLY_OR_DEV_EDITION@": "Nightly and Dev Edition",
    "@IS_ANDROID@": "Android only",
    "@IS_NOT_ANDROID@": "not on Android",
    "@IS_NOT_MOBILE@": "desktop only",
}
BLINK_STATUS = {
    "stable": "on",
    "experimental": "experimental web platform features flag",
    "test": "tests only",
    "": "off (no status)",
}
WEBKIT_STATUS = {
    "stable": "on",
    "mature": "on (mature)",
    "preview": "Safari Technology Preview",
    "testable": "tests only",
    "developer": "developer setting",
    "unstable": "off (unstable)",
    "internal": "internal setting",
    "embedder": "embedder setting",
}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def gecko_flags(lines: list[str], term: str) -> list[dict]:
    """Parse StaticPrefList.yaml: `- name:` entries, tracking #if blocks."""
    out: list[dict] = []
    conds: list[str] = []
    cur: dict | None = None
    for i, line in enumerate(lines, 1):
        directive = re.match(r"#(if|ifdef|ifndef|elif|else|endif)\b\s*(.*)", line)
        if directive:
            kind, arg = directive.groups()
            if kind in ("if", "ifdef", "ifndef"):
                conds.append(f"#{kind} {arg}".strip())
            elif kind in ("elif", "else") and conds:
                conds[-1] = f"#{kind} {arg}".strip() + f" (of {conds[-1]})"
            elif kind == "endif" and conds:
                conds.pop()
            continue
        m = re.match(r"- name: (\S+)", line)
        if m:
            cur = None
            if term in _norm(m.group(1)):
                cur = {
                    "name": m.group(1),
                    "line": i,
                    "value": "",
                    "type": "",
                    "cond": list(conds),
                }
                out.append(cur)
            continue
        if cur is not None:
            t = re.match(r"\s+type:\s*(\S+)", line)
            if t:
                cur["type"] = t.group(1)
            v = re.match(r"\s+value:\s*(.*)", line)
            if v:
                value = v.group(1).partition("#")[0].strip()
                cur["value"] = value
                cur["cond"] = list(conds)
                cur.setdefault("branches", []).append(
                    dict(
                        value=value,
                        conditions=list(conds),
                        status=GECKO_VALUES.get(value, f"value {value}"),
                    )
                )
    for e in out:
        if len(e.get("branches", [])) > 1:
            e["value"] = "conditional"
            e["status"] = ", ".join(
                branch["status"] + " [" + " / ".join(branch["conditions"]) + "]"
                for branch in e["branches"]
            )
            continue
        raw = e["value"]
        e["status"] = GECKO_VALUES.get(raw) or (f"value {raw}" if raw else "?")
        if e["cond"]:
            e["status"] += f"  [{'; '.join(e['cond'])}]"
    return out


def blink_flags(lines: list[str], term: str) -> list[dict]:
    """Parse runtime_enabled_features.json5 feature entries."""
    text = "\n".join(lines)
    starts = []
    offset = 0
    for lno, line in enumerate(lines, 1):
        if match := re.match(r'\s*name:\s*"([^"]+)"', line):
            starts.append((offset, match.group(1), lno))
        offset += len(line) + 1
    out = []
    for idx, (pos, name, lno) in enumerate(starts):
        if term not in _norm(name):
            continue
        end = starts[idx + 1][0] if idx + 1 < len(starts) else len(text)
        body = text[pos:end]
        sm = re.search(r'\bstatus:\s*(?:"(\w*)"|\{([^}]*)\})', body)
        if sm and sm.group(2) is not None:
            pairs = re.findall(r'"(\w+)":\s*"(\w*)"', sm.group(2))
            status = ", ".join(f"{k}: {BLINK_STATUS.get(v, v)}" for k, v in pairs)
            value = "{" + ", ".join(f"{k}: {v}" for k, v in pairs) + "}"
        else:
            value = sm.group(1) if sm else ""
            status = BLINK_STATUS.get(value, value)
        trial = re.search(r'origin_trial_feature_name:\s*"([^"]+)"', body)
        if trial:
            status += f"  [origin trial {trial.group(1)}]"
        out.append({"name": name, "line": lno, "value": value, "status": status})
    return out


def webkit_flags(lines: list[str], term: str) -> list[dict]:
    """Parse UnifiedWebPreferences.yaml top-level entries."""
    out: list[dict] = []
    cur: dict | None = None
    in_default = False
    for i, line in enumerate(lines, 1):
        top = re.match(r"^(\w+):\s*$", line)
        if top:
            cur = None
            in_default = False
            if term in _norm(top.group(1)):
                cur = {
                    "name": top.group(1),
                    "line": i,
                    "value": "",
                    "type": "",
                    "defaults": [],
                }
                out.append(cur)
            continue
        if cur is None:
            continue
        ty = re.match(r"^  type:\s*(\S+)", line)
        if ty:
            cur["type"] = ty.group(1)
        st = re.match(r"^  status:\s*(\S+)", line)
        if st:
            cur["value"] = st.group(1)
        if re.match(r"^  defaultValue:", line):
            in_default = True
            continue
        if in_default:
            if re.match(r"^  \S", line) or not line.strip():
                in_default = False
            else:
                kv = re.match(r"^\s+(\S+):\s*(\S.*)$", line)
                if kv:
                    cur["defaults"].append(f"{kv.group(1)}: {kv.group(2)}")
    for e in out:
        v = e["value"]
        if v.endswith("_feature_status"):
            # Set per platform by the build (e.g. Webgpu_feature_status).
            e["status"] = f"set per build ({v})"
        else:
            e["status"] = WEBKIT_STATUS.get(v, v or "?")
        if e["defaults"]:
            e["status"] += f"  [{', '.join(e['defaults'])}]"
    return out


# `\S*\]` allows `] interface X` and `[Exposed=Window] interface X` on one line.
# (Grimoire mishandles `(^|...)`, so keep the anchor outside the group.)
IDL_DEF = (
    r"^\s*(\S*\]\s*)?(/\*sealed\*/\s*)?(partial\s+)?"
    r"(callback\s+)?interface\s+(mixin\s+)?{name}\b"
)


def _is_spec_copy(path: str) -> bool:
    # Each engine vendors WPT's interfaces/*.idl, which is the spec's own IDL.
    return "/interfaces/" in path and (
        "wpt" in path
        or "web-platform-tests" in path
        or path.startswith("testing/web-platform/tests/")
    )


def idl_members(block: str) -> list[str]:
    text = re.sub(r"//[^\n]*", "", block)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    prev = None
    while prev != text:  # strip [extended attributes], innermost first
        prev = text
        text = re.sub(r"\[[^\[\]]*\]", "", text)
    if "{" not in text:
        return []
    body = text.split("{", 1)[1].rsplit("}", 1)[0]
    out: list[str] = []
    for stmt in body.split(";"):
        st = " ".join(stmt.split())
        if not st:
            continue
        if st.startswith("constructor"):
            name = "constructor()"
        elif (m := re.search(r"\battribute\b.*?(\w+)$", st)) or (
            st.startswith("const ") and (m := re.search(r"(\w+)\s*=", st))
        ):
            name = m.group(1)
        elif m := re.search(r"(\w+)\s*\(", st):
            name = m.group(1) + "()"
        elif m := re.match(
            r"(async iterable|iterable|maplike|setlike|stringifier)", st
        ):
            name = m.group(1)
        else:
            continue
        if name not in out:
            out.append(name)
    return out


def idl_block(lines: list[str], start: int) -> str:
    """The interface block that starts at 1-based line `start`."""
    # Ignore terminators in comments, preserve source text and line positions.
    text = "\n".join(lines[start - 1 :])
    cleaned = re.sub(r"//[^\n]*|/\*.*?\*/", lambda m: " " * len(m[0]), text, flags=re.S)
    end = re.search(r"}\s*;", cleaned)
    return text[: end.end()] if end else ""


def _rx(text: str) -> str:
    # Escape only what regex engines treat specially. re.escape also escapes
    # characters like '#' and '-', which some backends reject.
    return re.sub(r"([.^$*+?()\[\]{}|\\/])", r"\\\1", text)


def spec_regex(url: str) -> str:
    u = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    if not u.netloc:
        raise ValueError("--spec takes a spec URL, e.g. https://drafts.csswg.org/x/#y")
    if u.fragment:
        # Engines cite single-page and multipage URLs; match host + fragment.
        return _rx(u.netloc) + r"\S*#" + _rx(u.fragment) + r"([^\w-]|$)"
    return _rx(u.netloc + u.path.rstrip("/"))


# ---------------------------------------------------------------------------
# WPT expectations (compare --wpt)
# ---------------------------------------------------------------------------

WPT_ROOTS = {
    "gecko": "testing/web-platform/tests/",
    "blink": "third_party/blink/web_tests/external/wpt/",
    "chromium": "third_party/blink/web_tests/external/wpt/",
    "webkit": "LayoutTests/imported/w3c/web-platform-tests/",
}
NOT_PASS = re.compile(r"\b(FAIL|TIMEOUT|ERROR|CRASH|NOTRUN|PRECONDITION_FAILED)\b")


def wpt_test_path(raw: str) -> str:
    t = raw.strip()
    if re.match(r"^(?:https?://)?wpt[.]fyi/results/", t):
        t = urllib.parse.unquote(urllib.parse.urlsplit(t).path.split("/results/", 1)[1])
    for root in (
        *WPT_ROOTS.values(),
        "external/wpt/",
        "imported/w3c/web-platform-tests/",
        "web-platform-tests/",
    ):
        if root in t:
            t = t.split(root, 1)[1]
            break
    t = t.strip("/")
    if not t or ".." in t.split("/"):
        raise ValueError("--wpt takes a test path, e.g. css/css-grid/grid-001.html")
    return t


def _wpt_base(test: str) -> str:
    return re.sub(r"\.(html|htm|xhtml|xht|svg|js)$", "", test)


def _count_baseline(lines: list[str]) -> tuple[int, int]:
    fails = sum(1 for ln in lines if re.match(r"\[?(FAIL|TIMEOUT|NOTRUN)\b", ln))
    passes = sum(1 for ln in lines if re.match(r"\[?PASS\b", ln))
    return fails, passes
