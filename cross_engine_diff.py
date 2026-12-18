"""Compare observed member names without treating unavailable evidence as absence."""

from cross_engine_core import EngineResult


def combine(idl: EngineResult, flags: EngineResult, limit: int) -> EngineResult:
    result = EngineResult(idl.engine)
    result.data = dict(idl.data)
    if not idl.rows or idl.error:
        result.data["partial"] = True
    result.data["idl_incomplete"] = bool(result.data.get("partial"))
    if not flags.complete:
        result.data["partial"] = True
    result.data["flags"] = [
        {"name": r.text, "status": r.extra["status"]} for r in flags.rows
    ]
    for label, part in (("IDL", idl), ("flags", flags)):
        if part.error:
            result.notes.append(f"{label} unavailable: {part.error}")
            result.data["partial"] = True
        result.notes.extend(part.notes)
    result.notes = list(dict.fromkeys(result.notes))
    if idl.error and flags.error:
        result.error = f"{idl.error}, {flags.error}"
    result.rows = (idl.rows + flags.rows)[:limit]
    result.summary = idl.summary or "IDL unavailable"
    if result.data["flags"]:
        result.summary += ". Flags: " + ", ".join(
            f"{f['name']} ({f['status']})" for f in result.data["flags"]
        )
    return result


def matrix(results: list[EngineResult], spec_path: str, spec: list[str]) -> dict:
    columns = {res.engine: res.data.get("members", []) for res in results}
    incomplete = {
        res.engine
        for res in results
        if res.error or res.data.get("idl_incomplete", res.data.get("partial"))
    }
    if spec_path:
        columns = {"spec": spec, **columns}
        if any(r.data.get("reference") and r.data.get("spec_partial") for r in results):
            incomplete.add("spec")
    names = sorted({member for members in columns.values() for member in members})
    rows = {}
    groups = {"common": [], "different": [], "uncertain": []}
    for name in names:
        cells = {
            key: "present"
            if name in values
            else "unknown"
            if key in incomplete
            else "not_seen"
            for key, values in columns.items()
        }
        rows[name] = cells
        group = (
            "different"
            if "not_seen" in cells.values()
            else "uncertain"
            if "unknown" in cells.values() or len(columns) < 2
            else "common"
        )
        groups[group].append(name)
    return {
        **groups,
        "members": rows,
        "incomplete": sorted(incomplete),
        "flags": {res.engine: res.data.get("flags", []) for res in results},
    }


def print_matrix(data: dict) -> None:
    rows = data["members"]
    if not rows:
        print("No IDL members available to compare.")
        return
    width = max(8, max(map(len, rows)))
    print(
        "\n"
        + "member".ljust(width)
        + "  "
        + "  ".join(f"{key:10}" for key in next(iter(rows.values())))
    )
    for group in ("different", "uncertain", "common"):
        for name in data[group]:
            print(
                name.ljust(width)
                + "  "
                + "  ".join(f"{status:10}" for status in rows[name].values())
            )
    print("not_seen = absent in inspected declarations. unknown = incomplete evidence.")
