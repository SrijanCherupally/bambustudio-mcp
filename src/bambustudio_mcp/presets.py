"""Bambu Studio preset index + inheritance resolver.

Bambu Studio's bundled profiles are fragments (``inherits`` / ``include`` / ``"nil"``
placeholders). The CLI's ``--load-settings`` / ``--load-filaments`` need fully flattened
configs, so we resolve the chain here and write temp JSON files.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KINDS = ("machine", "process", "filament")
META_KEYS = {"inherits", "include", "instantiation"}


@dataclass
class PresetFile:
    name: str
    kind: str
    path: Path
    source: str  # "system" | "user"
    data: dict[str, Any]

    @property
    def instantiable(self) -> bool:
        if self.source == "user":
            return True
        return str(self.data.get("instantiation", "true")).lower() == "true"


def _load_json(path: Path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _merge_values(base: Any, over: Any) -> Any:
    """Child list values may contain "nil" meaning "keep the parent's entry".

    When the parent has no entry, "nil" must stay "nil": for nullable filament options it means
    "use the printer/process value", and the CLI rejects the preset file if it becomes ""."""
    if isinstance(over, list) and any(v == "nil" for v in over):
        base_list = base if isinstance(base, list) else []
        out = []
        for i, v in enumerate(over):
            if v == "nil":
                out.append(base_list[i] if i < len(base_list) else (base_list[-1] if base_list else "nil"))
            else:
                out.append(v)
        return out
    return over


class PresetLibrary:
    def __init__(self, system_roots: list[Path], user_roots: list[Path]):
        self.system_roots = [r for r in system_roots if r and r.is_dir()]
        self.user_roots = [r for r in user_roots if r and r.is_dir()]
        self._index: dict[str, dict[str, PresetFile]] | None = None

    @classmethod
    def discover(cls, bambu_studio_path: str | None, data_dir: str | None, profiles_dir: str | None = None) -> "PresetLibrary":
        system_roots: list[Path] = []
        if profiles_dir:
            p = Path(profiles_dir)
            system_roots.append(p / "BBL" if (p / "BBL").is_dir() else p)
        if data_dir:
            system_roots.append(Path(data_dir) / "system" / "BBL")  # updated profiles downloaded by the app
        if bambu_studio_path:
            exe_dir = Path(bambu_studio_path).resolve().parent
            for cand in (exe_dir / "resources" / "profiles" / "BBL",
                         exe_dir.parent / "Resources" / "profiles" / "BBL",  # macOS bundle
                         exe_dir.parent / "resources" / "profiles" / "BBL"):
                system_roots.append(cand)
        user_roots: list[Path] = []
        if data_dir:
            udir = Path(data_dir) / "user"
            if udir.is_dir():
                user_roots.extend(sorted(p for p in udir.iterdir() if p.is_dir()))
        return cls(system_roots, user_roots)

    # ----------------------------------------------------------------- indexing
    def index(self) -> dict[str, dict[str, PresetFile]]:
        if self._index is not None:
            return self._index
        idx: dict[str, dict[str, PresetFile]] = {k: {} for k in KINDS}
        # lower-priority roots first so higher-priority ones overwrite
        for root in reversed(self.system_roots):
            for kind in KINDS:
                d = root / kind
                if not d.is_dir():
                    continue
                for path in d.rglob("*.json"):
                    data = _load_json(path)
                    if not data or "name" not in data or data.get("type", kind) != kind:
                        continue
                    idx[kind][data["name"]] = PresetFile(data["name"], kind, path, "system", data)
        for root in self.user_roots:
            for kind in KINDS:
                d = root / kind
                if not d.is_dir():
                    continue
                for path in d.rglob("*.json"):
                    data = _load_json(path)
                    if not data or "name" not in data:
                        continue
                    idx[kind][data["name"]] = PresetFile(data["name"], kind, path, "user", data)
        self._index = idx
        return idx

    def refresh(self) -> None:
        self._index = None

    def find(self, kind: str, name: str) -> PresetFile:
        idx = self.index()[kind]
        if name in idx:
            return idx[name]
        lowered = {k.lower(): v for k, v in idx.items()}
        if name.lower() in lowered:
            return lowered[name.lower()]
        matches = [v for k, v in idx.items() if name.lower() in k.lower() and v.instantiable]
        if len(matches) == 1:
            return matches[0]
        if matches:
            names = ", ".join(sorted(m.name for m in matches)[:15])
            raise KeyError(f"'{name}' is ambiguous for {kind} presets. Candidates: {names}")
        raise KeyError(f"No {kind} preset named '{name}'. Use list_presets to search.")

    def list(self, kind: str, query: str = "", printer: str | None = None, include_hidden: bool = False,
             limit: int = 200) -> list[dict]:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {KINDS}")
        out = []
        q = query.lower()
        for name, pf in sorted(self.index()[kind].items()):
            if not include_hidden and not pf.instantiable:
                continue
            if q and q not in name.lower():
                continue
            if printer and kind != "machine":
                compat = self.resolve(kind, name).get("compatible_printers") or []
                if compat and printer not in compat:
                    continue
            out.append({"name": name, "source": pf.source})
            if len(out) >= limit:
                break
        return out

    # ----------------------------------------------------------------- resolving
    def _resolve_raw(self, kind: str, name: str, seen: tuple[str, ...] = ()) -> dict[str, Any]:
        if name in seen:
            raise ValueError(f"Inheritance cycle in {kind} presets: {' -> '.join(seen + (name,))}")
        pf = self.find(kind, name)
        result: dict[str, Any] = {}
        parent = pf.data.get("inherits")
        if parent:
            result = self._resolve_raw(kind, parent, seen + (name,))
        for inc in pf.data.get("include", []) or []:
            inc_data = self._resolve_raw(kind, inc, seen + (name,))
            for k, v in inc_data.items():
                result[k] = _merge_values(result.get(k), v)
        for k, v in pf.data.items():
            result[k] = _merge_values(result.get(k), v)
        return result

    def system_ancestor(self, kind: str, name: str) -> str:
        """Nearest instantiable system preset in the chain (for user presets)."""
        pf = self.find(kind, name)
        cur: PresetFile | None = pf
        while cur is not None:
            if cur.source == "system" and cur.instantiable:
                return cur.name
            parent = cur.data.get("inherits")
            cur = self.find(kind, parent) if parent else None
        return ""

    def resolve(self, kind: str, name: str) -> dict[str, Any]:
        pf = self.find(kind, name)
        cfg = self._resolve_raw(kind, pf.name)
        for k in META_KEYS:
            cfg.pop(k, None)
        cfg["name"] = pf.name
        cfg["type"] = kind
        if pf.source == "system":
            cfg["from"] = "system"
        else:
            cfg["from"] = "User"
            cfg["inherits"] = self.system_ancestor(kind, pf.name)
        return cfg

    def write_resolved(self, kind: str, name: str, out_dir: Path, overrides: dict[str, Any] | None = None) -> Path:
        cfg = self.resolve(kind, name)
        if overrides:
            for k, v in overrides.items():
                cfg[k] = coerce_like(cfg.get(k), v)
        out_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in cfg["name"])
        path = out_dir / f"{kind}_{safe}.json"
        path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return path


def coerce_like(existing: Any, value: Any) -> Any:
    """Bambu configs store everything as strings (or lists of strings). Coerce a user value
    to the same shape as the existing value."""

    def s(v: Any) -> str:
        if isinstance(v, bool):
            return "1" if v else "0"
        return str(v)

    if isinstance(value, list):
        return [s(v) for v in value]
    if isinstance(existing, list):
        n = max(1, len(existing))
        return [s(value)] * n
    return s(value)


def default_library(cfg) -> PresetLibrary:
    return PresetLibrary.discover(cfg.bambu_studio_path, cfg.bambu_data_dir, cfg.profiles_dir)


__all__ = ["PresetLibrary", "PresetFile", "coerce_like", "default_library", "KINDS"]
