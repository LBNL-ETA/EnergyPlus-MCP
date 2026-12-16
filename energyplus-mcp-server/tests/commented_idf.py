"""A small eppy stand-in that reads field names from an IDF's own ``!-`` comments.

EnergyPlus's example files label every field, so a test can work on a real
model's structure without the Energy+.idd. Field names are made the way eppy
makes them (``eppy.bunchhelpers.makefieldname``), with units dropped.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

from eppy.bunchhelpers import makefieldname


class CommentedObject:
    def __init__(self, key: str, names: List[str], values: List[str]):
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "fieldnames", ["key", *names])
        object.__setattr__(self, "fieldvalues", [key, *values])

    def __getattr__(self, name: str) -> Any:
        names = object.__getattribute__(self, "fieldnames")
        if name in names:
            index = names.index(name)
            values = object.__getattribute__(self, "fieldvalues")
            return values[index] if index < len(values) else ""
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        names = self.fieldnames
        if name not in names:
            names.append(name)
        index = names.index(name)
        while len(self.fieldvalues) <= index:
            self.fieldvalues.append("")
        self.fieldvalues[index] = value

    def __repr__(self) -> str:
        return f"{self.key}({self.fieldvalues[1] if len(self.fieldvalues) > 1 else ''})"


class CommentedIDF:
    def __init__(self, path: str | Path):
        self.idfobjects: Dict[str, List[CommentedObject]] = {}
        self.saved_to = None
        for key, names, values in _parse(Path(path).read_text(encoding="utf-8", errors="replace")):
            self.idfobjects.setdefault(key.upper(), []).append(CommentedObject(key, names, values))

    def removeidfobject(self, obj: CommentedObject) -> None:
        self.idfobjects[obj.key.upper()].remove(obj)

    def newidfobject(self, key: str, **fields: Any) -> CommentedObject:
        obj = CommentedObject(_canonical_key(self, key), list(fields), [str(v) for v in fields.values()])
        self.idfobjects.setdefault(key.upper(), []).append(obj)
        return obj

    def save(self, path: str | Path) -> None:
        self.saved_to = str(path)
        Path(path).write_text(self.idfstr(), encoding="utf-8")

    def idfstr(self) -> str:
        out = []
        for objects in self.idfobjects.values():
            for obj in objects:
                values = [str(v) for v in obj.fieldvalues[1:]]
                lines = [f"  {obj.key},"]
                for index, value in enumerate(values):
                    end = ";" if index == len(values) - 1 else ","
                    lines.append(f"    {value}{end}  !- {obj.fieldnames[index + 1].replace('_', ' ')}")
                if not values:
                    lines[0] = f"  {obj.key};"
                out.append("\n".join(lines))
        return "\n\n".join(out) + "\n"

    def count(self, key: str) -> int:
        return len(self.idfobjects.get(key.upper(), []))

    def get(self, key: str, name: str) -> CommentedObject | None:
        for obj in self.idfobjects.get(key.upper(), []):
            if len(obj.fieldvalues) > 1 and str(obj.fieldvalues[1]).upper() == name.upper():
                return obj
        return None


_KNOWN_CASE = {"ZONEHVAC:IDEALLOADSAIRSYSTEM": "ZoneHVAC:IdealLoadsAirSystem",
               "ZONEHVAC:EQUIPMENTLIST": "ZoneHVAC:EquipmentList",
               "ZONEHVAC:EQUIPMENTCONNECTIONS": "ZoneHVAC:EquipmentConnections"}


def _canonical_key(idf: CommentedIDF, key: str) -> str:
    existing = idf.idfobjects.get(key.upper())
    if existing:
        return existing[0].key
    return _KNOWN_CASE.get(key.upper(), key)


def _field_name(comment: str, index: int) -> str:
    label = re.sub(r"\{.*?\}", "", comment).strip()
    return makefieldname(label).strip("_") if label else f"Field_{index}"


def _parse(text: str):
    key = None
    names: List[str] = []
    values: List[str] = []
    for raw in text.splitlines():
        code, _, comment = raw.partition("!")
        comment = comment[1:].strip() if comment.startswith("-") else ""
        code = code.strip()
        if not code:
            continue
        tokens = re.split(r"([,;])", code)
        pieces = []
        for i in range(0, len(tokens) - 1, 2):
            pieces.append((tokens[i].strip(), tokens[i + 1]))
        if len(tokens) % 2 == 1 and tokens[-1].strip():
            pieces.append((tokens[-1].strip(), ""))
        for value, separator in pieces:
            if key is None:
                key = value
                names, values = [], []
            else:
                values.append(value)
                names.append(_field_name(comment, len(values)) if len(pieces) == 1 else f"Field_{len(values)}")
            if separator == ";":
                yield key, names, values
                key = None
