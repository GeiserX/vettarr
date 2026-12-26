"""Catalogue lookup for books, audiobooks and comics.

There is no parental guide for books, so the signals a policy reads about a
book come from the record a catalogue already carries: its subjects, language,
publisher and page count. Open Library first, Google Books as a second
opinion, or as the first one while Open Library limits requests. Open Library
is keyless. Google Books takes an optional key, because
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
import math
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
from vettarr.searcher.tracker_guard import parse_retry_after

log = logging.getLogger(__name__)

_OPENLIBRARY_URL = "https://openlibrary.org/search.json"
_GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"

_OPENLIBRARY_HOST = urllib.parse.urlsplit(_OPENLIBRARY_URL).hostname or ""
_GOOGLE_BOOKS_HOST = urllib.parse.urlsplit(_GOOGLE_BOOKS_URL).hostname or ""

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

# A host that answered 429 gets no request until its cooldown is over: its
# Retry-After, or this long when it sends none that can be read.
_COOLDOWN = 60.0
_SHORTEST_COOLDOWN = 2.0
# A daily limit is over by then. Without an end, one absurd value would last until a restart.
_LONGEST_COOLDOWN = 86400.0
# When both catalogues are cooling, a lookup waits this long at most.
_LONGEST_WAIT = 30.0
_cooling_until: dict[str, float] = {}
_THROTTLED = "http 429"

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
DEFAULT_COMPANION_WORDS: tuple[str, ...] = tuple(ReleaseWords().companion_words)
_TAG_JOIN = re.compile(r"\s*[-,/+&]\s*|\s+(?:y|and)\s+|\s+", re.IGNORECASE)
_CLOSED_BRACKET = re.compile(r"[(\[]([^()\[\]]*)[)\]]")
# A longer bracket is never a list of tags, which bounds the cost of reading one.
_LONGEST_TAG = 100


def _word_source(word: str) -> str:
    """One word as regex source: ``/regex/`` as written, anything else literal."""
    if len(word) > 2 and word.startswith("/") and word.endswith("/"):
        return word[1:-1]
    return r"\s+".join(re.escape(part) for part in word.split())


@functools.lru_cache(maxsize=8)
def _any_of(words: tuple[str, ...]) -> re.Pattern[str] | None:
    sources = [_word_source(word) for word in words if word.strip()]
    return re.compile("|".join(sources), re.IGNORECASE) if sources else None


def _lists_only(words: tuple[str, ...], text: str) -> bool:
    """The text is a list of these words. Each run of pieces is tried once, so no word is slow."""
    word = _any_of(words)
    if word is None or len(text) > _LONGEST_TAG:
        return False
    joins = [m.span() for m in _TAG_JOIN.finditer(text)]
    starts, ends = [0, *(end for _, end in joins)], [*(start for start, _ in joins), len(text)]
    reached = {0}
    for n, start in enumerate(starts):
        if n in reached:
            reached |= {m for m, end in enumerate(ends[n:], n + 1) if word.fullmatch(text, start, end)}
    return len(starts) in reached


def _split_tags(words: tuple[str, ...], text: str) -> tuple[str, str]:
    """The text without the brackets made only of these words, and those brackets."""
    tags = dict.fromkeys(m[0] for m in _CLOSED_BRACKET.finditer(text) if _lists_only(words, m[1].strip()))
    bare = _CLOSED_BRACKET.sub(lambda m: " " if m[0] in tags else m[0], text)
    return _MULTI_SPACE.sub(" ", bare).strip(), " ".join(tags)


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


# What ``similarity`` cannot see: letters of other scripts, numbers, subtitles
# and what a bracket says. Each has to agree on its own, and a doubt is no match.

_LATIN_ACCENT = re.compile(r"([A-Za-z])[\u0300-\u036f]+")
_NOT_WORD = re.compile(r"[\W_]")
_TOKEN = re.compile(r"[^\W_]+|[^\w\s'’]")
_BRACKET = re.compile(r"[(\[][^)\]]*[)\]]?")
_MARKERS = tuple("part parte pt volume volumen vol tome tomo book libro number numero no".split())
_UNCOUNTED = (*_MARKERS, *"a an the el la los las un una and y".split())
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
    """Accent-free where the letter is Latin."""
    return _LATIN_ACCENT.sub(r"\1", unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text)))


def _plain(text: str) -> str:
    """``fold``, with the letters and vowel signs of every script kept."""
    text = _NOT_WORD.sub(lambda m: m[0] if unicodedata.category(m[0])[0] == "M" else " ", _letters(text).lower())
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


def _read(title: str) -> tuple[tuple[str, ...], str]:
    """The numbers a title states, in order, and the title without them, but with its years."""
    found, rest, before = [], [], ""
    text = _letters(title)
    tokens = _TOKEN.findall(text)
    for raw, after in zip(tokens, [*tokens[1:], "."], strict=False):
        token = raw.lower()
        if not token[0].isalnum():
            rest.append(token)
            before = before if token == "." else ""
            continue
        # One letter is a number in "Vol. V", "Part B", "Title V" and "Title V: More". A longer
        # Roman numeral is one there too, and in "Title II more" when the capitals are its own.
        letter, marked = len(token) == 1 and token.isalpha(), before in _MARKERS
        stated = marked or not after[0].isalnum() or (not letter and raw.isupper() and not text.isupper())
        value = _value(token) if stated or not _ROMAN.fullmatch(token) else None
        if letter and marked:
            value = value or token
        if value:
            found.append(value)
        if _YEAR.fullmatch(value or "") or (not value and token not in _UNCOUNTED):
            rest.append(token)
        before = token
    return tuple(found), " ".join(rest)


def _same_numbers(na: tuple[str, ...], nb: tuple[str, ...]) -> bool:
    """A year counts only when both sides state one: it is often the edition's."""
    if not (any(map(_YEAR.fullmatch, na)) and any(map(_YEAR.fullmatch, nb))):
        na, nb = (tuple(n for n in side if not _YEAR.fullmatch(n)) for side in (na, nb))
    return na == nb


def _parts(rest: str) -> tuple[list[str], list[str], set[str]]:
    """What ``similarity`` cannot see in the main title, the subtitles, and the brackets."""
    main, *subtitles = (_plain(part) for part in _BRACKET.sub(" ", rest).split(":"))
    unseen = [w for w in main.split() if not w.isascii() or (len(w) > 1 and set(w) <= set("ivxlcdm"))]
    return unseen, [s for s in subtitles if s], {_plain(_YEAR.sub("", b)) for b in _BRACKET.findall(rest)} - {""}


def _same_book(asked: str, listed: str) -> bool:
    if similarity(_BRACKET.sub(" ", asked), _BRACKET.sub(" ", listed)) < MATCH_THRESHOLD:
        return False
    (na, rest_a), (nb, rest_b) = _read(asked), _read(listed)
    (unseen_a, subs_a, brackets_a), (unseen_b, subs_b, brackets_b) = _parts(rest_a), _parts(rest_b)
    return (
        _same_numbers(na, nb)
        and unseen_a == unseen_b
        and all(a == b for a, b in zip(subs_a, subs_b, strict=False))
        and brackets_a <= {*brackets_b, *subs_b}
        and brackets_b <= {*brackets_a, *subs_a}
    )


def _translated(asked: str, listed: str) -> bool:
    """ "Título = Title" states one title in two languages, and one of them is the title asked."""
    parts = [] if _SUBTITLE_CUT.search(listed) else " ".join(listed.split()).split(" = ")
    numbers = _read(asked)[0]
    return (
        _plain(asked) in map(_plain, parts)
        and set(numbers) == set(_read(listed)[0])
        # "Vol. 1 Parte 2 = Vol. 2 Part 1" has the same numbers and is two books.
        and all(_read(part)[0] in ((), numbers) for part in parts)
    )


@functools.lru_cache(maxsize=8)
def _companion(words: tuple[str, ...]) -> re.Pattern[str]:
    """These words as they stand in a ``_plain`` title. No word matches nothing."""
    sources = [
        _LATIN_ACCENT.sub(r"\1", unicodedata.normalize("NFD", source))
        for word in words if (source := _word_source(word if word.startswith("/") else _plain(word)))
    ]
    return re.compile(rf"(?<!\w)(?:{'|'.join(sources) or '(?!)'})(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class BookQuery:
    """What we think the post is about.

    The parser has no author field, so the author is whatever sits on the left
    of an "Author - Title" separator, which is how the group writes books.
    """

    raw: str
    title: str
    author: str | None = None
    edition_tags: tuple[str, ...] = DEFAULT_EDITION_TAGS
    companion_words: tuple[str, ...] = DEFAULT_COMPANION_WORDS

    @property
    def bare(self) -> str:
        """The title without its edition brackets."""
        return _split_tags(self.edition_tags, self.title)[0]


def build_query(
    raw_title: str, format_tags: Iterable[str] | None = None, edition_tags: Iterable[str] | None = None,
    companion_words: Iterable[str] | None = None,
) -> BookQuery:
    """Split "Title - Author", which is the order the group writes.

    Backwards for a long time, which put the author in the title field and
    searched catalogues for a person's name. ``format_tags`` and
    ``edition_tags`` are the words a bracket of file formats or of an edition
    is made of, and ``companion_words`` name another work; ``None`` is the default.
    """
    raw = (raw_title or "").strip()
    text = _split_tags(DEFAULT_FORMAT_TAGS if format_tags is None else tuple(format_tags), raw)[0]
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
    return BookQuery(
        raw, title, author,
        DEFAULT_EDITION_TAGS if edition_tags is None else tuple(edition_tags),
        DEFAULT_COMPANION_WORDS if companion_words is None else tuple(companion_words),
    )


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
    asked = normalise(query.author).split()
    wanted = {w for w in asked if len(w) >= 4}
    if not wanted:
        # Too short to compare in parts. "Yu Hua" agrees with a listed "Yu Hua"
        # and nothing less: one short name, or initials alone, name nobody.
        return len(asked) >= 2 and any(len(w) > 1 for w in asked) and asked in [normalise(a).split() for a in record.authors]
    for author in record.authors:
        listed = normalise(author).split()
        got = {w for w in listed if len(w) >= 4}
        if not got:
            continue
        # The shorter name has to sit entirely inside the longer one, so
        # "Rothfuss" agrees with "Patrick Rothfuss" while "Frank Herbert" and
        # "Brian Herbert" do not: a shared surname is not the same author.
        # What is left on both sides must pair up, as "J. K." does with "Jane".
        left = zip([w for w in asked if w not in listed], [w for w in listed if w not in asked], strict=False)
        if (wanted <= got or got <= wanted) and all(a.startswith(b) or b.startswith(a) for a, b in left):
            return True
    return False


def best_match(records: list[BookRecord], query: BookQuery) -> BookRecord | None:
    """The one record that can be told to be the book asked for, or None."""
    asked, key = query.title, _plain(query.title)
    # "X / Y" is two works, whatever else agrees, and "X: Y" is one.
    records = [r for r in records if key and _authors_agree(query, r) and ("/" in asked) == ("/" in r.full_title)]
    same = [r for r in records if _plain(r.full_title) == key]
    bare, edition = _split_tags(query.edition_tags, asked)
    if not same and _plain(bare):
        companions = _companion(query.companion_words).findall
        similar: dict[str, list[BookRecord]] = {}
        for record in records:
            title = record.full_title
            if max(len(asked), len(title)) > _LONGEST_COMPARED:
                continue
            listed, other_edition = _split_tags(query.edition_tags, title)
            editions = {_read(edition)[0], _read(other_edition)[0]} - {()}
            if len(editions) > 1 or set(companions(key)) != set(companions(_plain(title))):
                continue
            if _plain(listed) == _plain(bare) or _translated(bare, listed):
                same.append(record)
            elif _same_book(bare, listed):
                similar.setdefault(_plain(listed), []).append(record)
        # With two titles left, nothing says which one was meant.
        if not same and len(similar) == 1:
            same = similar.popitem()[1]
    # An exact record without subjects never takes those of one with a subtitle.
    return next((r for r in same if r.subjects), same[0] if same else None)


# ---------------------------------------------------------------------------
# Catalogue lookups
# ---------------------------------------------------------------------------


def _pace(host: str) -> bool:
    """Wait for this host's turn. False means it is cooling down and must not be asked.

    The sleep is outside the lock, so nobody waits for another host. After it
    everything is read again: another thread may have taken the turn, or been
    told 429.
    """
    slept_to = float("-inf")
    while True:
        with _pace_lock:
            now = max(_clock(), slept_to)
            if _cooling_until.get(host, now) > now:
                return False
            turn = _last_request_at.get(host, float("-inf")) + _MIN_INTERVAL
            if now >= turn:
                _last_request_at[host] = now
                return True
        _sleep(turn - now)
        slept_to = turn


def _cooldown_seconds(retry_after: str | None) -> float:
    """How long a 429 asks for: digits or an HTTP date, and the default for anything else."""
    value, seconds = (retry_after or "").strip(), None
    if value.isascii() and value.isdigit():
        seconds = float(value)
    elif ":" in value:  # only a date has one
        try:
            seconds = parse_retry_after(value)
        except (ValueError, OverflowError):
            pass
    if seconds is None or not math.isfinite(seconds):
        seconds = _COOLDOWN
    return min(max(seconds, _SHORTEST_COOLDOWN), _LONGEST_COOLDOWN)


def _cool_down(host: str, retry_after: str | None) -> None:
    """Rest this host. A longer rest that already runs is kept."""
    seconds = _cooldown_seconds(retry_after)
    with _pace_lock:
        until = _clock() + seconds
        _cooling_until[host] = max(until, _cooling_until.get(host, until))
    log.warning("Book lookup on %s: HTTP 429, no request for %.0f seconds", host, seconds)


def _cooldown_left(host: str) -> float:
    with _pace_lock:
        now = _clock()
        return max(0.0, _cooling_until.get(host, now) - now)


def _get_json(url: str) -> tuple[object | None, str | None]:
    host = urllib.parse.urlsplit(url).hostname or url
    req = urllib.request.Request(url, headers=_HEADERS, method="GET")

    if not _pace(host):
        log.info("Book lookup on %s skipped: it is limiting requests", host)
        return None, _THROTTLED
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        exc.close()  # it is the answer, with its connection
        # 403 is final: no retry, and no second source. 429 rests this host only.
        if exc.code == 429:
            _cool_down(host, exc.headers.get("Retry-After"))
        else:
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


def _unread(error: str | None, google_error: str | None, api_key: str | None, google_books: bool) -> str | None:
    """Why no catalogue classified the book. A throttle is told apart from a book nobody lists."""
    if error == google_error == _THROTTLED:
        reason = "Open Library and Google Books are both limiting requests (http 429), so the book was not looked up"
        return reason if api_key else f"{reason}; a free key in integrations.google_books.api_key raises that limit"
    ours, theirs = _failure(error, "Open Library"), _google_failure(google_error, api_key)
    if error == _THROTTLED and not theirs:
        reason = f"{ours}, which is limiting requests"
        return f"{reason}; Google Books has no confident match" if google_books else reason
    if ours and theirs and _THROTTLED in (error, google_error):
        return f"{ours}; {theirs}"
    return theirs if google_error == "http 403" else ours or theirs


def _edition(query: BookQuery, title: str) -> tuple[str, tuple[tuple[str, ...], str]]:
    """The title without its edition brackets, and the edition they state."""
    bare, edition = _split_tags(query.edition_tags, title)
    numbers, rest = _read(edition)
    return _plain(bare), (numbers, _plain(rest))


def _same_title(query: BookQuery, record: BookRecord, held: BookRecord) -> bool:
    """The record has the title asked for, or that of the record already held."""
    return _edition(query, record.full_title)[0] in {
        _edition(query, query.title)[0], _edition(query, held.full_title)[0],
    }


def _verdict_from(record: BookRecord, query: BookQuery) -> BookVerdict:
    asked, listed = (_edition(query, title)[1] for title in (query.title, record.full_title))
    if asked != listed and ((), "") not in (asked, listed):
        # The work is the same, so its subjects hold. The rest describes an edition nobody asked for.
        record = replace(record, languages=[], publishers=[], pages=None)
    return BookVerdict(
        matched=True,
        source=record.source,
        matched_title=record.title,
        subjects=list(record.subjects),
        languages=list(record.languages),
        publishers=list(record.publishers),
        pages=record.pages,
    )


def _ask_openlibrary(query: BookQuery, titles: list[str]) -> tuple[list[BookRecord], str | None]:
    """The first of these titles with a record. A title that was refused stays in the list."""
    while titles:
        records, error = search_openlibrary(replace(query, title=titles[0]))
        if records or error is not None:
            return records, error
        titles.pop(0)
    return [], None


def check_book_sync(
    raw_title: str, google_api_key: str | None = None, format_tags: Iterable[str] | None = None,
    edition_tags: Iterable[str] | None = None, companion_words: Iterable[str] | None = None,
    google_books: bool = True,
) -> BookVerdict:
    query = build_query(raw_title, format_tags, edition_tags, companion_words)
    if not query.raw:
        return BookVerdict()

    titles = [query.title]
    if query.bare not in ("", query.title):
        titles.append(query.bare)
    records, error = _ask_openlibrary(query, titles)
    if error == "http 403":
        return BookVerdict(error=_failure(error, "Open Library"))

    match = best_match(records, query)
    if match is not None and match.subjects:
        return _verdict_from(match, query)

    # Open Library had nothing useful, or takes no requests now. Google Books is the second opinion.
    google_records, google_error = search_google_books(query, google_api_key) if google_books else ([], None)
    if error == _THROTTLED and (google_error == _THROTTLED or not google_books):
        # Nobody was asked. Wait for the first one to be back, if that is soon, and ask it once more.
        ours = _cooldown_left(_OPENLIBRARY_HOST)
        theirs = _cooldown_left(_GOOGLE_BOOKS_HOST) if google_books else math.inf
        if min(ours, theirs) <= _LONGEST_WAIT:
            _sleep(min(ours, theirs))
            if ours <= theirs:
                records, error = _ask_openlibrary(query, titles)
                match = best_match(records, query)
            else:
                google_records, google_error = search_google_books(query, google_api_key)

    google_match = best_match(google_records, query)
    if match is not None and google_match is not None and not _same_title(query, google_match, match):
        google_match = None
    # One record, never two thin ones pooled: the first with subjects, else Open Library's.
    found = [record for record in (match, google_match) if record is not None]
    for record in found:
        if record.subjects:
            return _verdict_from(record, query)
    if found:
        return _verdict_from(found[0], query)
    return BookVerdict(error=_unread(error, google_error, google_api_key, google_books))


async def check_book(
    raw_title: str, google_api_key: str | None = None, format_tags: Iterable[str] | None = None,
    edition_tags: Iterable[str] | None = None, companion_words: Iterable[str] | None = None,
    google_books: bool = True,
) -> BookVerdict:
    """Classify a book by its catalogue subjects. Never raises. ``google_books`` False never asks it."""
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            _executor, check_book_sync, raw_title, google_api_key,
            None if format_tags is None else tuple(format_tags),
            None if edition_tags is None else tuple(edition_tags),
            None if companion_words is None else tuple(companion_words), google_books,
        )
    except Exception:
        log.exception("Book lookup failed for '%s'", raw_title)
        return BookVerdict(error="network error")
