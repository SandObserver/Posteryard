import pytest

from posteryard.titles import plain, preview_name, slug


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Amélie", "AMELIE"),
        ("Straße", "STRASSE"),
        ("Küçük Gelin", "kucuk gelin"),
        ("Spider-Man: No Way Home", "spidermannowayhome"),
    ],
)
def test_titles_that_differ_only_in_case_accents_or_marks_are_plain_equal(first: str, second: str) -> None:
    assert plain(first) == plain(second)


def test_different_titles_stay_different() -> None:
    assert plain("Dune") != plain("Dunes")
    assert plain("1984") == "1984"


def test_slug_keeps_letters_and_digits_up_to_the_length() -> None:
    assert slug("The Office (US): Season 2", 60) == "the-office-us-season-2"
    assert slug("A Very Long Title", 6) == "a-very"
    assert slug("!!!", 10) == ""


def test_preview_name_adds_the_title_when_it_has_letters_or_digits() -> None:
    assert preview_name("5646", "poster", "The Office (US): Season 2") == "5646-poster-the-office-us-season-2.jpg"
    assert preview_name("7", "art", "x" * 59 + " y") == f"7-art-{'x' * 59}.jpg"
    assert preview_name("7", "thumb", "千と千尋の神隠し") == "7-thumb.jpg"
