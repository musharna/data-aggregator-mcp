"""Property-based tests of the NASA CMR adapter's invariants (Hypothesis).

Deterministic and bounded like ``tests/test_fuzz_properties.py``; no network, every
request answered by ``httpx.MockTransport``. Each property sits beside a positive
control: a live-shaped record always passes the check, and a well-formed id is always
asked for.
"""

from __future__ import annotations

import asyncio
import re
import string

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, nasacmr
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.license_compat import _CC_PORTED_IDS, LICENSE_MATRIX
from data_aggregator_mcp.models import compact, year_from

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# --- strategies ---------------------------------------------------------------

_leaf = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text(max_size=12)
)
_json = st.recursive(
    _leaf,
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=3)
    ),
    max_leaves=8,
)
# Wrong values the reader's ``or []`` / ``or ""`` cannot absorb: Hypothesis draws the
# simplest JSON first (null, 0, "", []), and every one of those is falsy.
_truthy = st.one_of(
    st.integers(min_value=1),
    st.just(True),
    st.floats(min_value=0.5, max_value=1e9),
    st.text(min_size=1, max_size=8),
    st.lists(_leaf, min_size=1, max_size=2),
    st.dictionaries(st.text(max_size=4), _leaf, min_size=1, max_size=2),
)
_concept_id = st.from_regex(r"C[0-9]{1,12}-[A-Za-z0-9_]{1,10}", fullmatch=True)
_opt_text = st.one_of(st.none(), st.text(max_size=20))
_date = st.one_of(
    st.none(),
    st.text(max_size=12),
    st.dates().map(lambda d: d.isoformat() + "T00:00:00.000Z"),
)
_date_type = st.one_of(
    st.none(),
    st.sampled_from(["CREATE", "PRODUCTION", "UPDATE", "REVIEW", "DELETE", "create", "Production"]),
)
_cc_url = st.sampled_from(
    [
        "https://creativecommons.org/licenses/by/4.0/",
        "http://creativecommons.org/licenses/by-sa/3.0/",
        "https://creativecommons.org/publicdomain/zero/1.0/",
        "https://www.creativecommons.org/licenses/by-nc/4.0/",
        "https://creativecommons.org/about/",
        "https://creativecommons.org/publicdomain/mark/1.0/",
        "https://science.nasa.gov/earth-science/data-information-policy",
    ]
)
_licence_text = st.one_of(
    st.none(),
    st.text(max_size=20),
    st.lists(st.one_of(_cc_url, st.text(max_size=8)), max_size=3).map(" ".join),
)
_use_constraints = st.one_of(
    st.none(),
    st.fixed_dictionaries(
        {},
        optional={
            "Description": _licence_text,
            "LicenseText": _licence_text,
            "LicenseURL": st.fixed_dictionaries({"Linkage": _licence_text}),
        },
    ),
)


def _well_typed_umm() -> st.SearchStrategy[dict]:
    """Every field ``_normalize`` reads, at the type the live sample served it (or null)."""
    return st.fixed_dictionaries(
        {},
        optional={
            "EntryTitle": _opt_text,
            "Abstract": _opt_text,
            "DOI": st.one_of(st.none(), st.fixed_dictionaries({}, optional={"DOI": _opt_text})),
            "DataCenters": st.one_of(
                st.none(),
                st.lists(st.fixed_dictionaries({}, optional={"ShortName": _opt_text}), max_size=4),
            ),
            "ScienceKeywords": st.one_of(
                st.none(),
                st.lists(
                    st.fixed_dictionaries(
                        {}, optional={"Term": _opt_text, "Topic": _opt_text, "Category": _opt_text}
                    ),
                    max_size=4,
                ),
            ),
            "UseConstraints": _use_constraints,
            "RelatedUrls": st.one_of(
                st.none(),
                st.lists(
                    st.fixed_dictionaries(
                        {},
                        optional={
                            "URL": _opt_text,
                            "Type": st.sampled_from(["GET DATA", "VIEW RELATED INFORMATION"]),
                        },
                    ),
                    max_size=3,
                ),
            ),
            "DataDates": st.one_of(
                st.none(),
                st.lists(
                    st.fixed_dictionaries({}, optional={"Type": _date_type, "Date": _date}),
                    max_size=4,
                ),
            ),
        },
    )


def _well_typed_item() -> st.SearchStrategy[dict]:
    return st.fixed_dictionaries(
        {
            "meta": st.fixed_dictionaries(
                {"concept-id": _concept_id}, optional={"revision-date": _opt_text}
            ),
            "umm": _well_typed_umm(),
        }
    )


def _paths(node: object, path: tuple = ()) -> list[tuple]:
    """Every path into ``node``, each list element and each object key included."""
    out = [path]
    if isinstance(node, dict):
        for k, v in node.items():
            out += _paths(v, (*path, k))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out += _paths(v, (*path, i))
    return out


def _set(node: object, path: tuple, value: object) -> object:
    if not path:
        return value
    head, *rest = path
    copy = dict(node) if isinstance(node, dict) else list(node)  # type: ignore[call-overload]
    copy[head] = _set(copy[head], tuple(rest), value)
    return copy


_text = st.text(min_size=1, max_size=12)


def _dense_item() -> st.SearchStrategy[dict]:
    """Every field ``_normalize`` reads present, each list with an entry, each leaf a
    string: the base a one-path corruption most often reaches the reader from."""
    return st.fixed_dictionaries(
        {
            "meta": st.fixed_dictionaries({"concept-id": _concept_id, "revision-date": _text}),
            "umm": st.fixed_dictionaries(
                {
                    "EntryTitle": _text,
                    "Abstract": _text,
                    "DOI": st.fixed_dictionaries({"DOI": _text}),
                    "DataCenters": st.lists(
                        st.fixed_dictionaries({"ShortName": _text}), min_size=1, max_size=2
                    ),
                    "ScienceKeywords": st.lists(
                        st.fixed_dictionaries({"Term": _text, "Topic": _text, "Category": _text}),
                        min_size=1,
                        max_size=2,
                    ),
                    "UseConstraints": st.fixed_dictionaries(
                        {
                            "Description": _licence_text,
                            "LicenseText": _licence_text,
                            "LicenseURL": st.fixed_dictionaries({"Linkage": _cc_url}),
                        }
                    ),
                    "RelatedUrls": st.lists(
                        st.fixed_dictionaries({"URL": _text, "Type": st.just("GET DATA")}),
                        min_size=1,
                        max_size=2,
                    ),
                    "DataDates": st.lists(
                        st.fixed_dictionaries({"Type": _date_type, "Date": _date}),
                        min_size=1,
                        max_size=2,
                    ),
                }
            ),
        }
    )


@st.composite
def _fuzzed_item(draw: st.DrawFn) -> object:
    """A live-shaped record with ONE path (a field, a list entry, a leaf, or the whole
    item) replaced by any JSON value: what the check must refuse or the reader read
    without a bare error. One path at a time, so the rest still passes the check and the
    reader reaches the corrupted value."""
    item = draw(st.one_of(_dense_item(), _well_typed_item()))
    # A field first, then a path inside it: drawn from every path at once, the deep
    # leaves of the long lists crowd out the fields with one (EntryTitle, DataDates).
    fields = [()] + [(part, key) for part in ("meta", "umm") for key in item[part]]
    field = draw(st.sampled_from(fields))
    node = item
    for key in field:
        node = node[key]
    path = draw(st.sampled_from([(*field, *rest) for rest in _paths(node)]))
    return _set(item, path, draw(st.one_of(_truthy, _json)))


def _page(*items: object) -> dict:
    return {"hits": len(items), "took": 1, "items": list(items)}


def _assert_record_invariants(item: dict, r) -> None:
    cid = item["meta"]["concept-id"]
    assert (r.id, r.source, r.kind, r.files) == (f"nasacmr:{cid}", "nasacmr", "dataset", [])
    # A collection id CMR would accept back on resolve: never a granule id or garbage.
    assert re.fullmatch(r"nasacmr:C[0-9]+-[A-Za-z0-9_]+", r.id, flags=re.ASCII)
    names = [c.name for c in r.creators]
    assert len(names) == len(set(names))
    assert all(n and n == n.strip() for n in names)
    assert len(r.subjects) == len(set(r.subjects)) and all(r.subjects)
    assert (r.license is None) == (r.access is None)
    assert r.access in (None, "open")
    assert r.license is None or r.license in (*LICENSE_MATRIX, *_CC_PORTED_IDS)
    assert r.doi is None or (r.doi == r.doi.strip() and r.doi)
    assert r.year is None or 1 <= r.year <= 9999
    assert len(r.links) <= 1 and all(lk.rel == "data_access" and lk.target_id for lk in r.links)


# --- the check and the reader agree -------------------------------------------


@_SETTINGS
@given(item=_well_typed_item())
def test_a_live_shaped_record_passes_the_check_and_reads_whole(item):
    """Positive control for the property below: the check refuses no record whose every
    field has the type the live sample served."""
    nasacmr._check_page(_page(item))
    r = nasacmr._normalize(item)
    _assert_record_invariants(item, r)
    hit = compact(r)
    assert hit.id == r.id and hit.doi == r.doi and hit.license == r.license


@settings(_SETTINGS, max_examples=600)
@given(item=_fuzzed_item())
@example(item={"meta": {"concept-id": "G1-PROV"}, "umm": {}})
@example(item={"meta": {"concept-id": "C1-PROV"}, "umm": {"DOI": "10.5067/x"}})
@example(item={"meta": {"concept-id": "C1-PROV"}, "umm": {"DataCenters": [{"ShortName": []}]}})
def test_a_record_is_refused_by_the_check_or_read_without_a_bare_error(item):
    """Whatever an item holds, the page check refuses it with the adapter's own envelope
    error, or ``_normalize`` and ``compact`` read it and every record invariant holds."""
    try:
        nasacmr._check_page(_page(item))
    except _http.UpstreamEnvelopeError as exc:
        assert str(exc).startswith("no NASA CMR collection list in ")
        return
    assert isinstance(item, dict)
    _assert_record_invariants(item, compact(nasacmr._normalize(item)))


# --- DOI spellings ------------------------------------------------------------

_bare_doi = st.builds(
    lambda reg, suffix: f"10.{reg}/{suffix}",
    st.integers(min_value=1000, max_value=99999),
    st.text(alphabet=string.ascii_letters + string.digits + "-._/()", min_size=1, max_size=20),
)
_scheme = st.sampled_from(
    [
        "",
        "doi:",
        "DOI:",
        "Doi:",
        "info:doi/",
        "https://doi.org/",
        "http://dx.doi.org/",
        "HTTPS://DOI.ORG/",
        "http://doi.org/",
        "https://dx.doi.org/",
    ]
)
_space = st.sampled_from(["", " ", "  ", "\t", " "])


@_SETTINGS
@given(doi=_bare_doi, scheme=_scheme, before=_space, between=_space, after=_space)
def test_every_spelling_of_a_doi_reduces_to_the_bare_doi(doi, scheme, before, between, after):
    raw = f"{before}{scheme}{between if scheme else ''}{doi}{after}"
    assert nasacmr._strip_doi(raw) == doi


@_SETTINGS
@given(raw=st.one_of(st.none(), st.text(max_size=30)))
@example(raw="doi:")
@example(raw="https://doi.org/ ")
def test_a_stripped_doi_is_none_or_trimmed_and_unprefixed(raw):
    out = nasacmr._strip_doi(raw)
    assert out is None or (out == out.strip() and out)
    if out is not None and raw is not None:
        assert out in raw  # only removed from the ends, never rewritten
    if raw is None or not raw.strip():
        assert out is None


# --- year, creators, subjects, licence ----------------------------------------

_dates = st.lists(
    st.one_of(st.fixed_dictionaries({"Type": _date_type, "Date": _date}), _json), max_size=6
)


@_SETTINGS
@given(dates=_dates)
def test_the_year_is_the_first_creation_year_else_the_first_year(dates):
    entries = [d for d in dates if isinstance(d, dict)]
    created = [
        y
        for d in entries
        if str(d.get("Type")).upper() in ("CREATE", "PRODUCTION")
        and (y := year_from(d.get("Date")))
    ]
    anyyear = [y for d in entries if (y := year_from(d.get("Date")))]
    expected = created[0] if created else (anyyear[0] if anyyear else None)
    assert nasacmr._pub_year({"DataDates": dates}) == expected


@_SETTINGS
@given(
    centers=st.lists(st.one_of(st.fixed_dictionaries({"ShortName": _opt_text}), _json), max_size=6)
)
def test_creators_are_each_named_center_once_in_first_seen_order(centers):
    names = [
        n
        for dc in centers
        if isinstance(dc, dict) and isinstance(dc.get("ShortName"), str)
        if (n := dc["ShortName"].strip())
    ]
    assert [c.name for c in nasacmr._creators({"DataCenters": centers})] == list(
        dict.fromkeys(names)
    )


@_SETTINGS
@given(
    keywords=st.lists(
        st.one_of(
            st.fixed_dictionaries(
                {}, optional={"Term": _opt_text, "Topic": _opt_text, "Category": _opt_text}
            ),
            _json,
        ),
        max_size=6,
    )
)
def test_subjects_are_each_most_specific_leaf_once(keywords):
    leaves = [
        kw.get("Term") or kw.get("Topic") or kw.get("Category")
        for kw in keywords
        if isinstance(kw, dict)
    ]
    out = nasacmr._subjects({"ScienceKeywords": keywords})
    assert out == list(dict.fromkeys(leaf for leaf in leaves if leaf))


@_SETTINGS
@given(constraints=_use_constraints)
@example(
    constraints={
        "Description": "https://creativecommons.org/about/ https://creativecommons.org/licenses/by/4.0/"
    }
)
def test_a_licence_is_open_only_on_a_recognised_cc_url_in_the_text(constraints):
    lic, access = nasacmr._license_and_access({"UseConstraints": constraints})
    assert (lic is None) == (access is None) and access in (None, "open")
    texts = []
    if constraints:
        lu = constraints.get("LicenseURL")
        texts = [
            t
            for t in (
                lu.get("Linkage") if isinstance(lu, dict) else None,
                constraints.get("Description"),
                constraints.get("LicenseText"),
            )
            if isinstance(t, str)
        ]
    if lic is not None:
        assert lic in (*LICENSE_MATRIX, *_CC_PORTED_IDS)
        assert any(re.search(r"https?://(?:www\.)?creativecommons\.org/", t) for t in texts)
    elif any("/licenses/" in t or "/publicdomain/zero/" in t for t in texts):
        # Every licence URL the generator offers maps, so one present is read.
        assert not any(
            u in t
            for t in texts
            for u in (
                "https://creativecommons.org/licenses/by/4.0/",
                "http://creativecommons.org/licenses/by-sa/3.0/",
                "https://creativecommons.org/publicdomain/zero/1.0/",
                "https://www.creativecommons.org/licenses/by-nc/4.0/",
            )
        )


# --- the two entry points -----------------------------------------------------


def _recording(body: object, sent: list[httpx.Request]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=body)

    # Each example starts with a full token bucket, as test_fuzz_properties does: the
    # 10 req/s pacing of one host otherwise spends ~0.1 s of every example waiting.
    _ratelimit.reset()
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@_SETTINGS
@given(
    items=st.lists(_well_typed_item(), max_size=5),
    size=st.integers(min_value=1, max_value=10_000),
    offset=st.integers(min_value=0, max_value=1_000_000),
    query=st.text(max_size=20),
    extra=st.integers(min_value=0, max_value=10**9),
)
def test_search_asks_for_a_capped_page_and_reads_every_item_in_order(
    items, size, offset, query, extra
):
    sent: list[httpx.Request] = []

    async def run():
        async with _recording({"hits": len(items) + extra, "items": items}, sent) as c:
            return await nasacmr.search(c, query, size=size, offset=offset)

    total, recs = asyncio.run(run())
    assert total == len(items) + extra
    assert [r.id for r in recs] == [f"nasacmr:{i['meta']['concept-id']}" for i in items]
    assert [dict(r.url.params) for r in sent] == [
        {"keyword": query, "page_size": str(min(size, nasacmr.MAX_SIZE)), "offset": str(offset)}
    ]


@_SETTINGS
@given(local=st.one_of(_concept_id, st.text(max_size=20)))
@example(local="C1-PROV\n")
@example(local=" C1-PROV")
@example(local="C1-PRÖV")
@example(local="C١-PROV")  # an Arabic-Indic digit is not [0-9]
def test_resolve_asks_for_a_well_formed_id_and_refuses_any_other_offline(local):
    """A concept id is asked for once and read; any other shape is NotFound with no
    request at all (CMR answers it with HTTP 400)."""
    sent: list[httpx.Request] = []
    well_formed = re.fullmatch(r"C[0-9]+-[A-Za-z0-9_]+", local, flags=re.ASCII) is not None
    item = {"meta": {"concept-id": local if well_formed else "C1-PROV"}, "umm": {}}

    async def run():
        async with _recording(_page(item), sent) as c:
            return await nasacmr.resolve(c, f"nasacmr:{local}")

    if well_formed:
        r = asyncio.run(run())
        assert r.id == f"nasacmr:{local}"
        assert [dict(q.url.params) for q in sent] == [{"concept_id": local}]
    else:
        with pytest.raises(NotFoundError, match=r"^\[NotFoundError\] malformed NASA CMR"):
            asyncio.run(run())
        assert sent == []
