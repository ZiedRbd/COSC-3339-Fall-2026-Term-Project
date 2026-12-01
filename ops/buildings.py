"""Finding a campus building from what somebody typed."""
import re
import unicodedata
from collections.abc import Iterable

from .json_settings import SETTINGS
from .models import Building

# Words that only say where inside a building something is. Typed text may
# carry these around a building's name and still be about that building.
DETAIL_WORDS = set(SETTINGS["building_search"]["words_that_describe_a_place_inside_a_building"])


def normalize(text: str | None) -> str:
    """
    Lower case, no accents, no punctuation, single spaces, so that two
    spellings of one name compare equal.
    "Jacques Dujarié Hall" becomes "jacques dujarie hall".
    """
    # Split every accented letter into the plain letter and its accent mark, then drop the marks
    text = unicodedata.normalize("NFKD", (text or "").casefold())
    text = "".join(character for character in text if not unicodedata.combining(character))
    # Anything that is not a letter or a digit, in any alphabet, becomes one space
    return re.sub(r"[\W_]+", " ", text).strip()


def names_of(building: Building) -> list[str]:
    """The building's name and each of its short names, normalized."""
    names = [building.name] + (building.aliases or "").split(",")
    return [name for name in (normalize(raw_name) for raw_name in names) if name]


def matches(query: str | None, building: Building) -> bool:
    """
    True when every typed word is the beginning of a word in the
    building's name, or in one of its short names. "nat sci" fits Natural
    Sciences Center, and "lbj" fits Lady Bird Johnson Hall through its
    short name.
    """
    typed = normalize(query).split()
    return any(
        all(any(word.startswith(part) for word in name.split()) for part in typed)
        for name in names_of(building)
    )


def closeness(query: str | None, building: Building) -> int:
    """
    How well a building fits what was typed: 0 when the text is exactly
    its name or one of its short names, 1 when a name begins with the
    text, 2 when the text is only found further inside a name.
    """
    typed = normalize(query)
    names = names_of(building)
    if typed in names:
        return 0
    if any(name.startswith(typed) for name in names):
        return 1
    return 2


def search(query: str | None, buildings: Iterable[Building]) -> list[Building]:
    """
    For a search box, where a person picks from what is offered: the
    buildings that match what was typed, closest first. An exact name,
    then names that begin with the text, then the rest, alphabetical
    inside each group. Nothing typed offers every building.
    """
    matching = [building for building in buildings if matches(query, building)]
    return sorted(matching, key=lambda building: (closeness(query, building), normalize(building.name)))


def _is_detail(word: str) -> bool:
    """A word that says where inside a building: "lobby", "3rd", "214", or a wing's letter."""
    return word in DETAIL_WORDS or len(word) == 1 or any(character.isdigit() for character in word)


def _without(words: list[str], name_words: list[str]) -> list[str]:
    """The words left once every run of name_words is taken out of words."""
    words_left, position, length = [], 0, len(name_words)
    while position < len(words):
        if words[position:position + length] == name_words:
            position += length
        else:
            words_left.append(words[position])
            position += 1
    return words_left


def name_found_in(typed_words: list[str], building: Building) -> str | None:
    """
    The longest of the building's names that the typed words spell out in
    full, when everything else typed only says where inside it. None when
    the text is not clearly about this building. "Moody 214" names Moody
    Hall through its short name; "Main St entrance" names nothing, because
    "st" is not a place inside a building.
    """
    longest = None
    for name in names_of(building):
        words_left = _without(typed_words, name.split())
        if len(words_left) < len(typed_words) and all(_is_detail(word) for word in words_left):
            if longest is None or len(name) > len(longest):
                longest = name
    return longest


def best_match(text: str | None, buildings: Iterable[Building]) -> Building | None:
    """
    The one building a piece of free text is clearly about, or None. With
    nobody there to confirm, it has to be sure: a wrong building on a
    ticket is worse than none. So the text must spell out a whole name or
    short name of the building, and nothing else but words for a place
    inside it. The beginning of a word, which is enough for a search box,
    is not enough here.

    When the text names two buildings it is about neither, unless one name
    sits inside the other, as "Moreau" does inside "Moreau Casitas": then
    it is about the longer one.
    """
    typed_words = normalize(text).split()
    if not typed_words:
        return None
    # Each building the text names, with the name it was found by. The one-item list is a way
    # to call name_found_in once for a building and use its answer twice.
    named_buildings = [(building, name) for building in buildings
                       for name in [name_found_in(typed_words, building)] if name is not None]
    if not named_buildings:
        return None
    best, best_name = max(named_buildings, key=lambda pair: len(pair[1]))
    for building, name in named_buildings:
        if building is best:
            continue
        if name == best_name or f" {name} " not in f" {best_name} ":
            return None
    return best
