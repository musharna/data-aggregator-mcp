"""Property-based tests of ``taxonomy``'s invariants (Hypothesis).

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties.py``. No network: esearch, efetch and the record counts are
fakes. Each oracle is written independently of the code it checks (no shared regex or
helper), so a property cannot pass by agreeing with the bug.
"""

from __future__ import annotations

import asyncio
import random
from unittest import mock
from xml.sax.saxutils import escape

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import taxonomy
from data_aggregator_mcp._relevance import _pluralisable
from data_aggregator_mcp.errors import UpstreamUnavailableError

_SETTINGS = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

# Characters XML 1.0 can carry in element text and read back unchanged: no control
# characters (``\r`` is normalised to ``\n`` by the parser), no surrogates, no U+FFFE/F.
_XML_CHARS = st.characters(exclude_categories=("Cc", "Cs"), exclude_characters="￾￿")
_xml_text = st.text(_XML_CHARS, max_size=20)
_ASCII_DIGITS = "0123456789"


@pytest.fixture(autouse=True)
def _clear_cache():
    taxonomy._CACHE.clear()
    yield
    taxonomy._CACHE.clear()


def _taxon_xml(taxid: str, name: str, synonyms: list[str], lineage: list[str] | None) -> str:
    syn = "".join(f"<Synonym>{escape(s)}</Synonym>" for s in synonyms)
    lin = "" if lineage is None else f"<Lineage>{escape('; '.join(lineage))}</Lineage>"
    return (
        f"<Taxon><TaxId>{escape(taxid)}</TaxId><ScientificName>{escape(name)}"
        f"</ScientificName><OtherNames>{syn}</OtherNames>{lin}</Taxon>"
    )


_taxa = st.lists(
    st.tuples(
        st.integers(min_value=1, max_value=10**12),
        st.one_of(st.text(_XML_CHARS, min_size=1, max_size=20), st.just("Viridiplantae")),
        st.lists(st.text(_XML_CHARS, min_size=1, max_size=12), max_size=4),
        st.one_of(
            st.none(),
            st.lists(
                st.one_of(
                    st.text(_XML_CHARS.filter(lambda c: c != ";"), max_size=12),
                    st.sampled_from(["Viridiplantae", " Viridiplantae ", "Metazoa"]),
                ),
                max_size=5,
            ),
        ),
    ),
    max_size=6,
)


@_SETTINGS
@given(_taxa)
def test_every_taxon_is_read_back_in_order(taxa) -> None:
    """``_parse_taxa`` returns one ``TaxonInfo`` per ``<Taxon>``, in document order, with
    its id, name and synonyms as written, and the plant flag set exactly when the taxon
    is Viridiplantae or descends from it."""
    body = "".join(_taxon_xml(str(i), n, s, lin) for i, n, s, lin in taxa)
    parsed = taxonomy._parse_taxa(f"<TaxaSet>{body}</TaxaSet>")
    assert [(t.taxid, t.canonical_name, t.synonyms) for t in parsed] == [
        (i, n, tuple(s)) for i, n, s, _lin in taxa
    ]
    for info, (_i, name, _s, lineage) in zip(parsed, taxa, strict=True):
        ancestors = [] if lineage is None else [p.strip() for p in "; ".join(lineage).split(";")]
        assert info.is_plant == (name == "Viridiplantae" or "Viridiplantae" in ancestors)
        assert info.alternatives == ()
    assert (taxonomy._parse_taxon(f"<TaxaSet>{body}</TaxaSet>") is None) == (not taxa)


def _ncbi_writes(text: str) -> bool:
    """A TaxId as NCBI writes it, checked character by character (no regex, no int())."""
    s = text.strip()
    return bool(s) and s[0] != "0" and all(c in _ASCII_DIGITS for c in s)


@_SETTINGS
@given(
    st.one_of(
        st.integers(min_value=-(10**6), max_value=10**12).map(str),
        st.text(_ASCII_DIGITS + "_+- \t\n٣９²", max_size=8),
        _xml_text,
    )
)
@example("9_606")
@example("0")
@example("007")
@example(" 9606\n")
@example("٩٦٠٦")
def test_a_taxid_is_read_only_when_ncbi_could_have_written_it(text: str) -> None:
    xml = f"<TaxaSet>{_taxon_xml(text, 'Homo sapiens', [], None)}</TaxaSet>"
    if _ncbi_writes(text):
        info = taxonomy._parse_taxon(xml)
        assert info is not None and info.taxid == int(text.strip())
        assert str(info.taxid) == text.strip()  # the id read is the id written
    else:
        with pytest.raises(UpstreamUnavailableError, match="TaxId"):
            taxonomy._parse_taxon(xml)


_word = st.text(
    st.characters(exclude_characters='"', exclude_categories=("Z", "Cc", "Cs")),
    min_size=1,
    max_size=10,
)


@_SETTINGS
@given(st.lists(_word, min_size=1, max_size=4))
def test_a_name_term_asks_for_the_name_and_at_most_its_plural(words: list[str]) -> None:
    term = taxonomy._name_term(words)
    forms = [" ".join(words)]
    if _pluralisable(words[-1]):
        forms.append(" ".join(words[:-1] + [words[-1] + "s"]))
    assert term == " OR ".join(f'"{f}"[All Names]' for f in forms)
    assert term.count('"') == 2 * len(forms)  # no quote of the name ends a phrase early


class _Taxonomy:
    """esearch db=taxonomy answering every name with one taxon named after it; counts
    the esearches and yields first, so concurrent callers overlap."""

    def __init__(self) -> None:
        self.terms: list[str] = []

    async def esearch(self, client, db, term, *, retmax, retstart=0):
        assert db == "taxonomy"
        self.terms.append(term)
        await asyncio.sleep(0)
        return 1, [str(len(self.terms))]

    async def efetch(self, client, db, ids, retmode="xml"):
        return f"<TaxaSet>{_taxon_xml(ids[0], 'Taxon ' + ids[0], [], None)}</TaxaSet>"


_ascii_word = st.text(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-", min_size=1, max_size=8
)


def _spell(words: list[str], seed: int) -> str:
    """``words`` re-spelt: random case, whitespace runs and quotes between and around."""
    rnd = random.Random(seed)
    gap = lambda: rnd.choice([" ", "  ", "\t", ' "', '" ', " \n "])  # noqa: E731
    cased = [w.upper() if rnd.random() < 0.5 else w.lower() for w in words]
    return rnd.choice(["", " ", '"']) + gap().join(cased) + rnd.choice(["", " ", '"'])


@_SETTINGS
@given(st.lists(_ascii_word, min_size=1, max_size=4), st.integers(0, 2**32), st.integers(0, 2**32))
def test_every_spelling_of_a_name_is_one_lookup(words: list[str], a: int, b: int) -> None:
    fake = _Taxonomy()
    taxonomy._CACHE.clear()

    async def run():
        first = await taxonomy.resolve_taxon(None, _spell(words, a))
        second = await taxonomy.resolve_taxon(None, _spell(words, b))
        return first, second

    with (
        mock.patch.object(taxonomy._eutils, "esearch", fake.esearch),
        mock.patch.object(taxonomy._eutils, "efetch", fake.efetch),
    ):
        first, second = asyncio.run(run())
    assert len(fake.terms) == 1
    assert first is second and first is not None
    assert taxonomy._CACHE.get(" ".join(words).lower()) is first


@_SETTINGS
@given(
    st.lists(
        st.sampled_from(["mouse", "Mouse", " MOUSE", "rat", "zea mays", "Zea  Mays"]),
        min_size=1,
        max_size=12,
    )
)
def test_concurrent_lookups_cost_one_esearch_per_distinct_name(names: list[str]) -> None:
    fake = _Taxonomy()
    taxonomy._CACHE.clear()

    async def run():
        return await asyncio.gather(*(taxonomy.resolve_taxon(None, n) for n in names))

    with (
        mock.patch.object(taxonomy._eutils, "esearch", fake.esearch),
        mock.patch.object(taxonomy._eutils, "efetch", fake.efetch),
    ):
        results = asyncio.run(run())
    keys = [" ".join(n.split()).lower() for n in names]
    assert len(fake.terms) == len(set(keys))
    by_key: dict[str, object] = {}
    for key, info in zip(keys, results, strict=True):
        assert by_key.setdefault(key, info) is info  # one answer per name, shared
    assert taxonomy._IN_FLIGHT == {}


# A pool of taxa for _best_known: (taxid, name, own records, records with descendants).
_pool = st.lists(
    st.tuples(
        st.integers(1, 50),
        st.sampled_from(["Drosophila", "drosophila", "Mus", "Mus musculus", "Zea mays"]),
        st.integers(0, 3),
        st.integers(0, 3),
    ),
    min_size=2,
    max_size=6,
    unique_by=lambda t: t[0],
)


@_SETTINGS
@given(_pool, st.sampled_from(["drosophila", "mus", "zea mays", "fruit fly"]), st.randoms())
def test_the_best_known_taxon_does_not_depend_on_ncbi_order(pool, key, rnd) -> None:
    """The choice is a function of the candidates, not of the order NCBI lists them:
    the one exact scientific name if there is one; else the most records of its own
    (among the exact names if several, else all), then with descendants, then the
    smaller taxid."""
    taxa = [taxonomy.TaxonInfo(i, n, (), False) for i, n, _own, _wide in pool]
    counts = {i: (own, wide) for i, _n, own, wide in pool}

    async def records(client, taxid, scope):
        return counts[taxid][0 if scope == "noexp" else 1]

    shuffled = list(taxa)
    rnd.shuffle(shuffled)
    with mock.patch.object(taxonomy, "_records", records):
        chosen = asyncio.run(taxonomy._best_known(None, key, taxa))
        again = asyncio.run(taxonomy._best_known(None, key, shuffled))
    assert again == chosen and chosen in taxa
    exact = [t for t in taxa if t.canonical_name.lower() == key]
    candidates = exact or taxa
    expected = sorted(
        candidates, key=lambda t: (-counts[t.taxid][0], -counts[t.taxid][1], t.taxid)
    )[0]
    if len(exact) == 1:
        expected = exact[0]
    assert chosen == expected
