"""Each RCSB PDB answer or caller input beside how the adapter must read it.

Found by the 2026-12-15 correctness review of ``pdb.py``:

- A search hit with no ``identifier``, a non-object hit, or one whose identifier is not a
  PDB id failed the whole pdb page: a bare ``KeyError``/``TypeError`` from
  ``hit["identifier"]``, or a GraphQL syntax error from the identifier pasted into the
  hydration query. One bad hit must cost that hit only.
- ``resolve`` upper-cased the id before checking it, and ``str.upper`` maps some
  non-ASCII letters to ASCII (``ß`` to ``SS``, ``ﬀ`` to ``FF``, dotless ``ı`` to ``I``),
  so ``pdb:1ßA`` resolved the different entry 1SSA instead of being refused as malformed.
- ``_taxa`` took ``isinstance(taxid, int)`` as its int check, which ``True`` passes, so
  a boolean taxid became taxon 1 (NCBI's root).

The property tests at the end drive the module's invariants with generated input.
No network: every request goes to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, pdb
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import Creator, FundingRef, Link, Taxon

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


def _entry(rid: str) -> dict:
    return {
        "rcsb_id": rid,
        "struct": {"title": f"Structure {rid}"},
        "database_2": [{"database_id": "PDB", "pdbx_DOI": f"10.2210/pdb{rid.lower()}/pdb"}],
    }


# RCSB's answer to a query string it cannot parse: HTTP 200, ``errors``, no ``data``.
_SYNTAX_ERROR = {"errors": [{"message": "Invalid Syntax : offending token"}]}
_QUOTED = re.compile(r'"([^"]*)"')


class _Rcsb:
    """Search answers ``hits``; GraphQL answers the entries named in a well-formed query
    (every quoted id a PDB id) and a syntax error to any other, as RCSB does."""

    def __init__(self, hits: object, total: int = 99) -> None:
        self.hits = hits
        self.total = total
        self.gql: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "search.rcsb.org":
            return httpx.Response(200, json={"total_count": self.total, "result_set": self.hits})
        query = json.loads(request.content)["query"]
        self.gql.append(query)
        ids = _QUOTED.findall(query)
        if not all(re.fullmatch(r"[A-Za-z0-9_]{4,12}", i) for i in ids):
            return httpx.Response(200, json=_SYNTAX_ERROR)
        if query != pdb._GQL.format(ids=",".join(f'"{i}"' for i in ids)):
            return httpx.Response(200, json=_SYNTAX_ERROR)
        return httpx.Response(200, json={"data": {"entries": [_entry(i) for i in ids]}})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"score": 1.0},  # no identifier: KeyError
        "1ABC",  # not an object: TypeError
        None,
        {"identifier": None},  # sent as the id "None"
        {"identifier": 1234},
        {"identifier": '1ABC"]){x}#'},  # closes the GraphQL string
        {"identifier": "1ABC\n"},  # a raw newline inside a GraphQL string
        {"identifier": "1A"},  # too short to be a PDB id
    ],
)
async def test_a_malformed_search_hit_costs_that_hit_not_the_page(bad):
    srv = _Rcsb([{"identifier": "1GOJ"}, bad, {"identifier": "1BG2"}], total=3)
    async with srv.client() as c:
        total, recs = await pdb.search(c, "kinesin")
    # Positive control in the same answer: the well-formed hits around it are returned,
    # hydrated in one query that names only them.
    assert total == 3
    assert [r.id for r in recs] == ["pdb:1GOJ", "pdb:1BG2"]
    assert srv.gql == [pdb._GQL.format(ids='"1GOJ","1BG2"')]


@pytest.mark.asyncio
async def test_a_page_of_only_malformed_hits_is_empty_and_skips_hydration():
    srv = _Rcsb([{"score": 1.0}, {"identifier": "x"}], total=2)
    async with srv.client() as c:
        assert await pdb.search(c, "kinesin") == (2, [])
    assert srv.gql == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given_id", "folded"),
    [
        ("pdb:1ßA", "1SSA"),  # ß upper-cases to SS
        ("pdb:1bﬀ", "1BFF"),  # the ff ligature upper-cases to FF
        ("pdb:ıabc", "IABC"),  # dotless i upper-cases to I
        ("pdb:1ſbc", "1SBC"),  # long s upper-cases to S
    ],
)
async def test_resolve_refuses_a_non_ascii_id_instead_of_resolving_its_case_fold(given_id, folded):
    srv = _Rcsb([])
    async with srv.client() as c:
        with pytest.raises(NotFoundError) as err:
            await pdb.resolve(c, given_id)
        assert srv.gql == [], f"{given_id!r} was looked up as {folded}"
        # Positive control: the ASCII id it folds to, typed as such, still resolves.
        assert (await pdb.resolve(c, f"pdb:{folded.lower()}")).id == f"pdb:{folded}"
    assert str(err.value) == f"[NotFoundError] malformed PDB id {given_id!r}"


def test_a_boolean_taxid_is_not_taxon_one():
    entry = {
        "polymer_entities": [
            {
                "rcsb_entity_source_organism": [
                    {"ncbi_taxonomy_id": True, "ncbi_scientific_name": "Homo sapiens"},
                    {"ncbi_taxonomy_id": 9606, "ncbi_scientific_name": "Homo sapiens"},
                ]
            }
        ]
    }
    # The int beside it is kept (positive control); the boolean is no taxid at all.
    assert pdb._taxa(entry) == [Taxon(taxid=9606, name="Homo sapiens")]


# --- properties -----------------------------------------------------------------------

_ID_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
_pdb_ids = st.text(alphabet=_ID_CHARS, min_size=4, max_size=12)
_json_scalars = st.none() | st.booleans() | st.integers() | st.text(max_size=8)
_hits = st.one_of(
    st.fixed_dictionaries({"identifier": _pdb_ids}),
    st.fixed_dictionaries({"identifier": _json_scalars}),
    st.dictionaries(st.text(max_size=8), _json_scalars, max_size=3),
    _json_scalars,
)


@given(st.lists(_hits, max_size=12))
@_FAST
def test_search_returns_exactly_the_well_formed_hits_in_order(hits):
    """Whatever the hit list holds, search returns one record per hit whose identifier is
    a PDB id, in hit order, and never raises past them."""
    srv = _Rcsb(hits, total=len(hits))

    async def run() -> tuple[int, list]:
        async with srv.client() as c:
            return await pdb.search(c, "q")

    total, recs = asyncio.run(run())
    good = [
        h["identifier"]
        for h in hits
        if isinstance(h, dict)
        and isinstance(h.get("identifier"), str)
        and re.fullmatch(r"[A-Za-z0-9_]{4,12}", h["identifier"])
    ]
    assert total == len(hits)
    assert [r.id for r in recs] == [f"pdb:{i}" for i in good]
    assert srv.gql == ([pdb._GQL.format(ids=",".join(f'"{i}"' for i in good))] if good else [])


@given(st.text(max_size=20))
@example("1ßA")
@example(" 1bg2 ")
@_FAST
def test_resolve_looks_up_only_an_ascii_pdb_id(raw):
    """Any id either resolves the ASCII PDB id it names (upper-cased) or is refused as
    one of the package's own errors before any request; nothing else escapes."""
    srv = _Rcsb([])
    rid = f"pdb:{raw}"

    async def run():
        async with srv.client() as c:
            return await pdb.resolve(c, rid)

    stripped = raw.strip()
    if re.fullmatch(r"[A-Za-z0-9_]{4,12}", stripped):
        assert asyncio.run(run()).id == f"pdb:{stripped.upper()}"
        assert srv.gql == [pdb._GQL.format(ids=f'"{stripped.upper()}"')]
    else:
        with pytest.raises(NotFoundError, match="malformed PDB id"):
            asyncio.run(run())
        assert srv.gql == []


@given(st.text(max_size=40), st.integers(0, 10_000), st.integers(1, pdb.MAX_SIZE))
@_FAST
def test_search_body_round_trips_any_query(query, start, rows):
    assert json.loads(pdb._search_body(query, start, rows)) == {
        "query": {"type": "terminal", "service": "full_text", "parameters": {"value": query}},
        "return_type": "entry",
        "request_options": {"paginate": {"start": start, "rows": rows}},
    }


_organism = st.fixed_dictionaries(
    {
        "ncbi_taxonomy_id": st.none() | st.booleans() | st.integers(-5, 50) | st.text(max_size=3),
        "ncbi_scientific_name": st.none() | st.sampled_from(["", "a", "b", "c"]),
    }
)
_entities = st.lists(
    st.none()
    | st.fixed_dictionaries({"rcsb_entity_source_organism": st.none() | st.lists(_organism)}),
    max_size=4,
)


@given(_entities)
@_FAST
def test_taxa_are_the_first_named_int_taxid_of_each_organism(entities):
    entry = {"polymer_entities": entities}
    rows = [o for pe in entities if pe for o in (pe["rcsb_entity_source_organism"] or [])]
    expected: dict[int, str] = {}
    for o in rows:
        t, n = o["ncbi_taxonomy_id"], o["ncbi_scientific_name"]
        if type(t) is int and n and t not in expected:
            expected[t] = n
    taxa = pdb._taxa(entry)
    assert [(x.taxid, x.name) for x in taxa] == list(expected.items())
    assert all(type(x.taxid) is int for x in taxa)


_authors = st.lists(
    st.none()
    | st.fixed_dictionaries(
        {"name": st.none() | st.text(max_size=5)},
        optional={"pdbx_ordinal": st.none() | st.integers(-3, 20)},
    ),
    max_size=8,
)


@given(_authors)
@_FAST
def test_creators_are_every_named_author_by_ordinal(authors):
    named = [a for a in authors if a and a["name"]]
    creators = pdb._creators({"audit_author": authors})
    # Every named author once, none invented; ordinals ascending, ties in given order.
    key = [a.get("pdbx_ordinal") or 0 for a in named]
    order = sorted(range(len(named)), key=lambda i: key[i])
    assert creators == [Creator(name=named[i]["name"]) for i in order]


_supports = st.lists(
    st.none()
    | st.fixed_dictionaries(
        {
            "funding_organization": st.none() | st.sampled_from(["", "NIH", "ERC"]),
            "grant_number": st.none() | st.text(max_size=5),
        }
    ),
    max_size=6,
)


@given(_supports)
@_FAST
def test_funding_is_one_row_per_named_funder_in_order(supports):
    assert pdb._funding({"pdbx_audit_support": supports}) == [
        FundingRef(funder=s["funding_organization"], award=s["grant_number"])
        for s in supports
        if s and s["funding_organization"]
    ]


_db2 = st.lists(
    st.none()
    | st.fixed_dictionaries(
        {
            "database_id": st.sampled_from(["PDB", "WWPDB", "EMDB", "pdb", None]),
            "pdbx_DOI": st.none() | st.sampled_from(["", "10.2210/pdb1abc/pdb", "10.1/x"]),
        }
    ),
    max_size=5,
)


@given(_db2)
@_FAST
def test_entry_doi_is_the_first_pdb_row_with_a_doi(rows):
    expected = next(
        (r["pdbx_DOI"] for r in rows if r and r["database_id"] == "PDB" and r["pdbx_DOI"]),
        None,
    )
    assert pdb._entry_doi({"database_2": rows}) == expected


@given(_pdb_ids, st.none() | st.text(max_size=6), st.none() | st.integers(1, 10**8))
@_FAST
def test_normalize_names_the_entry_and_links_its_landing_page_first(rid, paper, pmid):
    entry = {
        "rcsb_id": rid,
        "rcsb_primary_citation": {"pdbx_database_id_DOI": paper, "pdbx_database_id_PubMed": pmid},
    }
    r = pdb._normalize(entry)
    assert (r.id, r.source, r.kind) == (f"pdb:{rid}", "pdb", "dataset")
    assert r.links[0] == Link(rel="landing_page", target_id=f"https://www.rcsb.org/structure/{rid}")
    assert [x.target_id for x in r.links if x.rel == "described_in"] == ([paper] if paper else [])
    assert r.identifiers == ({"pmid": str(pmid)} if pmid else {})
    assert r.doi is None  # never constructed from the id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {},
        {"entries": "1BG2"},
        {"entries": {"rcsb_id": "1BG2"}},
        {"entries": [1]},
        {"entries": ["1BG2"]},
    ],
)
async def test_an_entries_answer_off_schema_is_an_outage_not_no_entry(data):
    """``entries`` is ``[CoreEntry]``: null, or a list of objects and nulls. Anything else
    is retried and then an outage, never read as "RCSB PDB has no entry"."""
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    answer = {"body": {"data": data}}
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=answer["body"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(UpstreamUnavailableError, match="no entries list") as err:
            await pdb.resolve(c, "pdb:1BG2")
        assert not isinstance(err.value, NotFoundError)
        assert len(calls) == pdb.MAX_RETRIES
        # Positive controls: a null list is RCSB's "none of these", an entry list resolves.
        answer["body"] = {"data": {"entries": None}}
        with pytest.raises(NotFoundError, match="has no entry 1BG2"):
            await pdb.resolve(c, "pdb:1BG2")
        answer["body"] = {"data": {"entries": [None, _entry("1BG2")]}}
        assert (await pdb.resolve(c, "pdb:1BG2")).doi == "10.2210/pdb1bg2/pdb"
