"""Property-based tests of the OpenAIRE adapter's invariants (Hypothesis).

Deterministic (``derandomize=True``, no example database) and offline: every request
goes to an ``httpx.MockTransport`` that serves a synthetic upstream by the Graph API's
own paging rules (``page`` from 1, ``pageSize``, a 10,000-record window).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from unittest import mock
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, fulltext, openaire
from data_aggregator_mcp.errors import NotFoundError, ValidationError
from tests.test_openaire_answers import _FULL

_SETTINGS = settings(max_examples=200, derandomize=True, database=None, deadline=None)
_PATH = b"/graph/v2/researchProducts"


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


@contextmanager
def _offline() -> Iterator[None]:
    """No retry backoff, no host pacing (its bucket sleeps in real time, ~0.1 s a
    request), and resolve's enrichment lookups answer nothing."""

    async def _no_links(client, doi):
        return [], None

    async def _no_ids(client, doi):
        return {}, None

    async def _no_fulltext(client, pmcid=None, doi=None):
        return fulltext.FullText()

    with (
        mock.patch.object(_http.asyncio, "sleep", _no_sleep),
        mock.patch.object(_ratelimit, "acquire", _no_sleep),
        mock.patch("data_aggregator_mcp.scholix.links_for", _no_links),
        mock.patch("data_aggregator_mcp.idconv.identifiers_for", _no_ids),
        mock.patch("data_aggregator_mcp.fulltext.find", _no_fulltext),
    ):
        yield


# --- markup ---------------------------------------------------------------------------

# Text with no tag in it, comparison signs included ("p < 0.05", "n<=5", "x <0"): what a
# tag stripper must hand back word for word. A "<" here is never followed by a letter,
# "/", "!" or "?", so it opens no tag.
_plain = st.lists(
    st.text(st.characters(blacklist_characters="<", blacklist_categories=("Cs",)), max_size=8)
    | st.sampled_from(["< ", "<=", "<0", " > ", ">"]),
    max_size=8,
).map("".join)
_tags = st.sampled_from(
    ["<i>", "</i>", "<jats:p>", "</jats:p>", "<br/>", '<a href="x">', "<!-- c -->", "<?xml?>"]
)
_markupish = st.text(st.sampled_from("<>/!?ab =\"'\n"), max_size=40)
# Tag opens, closes, whole tags and text as tokens, so nesting an unclosed open before a
# tag ("<a" + "<b>" + "b>") is a few draws, not a character-level coincidence: 200
# character-level examples never drew "<a<b>b>" (review finding on #457).
_fragments = st.lists(
    st.sampled_from(["<a", "</a", "<!", "<?", "<?a", "<", "<b>", "</b>", ">", "b>", " ", "x"]),
    max_size=10,
).map("".join)


@_SETTINGS
@given(_plain)
@example("p > 0.05 and q>1")
def test_text_without_a_tag_keeps_every_word(text):
    assert openaire._strip_tags(text) == " ".join(text.split())


@_SETTINGS
@given(st.lists(st.tuples(_plain, _tags), max_size=6), _plain)
def test_stripping_tags_keeps_the_words_between_them(pieces, tail):
    # A tag stands for a space, so the words are the plain pieces', in order.
    marked = "".join(word + tag for word, tag in pieces) + tail
    plain = " ".join(word for word, _ in pieces) + " " + tail
    assert openaire._strip_tags(marked).split() == plain.split()


@_SETTINGS
@given(st.one_of(_fragments, _markupish, st.text(max_size=40)))
@example("<<a>b>")
@example("a < b <i>c</i>")
@example("<?<?>>")
@example("<a<b>b>")
@example("</a<b>b>")
@example("<?a<b>c>")
def test_stripped_text_holds_no_tag_and_strips_to_itself(text):
    out = openaire._strip_tags(text)
    assert openaire._TAG.search(out) is None
    assert openaire._strip_tags(out) == out
    assert out == out.strip() and "  " not in out


# --- the record reader ----------------------------------------------------------------

_texts = st.text(max_size=12)
_maybe_texts = st.none() | _texts
_pid = st.fixed_dictionaries(
    {},
    optional={
        "scheme": st.none() | st.sampled_from(["doi", "DOI", "pmid", "x"]),
        "value": _maybe_texts,
    },
)
_pids = st.none() | st.lists(_pid, max_size=3)
_record = st.fixed_dictionaries(
    {"id": st.text(min_size=1, max_size=12)},
    optional={
        "mainTitle": _maybe_texts,
        "publicationDate": st.none()
        | st.text(max_size=10)
        | st.sampled_from(["2012-03-30", "²⁰¹²"]),
        "type": st.none() | st.sampled_from(["publication", "dataset", "software", "other", "x"]),
        "authors": st.none()
        | st.lists(st.fixed_dictionaries({}, optional={"fullName": _maybe_texts}), max_size=3),
        "descriptions": st.none() | st.lists(st.none() | _markupish | _texts, max_size=3),
        "pids": _pids,
        "instances": st.none()
        | st.lists(
            st.fixed_dictionaries({}, optional={"pids": _pids, "license": _maybe_texts}),
            max_size=3,
        ),
        "subjects": st.none()
        | st.lists(
            st.fixed_dictionaries(
                {},
                optional={
                    "subject": st.none()
                    | st.fixed_dictionaries({}, optional={"value": _maybe_texts})
                },
            ),
            max_size=3,
        ),
        "bestAccessRight": st.none()
        | st.fixed_dictionaries(
            {}, optional={"label": st.none() | st.sampled_from(["OPEN", "CLOSED", "EMBARGO", ""])}
        ),
    },
)


def _doi_values(record: dict) -> set[str]:
    pids = list(record.get("pids") or [])
    for inst in record.get("instances") or []:
        pids += inst.get("pids") or []
    return {p["value"] for p in pids if (p.get("scheme") or "").lower() == "doi" and p.get("value")}


@_SETTINGS
@given(_record)
@example(_FULL)
def test_every_well_typed_record_reads_and_keeps_its_own_values(record):
    assert openaire._is_record(record)
    r = openaire._normalize_openaire(record)
    assert r.id == f"openaire:{record['id']}" and r.source == "openaire"
    assert r.kind == (record.get("type") if record.get("type") in openaire._KINDS else "other")
    assert r.title == (record.get("mainTitle") or "")
    assert r.doi is None or r.doi in _doi_values(record)
    assert (r.doi is None) == (not _doi_values(record))
    assert [c.name for c in r.creators] == [
        a["fullName"] for a in record.get("authors") or [] if a.get("fullName")
    ]
    if r.description is not None:
        assert r.description and openaire._TAG.search(r.description) is None
    assert all(r.subjects)
    assert r.license is None or (r.license and r.license == r.license.strip())


@_SETTINGS
@given(st.none() | st.text(max_size=8))
@example("²⁰¹²")
@example("٢٠١٢-01")
def test_a_year_is_the_date_s_four_leading_decimals_or_none(date):
    year = openaire._year_of({"publicationDate": date})
    head = (date or "")[:4]
    assert year == (int(head) if len(head) == 4 and head.isdecimal() else None)


# --- search paging --------------------------------------------------------------------


def _upstream(total: int, sent: list[httpx.Request]) -> httpx.AsyncClient:
    """Serves records ``r0`` .. ``r{total-1}`` by page/pageSize, refusing past the window
    the way OpenAIRE does (HTTP 400)."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        size = int(request.url.params["pageSize"])
        page = int(request.url.params.get("page", "1"))
        if page < 1 or size < 1 or page * size > openaire._WINDOW:
            return httpx.Response(400, json={"message": "bad page"})
        ids = range((page - 1) * size, min(page * size, total))
        return httpx.Response(
            200,
            json={"header": {"numFound": total}, "results": [{"id": f"r{i}"} for i in ids]},
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _search(total: int, size: int, offset: int, sent: list[httpx.Request]):
    async with _upstream(total, sent) as c:
        return await openaire.search(c, "q", size=size, offset=offset)


@_SETTINGS
@given(
    total=st.integers(0, 12_000),
    size=st.integers(1, 80),
    offset=st.integers(0, 10_500),
)
@example(total=10_000, size=50, offset=9_950)
@example(total=10_000, size=30, offset=9_990)
@example(total=221, size=10, offset=0)
def test_a_page_is_the_upstream_records_from_the_offset_to_its_page_end(total, size, offset):
    capped = min(size, openaire.MAX_SIZE)
    page = offset // capped + 1
    sent: list[httpx.Request] = []
    with _offline():
        if page * capped > openaire._WINDOW:
            with pytest.raises(ValidationError, match=r"first 10000 records"):
                asyncio.run(_search(total, size, offset, sent))
            assert sent == []
            return
        got_total, recs = asyncio.run(_search(total, size, offset, sent))
    (req,) = sent
    assert req.url.params["pageSize"] == str(capped)
    assert req.url.params.get("page") == (str(page) if offset else None)
    assert got_total == total
    assert [r.id for r in recs] == [
        f"openaire:r{i}" for i in range(offset, min(total, page * capped))
    ]


async def _walk(total: int, size: int) -> list[str]:
    """Every page from offset 0, advancing by the records each page handed back, the
    way the router advances a stream; stops at the first empty page."""
    seen: list[str] = []
    async with _upstream(total, []) as c:
        for _ in range(total + 1):
            _, recs = await openaire.search(c, "q", size=size, offset=len(seen))
            if not recs:
                break
            seen += [r.id for r in recs]
    return seen


@_SETTINGS
@given(total=st.integers(0, 300), size=st.integers(1, 60))
@example(total=300, size=1)
@example(total=101, size=7)
def test_walking_every_page_yields_each_record_once_in_order(total, size):
    with _offline():
        seen = asyncio.run(_walk(total, size))
    assert seen == [f"openaire:r{i}" for i in range(total)]


@_SETTINGS
@given(size=st.integers(-50, 0) | st.integers(1, 50), offset=st.integers(-50, 50))
def test_an_out_of_range_argument_is_refused_unsent(size, offset):
    sent: list[httpx.Request] = []
    with _offline():
        if size < 1 or offset < 0:
            with pytest.raises(ValidationError, match=r"OpenAIRE search needs"):
                asyncio.run(_search(100, size, offset, sent))
            assert sent == []
        else:
            asyncio.run(_search(100, size, offset, sent))
            assert len(sent) == 1


# --- resolve --------------------------------------------------------------------------


async def _resolve(oid: str, sent: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"id": oid, "mainTitle": "t"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        return await openaire.resolve(c, f"openaire:{oid}")


@_SETTINGS
@given(st.text(min_size=1, max_size=20))
@example(".")
@example("..")
@example("...")
@example("a/../b")
@example("doi_dedup___::a/b?c#d %")
def test_an_id_is_sent_as_exactly_one_path_segment_or_refused(oid):
    sent: list[httpx.Request] = []
    with _offline():
        if oid in (".", ".."):
            with pytest.raises(NotFoundError, match=r"unroutable openaire id"):
                asyncio.run(_resolve(oid, sent))
            assert sent == []
            return
        r = asyncio.run(_resolve(oid, sent))
    (req,) = sent
    parent, _, segment = req.url.raw_path.rpartition(b"/")
    assert parent == _PATH and req.url.query == b""
    assert unquote(segment.decode("ascii")) == oid
    assert r.id == f"openaire:{oid}"
