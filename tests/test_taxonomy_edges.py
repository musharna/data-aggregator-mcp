"""Edge inputs of ``taxonomy.resolve_taxon`` and ``_parse_taxa`` (review 2026-12-15).

Each test was seen to fail on the code before its fix, for the reason in its docstring,
and carries a positive control on the path that already worked. No network: NCBI is a
fake that answers ``_eutils.esearch`` / ``_eutils.efetch`` from a table.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from data_aggregator_mcp import taxonomy
from data_aggregator_mcp.errors import UpstreamUnavailableError

# taxid -> (scientific name, own nuccore records, records with descendants, lineage)
_TAXA = {
    4577: ("Zea mays", 4_335_445, 4_890_239, "cellular organisms; Eukaryota; Viridiplantae"),
    381124: (
        "Zea mays subsp. mays",
        9_999_999_999,  # more than Zea mays, so only the exact-name rule picks 4577
        9_999_999_999,
        "cellular organisms; Eukaryota; Viridiplantae",
    ),
    10090: ("Mus musculus", 10_596_556, 11_207_660, "cellular organisms; Eukaryota; Metazoa"),
    10088: ("Mus", 2_375, 11_349_589, "cellular organisms; Eukaryota; Metazoa"),
}
_NAMES = {"zea mays": [381124, 4577], "mouse": [10090, 10088]}


class _NCBI:
    """esearch/efetch from the tables above. ``gate``, when set, holds every taxonomy
    esearch until it opens, so concurrent callers really overlap."""

    def __init__(self) -> None:
        self.searched: list[str] = []
        self.counted: list[str] = []
        self.fail_next: Exception | None = None
        self.gate: asyncio.Event | None = None
        self.started = 0

    async def esearch(self, client, db, term, *, retmax, retstart=0):
        if db == "nuccore":
            self.counted.append(term)
            m = re.fullmatch(r"txid(\d+)\[Organism:(noexp|exp)\]", term)
            assert m, term
            _name, own, wide, _lineage = _TAXA[int(m[1])]
            return (own if m[2] == "noexp" else wide), []
        assert db == "taxonomy", db
        self.searched.append(term)
        self.started += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        names = re.findall(r'"([^"]+)"\[All Names\]', term)
        assert names, term
        ids = _NAMES.get(names[0].lower(), [])
        return len(ids), [str(i) for i in ids[:retmax]]

    async def efetch(self, client, db, ids, retmode="xml"):
        assert db == "taxonomy"
        body = "".join(
            f"<Taxon><TaxId>{i}</TaxId><ScientificName>{_TAXA[int(i)][0]}</ScientificName>"
            f"<Lineage>{_TAXA[int(i)][3]}</Lineage></Taxon>"
            for i in ids
        )
        return f"<TaxaSet>{body}</TaxaSet>"


@pytest.fixture
def ncbi(monkeypatch) -> _NCBI:
    fake = _NCBI()
    monkeypatch.setattr(taxonomy._eutils, "esearch", fake.esearch)
    monkeypatch.setattr(taxonomy._eutils, "efetch", fake.efetch)
    taxonomy._CACHE.clear()
    yield fake
    taxonomy._CACHE.clear()


# --- the name a caller wrote and the name that was searched ---------------------------


@pytest.mark.parametrize("written", ["Zea  mays", "Zea\tmays", '"Zea mays"', ' "zea" mays '])
async def test_a_name_with_extra_spaces_or_quotes_still_matches_its_scientific_name(
    ncbi: _NCBI, written: str
) -> None:
    """The name was searched with its quotes dropped and its spaces collapsed, but judged
    against the taxa as written (only stripped and lower-cased): ``"zea  mays"`` named no
    candidate exactly, so the record counts chose the subspecies over *Zea mays*."""
    info = await taxonomy.resolve_taxon(None, written)
    assert info is not None and info.taxid == 4577, written
    assert [term.lower() for term in ncbi.searched] == ['"zea mays"[all names]']
    assert ncbi.counted == []  # the exact-name rule decided; no records were counted


async def test_spellings_of_one_name_share_one_cache_entry(ncbi: _NCBI) -> None:
    """``Zea  mays`` and ``Zea mays`` are the same esearch; they were two cache keys, so
    the second spelling cost a second round-trip (and could resolve differently)."""
    first = await taxonomy.resolve_taxon(None, "Zea mays")  # positive control
    assert first is not None and first.taxid == 4577
    again = await taxonomy.resolve_taxon(None, '  "ZEA   MAYS" ')
    assert again is first
    assert len(ncbi.searched) == 1


# --- the plant flag --------------------------------------------------------------------


def test_viridiplantae_itself_is_a_plant() -> None:
    """NCBI's ``<Lineage>`` lists a taxon's ancestors, not the taxon, so the kingdom of
    green plants (33090) carries ``cellular organisms; Eukaryota`` and was flagged not a
    plant, and got no plant-genomics cross-link."""
    xml = (
        "<TaxaSet><Taxon><TaxId>{id}</TaxId><ScientificName>{name}</ScientificName>"
        "<Lineage>cellular organisms; Eukaryota</Lineage></Taxon></TaxaSet>"
    )
    plants = taxonomy._parse_taxon(xml.format(id=33090, name="Viridiplantae"))
    assert plants is not None and plants.is_plant is True
    # positive control: its sibling kingdom under the same lineage is not a plant
    animals = taxonomy._parse_taxon(xml.format(id=33208, name="Metazoa"))
    assert animals is not None and animals.is_plant is False


# --- TaxId ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "taxid",
    [
        "9_606",  # int() reads 9606
        "+9606",
        "-5",
        "0",  # NCBI refuses id 0; the root is 1
        "٩٦٠٦",  # Arabic-Indic digits: int() reads 9606
        "９６０６",  # fullwidth digits: int() reads 9606
    ],
)
def test_a_taxid_int_reads_but_ncbi_never_writes_is_an_upstream_error(taxid: str) -> None:
    """``int()`` accepts underscores, signs and any Unicode decimal digits, so a TaxId
    NCBI never writes became a taxon id (``9_606`` became 9606, ``-5`` a negative id)
    and was cached for an hour. A TaxId is a positive integer in ASCII digits."""
    xml = (
        f"<TaxaSet><Taxon><TaxId>{taxid}</TaxId><ScientificName>Homo sapiens"
        "</ScientificName></Taxon></TaxaSet>"
    )
    with pytest.raises(UpstreamUnavailableError, match=r"TaxId .* not a positive integer$") as exc:
        taxonomy._parse_taxon(xml)
    assert repr(taxid) in str(exc.value)
    # positive control: the same document with NCBI's own TaxId parses
    info = taxonomy._parse_taxon(xml.replace(f"<TaxId>{taxid}<", "<TaxId>9606<"))
    assert info is not None and info.taxid == 9606


# --- concurrent lookups of one name -----------------------------------------------------


async def _overlapping(ncbi: _NCBI, names: list[str]) -> list:
    """Resolve ``names`` concurrently, each started before any esearch answers."""
    ncbi.gate = asyncio.Event()
    tasks = [asyncio.create_task(taxonomy.resolve_taxon(None, n)) for n in names]
    for _ in range(10):  # let every task run up to its first await
        await asyncio.sleep(0)
    ncbi.gate.set()
    return await asyncio.gather(*tasks, return_exceptions=True)


async def test_concurrent_lookups_of_one_name_cost_one_round_trip(ncbi: _NCBI) -> None:
    """The docstring promises "repeated organisms in one request cost a single NCBI
    round-trip", but ``router._enrich`` resolves a page's organisms concurrently and
    each lookup missed the cache before the first answered: a page of 20 human records
    sent 20 esearches, 20 efetches and 40 record counts on a 3-per-second budget."""
    results = await _overlapping(ncbi, ["mouse"] * 5 + [" MOUSE "])
    assert ncbi.started == 1
    assert len(ncbi.counted) == 2  # one ranking of the two candidates, not six
    assert all(r is results[0] for r in results)
    assert results[0].taxid == 10090
    # positive control: different names still each get their own lookup
    taxonomy._CACHE.clear()
    ncbi.started = 0
    mouse, maize = await _overlapping(ncbi, ["mouse", "zea mays"])
    assert ncbi.started == 2
    assert mouse.taxid == 10090 and maize.taxid == 4577


async def test_a_failure_reaches_every_concurrent_caller_and_is_not_cached(
    ncbi: _NCBI,
) -> None:
    ncbi.fail_next = UpstreamUnavailableError("NCBI esearch (taxonomy) HTTP 429")
    results = await _overlapping(ncbi, ["mouse"] * 3)
    assert ncbi.started == 1
    assert all(isinstance(r, UpstreamUnavailableError) for r in results)
    assert taxonomy._CACHE.get("mouse") is taxonomy.MISS
    # positive control: the next lookup asks again and resolves
    info = await taxonomy.resolve_taxon(None, "mouse")
    assert info is not None and info.taxid == 10090 and ncbi.started == 2


async def test_a_cancelled_first_caller_does_not_cancel_the_others(ncbi: _NCBI) -> None:
    """The callers waiting on another's lookup were not cancelled: when the one asking
    NCBI is, one of them asks instead."""
    ncbi.gate = asyncio.Event()
    leader = asyncio.create_task(taxonomy.resolve_taxon(None, "mouse"))
    for _ in range(5):
        await asyncio.sleep(0)
    waiters = [asyncio.create_task(taxonomy.resolve_taxon(None, "mouse")) for _ in range(3)]
    for _ in range(5):
        await asyncio.sleep(0)
    leader.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    ncbi.gate.set()
    results = await asyncio.gather(*waiters)
    assert leader.cancelled()
    assert all(r is results[0] for r in results) and results[0].taxid == 10090
    assert ncbi.started == 2  # the cancelled lookup, then one retry for all three


async def test_a_cancelled_waiter_leaves_the_lookup_running(ncbi: _NCBI) -> None:
    ncbi.gate = asyncio.Event()
    leader = asyncio.create_task(taxonomy.resolve_taxon(None, "mouse"))
    for _ in range(5):
        await asyncio.sleep(0)
    waiter = asyncio.create_task(taxonomy.resolve_taxon(None, "mouse"))
    for _ in range(5):
        await asyncio.sleep(0)
    waiter.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    ncbi.gate.set()
    info = await leader
    assert waiter.cancelled()
    assert info is not None and info.taxid == 10090 and ncbi.started == 1


async def test_a_lookup_left_under_way_on_another_event_loop_is_not_waited_for(
    ncbi: _NCBI,
) -> None:
    """A lookup is waited for only on the loop it runs on: one left in the table by a
    loop that closed mid-lookup is never answered, and awaiting it from this loop
    raises "attached to a different loop"."""
    other = asyncio.new_event_loop()
    try:
        taxonomy._IN_FLIGHT["mouse"] = other.create_future()
        info = await taxonomy.resolve_taxon(None, "mouse")
        assert info is not None and info.taxid == 10090 and ncbi.started == 1
        assert "mouse" not in taxonomy._IN_FLIGHT  # replaced by this lookup, then cleared
    finally:
        taxonomy._IN_FLIGHT.pop("mouse", None)
        other.close()
