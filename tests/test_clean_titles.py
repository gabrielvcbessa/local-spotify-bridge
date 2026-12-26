import pytest

from app.clean_titles import clean_title


ARTISTS = ["Ana Sol", "Davi Luz", "Mar, Vento & Fogo", "Zé"]


@pytest.mark.parametrize(
    "part",
    [
        "Remaster",
        "Remastered",
        "REMASTERED 2011",
        "2011 Remaster",
        "2011 Digital Remaster",
        "2015 Remastered Version",
        "Remastered in 2009",
        "Remasterizado",
        "Remasterizado em 2010",
        "Versão Remasterizada",
        "Versión Remasterizada 2012",
        "Single Version",
        "Single Edit",
        "Album Version",
        "Original Album Version",
        "Mono Version",
        "Stereo Version",
        "Remastered 2009 / Mono Version",
        "Radio Edit",
        "Radio Version",
        "Versão Single",
        "Versão do Álbum",
        "Versão Rádio",
        "Versión del Álbum",
        "Versión de Radio",
        "Edición de Lujo",
        "Edição Deluxe",
        "Edição de Luxo",
        "Deluxe",
        "Deluxe Edition",
        "Super Deluxe",
        "Deluxe Edition, Remastered 2011",
        "Bonus Track",
        "Faixa Bônus",
        "Pista adicional",
    ],
)
def test_the_edition_goes(part):
    for title in (f"Canto do Mar - {part}", f"Canto do Mar ({part})", f"Canto do Mar [{part}]", f"Canto do Mar – {part}"):
        assert clean_title(title) == "Canto do Mar"
    assert clean_title(f"Canto do Mar ({part}) - Ao Vivo") == "Canto do Mar - Ao Vivo"
    assert clean_title(part) == part


@pytest.mark.parametrize(
    "title, clean",
    [
        ("Canto do Mar (feat. Davi Luz) - Ao Vivo", "Canto do Mar - Ao Vivo"),
        ("Canto do Mar (ft. DAVI LUZ)", "Canto do Mar"),
        ("Canto do Mar (com Davi Luz e Zé)", "Canto do Mar"),
        ("Canto do Mar (with Ze) [Radio Edit]", "Canto do Mar"),
        ("Canto do Mar (feat. Davi Luz, Zé & Ana Sol)", "Canto do Mar"),
        ("Canto do Mar (feat. Mar, Vento & Fogo)", "Canto do Mar"),
        ("Canto do Mar (feat. Davi Luz) [Remix]", "Canto do Mar [Remix]"),
        ("Canto do Mar - Ao Vivo / Remastered 2012", "Canto do Mar - Ao Vivo"),
        ("Canto do Mar - Live - 2012 Remaster", "Canto do Mar - Live"),
        ("Canto do Mar (Live, Remastered)", "Canto do Mar (Live)"),
    ],
)
def test_the_rest_stays(title, clean):
    assert clean_title(title, ARTISTS) == clean


@pytest.mark.parametrize(
    "title",
    [
        "Version of Me",
        "Live and Let Die",
        "Remaster",
        "Radio Edit",
        "(Remastered)",
        "(Deluxe) Canto",
        "Deluxe - Remix",
        "Canto do Mar (feat. Outra Pessoa)",
        "Canto do Mar (feat. Davi Luz & Outra Pessoa)",
        "Canto do Mar (feat. Davi Luzes)",
        "Canto do Mar (com Você)",
        "Canto do Mar (With You)",
        "Canto do Mar - Ao Vivo",
        "Canto do Mar - Live Version",
        "Canto do Mar (Acústico)",
        "Canto do Mar - Acoustic Version",
        "Canto do Mar - Remix",
        "Canto do Mar - Radio Remix",
        "Canto do Mar (Instrumental)",
        "Canto do Mar - Demo",
        "Canto do Mar - Sped Up",
        "Canto do Mar - Version 2",
        "Canto do Mar - 2011",
        "Canto do Mar (Versão Brasileira)",
        "Canto do Mar (Taylor's Version)",
        "Canto  do Mar  (Ao Vivo) ",
        "Guarda-Chuva / Radio Edit",
        "",
        "()",
        " - ",
    ],
)
def test_other_names_keep_every_byte(title):
    assert clean_title(title, ARTISTS) == title


def test_an_artist_with_signs_in_the_name():
    assert clean_title("Canto (feat. A$AP (X))", ["A$AP (X)"]) == "Canto (feat. A$AP (X))"
    assert clean_title("Canto (feat. P!nk)", ["P!nk"]) == "Canto"
