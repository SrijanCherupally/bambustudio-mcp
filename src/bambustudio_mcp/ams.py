"""Map project filament slots to physical AMS trays."""

from __future__ import annotations

EXTERNAL = 254


def _rgb(c: str | None) -> tuple[int, int, int] | None:
    if not c:
        return None
    c = c.lstrip("#")
    if len(c) < 6:
        return None
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except ValueError:
        return None


def color_distance(a: str | None, b: str | None) -> float:
    ra, rb = _rgb(a), _rgb(b)
    if ra is None or rb is None:
        return 1e9
    # weighted RGB ("redmean") approximation of perceptual distance
    r = (ra[0] + rb[0]) / 2
    dr, dg, db = (ra[i] - rb[i] for i in range(3))
    return ((2 + r / 256) * dr * dr + 4 * dg * dg + (2 + (255 - r) / 256) * db * db) ** 0.5


def _type_match(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    a, b = a.upper().replace("-", " ").split()[0], b.upper().replace("-", " ").split()[0]
    return a == b


def auto_map(project_filaments: list[dict], ams: dict) -> tuple[list[int], list[dict]]:
    """Return (ams_mapping, explanation).

    project_filaments: [{"slot": 1, "type": "PLA", "color": "#FF0000", ...}] for filaments USED on the plate.
    ams: printer.ams_summary().
    ams_mapping has one entry per project filament slot (1..max slot), -1 for unused slots.
    """
    trays = []
    for unit in ams.get("units", []):
        for t in unit["trays"]:
            if not t.get("empty"):
                trays.append({"index": t["global_index"], "type": t.get("type"), "color": t.get("color")})
    ext = ams.get("external")
    if ext and ext.get("type"):
        trays.append({"index": EXTERNAL, "type": ext.get("type"), "color": ext.get("color")})

    max_slot = max((f["slot"] for f in project_filaments), default=0)
    mapping = [-1] * max_slot
    used: set[int] = set()
    notes = []
    for f in sorted(project_filaments, key=lambda f: f["slot"]):
        candidates = [t for t in trays if t["index"] not in used and _type_match(t["type"], f.get("type"))]
        reason = "type+closest color"
        if not candidates:
            candidates = [t for t in trays if t["index"] not in used]
            reason = "NO TYPE MATCH, closest color"
        if not candidates:
            notes.append({"slot": f["slot"], "error": "no free tray available"})
            continue
        best = min(candidates, key=lambda t: color_distance(t["color"], f.get("color")))
        used.add(best["index"])
        mapping[f["slot"] - 1] = best["index"]
        notes.append({
            "slot": f["slot"], "wants": f"{f.get('type')} {f.get('color')}",
            "tray": "external" if best["index"] == EXTERNAL else f"AMS{best['index'] // 4 + 1}-{best['index'] % 4 + 1}",
            "tray_has": f"{best['type']} {best['color']}", "match": reason,
        })
    return mapping, notes
