import json

import pytest

from app.art import ArtOptions
from app.knob import knob_snapshot
from app.knob_mqtt import library_item_payload
from app.library_payloads import build_library_page_payload
from app.models import CompactLibraryItem, PlaybackSnapshot
from app.mqtt_contract import mqtt_control_state_payload
from app.tidy_names import shown_names, tidy_artist, tidy_artists, tidy_title


@pytest.mark.parametrize(
    "name, shown",
    [
        ("TUDO DE BOM", "Tudo de Bom"),
        ("A NOITE E O DIA", "A Noite e o Dia"),
        ("TÁ TUDO BEM PRA VOCÊ", "Tá Tudo Bem pra Você"),
        ("É O AMOR", "É o Amor"),
        ("COPO D'ÁGUA", "Copo D'Água"),
        ("COPO D’ÁGUA", "Copo D’Água"),
        ("CORAÇÃO NÃO É TÃO SIMPLES", "Coração Não É Tão Simples"),
        ("LADO A", "Lado A"),
        ("DEIXA-ME IR NA SEGUNDA-FEIRA CEDO", "Deixa-me Ir na Segunda-Feira Cedo"),
        ("EU VI", "Eu Vi"),
        ("EU VI VOCÊ", "Eu Vi Você"),
        ("CAPÍTULO VI", "Capítulo VI"),
        ("PARTE III", "Parte III"),
        ("VOLUME MIL", "Volume Mil"),
        # Funk
        ("MTG QUEM NÃO QUER SOU EU", "MTG Quem Não Quer Sou Eu"),
        ("SET DO DJ 2F DE BH", "Set do DJ 2F de BH"),
        ("BAILE DO G15 150BPM (ZN SP)", "Baile do G15 150BPM (ZN SP)"),
        ("VAI NO RJ / VOLTA PRA SP", "Vai no RJ / Volta pra SP"),
        ("NOITE LOUCA FEAT. MC HARIEL & ANITTA", "Noite Louca feat. MC Hariel & ANITTA"),
        ("NOITE LOUCA (feat. ANAVITÓRIA)", "Noite Louca (feat. ANAVITÓRIA)"),
        ("NOITE (PART. MC DA PRAIA E IZA)", "Noite (part. MC da Praia e IZA)"),
        # Only the part that shouts
        ("Noite Calma - AO VIVO", "Noite Calma - Ao Vivo"),
        ("NOITE CALMA (Ao Vivo)", "Noite Calma (Ao Vivo)"),
        ("Noite Calma [AO VIVO EM SP]", "Noite Calma [Ao Vivo em SP]"),
        # One word
        ("HUMBLE.", "Humble."),
        ("DNA.", "DNA."),
        ("LOYALTY. FEAT. RIHANNA.", "Loyalty. feat. RIHANNA."),
        ("SAUDADE", "Saudade"),
        ("TKN", "TKN"),
        ("NA NA NA", "Na Na Na"),
        ("VEM NO NA NA NA COMIGO", "Vem no Na Na Na Comigo"),
        # English
        ("THE END OF THE ROAD", "The End of the Road"),
        ("WHAT DO YOU WAIT FOR", "What Do You Wait For"),
        ("I DON'T CARE", "I Don't Care"),
        ("ROCK'N'ROLL ALL NIGHT", "Rock'n'Roll All Night"),
        ("R&B NIGHTS: THE BEST", "R&B Nights: The Best"),
        ("LOSING MY R.E.M. SLEEP", "Losing My R.E.M. Sleep"),
        ("F**K IT", "F**k It"),
    ],
)
def test_names_that_shout(name, shown):
    assert tidy_title(name) == shown
    assert tidy_title(shown) == shown


@pytest.mark.parametrize(
    "name",
    [
        "Tudo de Bom",
        "tudo de bom",
        "Set do DJ JAPA NK",
        "Noite  Calma  (Ao Vivo) ",
        "Ela Disse - EP",
        "Brasil (BR)",
        "iPhone",
        "A",
        "ABBA",
        "ABBA!",
        "X",
        "1406",
        "24/7",
        "AC/DC",
        "R.E.M.",
        "S.O.S",
        "IV",
        "",
        "...",
        "夜に駆ける",
    ],
)
def test_other_names_keep_every_byte(name):
    assert tidy_title(name) == name


@pytest.mark.parametrize(
    "name, shown",
    [
        ("ANAVITÓRIA", "ANAVITÓRIA"),
        ("IZA", "IZA"),
        ("AC/DC", "AC/DC"),
        ("JAY-Z", "JAY-Z"),
        ("MC HARIEL", "MC Hariel"),
        ("MC KEVIN O CHRIS", "MC Kevin o Chris"),
        ("OS PARALAMAS DO SUCESSO", "Os Paralamas do Sucesso"),
        ("DJ GBR", "DJ GBR"),
        ("A$AP ROCKY", "A$AP Rocky"),
        ("Marisa Monte", "Marisa Monte"),
    ],
)
def test_artists(name, shown):
    assert tidy_artist(name) == shown


def test_only_names_that_differ_are_sent():
    assert shown_names("Tudo", ["IZA"]) == {}
    assert shown_names(None, None) == {}
    assert shown_names("NOITE", ["IZA", "MC HARIEL"]) == {"display_title": "Noite", "display_artist": "IZA, MC Hariel"}
    assert tidy_artists(["IZA", "Tim Maia"]) == "IZA, Tim Maia"


# In the messages


LOUD = {"title": "TUDO DE BOM", "artists": ["MC HARIEL", "IZA"]}
TIDY = {"display_title": "Tudo de Bom", "display_artist": "MC Hariel, IZA"}


def messages(title, artists, playlist):
    near = {"id": "n", "uri": "spotify:track:n", "title": title, "artists": artists, "artist_text": ", ".join(artists)}
    state = PlaybackSnapshot(
        is_playing=True,
        item_id="a",
        item_uri="spotify:track:a",
        title=title,
        artists=artists,
        next_track=near,
        previous_track=dict(near),
        raw={"context": {"type": "playlist", "uri": "spotify:playlist:p"}},
    )
    snapshot = knob_snapshot(
        version=1, state=state, base_url="http://bridge", spotify_configured=True, art_options=ArtOptions(), context_name=playlist
    )
    return snapshot, mqtt_control_state_payload(1, state, context_name=playlist)


def shown(item):
    return {key: value for key, value in item.items() if key in ("display_title", "display_artist")}


def test_the_state_has_both_names():
    snapshot, control = messages(**LOUD, playlist="FUNK DO RJ")
    for item in (snapshot["track"], snapshot["next_track"], snapshot["previous_track"], control):
        assert (item["title"], item["artist_text"], shown(item)) == ("TUDO DE BOM", "MC HARIEL, IZA", TIDY)
        # Older firmware finds the fields by their name, so new ones come last.
        assert list(item).index("display_title") > list(item).index("artist_text")
    for context in (snapshot["context"], control["context"]):
        assert (context["display_name"], shown(context)) == ("FUNK DO RJ", {"display_title": "Funk do RJ"})


def test_calm_names_add_nothing_to_the_state():
    snapshot, control = messages("Tudo de Bom", ["IZA"], "Funk do RJ")
    for item in (snapshot["track"], snapshot["next_track"], snapshot["previous_track"], control, snapshot["context"], control["context"]):
        assert shown(item) == {}


def test_lists_have_both_names():
    playlist = library_item_payload(CompactLibraryItem(id="p", title="FUNK DO RJ", subtitle="SOME ONE", track_count=3), 0)
    assert (playlist["title"], playlist["display_name"], "display_artist" in playlist) == ("FUNK DO RJ", "Funk do RJ", False)
    song = library_item_payload(CompactLibraryItem(title="TUDO DE BOM", subtitle="MC HARIEL, IZA", duration_ms=1), 0)
    assert (song["title"], song["subtitle"]) == ("TUDO DE BOM", "MC HARIEL, IZA")
    assert (song["display_name"], song["display_artist"]) == ("Tudo de Bom", "MC Hariel, IZA")
    assert "display_name" not in library_item_payload(CompactLibraryItem(title="Funk do RJ"), 0)


def test_songs_and_albums_lose_the_edition_and_playlists_keep_their_words():
    song = library_item_payload(CompactLibraryItem(title="Canto (feat. Davi) - 2011 Remaster", subtitle="Ana, Davi", duration_ms=1), 0)
    assert (song["title"], song["display_name"]) == ("Canto (feat. Davi) - 2011 Remaster", "Canto")
    assert "display_name" not in library_item_payload(CompactLibraryItem(title="Rock (Deluxe)"), 0)
    snapshot, control = messages("CANTO DO MAR - RADIO EDIT", ["Ana"], "Rock (Deluxe)")
    assert snapshot["track"]["display_title"] == control["display_title"] == "Canto do Mar"
    assert shown(snapshot["context"]) == shown(control["context"]) == {}
    album = PlaybackSnapshot(album="Mar (Deluxe Edition)", raw={"context": {"type": "album", "uri": "spotify:album:a"}})
    assert mqtt_control_state_payload(1, album)["context"]["display_title"] == "Mar"


async def test_a_page_of_a_playlist_names_it_in_both_ways():
    class Client:
        async def playlist_name(self, _playlist_id):
            return "FUNK DO RJ"

        async def playlist_tracks(self, _playlist_id, **_options):
            return {"items": [], "limit": 3, "offset": 0, "total": 0}

    page = await build_library_page_payload(
        Client(), request_id=None, page=0, kind="playlist_tracks", offset=0, limit=3, parent_uri="spotify:playlist:p"
    )
    for place in (page, page["parent"]):
        assert (place["title"], place["display_name"]) == ("FUNK DO RJ", "Funk do RJ")


def test_the_longest_names_fit_the_packet_of_the_knob():
    """The older firmware takes 12 KiB. Accents become six bytes each."""
    snapshot, control = messages("CORAÇÃO À ÉPOCA DE VERÃO " * 8, ["MC JOÃO DA CONCEIÇÃO"] * 5, "SERTÃO É PAIXÃO " * 7)
    assert max(len(json.dumps(message)) for message in (snapshot, control)) < 12 * 1024


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Don'T Speak", "Don't Speak"),
        ("What'S Up", "What's Up"),
        ("I'M Yours", "I'm Yours"),
        ("We’Re Here - They'Ll Know", "We’re Here - They'll Know"),
        ("Sweet Child O' Mine", "Sweet Child O' Mine"),
        ("Rock'N'Road Acústico", "Rock'N'Road Acústico"),
        ("Copo D'Água", "Copo D'Água"),
        ("Rapper'S Delight", "Rapper's Delight"),
        ("O'Shea", "O'Shea"),
        ("DON'T Speak", "DON'T Speak"),
    ],
)
def test_wrong_capital_after_an_apostrophe(name, shown):
    assert tidy_title(name) == shown
