"""Property-based tests (Hypothesis) of the omics adapter's invariants.

Deterministic (``derandomize=True``, no example database) and offline: ``_eutils`` is
patched per example with ``mock.patch.object``, so no fixture is shared across examples.

Invariants:
- ``_year_from`` never raises; a year it returns is the int of the text's first four
  characters, and four leading ASCII digits always give one.
- every normalizer either returns a record of its db whose id is ``<prefix>:<accession>``
  with that accession listed, or raises ``UpstreamUnavailableError``: never another type.
- resolve returns the record whose id IS the one asked for, or raises; never a sibling.
  ``NotFoundError`` only when every candidate read; ``UpstreamUnavailableError`` when
  none matched and one did not read.
- a BioProject keeps every readable linked run, in elink order, and names the rest.
- ``search`` sums the per-db totals, returns at most ``min(size, MAX_SIZE)`` records and
  keeps each db's own order.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock
from xml.sax.saxutils import escape, quoteattr

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import omics
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import DataResource

_FAST = settings(max_examples=150, derandomize=True, database=None, deadline=None)

_PREFIX = {db: prefix for prefix, db in omics._DB.items()}
# Accession-like text: letters and digits of any script, never whitespace (XML attribute
# normalization would rewrite it) or a control character (XML refuses those).
_ACC = st.text(st.characters(categories=("Lu", "Ll", "Nd")), min_size=1, max_size=12)
_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: st.lists(inner, max_size=2) | st.dictionaries(st.text(max_size=3), inner),
    max_leaves=4,
)
# The fields each normalizer reads.
_FIELDS = {
    "gds": ("accession", "title", "summary", "taxon", "pdat"),
    "sra": ("expxml", "runs", "createdate"),
    "bioproject": (
        "project_acc",
        "project_title",
        "project_description",
        "organism_name",
        "registration_date",
    ),
}


@contextmanager
def _ncbi(
    found: list[str], docs: dict[str, dict], *, links: list[str] | None = None
) -> Iterator[None]:
    """esearch finds ``found``; esummary answers each uid from ``docs``; elink ``links``."""

    async def esearch(client, db, term, *, retmax, retstart=0):
        return len(found), found[:retmax]

    async def esummary(client, db, ids):
        return [docs[u] for u in ids if u in docs]

    async def elink(client, *, dbfrom, db, ids):
        return list(links or [])

    async def no_files(*_a: object) -> list:
        return []

    with (
        mock.patch.object(omics._eutils, "esearch", esearch),
        mock.patch.object(omics._eutils, "esummary", esummary),
        mock.patch.object(omics._eutils, "elink", elink),
        mock.patch.object(omics.geo, "supplementary_files", no_files),
        mock.patch.object(omics.ena, "filereport", no_files),
    ):
        yield


# --- _year_from -------------------------------------------------------------------------


@_FAST
@given(st.none() | st.text(max_size=12))
@example("²⁰²⁶/01/01")
@example("２０２６")
@example("0000")
def test_year_from_is_the_int_of_the_first_four_characters_or_none(text: str | None) -> None:
    year = omics._year_from(text)
    if year is not None:
        assert text is not None and year == int(text[:4])
        assert 0 <= year <= 9999
    if text and len(text) >= 4 and text[:4].isascii() and text[:4].isdigit():
        assert year == int(text[:4])


# --- normalizers ------------------------------------------------------------------------


def _check_record(db: str, rec: DataResource) -> None:
    prefix = _PREFIX[db]
    assert rec.source == prefix
    assert rec.kind == omics.SUBSOURCE_KINDS[prefix]
    head, _, acc = rec.id.partition(":")
    assert head == prefix and acc
    assert acc in rec.accessions
    assert rec.files == [] and rec.links == []


@_FAST
@given(
    db=st.sampled_from(list(_FIELDS)),
    data=st.data(),
)
def test_a_normalizer_returns_a_record_of_its_db_or_refuses_as_upstream_trouble(
    db: str, data: st.DataObject
) -> None:
    """Any JSON value in any field the normalizer reads: a well-formed record, or the
    refusal naming the db. Not a ``TypeError``, ``ValueError`` or pydantic error."""
    doc: dict[str, Any] = {"uid": "1"}
    for key in _FIELDS[db]:
        if data.draw(st.booleans(), label=f"has {key}"):
            doc[key] = data.draw(st.text(max_size=16) | _JSON, label=key)
    rec: DataResource | None = None
    try:
        rec = omics._normalize(db, doc)
    except UpstreamUnavailableError as exc:
        assert str(exc).startswith(f"[UpstreamUnavailableError] NCBI esummary ({db}) answered")
    else:
        _check_record(db, rec)
    # the table other adapters read behaves exactly the same
    same: DataResource | None = None
    with contextlib.suppress(UpstreamUnavailableError):
        same = omics._NORMALIZERS[db](doc)
    assert same == rec


@_FAST
@given(taxon=st.text(max_size=40))
@example("Homo sapiens; Mus musculus")
@example(" ; ;Homo sapiens ;")
def test_geo_organisms_are_the_nonblank_trimmed_parts_of_taxon(taxon: str) -> None:
    rec = omics._normalize("gds", {"accession": "GSE1", "taxon": taxon})
    assert rec.organism == [p.strip() for p in taxon.split(";") if p.strip()]
    assert all(o and o == o.strip() and o in taxon for o in rec.organism)


@_FAST
@given(
    exp=_ACC,
    study=st.none() | _ACC,
    project=st.none() | _ACC,
    runs=st.lists(_ACC, max_size=5),
    title=st.none() | st.text(st.characters(categories=("L", "N", "Zs")), max_size=12),
)
def test_sra_accessions_are_experiment_study_project_then_runs_in_order(
    exp: str, study: str | None, project: str | None, runs: list[str], title: str | None
) -> None:
    expxml = f"<Experiment acc={quoteattr(exp)}/>"
    if title is not None:
        expxml = f"<Summary><Title>{escape(title)}</Title></Summary>" + expxml
    if study is not None:
        expxml += f"<Study acc={quoteattr(study)}/>"
    if project is not None:
        expxml += f"<Bioproject>{escape(project)}</Bioproject>"
    doc = {
        "uid": "1",
        "expxml": expxml,
        "runs": "".join(f"<Run acc={quoteattr(r)}/>" for r in runs),
    }
    rec = omics._normalize("sra", doc)
    _check_record("sra", rec)
    assert rec.id == f"sra:{exp}"
    assert rec.accessions == [a for a in (exp, study, project, *runs) if a]
    assert rec.title == (title or "")
    assert rec.description is None  # with no study name the summary title IS the title


# --- resolve ----------------------------------------------------------------------------

# A candidate GEO summary: readable with some accession, or unreadable (a wrong-typed field).
_CANDIDATE = st.one_of(
    st.builds(lambda acc: {"accession": acc}, st.sampled_from(["GSM1", "gsm1", "GSE1", "GSM10"])),
    st.just({"accession": ["GSM1"]}),
    st.just({"accession": "GSM1", "title": 7}),
)


@_FAST
@given(st.lists(_CANDIDATE, max_size=6))
def test_resolve_returns_the_record_asked_for_or_raises(candidates: list[dict]) -> None:
    docs = {str(n): {"uid": str(n), **c} for n, c in enumerate(candidates)}
    readable = [c for c in candidates if all(isinstance(v, str) for v in c.values())]
    has_match = any(c["accession"].lower() == "gsm1" for c in readable)
    has_unreadable = len(readable) < len(candidates)
    with _ncbi(list(docs), docs):
        try:
            rec = asyncio.run(omics.resolve(None, "geo:GSM1"))
        except NotFoundError:
            assert not has_match and not has_unreadable
        except UpstreamUnavailableError:
            assert not has_match and has_unreadable
        else:
            assert has_match
            assert rec.id.lower() == "geo:gsm1"


@_FAST
@given(st.text(max_size=20))
@example("geo:")
@example("GEO:GSE1")
@example(":GSE1")
@example("pubmed:1")
def test_resolve_refuses_an_unroutable_id_before_asking_ncbi(resource_id: str) -> None:
    prefix, _, acc = resource_id.partition(":")
    if prefix in omics._DB and acc:
        return  # routable: covered above
    called = mock.AsyncMock()
    with (
        mock.patch.object(omics._eutils, "esearch", called),
        pytest.raises(NotFoundError, match="unroutable omics id"),
    ):
        asyncio.run(omics.resolve(None, resource_id))
    called.assert_not_called()


@_FAST
@given(st.lists(st.booleans(), max_size=8))
def test_a_bioproject_keeps_each_readable_run_in_order_and_names_the_rest(
    readable: list[bool],
) -> None:
    docs: dict[str, dict] = {
        "p": {"uid": "p", "project_acc": "PRJNA1", "project_title": "t"},
    }
    for n, ok in enumerate(readable):
        docs[str(n)] = {"uid": str(n), "expxml": f'<Experiment acc="SRX{n}"/>' if ok else "<x/>"}
    with _ncbi(["p"], docs, links=[str(n) for n in range(len(readable))]):
        rec = asyncio.run(omics.resolve(None, "bioproject:PRJNA1"))
    assert [link.target_id for link in rec.links] == [
        f"sra:SRX{n}" for n, ok in enumerate(readable) if ok
    ]
    bad = readable.count(False)
    if bad:
        assert rec.errors["links"].startswith(f"left out {bad} of {len(readable)} linked SRA")
    else:
        assert rec.errors == {}


# --- search -----------------------------------------------------------------------------


@_FAST
@given(
    per_db=st.fixed_dictionaries({db: st.integers(0, 7) for db in omics._DB.values()}),
    size=st.integers(0, 60),
)
def test_search_sums_totals_caps_the_page_and_keeps_each_db_order(
    per_db: dict[str, int], size: int
) -> None:
    def doc(db: str, n: int) -> dict:
        acc = f"{db.upper()}{n}"
        if db == "sra":
            return {"uid": f"{db}{n}", "expxml": f'<Experiment acc="{acc}"/>'}
        key = "accession" if db == "gds" else "project_acc"
        return {"uid": f"{db}{n}", key: acc}

    docs = {d["uid"]: d for db, k in per_db.items() for d in (doc(db, n) for n in range(k))}

    async def esearch(client, db, term, *, retmax, retstart=0):
        uids = [f"{db}{n}" for n in range(per_db[db])]
        return 1000 + len(uids), uids[retstart : retstart + retmax]

    async def esummary(client, db, ids):
        return [docs[u] for u in ids]

    with (
        mock.patch.object(omics._eutils, "esearch", esearch),
        mock.patch.object(omics._eutils, "esummary", esummary),
    ):
        total, recs = asyncio.run(omics.search(None, "q", size=size))
    assert total == sum(1000 + k for k in per_db.values())
    assert len(recs) == min(size, omics.MAX_SIZE, sum(min(k, size) for k in per_db.values()))
    for db, k in per_db.items():
        mine = [r.id for r in recs if r.source == _PREFIX[db]]
        assert len(mine) <= k
        assert mine == [f"{_PREFIX[db]}:{db.upper()}{n}" for n in range(len(mine))]
