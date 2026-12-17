"""Properties of the PubMed adapter (Hypothesis), driven offline through ``MockTransport``.

Each property is the module's own contract over generated input: what a DocSum
normalises to, which ids reach NCBI, which search pages are asked for, which abstract is
read, and that a paper's linked records fail one at a time.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from xml.sax.saxutils import escape

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, pubmed
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError, ValidationError

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
# Text XML 1.0 can carry: no control characters, surrogates or the two non-characters.
_xml_text = st.text(
    st.characters(codec="utf-8", exclude_categories=("Cc", "Cs"), exclude_characters="￾￿"),
    max_size=20,
)
_pmid = st.from_regex(r"[0-9]{1,12}", fullmatch=True)
_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3)
    ),
    max_leaves=8,
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch) -> None:
    async def _no_sleep(*_a: object, **_k: object) -> None:
        return None

    async def _unpaced(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)
    # NCBI is paced at 2 requests a second machine-wide; the transport here is a mock,
    # and paced, 150 examples of six requests each took minutes.
    monkeypatch.setattr(_ratelimit, "acquire", _unpaced)
    monkeypatch.delenv("NCBI_API_KEY", raising=False)


def _endpoint(request: httpx.Request) -> str:
    return request.url.path.rsplit("/", 1)[-1]


# --- _normalize_pubmed -----------------------------------------------------------------

_authors = st.lists(st.fixed_dictionaries({}, optional={"name": st.text(max_size=12)}), max_size=4)
_articleids = st.lists(
    st.fixed_dictionaries(
        {},
        optional={
            "idtype": st.sampled_from(["pubmed", "doi", "pmc", "pmcid", "mid"]),
            "value": st.text(max_size=12),
        },
    ),
    max_size=5,
)
_docs = st.fixed_dictionaries(
    {"uid": _pmid, "title": st.text(max_size=12)},
    optional={
        "booktitle": st.text(max_size=12),
        "sortpubdate": st.text(max_size=16),
        "authors": _authors,
        "articleids": _articleids,
    },
)


@_FAST
@given(_docs)
def test_a_well_typed_docsum_normalises_to_its_own_fields(doc: dict[str, Any]) -> None:
    r = pubmed._normalize_pubmed(doc)
    ids = doc.get("articleids", [])

    def first(idtype: str) -> str | None:
        return next((a["value"] for a in ids if a.get("idtype") == idtype and a.get("value")), None)

    assert (r.id, r.source, r.kind) == (f"pubmed:{doc['uid']}", "pubmed", "publication")
    assert r.title == (doc["title"] or doc.get("booktitle", ""))
    assert [c.name for c in r.creators] == [
        a["name"] for a in doc.get("authors", []) if a.get("name")
    ]
    assert r.doi == first("doi")
    assert r.identifiers == {
        k: v for k, v in (("pmid", doc["uid"]), ("doi", first("doi")), ("pmcid", first("pmc"))) if v
    }
    date = doc.get("sortpubdate", "")
    assert r.year == (int(date[:4]) if date[:4].isdigit() and len(date) >= 4 else None)


_FIELDS = ("uid", "title", "booktitle", "sortpubdate", "authors", "articleids")


@_FAST
@given(_docs, st.sampled_from(_FIELDS), _json)
def test_any_value_in_a_read_field_is_read_or_refused_as_upstream_trouble(
    doc: dict[str, Any], field: str, value: object
) -> None:
    doc = doc | {field: value}
    try:
        r = pubmed._normalize_pubmed(doc)
    except UpstreamUnavailableError:
        assert not pubmed._is_doc(doc)
    else:
        assert pubmed._is_doc(doc) and r.id == f"pubmed:{doc['uid']}"


# --- resolve: which ids reach NCBI -----------------------------------------------------


@_FAST
@given(st.one_of(_pmid, st.text(max_size=14)))
@example("١٢٣")  # Arabic-Indic digits: str.isdigit(), not a PMID
@example("123\n")
@example("０１")  # fullwidth digits
def test_only_an_ascii_decimal_pmid_is_sent_and_it_is_sent_alone(pmid: str) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"result": {"uids": []}})

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            await pubmed.resolve(client, f"pubmed:{pmid}")

    with pytest.raises(NotFoundError) as caught:
        asyncio.run(go())
    if re.fullmatch(r"[0-9]+", pmid, flags=re.ASCII):
        assert [(_endpoint(r), r.url.params["id"]) for r in sent] == [("esummary.fcgi", pmid)]
        assert str(caught.value) == f"[NotFoundError] no pubmed record for {pmid!r}"
    else:
        assert sent == []
        assert "a PMID is a decimal number" in str(caught.value)


# --- search: which pages are asked for -------------------------------------------------


@_FAST
@given(st.integers(0, 20_000), st.integers(1, 500))
@example(9998, 1)
@example(9999, 1)
@example(0, 50)
@example(0, 51)
def test_a_search_asks_for_its_window_and_refuses_past_pubmeds(offset: int, size: int) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"esearchresult": {"count": "12345", "idlist": []}})

    async def go() -> tuple[int, list]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await pubmed.search(client, "q", size=size, offset=offset)

    if offset > 9998:
        with pytest.raises(ValidationError, match=f"offset {offset} is past them"):
            asyncio.run(go())
        assert sent == []
        return
    assert asyncio.run(go()) == (12345, [])
    [request] = sent
    params = request.url.params
    assert _endpoint(request) == "esearch.fcgi"
    assert params["retmax"] == str(min(size, pubmed.MAX_SIZE))
    assert params.get("retstart") == (str(offset) if offset else None)


# --- _abstract_for: which abstract is read ---------------------------------------------

_sections = st.lists(_xml_text, max_size=3)


def _abstract(tag: str, texts: list[str]) -> str:
    return f"<{tag}>{''.join(f'<AbstractText>{escape(t)}</AbstractText>' for t in texts)}</{tag}>"


def _joined(texts: list[str]) -> str | None:
    return " ".join(t.strip() for t in texts if t.strip()) or None


@_FAST
@given(st.none() | _sections, st.lists(_sections, max_size=3))
@example(["  ", ""], [["Other."]])  # an abstract of blanks reads as none of its own
def test_the_abstract_is_the_articles_own_else_its_first_other_abstract(
    own: list[str] | None, others: list[list[str]]
) -> None:
    body = (
        "<PubmedArticleSet><PubmedArticle><MedlineCitation><Article>"
        f"{_abstract('Abstract', own) if own is not None else ''}</Article>"
        f"{''.join(_abstract('OtherAbstract', o) for o in others)}"
        "</MedlineCitation></PubmedArticle></PubmedArticleSet>"
    )

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body)

    async def go() -> tuple[str | None, str | None]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await pubmed._abstract_for(client, "42")

    expected = _joined(own or []) or (_joined(others[0]) if others else None)
    assert asyncio.run(go()) == (expected, None)


# --- _links_via_elink: one bad linked record is that record's failure ------------------

_readable = st.lists(
    st.tuples(st.integers(1, 10**6), st.booleans()), max_size=5, unique_by=lambda t: t[0]
)


def _summary(db: str, uid: str, readable: bool) -> dict[str, Any]:
    if db == "sra":
        acc = f' acc="SRX{uid}"' if readable else ""
        return {"uid": uid, "expxml": f"<Experiment{acc}/>", "runs": ""}
    key = "accession" if db == "gds" else "project_acc"
    prefix = "GSE" if db == "gds" else "PRJNA"
    return {"uid": uid, key: f"{prefix}{uid}" if readable else ""}


_TARGET = {"sra": "sra:SRX{}", "gds": "geo:GSE{}", "bioproject": "bioproject:PRJNA{}"}
_WHY = {
    "sra": "expxml names no Experiment accession",
    "gds": "no accession",
    "bioproject": "no project_acc",
}


@_FAST
@given(st.fixed_dictionaries({db: _readable for db in pubmed._ELINK_DBS}))
def test_every_readable_linked_record_is_linked_and_every_unreadable_one_named(
    linked: dict[str, list[tuple[int, bool]]],
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        db = params["db"]
        if _endpoint(request) == "elink.fcgi":
            uids = [str(u) for u, _ in linked[db]]
            return httpx.Response(200, json={"linksets": [{"linksetdbs": [{"links": uids}]}]})
        ok = {str(u): r for u, r in linked[db]}
        uids = params["id"].split(",")
        docs = {u: _summary(db, u, ok[u]) for u in uids}
        return httpx.Response(200, json={"result": {"uids": uids, **docs}})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await pubmed._links_via_elink(client, "42")

    links, cut, error = asyncio.run(go())
    order = [(db, str(u), r) for db in pubmed._ELINK_DBS for u, r in linked[db]]
    assert [lnk.target_id for lnk in links] == [_TARGET[db].format(u) for db, u, r in order if r]
    assert {lnk.rel for lnk in links} <= {"has_data"}
    assert cut is None
    assert error == (
        "; ".join(
            f"NCBI esummary ({db}) answered an unreadable summary for uid {u!r}: {_WHY[db]}"
            for db, u, r in order
            if not r
        )
        or None
    )
