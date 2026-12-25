"""Catalogue lookup for books, audiobooks and comics.

There is no parental guide for books, so the signals a policy reads about a
book come from the record a catalogue already carries: its subjects, language,
publisher and page count. Open Library first, Google Books as a second
opinion. Open Library is keyless. Google Books takes an optional key, because
keyless requests share one daily quota that stays exhausted.

No confident match, or a catalogue that will not answer, ends in an
unmatched verdict, and the policy treats the book signals as missing. Which
subjects matter is the operator's policy (`book.subject` rules), never this
module's.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher

from vettarr.config.schema import ReleaseWords

log = logging.getLogger(__name__)

_OPENLIBRARY_URL = "https://openlibrary.org/search.json"
_GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"

_USER_AGENT = "vettarr/1.0 (+https://github.com/GeiserX/vettarr)"
_HEADERS = {"Accept": "application/json", "User-Agent": _USER_AGENT}

_TIMEOUT = 15.0
_RESULT_LIMIT = 5

# A title only counts as the same book above this similarity. An exact match
# scores 1.0 and a missing or extra word costs a few points ("el nombre del
# viento" against "nombre del viento" is 0.95), so 0.85 survives accents,
# punctuation and an article, while a different book by the same author lands
# far below it. Anything under the line is handed to a human, not guessed at.
MATCH_THRESHOLD = 0.85
# Comparing long texts is slow. A longer full title than this is matched only
# when it is exactly the one asked for.
_LONGEST_COMPARED = 300

# One request every two seconds to any single host, across every worker thread.
_MIN_INTERVAL = 2.0
_pace_lock = threading.Lock()
_last_request_at: dict[str, float] = {}

# Indirection so the pacing test can drive a fake clock.
_clock = time.monotonic
_sleep = time.sleep

_executor = ThreadPoolExecutor(max_workers=2)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

_SUBTITLE_CUT = re.compile(r"[:(\[].*$", re.DOTALL)
_NON_ALNUM = re.compile(r"[^a-z0-9\s]")
_MULTI_SPACE = re.compile(r"\s{2,}")
_AUTHOR_SEP = re.compile(r"\s+[-–—]\s+")

# A parenthetical or bracket that holds nothing but file formats, like
# "(MP3)" or "[EPUB, PDF]", or nothing but an edition, like "(2nd Edition)".
# Left in the title, it gives Open Library zero records even for a book it
# holds. A parenthetical with any other word in it ("(1871)", "(Study Guide)")
# is part of the title. The words are `release_words.format_tags` and
# `release_words.edition_tags`, so a group's own tag ("(MP3-Narrated)") is a
# line of its config, not of this file.
DEFAULT_FORMAT_TAGS: tuple[str, ...] = tuple(ReleaseWords().format_tags)
DEFAULT_EDITION_TAGS: tuple[str, ...] = tuple(ReleaseWords().edition_tags)
_TAG_JOIN = r"(?:\s*[-,/+&]\s*|\s+(?:y|and)\s+|\s+)"


def _word_source(word: str) -> str:
    """One word as regex source: ``/regex/`` as written, anything else literal."""
    if len(word) > 2 and word.startswith("/") and word.endswith("/"):
        return word[1:-1]
    return r"\s+".join(re.escape(part) for part in word.split())


@functools.lru_cache(maxsize=8)
def _bracket_of(words: tuple[str, ...]) -> re.Pattern[str] | None:
    sources = [_word_source(word) for word in words if word.strip()]
    if not sources:
        return None
    one = "(?:" + "|".join(sources) + ")"
    return re.compile(rf"[(\[]\s*{one}(?:{_TAG_JOIN}{one})*\s*[)\]]", re.IGNORECASE)


def _without(words: Iterable[str], text: str) -> str:
    """The text without the brackets made only of these words."""
    tag = _bracket_of(tuple(words))
    return _MULTI_SPACE.sub(" ", tag.sub(" ", text) if tag else text).strip()


def fold(text: str) -> str:
    """Lowercase, accent-free, punctuation-free. Keeps any subtitle."""
    t = unicodedata.normalize("NFD", text or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = _NON_ALNUM.sub(" ", t.lower())
    return _MULTI_SPACE.sub(" ", t).strip()


def normalise(text: str) -> str:
    """Lowercase, accent-free, subtitle-free, punctuation-free."""
    return fold(_SUBTITLE_CUT.sub(" ", text or ""))


def similarity(a: str, b: str) -> float:
    na, nb = normalise(a), normalise(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


# What ``similarity`` cannot see: letters of other scripts, numbers, and what a
# bracket says. Each has to agree on its own, and a doubt is no match.

_LATIN_ACCENT = re.compile(r"([a-z])[\u0300-\u036f]+")
_NOT_WORD = re.compile(r"[\W_]")
_TOKEN = re.compile(r"[^\W_]+|[^\w\s'’]")
_BRACKET = re.compile(r"[(\[].*", re.DOTALL)
_MARKERS = tuple("part parte pt volume volumen vol tome tomo book libro number numero no".split())
_NUMBER_WORDS = tuple(frozenset(words.split()) for words in (
    "one uno first primer primero primera", "two dos second segundo segunda",
    "three tres third tercer tercero tercera", "four cuatro fourth cuarto cuarta",
    "five cinco fifth quinto quinta", "six seis sixth sexto sexta",
    "seven siete seventh septimo septima", "eight ocho eighth octavo octava",
    "nine nueve ninth noveno novena", "ten diez tenth decimo decima",
    "eleven once eleventh undecimo undecima", "twelve doce twelfth duodecimo duodecima",
    "thirteen trece thirteenth", "fourteen catorce fourteenth", "fifteen quince fifteenth",
    "sixteen dieciseis sixteenth", "seventeen diecisiete seventeenth", "eighteen dieciocho eighteenth",
    "nineteen diecinueve nineteenth", "twenty veinte twentieth",
))
_ROMAN = re.compile(r"m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})")
_YEAR = re.compile(r"[12]\d{3}")


def _letters(text: str) -> str:
    """Lowercase, and accent-free where the letter is Latin."""
    text = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).lower())
    return unicodedata.normalize("NFC", _LATIN_ACCENT.sub(r"\1", text))


def _plain(text: str) -> str:
    """``fold``, with the letters and vowel signs of every script kept."""
    text = _NOT_WORD.sub(lambda m: m[0] if unicodedata.category(m[0])[0] == "M" else " ", _letters(text))
    return " ".join(text.split())


def _value(word: str) -> str | None:
    """The number a word is, as digits: "2nd", "two", "segunda" and "ii" are "2"."""
    if digits := re.search(r"\d+", word):
        return digits[0].lstrip("0") or "0"
    for n, names in enumerate(_NUMBER_WORDS, 1):
        if word in names:
            return str(n)
    if not _ROMAN.fullmatch(word):
        return None
    values = [{"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}[c] for c in word]
    return str(sum(-v if v < after else v for v, after in zip(values, [*values[1:], 0], strict=True)))


def _numbers(title: str) -> tuple[str, ...]:
    """The numbers a full title states, in order."""
    found, before = [], ""
    tokens = _TOKEN.findall(_letters(title))
    for token, after in zip(tokens, [*tokens[1:], "."], strict=True):
        if not token[0].isalnum():
            continue
        # One letter is a number in "Vol. V", "Part B", "Title V" and "Title V: More".
        letter, marked = len(token) == 1 and token.isalpha(), before in _MARKERS
        value = None if letter and not marked and after[0].isalnum() else _value(token)
        if value or (letter and marked):
            found.append(value or token)
        before = token
    return tuple(found)


def _same_numbers(a: str, b: str) -> bool:
    """A year counts only when both sides state one: it is often the edition's."""
    na, nb = _numbers(a), _numbers(b)
    if not (any(map(_YEAR.fullmatch, na)) and any(map(_YEAR.fullmatch, nb))):
        na, nb = (tuple(n for n in side if not _YEAR.fullmatch(n)) for side in (na, nb))
    return na == nb


def _bracket_fits(title: str, other: str) -> bool:
    """The other title has every word this one puts in a bracket, numbers apart."""
    bracket = _BRACKET.search(title)
    words = _plain(bracket[0]).split() if bracket else []
    return {w for w in words if w not in _MARKERS and not _value(w)} <= set(_plain(other).split())


def _main(title: str) -> str:
    return _plain(_SUBTITLE_CUT.sub(" ", title))


def _dropped(title: str) -> list[str]:
    """The letters of the main title that ``fold`` drops."""
    return [c for c in _main(title) if not c.isascii()]


def _same_book(asked: str, listed: str) -> bool:
    return (
        similarity(asked, listed) >= MATCH_THRESHOLD
        and _dropped(asked) == _dropped(listed)
        and _same_numbers(asked, listed)
        and _bracket_fits(asked, listed)
        and _bracket_fits(listed, asked)
    )


def _joins(record: BookRecord, asked: str) -> bool:
    """ "One book / Another book", "Título = Title": one whole part is the title asked."""
    if record.subtitle or _SUBTITLE_CUT.search(record.title):
        return False
    parts = re.split(r" [/=] ", " ".join(record.title.split()))
    return _plain(asked) in map(_plain, parts) and _same_numbers(asked, record.title)


@dataclass(frozen=True)
class BookQuery:
    """What we think the post is about.

    The parser has no author field, so the author is whatever sits on the left
    of an "Author - Title" separator, which is how the group writes books.
    """

    raw: str
    title: str
    author: str | None = None
    #: The title without its edition brackets, when it has one.
    bare: str | None = None


def build_query(
    raw_title: str, format_tags: Iterable[str] | None = None, edition_tags: Iterable[str] | None = None,
) -> BookQuery:
    """Split "Title - Author", which is the order the group writes.

    Backwards for a long time, which put the author in the title field and
    searched catalogues for a person's name. ``format_tags`` and
    ``edition_tags`` are the words a bracket of file formats or of an edition
    is made of; ``None`` is the English default.
    """
    raw = (raw_title or "").strip()
    text = _without(DEFAULT_FORMAT_TAGS if format_tags is None else format_tags, raw)
    # The *last* separator, because a title may carry one of its own
    # ("Sobrevivi. El gran incendio, 1871 - Nombre Ejemplo") while the author
    # is always what comes after the final one.
    title, author = text, None
    separators = list(_AUTHOR_SEP.finditer(text))
    if separators:
        cut = separators[-1]
        left, right = text[: cut.start()].strip(), text[cut.end():].strip()
        if left and right:
            title, author = left, right
    bare = _without(DEFAULT_EDITION_TAGS if edition_tags is None else edition_tags, title)
    return BookQuery(raw=raw, title=title, author=author, bare=bare if bare != title else None)


@dataclass
class BookRecord:
    title: str
    authors: list[str] = field(default_factory=list)
    subjects: list[str] = field(default_factory=list)
    source: str = ""
    languages: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    pages: int | None = None
    subtitle: str = ""

    @property
    def full_title(self) -> str:
        return f"{self.title}: {self.subtitle}" if self.subtitle else self.title


@dataclass
class BookVerdict:
    #: True only when a catalogue record matched the parsed title confidently.
    matched: bool = False
    source: str | None = None
    matched_title: str | None = None
    subjects: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    publishers: list[str] = field(default_factory=list)
    pages: int | None = None
    #: Short reason when the lookup itself failed, with the catalogue
    #: ("http 429 from Open Library", "timeout from Google Books", ...).
    error: str | None = None


def _authors_agree(query: BookQuery, record: BookRecord) -> bool:
    """Both sides must name the same person, and both sides must name one.

    This used to abstain when either side had no author, which let a post
    carrying only a title match any book of that name by anybody. A book has
    no parental guide behind it, so the author is the only second opinion
    there is: without one, the record is not trusted and the title decides.
    """
    if not query.author or not record.authors:
        return False
    wanted = {w for w in normalise(query.author).split() if len(w) >= 4}
    if not wanted:
        # Nothing long enough to compare. Unconfirmed, which is a no.
        return False
    for author in record.authors:
        got = {w for w in normalise(author).split() if len(w) >= 4}
        if not got:
            continue
        # The shorter name has to sit entirely inside the longer one, so
        # "Rothfuss" agrees with "Patrick Rothfuss" while "Frank Herbert" and
        # "Brian Herbert" do not: a shared surname is not the same author.
        if wanted <= got or got <= wanted:
            return True
    return False


def _pick(records: list[BookRecord], asked: str) -> BookRecord | None:
    key = _plain(asked)
    if not key:
        return None
    exact = [r for r in records if _plain(r.full_title) == key]
    rest = [r for r in records if r not in exact and max(len(asked), len(r.full_title)) <= _LONGEST_COMPARED]
    others = [r for r in rest if _same_book(asked, r.full_title)]
    one_other = len({_plain(r.full_title) for r in others}) == 1

    if exact:
        # An exact record without subjects is often a bare duplicate of the one
        # other record, which has the title as asked and its subtitle apart.
        apart = [r for r in others if one_other and _main(r.full_title) == key]
        return next((r for r in (*exact, *apart) if r.subjects), exact[0])
    if joined := [r for r in rest if _joins(r, asked)]:
        return joined[0]
    # With two titles left, nothing says which one was meant.
    return next((r for r in others if r.subjects), others[0]) if one_other else None


def best_match(records: list[BookRecord], query: BookQuery) -> BookRecord | None:
    """The one record that can be told to be the book asked for, or None."""
    records = [r for r in records if _authors_agree(query, r)]
    return _pick(records, query.title) or (_pick(records, query.bare) if query.bare else None)


# ---------------------------------------------------------------------------
# Catalogue lookups
# ---------------------------------------------------------------------------


def _pace(host: str) -> None:
    """Block until at least _MIN_INTERVAL has passed since this host's last hit."""
    with _pace_lock:
        last = _last_request_at.get(host, float("-inf"))
        wait = _MIN_INTERVAL - (_clock() - last)
        if wait > 0:
            _sleep(wait)
        _last_request_at[host] = _clock()


def _get_json(url: str) -> tuple[object | None, str | None]:
    host = urllib.parse.urlsplit(url).hostname or url
    req = urllib.request.Request(url, headers=_HEADERS, method="GET")

    _pace(host)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        # 403 and 429 mean back off: no retry, and no second source either.
        log.warning("Book lookup on %s: HTTP %s", host, exc.code)
        return None, f"http {exc.code}"
    except TimeoutError:
        log.warning("Book lookup on %s timed out", host)
        return None, "timeout"
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            log.warning("Book lookup on %s timed out", host)
            return None, "timeout"
        log.warning("Book lookup on %s failed: %s", host, exc.reason)
        return None, "network error"
    except Exception as exc:  # noqa: BLE001 -- a lookup never raises
        # The type only: the message or a traceback can quote the URL, and the
        # Google Books URL can carry an API key.
        log.warning("Book lookup request failed on %s: %s", host, type(exc).__name__)
        return None, "network error"

    try:
        return json.loads(raw), None
    except json.JSONDecodeError:
        log.warning("Book lookup on %s: response was not JSON", host)
        return None, "malformed response"


def _backs_off(error: str | None) -> bool:
    return error in {"http 403", "http 429"}


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v.strip() for v in value if isinstance(v, str) and v.strip()]


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _pages(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _openlibrary_params(title: str, author: str | None) -> dict[str, str]:
    """Search the title and author fields, never the free-text q.

    Open Library runs Solr, which reads a leading hyphen in q as NOT: the raw
    "Author - Title" string that the group posts returns zero results.
    """
    params = {"title": title,
              "fields": "title,subtitle,author_name,subject,language,publisher,number_of_pages_median",
              "limit": str(_RESULT_LIMIT)}
    if author:
        params["author"] = author
    return params


def search_openlibrary(query: BookQuery) -> tuple[list[BookRecord], str | None]:
    params = _openlibrary_params(query.title, query.author)
    payload, error = _get_json(f"{_OPENLIBRARY_URL}?{urllib.parse.urlencode(params)}")
    if error is not None:
        return [], error
    if not isinstance(payload, dict):
        return [], "malformed response"

    records: list[BookRecord] = []
    docs = payload.get("docs")
    for doc in docs if isinstance(docs, list) else []:
        if not isinstance(doc, dict):
            continue
        title = doc.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        records.append(BookRecord(
            title=title.strip(),
            authors=_strings(doc.get("author_name")),
            subjects=_strings(doc.get("subject")),
            source="openlibrary",
            languages=_strings(doc.get("language")),
            publishers=_strings(doc.get("publisher")),
            pages=_pages(doc.get("number_of_pages_median")),
            subtitle=_text(doc.get("subtitle")),
        ))
    return records, None


def search_google_books(
    query: BookQuery, api_key: str | None = None
) -> tuple[list[BookRecord], str | None]:
    terms = f'intitle:"{query.title}"'
    if query.author:
        terms += f' inauthor:"{query.author}"'
    params = {"q": terms, "maxResults": str(_RESULT_LIMIT), "printType": "books"}
    if api_key:
        params["key"] = api_key
    payload, error = _get_json(f"{_GOOGLE_BOOKS_URL}?{urllib.parse.urlencode(params)}")
    if error is not None:
        return [], error
    if not isinstance(payload, dict):
        return [], "malformed response"

    records: list[BookRecord] = []
    items = payload.get("items")
    for item in items if isinstance(items, list) else []:
        info = item.get("volumeInfo") if isinstance(item, dict) else None
        if not isinstance(info, dict):
            continue
        title = info.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        records.append(BookRecord(
            title=title.strip(),
            authors=_strings(info.get("authors")),
            subjects=_strings(info.get("categories")),
            source="googlebooks",
            languages=_strings([info.get("language")]),
            publishers=_strings([info.get("publisher")]),
            pages=_pages(info.get("pageCount")),
            subtitle=_text(info.get("subtitle")),
        ))
    return records, None


def _failure(error: str | None, catalogue: str) -> str | None:
    return f"{error} from {catalogue}" if error else None


def _google_failure(error: str | None, api_key: str | None) -> str | None:
    reason = _failure(error, "Google Books")
    if error == "http 429" and not api_key:
        return f"{reason}, whose shared quota is spent; set a free key in integrations.google_books.api_key"
    return reason


def _verdict_from(record: BookRecord) -> BookVerdict:
    return BookVerdict(
        matched=True,
        source=record.source,
        matched_title=record.title,
        subjects=list(record.subjects),
        languages=list(record.languages),
        publishers=list(record.publishers),
        pages=record.pages,
    )


def check_book_sync(
    raw_title: str, google_api_key: str | None = None, format_tags: Iterable[str] | None = None,
    edition_tags: Iterable[str] | None = None,
) -> BookVerdict:
    query = build_query(raw_title, format_tags, edition_tags)
    if not query.raw:
        return BookVerdict()

    records, error = search_openlibrary(query)
    if query.bare and not records and error is None:
        records, error = search_openlibrary(replace(query, title=query.bare))
    if _backs_off(error):
        return BookVerdict(error=_failure(error, "Open Library"))

    match = best_match(records, query)
    if match is not None and match.subjects:
        return _verdict_from(match)

    # Open Library had nothing useful. Google Books is the second opinion.
    google_records, google_error = search_google_books(query, google_api_key)
    if _backs_off(google_error):
        # A match we already hold beats an empty back-off report.
        return _verdict_from(match) if match is not None else BookVerdict(
            error=_google_failure(google_error, google_api_key))

    google_match = best_match(google_records, query)
    if google_match is not None and google_match.subjects:
        return _verdict_from(google_match)

    if match is not None:
        return _verdict_from(match)
    if google_match is not None:
        return _verdict_from(google_match)
    return BookVerdict(error=_failure(error, "Open Library") or _google_failure(google_error, google_api_key))


async def check_book(
    raw_title: str, google_api_key: str | None = None, format_tags: Iterable[str] | None = None,
    edition_tags: Iterable[str] | None = None,
) -> BookVerdict:
    """Classify a book by its catalogue subjects. Never raises."""
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _executor, check_book_sync, raw_title, google_api_key,
            None if format_tags is None else tuple(format_tags),
            None if edition_tags is None else tuple(edition_tags),
        )
    except Exception:
        log.exception("Book lookup failed for '%s'", raw_title)
        return BookVerdict(error="network error")
