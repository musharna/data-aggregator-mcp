"""Property-based tests of ``datacite``'s invariants (Hypothesis).

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties``. No network: every request goes to ``httpx.MockTransport``.

The invariants:

- every record ``_is_record`` accepts normalizes, whatever its untyped fields hold, to a
  resource whose id, doi, kind, year, creators and access stay in their domains;
- a search answer is a well-formed page or ``UpstreamUnavailableError``, never another
  exception, and paging asks ``offset // capped + 1`` and drops ``offset % capped``;
- ``resolve`` asks only ``/dois/<the DOI>``, or nothing;
- an info:eu-repo access status decides ``access`` wherever it is listed, and is never
  the licence.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock
from urllib.parse import unquote

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _pushdown, _ratelimit, datacite
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_ACCESS = {"open", "embargoed", "restricted", "closed", None}
_KINDS = {*datacite._KIND_MAP.values(), _pushdown.OTHER_KIND}


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


@contextmanager
def _client(handler) -> Iterator[httpx.AsyncClient]:
    """A client answered by ``handler``; retry backoff and pacing off."""
    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        _ratelimit.reset()
        yield httpx.AsyncClient(transport=httpx.MockTransport(handler))


# --- records ----------------------------------------------------------------------------

# Any JSON value: what an untyped field (publicationYear, resourceTypeGeneral) may hold.
_json = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False)
    | st.text(max_size=8)
    # Digits of every Unicode kind, and long digit strings: what int() reads and refuses.
    | st.text(st.characters(categories=["Nd", "No"]), min_size=1, max_size=6)
    | st.integers(4290, 4310).map(lambda n: "1" * n),
    lambda inner: st.lists(inner, max_size=2) | st.dictionaries(st.text(max_size=4), inner),
    max_leaves=6,
)
_str_or_none = st.none() | st.text(max_size=12)


def _entries(keys: tuple[str, ...], vocab: dict[str, list[str]] | None = None) -> Any:
    """A list field ``_is_record`` accepts: absent, or objects whose text keys are str or
    absent (the vocabulary reaches the values ``_normalize`` branches on)."""
    vocab = vocab or {}
    entry = st.fixed_dictionaries(
        {},
        optional={
            k: st.none() | st.text(max_size=12) | st.sampled_from(vocab.get(k, ["x"])) for k in keys
        },
    )
    return st.none() | st.lists(entry, max_size=3)


_RIGHTS_VOCAB = {
    "rightsUri": [
        "info:eu-repo/semantics/openAccess",
        " INFO:EU-REPO/SEMANTICS/EMBARGOEDACCESS ",
        "info:eu-repo/semantics/closedAccess",
        "https://creativecommons.org/licenses/by/4.0/",
        "http://paywall.example.com/creativecommons.org",
        "https://creativecommons.org/publicdomain/zero/1.0/",
    ],
    "rights": ["info:eu-repo/semantics/restrictedAccess", "CC BY 4.0", ""],
    "rightsIdentifier": ["cc-by-4.0", "CC0-1.0", "mit", ""],
}


@st.composite
def _records(draw: st.DrawFn) -> dict[str, Any]:
    fields = datacite._LIST_FIELDS
    attributes: dict[str, Any] = {
        "doi": draw(st.text(max_size=20) | st.sampled_from(["10.25345/c5x", "10.5061/a"])),
        "types": draw(
            st.none()
            | st.fixed_dictionaries({"resourceTypeGeneral": _json})
            | st.fixed_dictionaries(
                {"resourceTypeGeneral": st.sampled_from([*datacite._KIND_MAP, "Image"])}
            )
        ),
        "updated": draw(_str_or_none),
        "url": draw(
            _str_or_none
            | st.sampled_from(["https://figshare.example.edu/articles/dataset/x/123/2"])
        ),
        "publicationYear": draw(_json),
        "titles": draw(
            _entries(fields["titles"], {"titleType": ["AlternativeTitle", "Subtitle"]})
            | st.sampled_from([[{"title": "MassIVE MSV000101299 - GNPS - x"}]])
        ),
        "descriptions": draw(
            _entries(fields["descriptions"], {"descriptionType": ["Abstract", "Other"]})
        ),
        "subjects": draw(_entries(fields["subjects"])),
        "rightsList": draw(_entries(fields["rightsList"], _RIGHTS_VOCAB)),
        "fundingReferences": draw(_entries(fields["fundingReferences"])),
        "relatedIdentifiers": draw(
            _entries(fields["relatedIdentifiers"], {"relationType": ["IsSupplementTo"]})
        ),
    }
    for count in datacite._COUNTS:
        attributes[count] = draw(st.none() | st.integers())
    creators = draw(_entries(fields["creators"]))
    for c in creators or []:
        ids = draw(
            _entries(
                datacite._NAME_IDENTIFIER_KEYS,
                {
                    "nameIdentifier": [
                        "https://orcid.org/0000-0002-1825-0097",
                        "0000-0002-1825-0097",
                    ],
                    "nameIdentifierScheme": ["ORCID", "orcid", "ISNI"],
                },
            )
        )
        if ids is not None:
            c["nameIdentifiers"] = ids
    attributes["creators"] = creators
    client = draw(
        st.none()
        | st.fixed_dictionaries(
            {
                "id": st.none()
                | st.sampled_from(["cern.zenodo", "cos.osf", "gdcc.harvard-dv"])
                | st.text(max_size=10)
            }
        )
    )
    record: dict[str, Any] = {"attributes": attributes}
    if client is not None:
        record["relationships"] = {"client": {"data": client}}
    return record


@_FAST
@given(_records())
@example({"attributes": {"doi": "10.1/x", "publicationYear": "²⁰²⁰"}}).via(
    "superscript year: raised ValueError before the fix"
)
@example({"attributes": {"doi": "10.1/x", "publicationYear": "1" * 5000}}).via(
    "past int()'s digit limit: raised ValueError before the fix"
)
def test_every_accepted_record_normalizes_into_its_domains(record) -> None:
    assert datacite._is_record(record)  # positive control: the generator makes records
    r = datacite._normalize(record)
    a = record["attributes"]
    assert (r.id, r.doi) == (f"datacite:{a['doi']}", a["doi"])
    assert r.kind in _KINDS
    assert r.year is None or type(r.year) is int
    assert r.access in _ACCESS
    assert all(c.name or c.orcid for c in r.creators)
    assert r.files == []
    # the MassIVE accession, exactly when a MassIVE DOI's title names one
    named = re.match(r"MassIVE (MSV[0-9]{9}) - ", r.title)
    massive = a["doi"].startswith("10.25345/") and named
    assert r.accessions == ([named[1]] if massive else [])
    # compact is what search returns; it must take every normalized record too
    datacite.compact(r)


@_FAST
@given(
    _records(), st.sampled_from(["attributes", "doi", "types", "updated", "url", "titles"]), _json
)
def test_a_wrong_type_is_refused_or_read(record, field, value) -> None:
    """Either ``_is_record`` refuses the record, or ``_normalize`` reads it: a type
    ``_is_record`` lets through cannot crash ``_normalize``."""
    if field == "attributes":
        record["attributes"] = value
    else:
        record["attributes"][field] = value
    if datacite._is_record(record):
        datacite._normalize(record)
    else:
        with pytest.raises(_http.UpstreamEnvelopeError):
            datacite._check_record({"data": record})


# --- search -----------------------------------------------------------------------------


def _hit(i: int) -> dict[str, Any]:
    return {"attributes": {"doi": f"10.1/{i}", "titles": [{"title": f"t{i}"}]}}


@_FAST
@given(
    size=st.integers(1, 120),
    offset=st.integers(0, 5_000),
    returned=st.integers(0, datacite.MAX_SIZE),
    total=st.integers(0, 10**7),
)
def test_search_pages_by_offset_and_drops_what_precedes_it(size, offset, returned, total) -> None:
    seen: list[httpx.Request] = []
    body = {"data": [_hit(i) for i in range(returned)], "meta": {"total": total}}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=body)

    async def run() -> tuple[int, list[Any]]:
        with _client(handler) as client:
            return await datacite.search(client, "snow", size=size, offset=offset)

    got_total, hits = asyncio.run(run())
    capped = min(size, datacite.MAX_SIZE)
    (request,) = seen
    params = request.url.params
    assert params["page[size]"] == str(capped)
    assert params.get("page[number]") == (str(offset // capped + 1) if offset else None)
    assert params["sort"] == "relevance"
    assert got_total == total
    assert [h.doi for h in hits] == [f"10.1/{i}" for i in range(offset % capped, returned)]


_page_bodies = st.recursive(
    st.none() | st.booleans() | st.integers(-1, 3) | st.text(max_size=4),
    lambda inner: (
        st.lists(inner, max_size=3)
        | st.dictionaries(st.sampled_from(["data", "meta", "total", "attributes", "doi"]), inner)
    ),
    max_leaves=12,
)


@_FAST
@given(_page_bodies | _records().map(lambda r: {"data": [r], "meta": {"total": 1}}))
def test_a_search_answer_is_a_page_or_an_upstream_error(body) -> None:
    """Whatever JSON DataCite answers, search returns a page or raises the package's
    own upstream error, never a KeyError or TypeError from what it read."""

    async def run() -> object:
        with _client(lambda _r: httpx.Response(200, json=body)) as client:
            return await datacite.search(client, "snow")

    try:
        total, hits = asyncio.run(run())  # type: ignore[misc]
    except UpstreamUnavailableError:
        assert not (
            isinstance(body, dict)
            and isinstance(body.get("data"), list)
            and all(datacite._is_record(d) for d in body["data"])
            and type((body.get("meta") or {}).get("total")) is int
        )
        return
    assert total == body["meta"]["total"]
    assert len(hits) == len(body["data"])


# --- resolve ----------------------------------------------------------------------------


@_FAST
@given(
    st.text(max_size=16)
    | st.lists(st.sampled_from(["10.1", ".", "..", "", "a", "%2e"]), max_size=4).map("/".join)
)
@example("../dois/10.5061/x").via("asked 10.5061/x before the fix")
@example("").via("asked the DOI list before the fix")
def test_resolve_asks_only_for_the_doi_it_was_given(doi) -> None:
    """``resolve`` sends one request, for ``/dois/<doi>`` exactly, or none."""
    if datacite._ZENODO_DOI_RE.fullmatch(doi):
        return  # Zenodo's own namespace goes to Zenodo (tested in test_datacite)
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(404)

    async def run() -> None:
        with _client(handler) as client:
            await datacite.resolve(client, f"datacite:{doi}")

    with pytest.raises(NotFoundError, match="DataCite has no DOI"):
        asyncio.run(run())
    if paths:
        (path,) = paths
        assert unquote(path) == f"/dois/{doi}"
    else:  # only an id that is no DOI is refused unasked
        assert doi == "" or {".", ".."} & set(doi.split("/"))


# --- rights -----------------------------------------------------------------------------

_STATUS_ENTRIES = {
    "open": {"rightsUri": "info:eu-repo/semantics/openAccess"},
    "embargoed": {"rights": "info:eu-repo/semantics/embargoedAccess"},
    "restricted": {"rightsUri": "INFO:EU-REPO/SEMANTICS/RESTRICTEDACCESS"},
    "closed": {"rightsUri": " info:eu-repo/semantics/closedAccess "},
}
# Each licence entry, and whether it alone makes a record open.
_LICENCES = [
    ({"rights": "CC BY 4.0", "rightsIdentifier": "cc-by-4.0"}, True),
    ({"rightsUri": "https://creativecommons.org/licenses/by/4.0/", "rights": "CC BY"}, True),
    ({"rightsUri": "https://www.usa.gov/publicdomain/label/1.0/", "rights": "PD"}, True),
    ({"rights": "MIT License"}, False),
    ({"rightsUri": "http://paywall.example.com/creativecommons.org", "rights": "Paid"}, False),
]


@_FAST
@given(
    st.sampled_from(sorted(_STATUS_ENTRIES)),
    st.lists(st.sampled_from(_LICENCES), max_size=4),
    st.integers(0, 4),
)
def test_an_access_status_decides_access_wherever_it_is_listed(status, licences, at) -> None:
    entries = [e for e, _ in licences]
    rights = [*entries]
    rights.insert(at, _STATUS_ENTRIES[status])
    assert datacite._access_from_rights(rights) == status
    # the status is never the licence: the licence is the first licence entry's
    first = entries[0] if entries else {}
    assert datacite._license_from_rights(rights) == (
        first.get("rightsIdentifier") or first.get("rights")
    )
    # positive control: with no status listed, access comes from the licences alone
    opens = any(o for _, o in licences)
    assert datacite._access_from_rights(entries) == ("open" if opens else None)


# --- small readers ----------------------------------------------------------------------


@_FAST
@given(_json)
@example(True).via("JSON true was the year 1")
@example("0042")
def test_year_is_an_int_int_reads_or_none(value) -> None:
    year = datacite._year(value)
    if type(value) is int:
        assert year == value
    elif isinstance(value, str) and value.isdecimal() and len(value) <= 4:
        assert year == int(value)
    else:
        assert year is None


@_FAST
@given(st.text(max_size=20))
def test_a_client_id_names_a_known_source_or_itself(client_id) -> None:
    source = datacite._source_for_client(client_id)
    names = {name for _, name in datacite._SOURCE_RULES}
    assert source in names or source == client_id
    assert (source in names) == any(n in client_id.lower() for n, _ in datacite._SOURCE_RULES)


@_FAST
@given(
    st.lists(
        st.fixed_dictionaries(
            {"title": st.text(max_size=4)},
            optional={"titleType": st.sampled_from(["AlternativeTitle", "Subtitle", None])},
        ),
        max_size=4,
    )
)
def test_main_is_the_first_untyped_entry_else_the_first(titles) -> None:
    main = datacite._main(titles, "title", "titleType", None)
    untyped = [t["title"] for t in titles if t.get("titleType") is None]
    assert main == (untyped[0] if untyped else titles[0]["title"] if titles else None)


_YEARS = st.none() | st.integers(1900, 2030)
_KIND_FILTERS = st.none() | st.sampled_from([*sorted(_KINDS), "sequencing_run", "study"])
# DataCite's types per kind, written out: the oracle for the kind clause (unquoted, as
# a filter clause is sent).
_TYPES = {
    "dataset": "Collection OR Dataset",
    "software": "ComputationalNotebook OR Software",
    "publication": "Book OR BookChapter OR ConferencePaper OR Dissertation OR "
    "JournalArticle OR Preprint OR Report OR Text",
}
_EVERY_TYPE = " OR ".join(sorted(datacite._KIND_MAP))


@_FAST
@given(
    st.fixed_dictionaries(
        {},
        optional={
            "published_after": _YEARS,
            "published_before": _YEARS,
            "kind": _KIND_FILTERS,
            "organism": st.none() | st.text(max_size=4),
        },
    )
)
def test_pushable_is_the_active_filters_datacite_can_evaluate(filters) -> None:
    expected = {
        k: v
        for k, v in filters.items()
        if v is not None and (k in _pushdown.YEAR_FILTERS or (k == "kind" and v in _KINDS))
    }
    assert datacite.pushable(filters) == expected


@_FAST
@given(
    after=_YEARS,
    before=_YEARS,
    kind=_KIND_FILTERS,
    plurals=st.booleans(),
)
def test_search_sends_the_words_and_one_clause_per_pushed_filter(
    after, before, kind, plurals
) -> None:
    """The query DataCite is sent: the words (each with its plural unless ``plurals``
    is off), ANDed with the year range on ``publicationYear`` and the kind's types."""
    filters = {"published_after": after, "published_before": before, "kind": kind}
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["query"])
        return httpx.Response(200, json={"data": [], "meta": {"total": 0}})

    async def run() -> None:
        with _client(handler) as client:
            await datacite.search(client, "snow", filters=filters, plurals=plurals)

    asyncio.run(run())
    words = "(snow OR snows)" if plurals else "snow"
    clauses = []
    if after is not None or before is not None:
        clauses.append(f"publicationYear:[{after or '*'} TO {before or '*'}]")
    if kind == _pushdown.OTHER_KIND:
        clauses.append(f"NOT types.resourceTypeGeneral:({_EVERY_TYPE})")
    elif kind in _TYPES:
        clauses.append(f"types.resourceTypeGeneral:({_TYPES[kind]})")
    assert sent == [" AND ".join([f"({words})", *clauses]) if clauses else words]


async def test_search_sends_each_word_with_its_plural_by_default() -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["query"])
        return httpx.Response(200, json={"data": [], "meta": {"total": 0}})

    with _client(handler) as client:
        await datacite.search(client, "snow")
    assert sent == ["(snow OR snows)"]
