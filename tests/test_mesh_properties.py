"""Property-based tests of ``mesh`` (Hypothesis): the parser and the cache contract.

``_parse_mesh`` is total over any esummary document list: it answers a ``MeshInfo``,
None ("no match": no document, or a first document that is not a descriptor), or an
``UpstreamUnavailableError``, never another exception; it reads only the first
document; and a ``MeshInfo`` holds exactly the non-blank string entry terms, in order.

``resolve_mesh`` caches what it answers and nothing it raises: a None is cached as
"no match", a ``MeshInfo`` as itself, an upstream failure not at all. Any spelling of a
name that differs only in letter case or surrounding whitespace reuses that answer
without another NCBI round-trip, and a blank name never reaches NCBI.

No network: ``_eutils.esearch``/``esummary`` are replaced by fakes that answer what
Hypothesis drew. Deterministic (``derandomize=True``, no example database).
"""

from __future__ import annotations

import asyncio
import string
from typing import Any
from unittest import mock

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import mesh
from data_aggregator_mcp.errors import UpstreamUnavailableError

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_json: st.SearchStrategy[Any] = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=4), inner, max_size=3)
    ),
    max_leaves=6,
)
# Entry terms as NCBI sends them (strings), blank ones, and off-contract values.
_term = st.text(max_size=12) | st.sampled_from(["", " ", "\t", "Asthma"]) | _json
_DROP = object()


@st.composite
def _docs(draw: st.DrawFn) -> dict[str, Any]:
    doc: dict[str, Any] = {"uid": "68001249"}
    fields = {
        "ds_recordtype": st.sampled_from(["descriptor", "qualifier", "scr", ""]) | _json,
        "ds_meshui": st.sampled_from(["D001249", "", " "]) | st.text(max_size=10) | _json,
        "ds_meshterms": st.lists(_term, max_size=6) | _json,
    }
    for key, values in fields.items():
        value = draw(st.just(_DROP) | values)
        if value is not _DROP:
            doc[key] = value
    return doc


_ASTHMA = {
    "uid": "68001249",
    "ds_recordtype": "descriptor",
    "ds_meshui": "D001249",
    "ds_meshterms": ["Asthma", "Asthmas", "Asthma, Bronchial", "Bronchial Asthma"],
}


def _outcome(docs: list[dict[str, Any]]) -> object:
    try:
        return mesh._parse_mesh(docs)
    except UpstreamUnavailableError as exc:
        return ("raised", str(exc))


@_FAST
@given(st.lists(_docs(), max_size=3))
@example([_ASTHMA])
@example([])
@example([{**_ASTHMA, "ds_meshterms": ["  ", 7, None, "Asthma", "", "Asthmas"]}])
def test_parse_mesh_is_total_and_keeps_the_non_blank_terms_in_order(
    docs: list[dict[str, Any]],
) -> None:
    out = _outcome(docs)  # any other exception fails the test here
    if not docs or docs[0].get("ds_recordtype") != "descriptor":
        assert out is None
        return
    doc = docs[0]
    raw = doc.get("ds_meshterms")
    kept = [t for t in raw if isinstance(t, str) and t.strip()] if isinstance(raw, list) else []
    ui = doc.get("ds_meshui")
    if kept and isinstance(ui, str) and ui:
        assert out == mesh.MeshInfo(ui=ui, canonical=kept[0], synonyms=tuple(kept[1:]))
        assert isinstance(out, mesh.MeshInfo) and out.canonical.strip()
    else:
        assert isinstance(out, tuple) and out[0] == "raised"
        assert "without a MeSH UI or entry terms" in out[1]


@_FAST
@given(_docs(), st.lists(_docs(), max_size=3))
@example(_ASTHMA, [{**_ASTHMA, "ds_meshui": "D000001", "ds_meshterms": ["Other"]}])
@example({**_ASTHMA, "ds_recordtype": "qualifier"}, [_ASTHMA])
def test_parse_mesh_reads_only_the_first_document(
    first: dict[str, Any], rest: list[dict[str, Any]]
) -> None:
    assert _outcome([first, *rest]) == _outcome([first])


class _FakeNcbi:
    """Answers esearch with ``ids`` and esummary with ``docs``; counts the calls."""

    def __init__(self, ids: list[str], docs: list[dict[str, Any]]) -> None:
        self.ids, self.docs = ids, docs
        self.calls: list[str] = []

    async def esearch(
        self, client: object, db: str, term: str, *, retmax: int
    ) -> tuple[int, list[str]]:
        assert (db, retmax) == ("mesh", 1)
        assert term.endswith("[MeSH Terms]")  # the load-bearing field restriction
        self.calls.append("esearch")
        return len(self.ids), list(self.ids)

    async def esummary(self, client: object, db: str, ids: list[str]) -> list[dict[str, Any]]:
        assert (db, ids) == ("mesh", self.ids[:1])
        self.calls.append("esummary")
        return list(self.docs)


def _resolve(fake: _FakeNcbi, name: str) -> object:
    async def go() -> object:
        try:
            return await mesh.resolve_mesh(None, name)  # type: ignore[arg-type]
        except UpstreamUnavailableError as exc:
            return exc

    with (
        mock.patch.object(mesh._eutils, "esearch", fake.esearch),
        mock.patch.object(mesh._eutils, "esummary", fake.esummary),
    ):
        return asyncio.run(go())


_name = st.text(
    alphabet=string.ascii_letters + string.digits + " -',", min_size=1, max_size=20
).filter(str.strip)
_pad = st.text(alphabet=" \t\n", max_size=3)


@pytest.fixture(autouse=True)
def _clear_mesh_cache():
    mesh._CACHE.clear()
    yield
    mesh._CACHE.clear()


@_FAST
@given(
    name=_name,
    ids=st.sampled_from([[], ["68001249"]]),
    docs=st.lists(_docs(), max_size=2),
    variant=st.sampled_from([str.lower, str.upper, str.title, str.swapcase]),
    left=_pad,
    right=_pad,
)
@example(name="asthma", ids=["68001249"], docs=[_ASTHMA], variant=str.upper, left=" ", right="")
@example(name="asthma", ids=["68001249"], docs=[], variant=str.lower, left="", right="")
@example(name="asthma", ids=[], docs=[], variant=str.title, left="", right="\n")
def test_resolve_mesh_caches_its_answers_and_never_its_failures(
    name: str,
    ids: list[str],
    docs: list[dict[str, Any]],
    variant: Any,
    left: str,
    right: str,
) -> None:
    mesh._CACHE.clear()
    fake = _FakeNcbi(ids, docs)
    key = name.strip().lower()
    first = _resolve(fake, name)
    calls = len(fake.calls)
    again = _resolve(fake, left + variant(name) + right)

    if isinstance(first, UpstreamUnavailableError):
        # Raised for an esearch hit whose record esummary did not give back, or for a
        # malformed descriptor; nothing is cached, so the next spelling asks NCBI again.
        assert ids and (not docs or docs[0].get("ds_recordtype") == "descriptor")
        assert isinstance(again, UpstreamUnavailableError)
        assert len(fake.calls) == 2 * calls
        assert mesh._CACHE.get(key) is mesh.MISS
        return

    # Answered: a hit needs a descriptor, a None is cached as "no match", and any case
    # or whitespace variant reuses the answer without another round-trip.
    assert fake.calls == (["esearch", "esummary"] if ids else ["esearch"])
    assert again is first
    if first is None:
        # never for a hit whose record esummary did not give back (that raises above)
        assert not ids or (bool(docs) and docs[0].get("ds_recordtype") != "descriptor")
        assert mesh._CACHE.get(key) is mesh._NEG
    else:
        assert isinstance(first, mesh.MeshInfo) and ids and docs
        assert first == mesh._parse_mesh(docs)
        assert mesh._CACHE.get(key) is first


@_FAST
@given(st.text(alphabet=" \t\n\r\x0b\x0c  　", max_size=6))
def test_a_blank_name_never_reaches_ncbi(name: str) -> None:
    mesh._CACHE.clear()  # the fixture runs once per test, not per example
    fake = _FakeNcbi(["68001249"], [_ASTHMA])
    assert _resolve(fake, name) is None
    assert fake.calls == []
    # positive control: a real name does reach it
    assert isinstance(_resolve(fake, name + "asthma"), mesh.MeshInfo)
    assert fake.calls == ["esearch", "esummary"]
