"""The MassIVE adapter on inputs its verbatim answers do not hold, and its invariants
checked over generated rows and queries (Hypothesis).

The answers here are built from S15's verbatim row (``tests/test_massive.py``) with one
field changed, or generated whole and served by a fake QueryDatasets that answers as the
real one was probed to (2026-10-12): the words of the text ORed, each matched as a
case-insensitive substring of a row's title, description, keywords and species, rows
oldest first, and ``total_rows`` the count as a string.
"""

from __future__ import annotations

import asyncio
import json
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, massive
from data_aggregator_mcp._relevance import _names, query_terms
from data_aggregator_mcp._relevance import _normalize as normalize_words
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from tests.test_massive import S15, _answer, _row, _search, _tick

_PROPS = settings(
    max_examples=60,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def instant(_delay):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", instant)


# --- one bad field, one bad record ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pi_name_that_is_not_text_drops_that_name_not_the_page():
    """A PI's ``name`` reached ``Creator(name=...)`` unchecked: a number raised pydantic's
    ValidationError out of ``search``, and the router dropped every MassIVE hit of the
    page for one field of one row. A blank name was kept as a creator named "  "."""
    bad = _row(pis=[{"name": 5}, {"name": "  "}, {"name": None}, {"name": " Matthieu Leray "}])
    other = _row(dataset="MSV000101300", pis=[{"name": "Andrew Allen"}])
    (total, recs), _ = await _search("resilience", {"resilience": _answer([bad, other])})
    assert total == 2
    by_id = {r.id: [c.name for c in r.creators] for r in recs}
    assert by_id == {
        f"massive:{S15}": ["Matthieu Leray"],
        "massive:MSV000101300": ["Andrew Allen"],  # positive control: the other row whole
    }
    # The same row with its names verbatim is read as before.
    (_, recs), _ = await _search("resilience", {"resilience": _answer([_row()])})
    assert [c.name for c in recs[0].creators] == ["Matthieu Leray"]


@pytest.mark.parametrize("count", ["²", "١٢", "1²", " 3", "3 ", "", "-1", "+3", "3.0"])
@pytest.mark.asyncio
async def test_a_count_that_is_not_ascii_digits_is_a_malformed_answer(count):
    """``str.isdigit`` is true of "²", which ``int`` refuses: the count passed ``_check``
    and its ValueError left ``search`` as a bare ValueError, which reads as a refused
    query, not as MassIVE answering out of shape."""
    body = json.dumps({"total_rows": count, "row_data": []}).encode()
    with pytest.raises(UpstreamUnavailableError, match="MassIVE search"):
        await _search("heatwave", {"heatwave": body})
    # Positive control: an ASCII count is read.
    (total, _), _ = await _search("heatwave", {"heatwave": _answer([_row()], total=1)})
    assert total == 1


@pytest.mark.asyncio
async def test_a_species_named_by_its_taxon_alone_adds_no_blank_organism():
    """``_list`` drops blank items, but the taxon suffix was cut after it, so an item of
    the suffix alone came out as an organism named ""."""
    row = _row(species_resolved="(NCBITaxon:9606)###Pocillopora verrucosa (NCBITaxon:203993)")
    (_, recs), _ = await _search("resilience", {"resilience": _answer([row])})
    assert recs[0].organism == ["Pocillopora verrucosa"]  # positive control: the name kept


@pytest.mark.asyncio
async def test_each_row_is_normalized_once_a_search_not_once_a_word():
    """A row's text was normalized again for every word it was tested for: 5,000 rows
    and 6 words held the event loop 0.8 s (2026-12-15), and the fill tests them again."""
    calls: list[str] = []

    def counting(text: str) -> str:
        calls.append(text)
        return normalize_words(text)

    rows = [_row(), _row(dataset="MSV000101300"), _row(dataset="MSV000101301")]
    answers = {w: _answer(rows) for w in ("resilience", "pacific", "corals")}
    with mock.patch.object(massive, "_normalize_words", counting):
        (total, recs), _ = await _search("resilience pacific corals", answers)
        assert len(calls) == 3  # one a row, for three words
        calls.clear()
        # The fill tests the same rows again for some of the words: still once a row.
        await _search("resilience pacific corals zzqx", answers, some_words=True)
        assert len(calls) == 3
    # Positive control: what is matched is unchanged; all three name every word.
    assert total == 3 and [r.id for r in recs][0] == "massive:MSV000101301"


# --- _once and _forget ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_left_by_another_loop_is_replaced_and_not_forgotten_for_it():
    """A task in ``_PENDING`` from a loop that has gone (a test's, or a restarted
    server's) cannot be awaited here: a new one is made, and when the old one finishes it
    must not remove its successor."""
    other = asyncio.new_event_loop()
    try:
        stale = mock.Mock(spec=asyncio.Task)
        stale.get_loop.return_value = other
        massive._PENDING[("k",)] = stale

        async def make() -> int:
            return 7

        assert await massive._once(("k",), make) == 7
        await _tick()
        assert ("k",) not in massive._PENDING  # its own task forgotten once answered

        # The old task finishing after its successor was made leaves the successor.
        loop = asyncio.get_running_loop()
        old, new = loop.create_task(make()), loop.create_task(make())
        massive._PENDING[("j",)] = new
        assert (await old, await new) == (7, 7)
        massive._forget(("j",), old)
        assert massive._PENDING[("j",)] is new
        massive._forget(("j",), new)  # positive control: its own task is forgotten
        assert massive._PENDING == {}
    finally:
        other.close()


# --- properties ----------------------------------------------------------------------------

# Words that hold one another ("wave" in "heatwave" and "waves"), a plural, a word of two
# letters (required, never sent beside a longer one) and a stop word.
_VOCAB = ["coral", "reef", "heat", "heatwave", "wave", "waves", "lipid", "ms", "of"]
_FIELD_TEXT = st.lists(st.sampled_from([*_VOCAB, "Coral", "HEAT-wave", "x"]), max_size=4).map(
    " ".join
)


@st.composite
def _rows(draw) -> list[dict]:
    """Up to 25 valid rows with distinct accessions, oldest first, as the server sends."""
    ids = sorted(draw(st.sets(st.integers(1, 999_999_999), max_size=25)))
    rows = []
    for i in ids:
        species = draw(st.lists(_FIELD_TEXT, max_size=2))
        rows.append(
            {
                "dataset": f"MSV{i:09d}",
                "title": draw(_FIELD_TEXT),
                "description": draw(st.one_of(st.none(), st.just("null"), _FIELD_TEXT)),
                "keywords": draw(st.one_of(st.none(), _FIELD_TEXT.map(lambda s: s + "###"))),
                "species_resolved": "###".join(f"{s} (NCBITaxon:1)" for s in species),
                "create_time": draw(st.sampled_from([None, "2024-07-23 18:30:29.0", ""])),
                "px": draw(st.sampled_from([None, "", "PXD012345", "PXD1"])),
                "pis": draw(st.lists(st.fixed_dictionaries({"name": _FIELD_TEXT}), max_size=2)),
            }
        )
    return rows


def _searched(r: dict) -> str:
    return " ".join(r.get(f) or "" for f in massive._TEXT_FIELDS).casefold()


def _hits(rows: list[dict], text: str) -> list[dict]:
    """The rows QueryDatasets answers ``text`` with: any of its words as a substring."""
    words = text.casefold().split()
    return [r for r in rows if any(w in _searched(r) for w in words)]


def _server(rows: list[dict], sent: list) -> httpx.AsyncClient:
    """QueryDatasets as probed: the text's words ORed, each a case-insensitive substring
    of a row's searched fields; ``pageSize`` rows from ``offset``, oldest first. Each
    request is noted in ``sent`` as ``(text, pageSize, offset)``."""

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.path.endswith("/MassiveServlet"):
            sent.append(f"info:{params['massiveid']}")
            return httpx.Response(404, text="no such dataset")
        text = json.loads(params["query"])["full_search_input"]
        size, offset = int(params["pageSize"]), int(params["offset"])
        sent.append((text, size, offset))
        hits = _hits(rows, text)
        body = {"total_rows": str(len(hits)), "row_data": hits[offset : offset + size]}
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _run_search(rows: list[dict], query: str, **kw) -> tuple[tuple[int, list], list]:
    massive._COUNTS.clear()  # each example its own session
    _ratelimit.reset()  # and its own full bucket: pacing is not under test here
    sent: list = []

    async def go():
        async with _server(rows, sent) as c:
            return await massive.search(c, query, **kw)

    return asyncio.run(go()), sent


def _requests(rows: list[dict], terms: list[str], *, read_words: int) -> list[tuple]:
    """The module docstring's budget: each word sent counted with one row, then the rows
    of the ``read_words`` rarest words that match anything (fewest matches first, ties by
    the word), each read once and whole while under ``MAX_ROWS``."""
    sent = [t for t in terms if len(t) >= massive._MIN_SENT] or terms
    counted = sorted((len(_hits(rows, t)), t) for t in sent)
    reads = [(t, n, 0) for n, t in counted if n][:read_words]
    if counted[0][0] == 0:  # the rarest matches nothing: the every-word search reads none
        reads = reads if read_words > 1 else []
    return sorted([(t, 1, 0) for t in sent] + reads)


def _names_every(r: dict, terms: list[str]) -> bool:
    return all(_names(massive._text(r), t) for t in terms)


_QUERY = st.lists(st.sampled_from(_VOCAB), min_size=1, max_size=3).map(" ".join)


@_PROPS
@given(rows=_rows(), query=_QUERY)
def test_search_returns_exactly_the_datasets_naming_every_word_newest_first(rows, query):
    terms = query_terms(query)
    if not terms:
        with pytest.raises(ValueError, match="needs a word"):
            _run_search(rows, query)
        return
    want = [f"massive:{r['dataset']}" for r in reversed(rows) if _names_every(r, terms)]
    (total, recs), sent = _run_search(rows, query, size=massive.MAX_SIZE)
    assert (total, [r.id for r in recs]) == (len(want), want)
    # Every word long enough is sent alone (a short one only when it is all there is),
    # counted once; then the rarest word's rows are read once, if it matches anything.
    assert sorted(sent) == _requests(rows, terms, read_words=1)


@_PROPS
@given(rows=_rows(), query=_QUERY, size=st.integers(0, 60), offset=st.integers(0, 30))
def test_search_pages_are_windows_of_one_list(rows, query, size, offset):
    if not query_terms(query):
        return
    (total, every), _ = _run_search(rows, query, size=massive.MAX_SIZE)
    (paged_total, page), _ = _run_search(rows, query, size=size, offset=offset)
    assert paged_total == total
    assert page == every[offset : offset + min(size, massive.MAX_SIZE)]


@_PROPS
@given(rows=_rows(), query=_QUERY)
def test_the_fill_holds_only_datasets_naming_some_but_not_every_word(rows, query):
    terms = query_terms(query)
    if not terms:
        return
    (_, every), _ = _run_search(rows, query, size=massive.MAX_SIZE)
    (total, some), sent = _run_search(rows, query, size=massive.MAX_SIZE, some_words=True)
    assert total == len(some) and len({r.id for r in some}) == len(some)
    if len(every) >= massive._FILL_BELOW:
        assert some == []
        assert sorted(sent) == _requests(rows, terms, read_words=1)
    else:
        # The fill reads the two rarest words that match anything, each once.
        assert sorted(sent) == _requests(rows, terms, read_words=massive._FILL_WORDS)
    by_id = {f"massive:{r['dataset']}": r for r in rows}
    for r in some:
        held = [t for t in terms if _names(massive._text(by_id[r.id]), t)]
        assert 0 < len(held) < len(terms), (r.id, held)
    # Ranked by the words held, never fewer before more.
    held_counts = [sum(_names(massive._text(by_id[r.id]), t) for t in terms) for r in some]
    assert held_counts == sorted(held_counts, reverse=True)


@_PROPS
@given(rows=_rows())
def test_a_row_reads_into_a_record_of_its_own_fields(rows):
    for row in rows:
        massive._check({"total_rows": "1", "row_data": [row]})  # every generated row valid
        r = massive._normalize(row)
        acc = row["dataset"]
        assert (r.id, r.accessions[0], r.title) == (f"massive:{acc}", acc, row["title"])
        assert r.accessions[1:] == (["PXD012345"] if row["px"] == "PXD012345" else [])
        for text in [*r.organism, *r.subjects, *(c.name for c in r.creators)]:
            assert text and text == text.strip() and "###" not in text
        assert len(set(r.organism)) == len(r.organism)
        assert not any(o.endswith(")") and "NCBITaxon:" in o for o in r.organism)
        assert r.description is None or (r.description.strip() and r.description != "null")


@_PROPS
@given(count=st.text(max_size=6))
def test_check_accepts_a_count_exactly_when_int_reads_it_as_digits(count):
    body = {"total_rows": count, "row_data": []}
    if count.isascii() and count.isdigit():
        massive._check(body)
        assert int(count) >= 0
    else:
        with pytest.raises(_http.UpstreamEnvelopeError, match="no MassIVE dataset list"):
            massive._check(body)


@_PROPS
@given(rows=st.lists(st.integers(1, 50), max_size=30))
def test_newest_first_is_each_dataset_once_by_accession_descending(rows):
    dicts = [{"dataset": f"MSV{i:09d}", "n": k} for k, i in enumerate(rows)]
    out = massive._newest_first(dicts)
    ids = [r["dataset"] for r in out]
    assert ids == sorted(set(ids), reverse=True) and set(ids) == {d["dataset"] for d in dicts}


@_PROPS
@given(
    rid=st.text(max_size=20)
    | st.from_regex(r"\A\s?[Mm][Ss][Vv][0-9]{8,10}\s?\Z")
    | st.from_regex(r"\AMSV[0-9]{9}\Z")
)
def test_resolve_of_any_id_is_a_record_of_it_or_not_found(rid):
    """No id escapes as anything but NotFoundError; a malformed one sends nothing, and a
    well-formed one the server does not hold asks both the query and the servlet."""
    _ratelimit.reset()
    sent: list = []

    async def go():
        async with _server([], sent) as c:
            return await massive.resolve(c, f"massive:{rid}")

    with pytest.raises(NotFoundError):
        asyncio.run(go())
    acc = rid.strip().upper()
    if massive._ID_RE.fullmatch(acc):
        assert len(sent) == 2 and set(sent) == {(acc, 5, 0), f"info:{acc}"}
    else:
        assert sent == []
