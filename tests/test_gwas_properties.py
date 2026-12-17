"""Invariants of the GWAS Catalog adapter, driven with generated input (Hypothesis).

No network: every request goes to an ``httpx.MockTransport`` that pages a generated
study list the way the v2 API does (``size`` + zero-based ``page``, no ``_embedded`` on a
page holding no rows; shapes in ``test_gwas_answers.py``).
"""

from __future__ import annotations

import asyncio
import re

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, gwas
from data_aggregator_mcp.errors import NotFoundError
from tests.test_gwas_answers import _PUBLICATION, _RECORD

_SETTINGS = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)


def _run(coro):
    """One example's requests, with the courtesy rate limit refilled: conftest resets it
    per test, and one property sends hundreds of requests to the one host."""
    _ratelimit.reset()
    return asyncio.run(coro)


def _paging_catalog(accs: list[str], sent: list[httpx.Request]) -> httpx.AsyncClient:
    """A Catalog holding ``accs`` for every trait, paged as v2 pages them."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        size, page = int(request.url.params["size"]), int(request.url.params["page"])
        chunk = accs[page * size : (page + 1) * size]
        body: dict = {"page": {"size": size, "totalElements": len(accs), "number": page}}
        if chunk:  # v2 leaves `_embedded` out of a page that holds no rows
            body["_embedded"] = {
                "studies": [{"accession_id": a, "disease_trait": "Asthma"} for a in chunk]
            }
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)


_ACCS = st.lists(st.integers(0, 10**8), max_size=130, unique=True).map(
    lambda ns: [f"GCST{n:06d}" for n in ns]
)


@_SETTINGS
@given(accs=_ACCS, size=st.integers(1, 80), offset=st.integers(0, 200))
def test_a_search_page_is_the_catalog_rows_from_offset_to_the_end_of_its_page(accs, size, offset):
    """search(size, offset) answers the rows from ``offset`` up to the end of the upstream
    page that holds it, in Catalog order, with the Catalog's total; one request, never
    more than ``MAX_SIZE`` rows asked for."""
    sent: list[httpx.Request] = []

    async def go():
        async with _paging_catalog(accs, sent) as c:
            return await gwas.search(c, "asthma", size=size, offset=offset)

    total, recs = _run(go())
    capped = min(size, gwas.MAX_SIZE)
    end = (offset // capped + 1) * capped
    assert total == len(accs)
    assert [r.id for r in recs] == [f"gwas:{a}" for a in accs[offset:end]]
    assert len(sent) == 1 and int(sent[0].url.params["size"]) == capped
    assert len(recs) <= capped


@_SETTINGS
@given(accs=_ACCS, size=st.integers(1, 80), start=st.integers(0, 60))
def test_paging_by_rows_returned_reads_every_study_once(accs, size, start):
    """A caller that advances its offset by the rows it was given (the router does)
    reads every study from ``start`` exactly once, in order, and stops at the total."""
    sent: list[httpx.Request] = []

    async def go():
        seen: list[str] = []
        offset = start
        async with _paging_catalog(accs, sent) as c:
            while True:
                total, recs = await gwas.search(c, "asthma", size=size, offset=offset)
                if not recs:
                    return total, seen, offset
                seen += [r.id for r in recs]
                offset += len(recs)

    total, seen, last = _run(go())
    assert total == len(accs)
    assert seen == [f"gwas:{a}" for a in accs[start:]]
    assert last == max(start, len(accs))


_ID_CHARS = st.sampled_from(list("GCSTgcst0123456789 :/._\n") + ["ſ", "K", "٣", "１"])


@_SETTINGS
@given(local=st.text(_ID_CHARS, max_size=16))
@example(local="gcst000028")  # case and surrounding space are not part of the id
@example(local=" GCST000028\n")
@example(local="GCST" + "1" * 70_000)  # longer than any URL httpx will build
@example(local="GCST" + "1" * 13)
@example(local="GCST" + "9" * 12)
@example(local="GCſT1")  # LATIN SMALL LETTER LONG S upper-cases to "S"
def test_resolve_sends_a_request_only_for_a_well_formed_accession(local):
    """A malformed id is refused as ``NotFoundError`` before any request, so the only
    errors resolve can raise for an id are the package's own; a well-formed one is
    fetched at its canonical (upper-case, stripped) accession."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if "/publications/" in request.url.path:
            return httpx.Response(200, json=_PUBLICATION)
        acc = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=dict(_RECORD, accession_id=acc))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as c:
            return await gwas.resolve(c, f"gwas:{local}")

    acc = local.strip().upper()
    if re.fullmatch(r"GCST[0-9]{1,12}", acc):
        r = _run(go())
        assert r.id == f"gwas:{acc}"
        assert sent[0].url.path == f"/gwas/rest/api/v2/studies/{acc}"
    else:
        with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] malformed GWAS id "):
            _run(go())
        assert sent == []


_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3)
    ),
    max_leaves=12,
)
_STUDY_FIELDS = st.fixed_dictionaries(
    {},
    optional={
        "accession_id": st.one_of(st.from_regex(r"GCST[0-9]{1,12}", fullmatch=True), _JSON),
        "pubmed_id": st.one_of(st.integers(-(10**12), 10**12), _JSON),
        "disease_trait": st.one_of(st.text(max_size=20), _JSON),
    },
)
_PUB_FIELDS = st.fixed_dictionaries(
    {},
    optional={
        "title": st.one_of(st.text(max_size=20), _JSON),
        "publication_date": st.one_of(st.text("0123456789-", max_size=12), _JSON),
    },
)


@_SETTINGS
@given(study=_STUDY_FIELDS, pub=_PUB_FIELDS)
def test_what_the_checks_pass_the_reader_reads(study, pub):
    """Every study and publication body either fails its check with the envelope error
    (retried, then reported as upstream trouble) or reads into a record: id from the
    accession, a non-empty title, the PMID only when there is one."""
    try:
        gwas._check_study(study)
        gwas._check_publication(pub)
    except _http.UpstreamEnvelopeError:
        return
    r = gwas._normalize(study, pub)
    assert r.id == f"gwas:{study['accession_id']}" and r.source == "gwas"
    assert r.title and r.kind == "study"
    pmid = study.get("pubmed_id")
    assert r.identifiers == ({"pmid": str(pmid)} if pmid else {})
    assert r.subjects == ([study["disease_trait"]] if study.get("disease_trait") else [])


@_SETTINGS
@given(
    body=st.dictionaries(st.sampled_from(["page", "_embedded", "x"]), _JSON, max_size=3),
    first=st.integers(0, 100),
)
def test_a_page_check_refuses_only_with_the_envelope_error(body, first):
    """Any JSON object is a valid page or an ``UpstreamEnvelopeError``, never a bare
    ``AttributeError``/``TypeError`` from the check reading it."""
    try:
        gwas._check_page(body, first=first)
    except _http.UpstreamEnvelopeError:
        return
    assert type(body["page"]["totalElements"]) is int
