"""Short speaker names for a small display. The real name stays what everything else works with."""

import re
from collections.abc import Mapping
from typing import Any


_SERIAL = re.compile(r"(?:\s+(?:\d{5,}|\([^\s()]+\)|\[[^\s\[\]]+\]))+$")
_OWNER_FIRST = re.compile(r"^[^'’]*(?:['’]s|s['’])\s+(?=\S)", re.IGNORECASE)
_OWNER_LAST = re.compile(r"(?<=\S)\s+de\s+(\S+(?:\s+\S+){0,3})$")
# "Sala de Estar" is a room and has no owner.
_NOT_OWNERS = frozenset(
    "banho campo casal cima baixo dentro entrada estar estudo estudos fora hóspedes hospedes jantar jogos leitura "
    "música musica praia reunião reuniao reuniões reunioes serviço servico som teste trabalho tv vidro visitas".split()
)


def shorten(name: str) -> str:
    """Without the owner and the serial number. Gives the full name when nothing else is left."""
    full = name.strip()
    short = _SERIAL.sub("", full)
    short = _OWNER_FIRST.sub("", short)
    owner = _OWNER_LAST.search(short)
    if owner and _is_owner(owner[1]):
        short = short[: owner.start()]
    return short.strip() or full


def _is_owner(text: str) -> bool:
    words = text.split()
    return (
        words[0][0].isupper()
        and words[0].casefold() not in _NOT_OWNERS
        and all(word[0].isupper() or word in ("da", "das", "de", "do", "dos", "e") for word in words)
    )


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
