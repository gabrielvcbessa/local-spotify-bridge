"""Short speaker names for a small display. The real name stays what everything else works with."""

import re
from collections.abc import Mapping
from typing import Any


_SERIAL = re.compile(r"(?:\s+(?:\d{5,}|\([^\s()]+\)|\[[^\s\[\]]+\]))+$")
_OWNER_FIRST = re.compile(r"^[^'’]*(?:['’]s|s['’])\s+(?=\S)", re.IGNORECASE)
_OWNER_LAST = re.compile(r"^(.*?\S)\s+d(?:e|o|a|os|as)\s+\S.*$", re.IGNORECASE)
# "Sala de Estar" is a room, but "iPhone de Someone" has an owner. So only personal devices lose the end.
_PERSONAL_DEVICE = re.compile(
    r"\d|\b(?:iphone|ipad|ipod|macbook|imac|mac|galaxy|pixel|xperia|redmi|xiaomi|motorola|moto|android|phone|"
    r"smartphone|telefone|celular|tablet|notebook|laptop|computador|computer|desktop|pc)\b",
    re.IGNORECASE,
)


def shorten(name: str) -> str:
    """Without the owner and the serial number. Gives the full name when nothing else is left."""
    full = name.strip()
    short = _SERIAL.sub("", full)
    short = _OWNER_FIRST.sub("", short)
    owned = _OWNER_LAST.match(short)
    if owned and _PERSONAL_DEVICE.search(owned[1]):
        short = owned[1]
    return short.strip() or full


def display_names(devices: list[dict[str, Any]], chosen: Mapping[str, str]) -> list[str | None]:
    """One name for each device. `chosen` maps a device id or name, in casefold, to the name to show."""
    names, possible = [], []
    for device in devices:
        name = device.get("name") if isinstance(device.get("name"), str) else None
        keys = [key.strip().casefold() for key in (device.get("id"), name) if isinstance(key, str)]
        own = next((chosen[key] for key in keys if key in chosen), None)
        names.append(own or (shorten(name) if name else name))
        possible.append({own.casefold()} if own else {text.strip().casefold() for text in (name, names[-1]) if text})
    result = list(names)
    for index, device in enumerate(devices):
        others = set().union(*possible[:index], *possible[index + 1 :])
        # With two possible names this one was shortened.
        if len(possible[index]) > 1 and names[index].casefold() in others:
            result[index] = device["name"].strip()
    return result
