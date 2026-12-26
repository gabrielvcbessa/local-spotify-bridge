"""Song and album names without the words that only tell the edition.

"Song - Remastered 2011" and "Song (Radio Edit)" become "Song". Only a whole part in brackets or after " - " can go,
and only if every word of it is about the edition. So words that name another recording (live, acoustic, remix, demo)
stay, and so does the beginning of a name, whatever it says ("Version of Me", "Remaster").

"(feat. X)" goes when every X is in the artist line, which is always shown with the title.
"""

import re
import unicodedata
from collections.abc import Iterable


_BRACKETS = re.compile(r"\s*(?:\(([^()\[\]]*)\)|\[([^()\[\]]*)\])")
_TAIL = re.compile(r"\s+[-–—]\s+((?:(?!\s[-–—]\s)[^()\[\]])*)")
_GUESTS = re.compile(r"(?:feat|ft|featuring|part|com|con|with)\b\.?\s+(.+)")
_BETWEEN_GUESTS = frozenset(("", "&", "e", "y", "and", "x", "+", "com", "feat", "with"))

_YEAR = r"(?:19|20)\d\d"
_VERSION = r"(?:version|versao|edit|edition|edicao|edicion)"
_KIND = r"(?:single|album|lp|mono|stereo|estereo|radio|sencillo)"
_REMASTER = r"(?:digital(?:ly)? )?re-?master(?:ed|ing|izado|izada|izacao|izacion)?"
_OF = r"(?:(?:do|da|de|del|para|the) )?"
_EDITION = re.compile(
    "|".join(
        (
            rf"(?:{_YEAR} )?(?:{_KIND} )?{_REMASTER}(?: {_VERSION})?(?: (?:em |en |in |de )?{_YEAR})?(?: {_VERSION})?",
            rf"{_VERSION} {_REMASTER}(?: (?:em |en |in |de )?{_YEAR})?",
            rf"(?:the )?(?:original )?(?:{_YEAR} )?{_KIND}(?: {_KIND})? {_VERSION}(?: {_YEAR})?",
            rf"{_VERSION} {_OF}(?:original )?{_KIND}",
            rf"(?:{_YEAR} )?(?:super )?deluxe(?: (?:{_VERSION}|album))?(?: {_YEAR})?",
            rf"{_VERSION} (?:super )?(?:deluxe|de luxo|de lujo)",
            rf"bonus tracks?(?: {_VERSION})?",
            r"(?:faixa|pista) (?:bonus|extra|adicional)",
        )
    )
)


def clean_title(title: str, artists: Iterable[str] = ()) -> str:
    """Never empty. A name without such words keeps every byte."""
    known = sorted({_plain(artist) for artist in artists} - {""}, key=len, reverse=True)

    def bracket(match: re.Match[str]) -> str:
        if not title[: match.start()].strip():
            return match[0]
        inside = match[1] if match[1] is not None else match[2]
        return "" if _names_only(inside, known) else _without_edition(match[0], inside)

    def tail(match: re.Match[str]) -> str:
        return _without_edition(match[0], match[1]) if match.string[: match.start()].strip() else match[0]

    cleaned = _TAIL.sub(tail, _BRACKETS.sub(bracket, title))
    return title if cleaned == title else cleaned.strip() or title


def _without_edition(part: str, inside: str) -> str:
    """The part without its pieces about the edition: "Live / Remastered 2012" keeps "Live"."""
    pieces = re.split(r"\s*[/,;]\s*", inside.strip())
    stay = [piece for piece in pieces if not _EDITION.fullmatch(_plain(piece))]
    if len(stay) == len(pieces):
        return part
    return part.replace(inside.strip(), " / ".join(stay)) if any(stay) else ""


def _names_only(inside: str, known: list[str]) -> bool:
    guests = _GUESTS.fullmatch(_plain(inside))
    if guests is None:
        return False
    rest = guests[1]
    for artist in known:
        rest = re.sub(rf"(?<!\w){re.escape(artist)}(?!\w)", ",", rest)
    return "," in rest and all(piece in _BETWEEN_GUESTS for piece in re.split(r"[\s,]+", rest))


def _plain(text: str) -> str:
    """Lower case, without accents and with single spaces."""
    letters = unicodedata.normalize("NFKD", text.casefold())
    return " ".join("".join(letter for letter in letters if not unicodedata.combining(letter)).split()).rstrip(".")
