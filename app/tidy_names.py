"""Names in capitals, written calmly. Everything else keeps every byte, and commands use the real name.

A name is cut into parts at " - ", brackets and "/". Only a part in which no word has a small letter is changed;
elsewhere only the wrong capital in "Don'T" is.
In such a part each word gets a capital, and small words such as "de" or "of" get none inside it. What stays in
capitals: the abbreviations in _KEEP, words without a vowel (TKN), words with a digit (G15), initials (R.E.M.)
and Roman numerals. So "HUMBLE." becomes "Humble.", and "DNA." stays. A whole name of one word with at most
four letters stays too, because it is often made of initials (ABBA).

The name of an artist can be stylised on purpose. One word stays as it is (ANAVITÓRIA); longer names are tidied.
"""

import re
from collections.abc import Iterable
from functools import lru_cache

from .clean_titles import clean_title


_PARTS = re.compile(r"( [-–—] |[()\[\]{}/])")
_TOKEN = re.compile(r"\S+")
_WORD = re.compile(r"[^\W_](?:[\w*]|['’&.-](?=[^\W_]))*")
_GUEST = re.compile(r"(?<!\S)(?:feat\.?|ft\.?|part\.)(?=\s)", re.IGNORECASE)
_BETWEEN_ARTISTS = re.compile(r"(\s*,\s+|\s+(?:&|\+|e|and|x)\s+)", re.IGNORECASE)
_INITIALS = re.compile(r"[^\W\d_](?:[.&][^\W\d_])+")
# "Don'T Speak", "What'S Up", "I'M Yours": a machine gave the ending of a short form its capital.
_ENDING = re.compile(r"(?:(?<=[a-zà-öø-ÿ])|(?<=\bI))(['’])(T|S|M|D|Re|Ve|Ll|RE|VE|LL)(?!\w|['’])")
_ROMAN = re.compile(r"(?=[IVX])X{0,3}(?:IX|IV|V?I{0,3})")
_VOWEL = re.compile(r"[AEIOUYÀ-ÆÈ-ÏÒ-ÖØ-Ý]")

_KEEP = frozenset(
    "MC MCS DJ DJS MTG BH SP RJ MG DF ZN ZS ZL ZO CDD BR UK USA NY NYC EP LP CD DVD TV FM AC DC OST VIP OK DNA SOS "
    "UFO CEO FBI CIA NASA USB SUV BMW GTA AK HBO EUA R&B EDM BPM IDK OMG WAP YMCA XO ILY LGBT LGBTQIA ONU UPP CEP INSS".split()
)
# Words without a vowel that are no abbreviation to be read letter by letter.
_ORDINARY = frozenset("MR MRS MS DR DRS ST SR JR HM HMM MM MMM SH SHH SHHH PSST PST BRR BRRR GRR ZZZ TCH VC TB TBM PQ BB".split())
_SMALL_PT = frozenset(
    "de da do das dos e o a os as no na nos nas em um uma num numa com por pra pro pras pros para ao aos à às ou "
    "the of and".split()
)
_SMALL_EN = frozenset("the of and a an in on at to for by or".split())
# "Do", "no" and "as" are small words in Portuguese only. One of these words tells that the part is English.
_ENGLISH = frozenset(
    "the of and you your i i'm i'll i've my is it it's we she he they this that what how who when don't can't to in "
    "on for with like want be are was not all".split()
)
# "Eu vi" is no numeral, "Parte VI" is one.
_BEFORE_VI = frozenset("eu te já ja nunca não nao que só so nem o a lhe".split())
_SHORT_NAME = 4
_CLITICS = frozenset("me te se lo la los las lhe lhes nos vos o a os as de da do".split())


@lru_cache(maxsize=2048)
def tidy_title(name: str) -> str:
    """The name of a song, an album or a playlist."""
    if len(name.split()) == 1 and len(_letters(name)) <= _SHORT_NAME:
        return name
    tidied = "".join(_tidy_part(part) if index % 2 == 0 else part for index, part in enumerate(_PARTS.split(name)))
    return _ENDING.sub(lambda ending: ending[0].lower(), tidied)


@lru_cache(maxsize=2048)
def tidy_artist(name: str) -> str:
    words = [word for word in _TOKEN.findall(name) if _letters(word)]
    return name if len(words) < 2 else tidy_title(name)


def tidy_artists(names: Iterable[str]) -> str:
    return ", ".join(tidy_artist(name) for name in names)


def shown_names(
    title: str | None, artists: Iterable[str] | None = None, *, key: str = "display_title", playlist: bool = False
) -> dict[str, str]:
    """The fields to add to a message: only names that differ from the real ones.

    Somebody chose the name of a playlist, so it keeps all its words.
    """
    fields = {}
    artists = [artist for artist in artists or [] if artist]
    if title:
        shown = tidy_title(title if playlist else clean_title(title, artists))
        if shown != title:
            fields[key] = shown
    if tidy_artists(artists) != ", ".join(artists):
        fields["display_artist"] = tidy_artists(artists)
    return fields


def _letters(text: str) -> str:
    return "".join(letter for letter in text if letter.lower() != letter.upper())


def _tidy_part(part: str) -> str:
    guest = _GUEST.search(part)
    song, names = (part[: guest.start()], part[guest.end() :]) if guest else (part, "")
    letters = _letters(song + names)
    if len(letters) < 2 or letters != letters.upper():
        return part
    if guest is None:
        return _tidy_words(song)
    pieces = _BETWEEN_ARTISTS.split(names)
    names = "".join(piece.lower() if index % 2 else _tidy_guest(piece) for index, piece in enumerate(pieces))
    return _tidy_words(song) + guest[0].lower() + names


def _tidy_guest(name: str) -> str:
    return name if len(name.split()) < 2 else _tidy_words(name)


def _tidy_words(text: str) -> str:
    words = list(_WORD.finditer(text))
    plain = [word[0].lower().replace("’", "'") for word in words]
    small = _SMALL_EN if _ENGLISH.intersection(plain) else _SMALL_PT
    result, end = [], 0
    for index, word in enumerate(words):
        between = text[end : word.start()]
        starts = index == 0 or any(sign in between for sign in ".!?:")
        inside = not starts and index < len(words) - 1
        after = plain[index - 1] if index else None
        if plain[index] in plain[index + 1 : index + 2] or plain[index] == after:
            inside = False  # "Na Na Na" is no "in the".
        result += [between, _tidy_word(word[0], small if inside else (), after=after, last=index == len(words) - 1)]
        end = word.end()
        if text[word.start() - 1 : word.start()] in ("$", "@") or text[end : end + 1] in ("$", "@"):
            result[-1] = word[0]  # A$AP
    return "".join(result) + text[end:]


def _tidy_word(word: str, small: Iterable[str], *, after: str | None, last: bool) -> str:
    if any(letter.isdigit() for letter in word) or word in _KEEP or _INITIALS.fullmatch(word):
        return word
    if _ROMAN.fullmatch(word) and (word != "VI" or (last and after is not None and after not in _BEFORE_VI)):
        return word
    if len(word) > 1 and word.isalpha() and not _VOWEL.search(word) and word not in _ORDINARY and word.isascii():
        return word
    if word.lower() in small:
        return word.lower()
    first, *others = word.split("-")
    return "-".join(
        [_capital(first), *(piece.lower() if piece.lower() in _CLITICS else _capital(piece) for piece in others)]
    )


def _capital(word: str) -> str:
    """With the apostrophe in mind: D'Água, Don't, Rock'n'Roll."""
    pieces = re.split(r"(['’])", word)
    for index in range(0, len(pieces), 2):
        before = pieces[index - 2] if index else None
        name = before in ("D", "L", "O", "n") and len(pieces[index]) > 2 and pieces[index] != "CLOCK"
        lower = pieces[index].lower()
        pieces[index] = lower[:1].upper() + lower[1:] if before is None or name else lower
    return "".join(pieces)
