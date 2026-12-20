"""Match tiers: the order of the default ``rank="relevance"`` page.

The streams of a search are merged round-robin, so each source's first hit took a top
slot however little of the search it named: a source that cannot apply the ontology
facets (keyword-only) or that matches loosely upstream put a crustacean or a cobra
above the hits about the organism asked for. Each fetched hit is now scored by what it
names, checked locally in its title, description, subjects and organisms:

1. how many facets (organism, disease, tissue, chemical, assay) it names, any of each
   facet's expanded names counting;
2. whether its title names the query as written (its words in order);
3. whether it names the query as written anywhere;
4. how many words of the query it names.

Tiers 2 and 3 exist because a name is its words in order: every one of the first 61
hits for "snow leopard" named both words and tied, so Antarctic station logs ("snow"
in one line, "leopard seals" in another) and a museum's whole mammal collection took
the slots of the snow leopard studies (2026-10-05).

The page is stably sorted by that score, so hits that score the same keep the
round-robin order, and nothing is dropped. Matching is whole-word after case folding,
with punctuation and hyphens read as spaces ("single-cell" names "single cell"); a
query word also matches its plural with "s".
"""

from __future__ import annotations

import itertools
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from typing import TYPE_CHECKING, TypeVar

from data_aggregator_mcp.models import DataResource

if TYPE_CHECKING:  # _ontology imports taxonomy, which imports this module
    from data_aggregator_mcp._ontology import FacetGroup

_T = TypeVar("_T")


def _mark_class() -> str:
    """Every combining mark (Unicode category M), as the body of a character class. They
    lie in planes 0 and 1 and the variation selectors of plane 14; scanning those, not
    all 1.1M code points, keeps the import at milliseconds."""
    marks = [
        c
        for c in itertools.chain(range(0x20000), range(0xE0000, 0xE1000))
        if unicodedata.category(chr(c)).startswith("M")
    ]
    runs: list[list[int]] = []
    for c in marks:
        if runs and runs[-1][1] == c - 1:
            runs[-1][1] = c
        else:
            runs.append([c, c])
    return "".join(f"{chr(a)}-{chr(b)}" for a, b in runs)


# Anything but a letter, digit or combining mark, and the underscore ``\w`` lets in. A mark
# is part of its letter: read as a break, "Müller" was the words "mu" and "ller".
_NON_WORD = re.compile(rf"(?:[^\w{_mark_class()}]|_)+")
# A double-quoted phrase or a run of non-space characters; neither nests a quantifier.
_PHRASE_OR_WORD = re.compile(r'"([^"]*)"|(\S+)')
_OPERATORS = frozenset({"AND", "OR", "NOT"})
# Words nearly every record contains: matching them says nothing about the record.
_STOP_WORDS = frozenset(
    {"a", "an", "and", "as", "at", "by", "for", "from", "in", "is", "of", "on", "or", "the",
     "to", "with"}
)  # fmt: skip


def _normalize(text: str) -> str:
    """Case-folded words joined by single spaces, padded so ``f" {term} "`` tests a
    whole-word match. Folded as Unicode's canonical caseless match (decompose, fold,
    compose), so an accent written precomposed or as a combining mark reads the same."""
    folded = unicodedata.normalize("NFC", unicodedata.normalize("NFD", text).casefold())
    words = _NON_WORD.sub(" ", folded).split()
    return f" {' '.join(words)} "


def query_terms(query: str) -> list[str]:
    """The terms of a query a hit can name: each quoted phrase whole, each other word
    alone, minus the boolean operators and stop words, normalized and de-duplicated."""
    terms: list[str] = []
    for phrase, word in _PHRASE_OR_WORD.findall(query):
        if word in _OPERATORS:
            continue
        term = _normalize(phrase or word).strip()
        if term and term not in _STOP_WORDS:
            terms.append(term)
    return list(dict.fromkeys(terms))


def query_phrase(query: str) -> str:
    """The query as written: its words in order, normalized, without the boolean
    operators and quotes (stop words kept: "seals of antarctica" is what a title says)."""
    return " ".join(
        w
        for phrase, word in _PHRASE_OR_WORD.findall(query)
        if word not in _OPERATORS
        for w in [_normalize(phrase or word).strip()]
        if w
    )


# A parenthesis, a double-quoted phrase, or a run of anything else; no nested quantifier.
# A backslash escapes what balance_query reads as syntax: an escaped quote does not end a
# phrase, and an escaped quote, parenthesis or backslash stays in its word. Any other
# backslash is a character of its word, and whitespace after it still ends the word.
_QUERY_TOKEN = re.compile(r'[()]|"(?:[^"\\]|\\.)*"|(?:[^\s"()\\]|\\["()\\]|\\)+', re.DOTALL)


def with_plurals(query: str) -> str:
    """``query`` with each plain word sent as ``(word OR words)``, for an upstream that
    matches words exactly, so it finds what :func:`_names` counts as naming the word.
    DataCite found "Spatial ecology of snow leopards" for "snow leopards" but not for
    "snow leopard" (probed 2026-10-05). Only words of three or more letters change:
    a quoted phrase, an operator, a stop word, a word ending in "s", and anything holding
    a field, wildcard or other syntax are sent as written."""

    def plural(m: re.Match[str]) -> str:
        word = m[0]
        return f"({word} OR {word}s)" if _pluralisable(word) else word

    return _QUERY_TOKEN.sub(plural, query)


# The colons closing a word, before a space or the end: a field needs its value attached.
# A run goes whole: only its last colon ends the word, and the others are still syntax.
_STRAY_COLON = re.compile(r"(?<=[^\s\\]):+(?=\s|$)")


def escape_stray_colons(query: str) -> str:
    """``query`` with each colon that ends a word escaped, for an upstream whose query
    language reads ``word:`` as a field. A pasted title "BEEHIVE: a public dataset of
    Apis mellifera images ..." found nothing on DataCite, which searched a field named
    BEEHIVE; escaped, the study ranked first (probed 2026-10-15). A field with its value
    attached (``title:wolf``), a URL and a time are sent as written; a run of colons
    ending a word is escaped whole."""
    return _STRAY_COLON.sub(lambda m: "\\:" * len(m[0]), query)


def balance_query(query: str) -> tuple[str, list[str]]:
    """``query`` without its unmatched quote and parentheses, and the marks dropped. An
    odd count of quotes drops the last; a ``)`` with nothing open, or a ``(`` never
    closed, outside quotes, is dropped. A quote or parenthesis after a backslash is text
    (after two, the backslash is). Probed 2026-10-17: an unmatched quote broke 8 sources
    and a parenthesis 5, each reported as an outage. A balanced query comes back as
    written."""
    escaped: set[int] = set()
    backslashes = 0  # the run of backslashes before i
    for i, c in enumerate(query):
        if backslashes % 2:
            escaped.add(i)
        backslashes = backslashes + 1 if c == "\\" else 0
    quotes = [i for i, c in enumerate(query) if c == '"' and i not in escaped]
    drop = {quotes[-1]} if len(quotes) % 2 else set()
    open_parens: list[int] = []
    in_quote = False  # pragma: no mutate: None reads alike (only `not in_quote` reads it)
    for i, c in enumerate(query):
        if i in escaped:
            continue
        if c == '"' and i not in drop:
            in_quote = not in_quote
        elif not in_quote and c == "(":
            open_parens.append(i)
        elif not in_quote and c == ")":
            if open_parens:
                open_parens.pop()
            else:
                drop.add(i)
    drop.update(open_parens)
    if not drop:
        return query, []
    kept = "".join(c for i, c in enumerate(query) if i not in drop)
    return " ".join(kept.split()), [query[i] for i in sorted(drop)]


def drop_stray_marks(query: str, marks: str) -> str:
    """``query`` with each of ``marks`` that ends a word dropped, for an upstream that reads
    it as syntax and takes no backslash escape. OmicsDI and NGDC found nothing for 5 of 5
    pasted titles with a colon each, as written and escaped, and each at rank 1 with the
    colon dropped; NGDC also found nothing for a semicolon (probed 2026-10-17). A mark
    with its value attached (``TAXONOMY:9606``), a URL and a time are sent as written; a
    run of them ending a word goes whole."""
    return re.sub(rf"(?<=[^\s\\])[{re.escape(marks)}]+(?=\s|$)", "", query)


def _pluralisable(word: str) -> bool:
    return (
        word.isalpha()
        and len(word) >= 3
        and word not in _OPERATORS
        and word.casefold() not in _STOP_WORDS
        and not word.casefold().endswith("s")
    )


# A word of letters, digits, hyphens and apostrophes: nothing an upstream query language
# reads as syntax.
_PLAIN_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'-]*")


def _plain(words: list[str]) -> bool:
    """One or more words, each letters and digits (with inner ' or -), none an operator."""
    return bool(words) and all(_PLAIN_WORD.fullmatch(w) and w not in _OPERATORS for w in words)


def title_clause(query: str, field: str) -> str | None:
    """A clause matching records whose ``field`` holds ``query`` as written, its last
    word also as a plural: ``title:("snow leopard" OR "snow leopards")``. None unless
    ``query`` is plain words; an operator, quote, field or wildcard means the caller
    already wrote the query they want."""
    words = query.split()
    if not _plain(words):
        return None
    phrase = " ".join(words)
    if not _pluralisable(words[-1]):
        return f'{field}:"{phrase}"'
    return f'{field}:("{phrase}" OR "{phrase}s")'


def any_word(query: str) -> str | None:
    """``query``'s words joined by OR, stop words left out: ``honey OR bee OR pollen``.
    None unless ``query`` is plain words, two or more of them not stop words; an
    operator, quote, field or wildcard means the caller already wrote the query they
    want, and one word ORed is the query itself."""
    words = query.split()
    if not _plain(words):
        return None
    kept = [w for w in words if w.casefold() not in _STOP_WORDS]
    return " OR ".join(kept) if len(kept) > 1 else None


def holding_words(
    items: Iterable[_T],
    holds: Callable[[_T, str], bool],
    terms: Sequence[str],
    *,
    some_words: bool = False,
) -> list[_T]:
    """The ``items`` holding every one of ``terms``, in their order. With
    ``some_words``, those holding only some of them instead: the any-word fill of a
    source that matches words in our code. Its page is fetched from the top, so the best
    come first: those holding more of the words, then those holding rarer ones (fewer
    of ``items`` hold them). For "tendon scRNA-seq" every collection of the fill holds
    one word, and CELLxGENE's list order put the 4 holding "tendon" past the first page,
    behind 63 holding "scRNA-seq" (2026-10-16)."""
    held = [([t for t in terms if holds(item, t)], item) for item in items]
    if not some_words:
        return [item for words, item in held if len(words) == len(terms)]
    some = [h for h in held if 0 < len(h[0]) < len(terms)]
    df = Counter(t for words, _ in some for t in words)

    # Rarer is a smaller product of how many hold each word, in integers: as a sum of
    # float logs, equal products did not tie (log 1 + log 10 > log 2 + log 5).
    def rank(h: tuple[list[str], _T]) -> tuple[int, int]:
        return len(h[0]), -math.prod(df[t] for t in h[0])

    # Stable: items holding words as many and as rare keep their order.
    return [item for _, item in sorted(some, key=rank, reverse=True)]


def _text(record: DataResource) -> str:
    return _normalize(
        " ".join(
            [
                record.title,
                record.description or "",
                *record.subjects,
                *record.organism,
                *(t.name for t in record.taxa),
            ]
        )
    )


def _names(text: str, term: str) -> bool:
    return f" {term} " in text or f" {term}s " in text


class MatchTiers:
    """Scores hits against one search: its query terms and its facet groups."""

    def __init__(self, query: str, groups: Sequence[FacetGroup]) -> None:
        self.terms = query_terms(query)
        self.phrase = query_phrase(query)
        self.facets = [[t for t in (_normalize(n).strip() for n in g.terms) if t] for g in groups]

    def score(self, record: DataResource) -> tuple[int, int, int, int]:
        """(facets named, phrase in title, phrase anywhere, query terms named): compare as
        a tuple, higher first. An empty query names no phrase."""
        text = _text(record)
        facets = sum(any(_names(text, n) for n in names) for names in self.facets)
        in_title = bool(self.phrase) and _names(_normalize(record.title), self.phrase)
        anywhere = bool(self.phrase) and _names(text, self.phrase)
        return facets, int(in_title), int(anywhere), sum(_names(text, t) for t in self.terms)

    def names_every_term(self, record: DataResource) -> bool:
        """Whether ``record`` names every term of the query; never for an empty query."""
        return bool(self.terms) and self.score(record)[3] == len(self.terms)

    def unshown(self, record: DataResource) -> list[str]:
        """The query terms ``record``'s text does not name, in query order."""
        text = _text(record)
        return [t for t in self.terms if not _names(text, t)]
