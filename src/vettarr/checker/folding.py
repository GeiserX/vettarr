"""One way to compare words, whatever script they are written in.

``fold`` is for the terms a rule lists, ``normalise`` for titles.
"""

from __future__ import annotations

import re
import unicodedata

# Latin letters past a-z that no accent makes (ø, ß, ı, ...), for a regex class.
LATIN = "\u00df-\u02af\u1e00-\u1eff\u2c60-\u2c7f\ua720-\ua7ff\ufb00-\ufb06"
_LATIN_LETTER = re.compile(f"[a-z{LATIN}]")
_GREEK_LETTER = re.compile("[\u0370-\u03ff\u1f00-\u1fff]")
_WIDTH_FORMS = re.compile("[\uff00-\uffef]+")
# They pick a glyph, never another letter.
_VARIATION_SELECTORS = re.compile("[\ufe00-\ufe0f\U000e0100-\U000e01ef]")


def fold(text: object, keep: str = "") -> str:
    """Lowercase, punctuation as spaces, single-spaced; letters and numbers of every script stay.

    An accent on a Latin or Greek letter is dropped. In any other script a
    mark makes another letter or carries a vowel (й, が, की), so it stays.
    ``keep`` names punctuation to leave in.
    """
    t = _VARIATION_SELECTORS.sub("", str(text))
    t = _WIDTH_FORMS.sub(lambda m: unicodedata.normalize("NFKC", m[0]), t)
    out: list[str] = []
    marks_stay = False
    # "ς" is how "σ" is written at the end of a word.
    for c in unicodedata.normalize("NFD", t.lower().replace("ς", "σ")):
        kind = unicodedata.category(c)
        if kind[0] == "M":
            if marks_stay:
                out.append(c)
            elif kind != "Mn":
                out.append(" ")
            continue
        # U+02B0 to U+02FF are apostrophe-like signs, letters only by category.
        stays = c in keep or (kind[0] in "LN" and not "\u02b0" <= c <= "\u02ff")
        out.append(c if stays else " ")
        marks_stay = stays and kind[0] == "L" and not (_LATIN_LETTER.match(c) or _GREEK_LETTER.match(c))
    return " ".join(unicodedata.normalize("NFC", "".join(out)).split())


def normalise(text: str | None) -> str:
    """A title as it is compared: ``fold``, down to a-z and 0-9 when no other script is in it.

    The similarity threshold is calibrated on Latin titles read that way, so
    they keep it. "" means there is nothing to compare, never a match.
    """
    t = fold(text or "")
    if any((c.isalpha() or c.isdecimal()) and c >= "\u0370" and not _LATIN_LETTER.match(c) for c in t):
        return t
    return " ".join(re.sub(r"[^a-z0-9]", " ", t).split())


def beyond_latin(folded: str) -> str:
    """The part of a folded title that is not Latin letters or digits."""
    return " ".join(re.sub(f"[a-z0-9{LATIN}]", " ", folded).split())


def _script(c: str) -> str:
    """The script of one letter. Japanese mixes three and Chinese is one of them, so those are one."""
    script = unicodedata.name(c, "?").split()[0].split("-")[0]
    return "CJK" if script in ("HIRAGANA", "KATAKANA") else script


def by_script(folded: str) -> dict[str, str]:
    """A folded title, one entry per script. The digits 0-9 are in the "LATIN" one."""
    parts: dict[str, str] = {}
    for c in beyond_latin(folded).replace(" ", ""):
        parts[_script(c)] = parts.get(_script(c), "") + c
    latin = " ".join(re.sub(f"[^a-z0-9{LATIN}]", " ", folded).split())
    return {**parts, "LATIN": latin} if latin else parts


# Written without spaces between words. Japanese and Chinese are both "CJK" here.
_NO_SPACES = {"CJK", "THAI", "LAO", "KHMER", "MYANMAR"}


def holds_title(longer: str, title: str) -> bool:
    """Whether one normalised title stands inside another as whole words, or as is in a script without spaces."""
    if _NO_SPACES & set(by_script(title)):
        return title.replace(" ", "") in longer.replace(" ", "")
    return f" {title} " in f" {longer} "


def only_scripts_of(folded: str, others: list[str], *, keep_latin: bool = False) -> str:
    """A folded title without its words in a script none of the others has: nothing there can agree or disagree."""
    def written(c: str) -> bool:  # A vowel sign goes with its letter. A number belongs to no script.
        return unicodedata.category(c)[0] in "LM"

    known = {_script(c) for other in others for c in other if written(c)} | ({"LATIN"} if keep_latin else set())
    return " ".join("".join(c if not written(c) or _script(c) in known else " " for c in folded).split())


def written_names(title: str | None, original: str | None) -> list[str]:
    """The ways a post may write a record's name: either title, or both side by side.

    Both only when another script is in one of them: "Lumo (架空の灯台)" is how
    such a film is posted, while two Latin titles in a row name nothing.
    """
    names = [name for name in (title, original) if normalise(name)]
    if len(names) == 2 and normalise(title) != normalise(original) and any(beyond_latin(normalise(n)) for n in names):
        names += [f"{title} {original}", f"{original} {title}"]
    return names
