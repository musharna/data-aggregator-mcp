"""Property-based tests of ``scholix``'s invariants (Hypothesis).

No network: ScholeXplorer and doi.org are both answered by an ``httpx.MockTransport``,
and the request URLs are built by the real httpx, so what doi.org would read off the
path is what these tests read. Deterministic (``derandomize=True``, no example
database), as ``test_fuzz_properties`` is.

The invariants, each the module's own contract:

- ``links_for`` never raises: whatever ScholeXplorer or doi.org answers, it returns
  ``(links, reason)`` (links are enrichment; an outage must not sink the resolve).
- Each link is one usable data target of the page, in page order: a ``dataset`` or
  ``software`` target with a DOI that is a UTF-8 string. A data target whose DOI is
  anything else is counted in the reason, never dropped silently.
- ``datacite:`` is claimed exactly for the DOIs doi.org said DataCite registered, and
  the batch doi.org reads off the URL path is exactly the distinct batchable DOIs.
- The rel is always one of the vocabulary's names, whatever ``Name`` says.
"""

from __future__ import annotations

import json
import string
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, scholix
from data_aggregator_mcp.models import Link

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_SOURCE = "10.9/src"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retried malformed answer would otherwise sleep through the real backoff."""

    async def _no_sleep(*_a: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)


# Any character, lone surrogates included (JSON's \ud800 escape decodes to one), and the
# characters a URL path treats specially, over-weighted so they meet.
_any_char = st.characters(exclude_categories=())
_url_char = st.sampled_from(list("/.,%?#;&=+ :@!$'()*[]~\\") + ["..", "\u00e9", "\u2028"])
_doi_text = st.lists(_url_char | _any_char | st.sampled_from(string.ascii_lowercase)).map("".join)
_doi = st.builds(lambda tail: f"10.5/{tail}", _doi_text) | _doi_text
_json_leaf = st.none() | st.booleans() | st.integers() | st.floats() | st.text(_any_char)
_json = st.recursive(
    _json_leaf,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3),
    max_leaves=8,
)
_data_type = st.sampled_from(["dataset", "Dataset", "SOFTWARE", "software"])
_other_type = st.sampled_from(["publication", "literature", "other", "", "datasets"])
_rel_name = st.sampled_from(
    ["IsSupplementedBy", "Is Supplement To", "references", "IS REFERENCED BY", "IsRelatedTo"]
) | st.text(_any_char)
# A DOI ID as ScholeXplorer should send it (a string) or as it must not (anything else).
_doi_id = _doi | _json


@st.composite
def _record(draw: st.DrawFn) -> dict[str, Any]:
    """A link object on contract (``_is_link``): its other fields may hold anything."""
    identifiers = draw(
        st.lists(
            st.fixed_dictionaries(
                {
                    "IDScheme": st.sampled_from(["doi", "DOI", "openaireIdentifier", "pmid"]),
                    "ID": _doi_id,
                }
            ),
            max_size=3,
        )
    )
    target: dict[str, Any] = {"Type": draw(_data_type | _other_type | _json)}
    if draw(st.booleans()):
        target["Identifier"] = identifiers
    record: dict[str, Any] = {"target": target}
    if draw(st.booleans()):
        record["RelationshipType"] = {"Name": draw(_rel_name | _json)}
    return record


def _usable_doi(record: dict[str, Any]) -> tuple[bool, str | None]:
    """``(is a data target, the ID of its first DOI identifier with one)``, that ID
    as sent, string or not: the oracle, from the module's docstring."""
    target = record["target"]
    if not (isinstance(target["Type"], str) and target["Type"].lower() in scholix._DATA_TYPES):
        return False, None
    for ident in target.get("Identifier") or []:
        if ident["IDScheme"].lower() == "doi" and ident["ID"]:
            return True, ident["ID"]
    return True, None


def _is_utf8(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _batchable(doi: str) -> bool:
    """The batch is a URL path: a comma splits it, and httpx removes dot segments."""
    return "," not in doi and "." not in doi.split("/") and ".." not in doi.split("/")


class _Upstreams:
    """ScholeXplorer answering ``page``; doi.org answering DataCite for the asked DOIs
    whose place in the batch ``datacite`` marks True, in a case of its own, read off
    the path as doi.org reads it."""

    def __init__(self, page: bytes, datacite: list[bool], ra_status: int = 200):
        self.page, self.datacite, self.ra_status = page, datacite, ra_status
        self.batches: list[list[str]] = []
        self.registered: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.scholexplorer.openaire.eu":
            assert request.url.params["sourcePid"] == _SOURCE
            return httpx.Response(200, content=self.page)
        assert request.url.host == "doi.org"
        path = request.url.raw_path.decode("ascii")
        assert path.startswith("/ra/")
        batch = unquote(path.removeprefix("/ra/"), errors="strict").split(",")
        self.batches.append(batch)
        if self.ra_status != 200:
            return httpx.Response(self.ra_status)
        rows = []
        for i, doi in enumerate(batch):
            if i < len(self.datacite) and self.datacite[i]:
                self.registered.add(doi.lower())
                # DOIs are case-insensitive over ASCII; answer in another ASCII case.
                ascii_upper = "".join(c.upper() if c.isascii() else c for c in doi)
                rows.append({"DOI": ascii_upper, "RA": "DataCite"})
            else:
                rows.append({"DOI": doi, "RA": "Crossref"})
        return httpx.Response(200, json=rows)


async def _links_for(
    answer: Callable[[httpx.Request], httpx.Response],
) -> tuple[list[Link], str | None]:
    # Per example: the hosts' token buckets sleep for real once a run drains them.
    _ratelimit.reset()
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        return await scholix.links_for(client, _SOURCE)


@_SETTINGS
@given(page=st.lists(_record(), max_size=8), datacite=st.lists(st.booleans(), max_size=8))
@example(  # the dot segment that ate its neighbour's agency lookup
    page=[
        {"target": {"Type": "dataset", "Identifier": [{"IDScheme": "doi", "ID": "10.5/a"}]}},
        {"target": {"Type": "dataset", "Identifier": [{"IDScheme": "doi", "ID": "10.5/../b"}]}},
    ],
    datacite=[True, True, True],
)
@example(  # a lone surrogate, and a number, where the DOI string goes
    page=[
        {"target": {"Type": "dataset", "Identifier": [{"IDScheme": "doi", "ID": "10.5/\ud800"}]}},
        {"target": {"Type": "software", "Identifier": [{"IDScheme": "doi", "ID": 7}]}},
        {"target": {"Type": "dataset", "Identifier": [{"IDScheme": "doi", "ID": "10.5/ok"}]}},
    ],
    datacite=[True, True, True],
)
async def test_each_usable_data_target_is_one_link_labelled_by_its_agency(
    page: list[dict[str, Any]], datacite: list[bool]
) -> None:
    upstreams = _Upstreams(json.dumps({"result": page}).encode("ascii"), datacite)
    links, error = await _links_for(upstreams)

    data = [_usable_doi(rec) for rec in page]
    dois = [doi for is_data, doi in data if is_data and doi is not None]
    usable = [doi for doi in dois if _is_utf8(doi)]
    unusable = len(dois) - len(usable)

    # One link per usable data target, in page order, labelled only where DataCite said so.
    assert [lnk.target_id.removeprefix("datacite:") for lnk in links] == usable
    for lnk, doi in zip(links, usable, strict=True):
        claimed = lnk.target_id.startswith("datacite:")
        assert claimed == (_batchable(doi) and doi.lower() in upstreams.registered)
        assert lnk.rel in set(scholix._REL_MAP.values())
    # The batch doi.org read is exactly the distinct batchable DOIs, asked once at most.
    expected_batch = [d for d in dict.fromkeys(usable) if _batchable(d)]
    assert upstreams.batches == ([expected_batch] if expected_batch else [])
    # A data target skipped for its DOI is named; with none skipped, nothing failed.
    if unusable:
        assert error == (
            f"ScholeXplorer sent {unusable} data link(s) whose target DOI is not a "
            "UTF-8 string; skipped"
        )
    else:
        assert error is None
    # The record these links join must serialise: no DOI that JSON output cannot carry.
    for lnk in links:
        lnk.model_dump_json()


@_SETTINGS
@given(page=st.lists(_record(), max_size=6), status=st.sampled_from([404, 500, 503]))
async def test_an_agency_outage_keeps_every_link_bare_and_says_so(
    page: list[dict[str, Any]], status: int
) -> None:
    upstreams = _Upstreams(json.dumps({"result": page}).encode("ascii"), [], status)
    links, error = await _links_for(upstreams)
    data = [_usable_doi(rec) for rec in page]
    usable = [d for is_data, d in data if is_data and d is not None and _is_utf8(d)]
    # Positive control: the links still come back, every one bare.
    assert [lnk.target_id for lnk in links] == usable
    if any(_batchable(d) for d in usable):
        assert error is not None and "registration-agency lookup failed" in error
        assert "not checked for DataCite" in error


@_SETTINGS
@given(body=_json, ra=_json)
async def test_links_for_never_raises_whatever_the_upstreams_answer(body: Any, ra: Any) -> None:
    """Totality: any JSON from ScholeXplorer (a page, a list, an error envelope, a
    record of the wrong shape) and any JSON from doi.org yields ``(links, reason)``."""

    def answer(request: httpx.Request) -> httpx.Response:
        payload = body if request.url.host == "api.scholexplorer.openaire.eu" else ra
        return httpx.Response(200, content=json.dumps(payload).encode("ascii"))

    links, error = await _links_for(answer)
    assert isinstance(links, list) and all(isinstance(lnk, Link) for lnk in links)
    assert error is None or isinstance(error, str)


@_SETTINGS
@given(page=st.lists(_record() | _json, max_size=6), ra=_json)
async def test_a_page_of_any_records_yields_links_or_a_reason(page: list[Any], ra: Any) -> None:
    """The same totality with a ``result`` list present, its entries any JSON: an
    off-contract entry costs the page (``_check_result``), never an exception."""

    def answer(request: httpx.Request) -> httpx.Response:
        payload = {"result": page} if request.url.host != "doi.org" else ra
        return httpx.Response(200, content=json.dumps(payload).encode("ascii"))

    links, error = await _links_for(answer)
    if not all(scholix._is_link(rec) for rec in page):
        assert links == []
        assert error is not None and "no result list of link objects" in error
    for lnk in links:
        assert lnk.rel in set(scholix._REL_MAP.values())


@pytest.mark.parametrize(
    ("name", "rel"),
    [
        ("IsSupplementedBy", "is_supplemented_by"),
        ("IsSupplementTo", "is_supplement_to"),
        ("References", "references"),
        ("IsReferencedBy", "is_referenced_by"),
        ("IsRelatedTo", "is_related_to"),
    ],
)
@_SETTINGS
@given(cases=st.lists(st.booleans()), spaces=st.lists(st.integers(0, 2)))
def test_a_relation_name_maps_whatever_its_case_and_spacing(
    name: str, rel: str, cases: list[bool], spaces: list[int]
) -> None:
    """``Is Supplemented By``, ``isSUPPLEMENTEDby`` and the CamelCase name are one rel."""
    styled = "".join(
        " " * (spaces[i] if i < len(spaces) else 0)
        + (c.upper() if i < len(cases) and cases[i] else c.lower())
        for i, c in enumerate(name)
    )
    assert scholix._map_rel({"Name": styled}) == rel


@_SETTINGS
@given(value=_json)
def test_any_other_relation_name_is_the_neutral_rel(value: Any) -> None:
    """An unknown, missing or non-string ``Name`` reads ``is_related_to``, never raises."""
    known = str(value).replace(" ", "").lower() in scholix._REL_MAP
    assert scholix._map_rel({"Name": value}) == (
        scholix._REL_MAP[str(value).replace(" ", "").lower()] if known else "is_related_to"
    )
    assert scholix._map_rel({}) == "is_related_to"
