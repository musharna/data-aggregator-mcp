"""Property-based tests of the GBIF adapter's invariants (Hypothesis).

Each property states what holds for every input of its shape, where the example tests
in ``test_gbif_observed.py`` pin one answer each. Deterministic (``derandomize=True``,
no example database) and bounded, so they run in the ordinary suite. No network: every
request goes to ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import re
import string
import uuid
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, gbif
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.license_compat import normalize_spdx
from tests.test_gbif_answers import _HIT, _RECORD

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_CANONICAL = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)


def _resolve_sending(rid: str, body: object) -> tuple[list[str], object]:
    """Resolve ``rid`` against a GBIF that answers ``body``: the URLs sent, and the
    record or the error raised."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json=body)

    async def run() -> object:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            try:
                return await gbif.resolve(c, rid)
            except NotFoundError as exc:
                return exc

    _ratelimit.reset()  # each example is one request, not one more in a paced queue
    return sent, asyncio.run(run())


# --- dataset keys -----------------------------------------------------------------


def _spellings(u: uuid.UUID) -> st.SearchStrategy[str]:
    canon = str(u)
    return st.sampled_from(
        [canon, canon.upper(), u.hex, u.hex.upper(), "{" + canon + "}", "urn:uuid:" + canon]
    )


@_FAST
@given(st.uuids().flatmap(lambda u: st.tuples(st.just(u), _spellings(u))))
def test_every_spelling_of_a_key_reaches_gbif_as_that_key(pair):
    u, spelling = pair
    sent, out = _resolve_sending(f"gbif:{spelling}", {**_RECORD, "key": str(u)})
    assert sent == [f"/v1/dataset/{u}"]
    assert getattr(out, "id", None) == f"gbif:{u}"


# Characters ``int(_, 16)`` reads besides ASCII hex digits, mixed with those digits, at
# the lengths ``uuid.UUID`` accepts, so most draws pass its length check.
_NEAR_KEYS = st.text(
    alphabet=string.hexdigits + "-+_ \t\n{}:urnid\uff10\uff16\u0663",
    min_size=30,
    max_size=46,
)


@_FAST
@given(st.one_of(_NEAR_KEYS, st.text(max_size=40)))
@example("+" + _RECORD["key"].replace("-", "")[:31])  # type: ignore[attr-defined]
def test_a_key_is_sent_only_when_its_digits_are_the_callers_own(raw):
    """Resolve either refuses the id before any request, or asks GBIF for the canonical
    key whose 32 hex digits are, in order, the hex digits the caller wrote."""
    sent, out = _resolve_sending(f"gbif:{raw}", _RECORD)
    if not sent:
        assert isinstance(out, NotFoundError)
        assert "(not a UUID)" in str(out)
        return
    [path] = sent
    key = path.removeprefix("/v1/dataset/")
    assert _CANONICAL.fullmatch(key), key
    assert key.replace("-", "") in raw.lower().replace("-", "")


# --- readers ----------------------------------------------------------------------

_KEYWORD = st.one_of(st.none(), st.text(max_size=8), st.sampled_from([" ", "Amphibia", "x "]))


@_FAST
@given(
    st.lists(_KEYWORD, max_size=6),
    st.lists(st.fixed_dictionaries({}, optional={"keywords": st.lists(_KEYWORD, max_size=4)})),
)
def test_subjects_are_every_trimmed_keyword_once_in_first_seen_order(flat, collections):
    doc = {"key": "k", "keywords": flat, "keywordCollections": collections}
    gbif._check_dataset(doc)  # the shape is one the check admits
    subjects = gbif._normalize(doc).subjects
    seen = [*flat, *(k for c in collections for k in c.get("keywords", []))]
    expected: list[str] = []
    for k in seen:
        if k and k.strip() and k.strip() not in expected:
            expected.append(k.strip())
    assert subjects == expected
    assert all(s == s.strip() and s for s in subjects)
    assert len(set(subjects)) == len(subjects)


_NAME = st.one_of(st.none(), st.text(max_size=6), st.sampled_from(["  ", " Kok ", "Ann"]))
_CONTACT = st.fixed_dictionaries(
    {},
    optional={
        "type": st.one_of(
            st.none(),
            st.sampled_from(sorted(gbif._AUTHOR_CONTACT_TYPES)),
            st.sampled_from(["author", "ADMINISTRATIVE_POINT_OF_CONTACT", "USER"]),
        ),
        "firstName": _NAME,
        "lastName": _NAME,
        "organization": _NAME,
    },
)


@_FAST
@given(st.lists(_CONTACT, max_size=5), _NAME)
def test_creators_are_the_named_authors_else_the_publisher(contacts, org):
    doc = {"key": "k", "contacts": contacts, "publishingOrganizationTitle": org}
    gbif._check_dataset(doc)
    names = [c.name for c in gbif._normalize(doc).creators]
    assert all(n and n == n.strip() for n in names)
    assert len(set(names)) == len(names)

    def trimmed(v: str | None) -> str:
        return (v or "").strip()

    # An author is named by first and last name, else by their organization.
    authors: list[str] = []
    for c in contacts:
        if str(c.get("type")).upper() not in gbif._AUTHOR_CONTACT_TYPES:
            continue
        person = " ".join(p for p in (trimmed(c.get("firstName")), trimmed(c.get("lastName"))) if p)
        name = person or trimmed(c.get("organization"))
        if name and name not in authors:
            authors.append(name)
    # The publisher stands in only when no author is named.
    assert names == (authors or ([trimmed(org)] if trimmed(org) else []))


_ENDPOINT = st.fixed_dictionaries(
    {},
    optional={
        "type": st.one_of(st.none(), st.sampled_from(["DWC_ARCHIVE", "dwc_archive", "EML"])),
        "url": st.one_of(st.none(), st.just(""), st.text(min_size=1, max_size=10)),
    },
)


@_FAST
@given(st.lists(_ENDPOINT, max_size=5))
def test_archive_files_are_the_dwca_endpoints_with_a_url_in_order(endpoints):
    doc = {"key": "k", "endpoints": endpoints}
    gbif._check_dataset(doc)
    files = gbif._archive_files(doc)
    assert [f.url for f in files] == [
        e["url"] for e in endpoints if str(e.get("type")).upper() == "DWC_ARCHIVE" and e.get("url")
    ]
    assert {(f.name, f.mime, f.source, f.checksum) for f in files} <= {
        ("k.dwca.zip", "application/zip", "gbif", None)
    }


@_FAST
@given(
    st.one_of(
        st.none(),
        st.text(max_size=12),
        st.sampled_from(
            [
                "http://creativecommons.org/licenses/by/4.0/legalcode",
                "http://creativecommons.org/licenses/by-nc/4.0/legalcode",
                "http://creativecommons.org/publicdomain/zero/1.0/legalcode",
                "unspecified",
                "MIT",
            ]
        ),
    )
)
def test_access_is_open_exactly_when_the_licence_is_creative_commons(lic):
    r = gbif._normalize({"key": "k", "license": lic})
    assert r.license == normalize_spdx(lic)
    assert r.access == ("open" if r.license and r.license.startswith("CC") else None)


# Dates drawn from ASCII only: ``models.year_from`` (shared, not this module) reads a
# non-ASCII digit with ``str.isdigit`` and then fails ``int``, a separate defect.
_DATE = st.one_of(st.none(), st.text(alphabet=string.printable, max_size=12))


@_FAST
@given(_DATE, _DATE, _DATE)
def test_year_is_the_first_date_that_leads_with_four_digits(pub, publication, created):
    doc = {"key": "k", "pubDate": pub, "publicationDate": publication, "created": created}
    lead = [d[:4] for d in (pub, publication, created) if d and d[:4].isdigit() and len(d) >= 4]
    assert gbif._normalize(doc).year == (int(lead[0]) if lead else None)


# Any JSON value, at the fields the readers use.
_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=6),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=3)
    ),
    max_leaves=8,
)
_FIELDS = [
    *(f for f in gbif._TEXT_FIELDS if f not in ("pubDate", "publicationDate", "created")),
    "contacts",
    "keywords",
    "keywordCollections",
    "endpoints",
]


@_FAST
@given(
    st.sampled_from([_HIT, _RECORD]),
    st.dictionaries(st.sampled_from(_FIELDS), _JSON, max_size=4),
)
def test_a_record_is_refused_by_the_check_or_read_whole(base, changes):
    """No field of any JSON type escapes the check as a bare error from a reader."""
    doc: dict[str, Any] = {**base, **changes}
    try:
        gbif._check_dataset(doc)
    except _http.UpstreamEnvelopeError:
        return
    r = gbif._normalize(doc)
    gbif._archive_files(doc)
    assert r.id == f"gbif:{doc['key']}"


# --- search -------------------------------------------------------------------------


@_FAST
@given(
    st.integers(1, 10_000),
    st.integers(0, 100_000),
    st.integers(0, 10**9),
    st.lists(st.uuids(), max_size=4, unique=True),
)
def test_search_asks_for_at_most_max_size_and_reads_every_hit_in_order(size, offset, count, keys):
    sent: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params)
        hits = [{**_HIT, "key": str(k)} for k in keys]
        return httpx.Response(200, json={"count": count, "results": hits})

    async def run() -> tuple[int, list[Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await gbif.search(c, "amphibian", size=size, offset=offset)

    _ratelimit.reset()
    total, recs = asyncio.run(run())
    [params] = sent
    assert params["limit"] == str(min(size, gbif.MAX_SIZE)) and params["offset"] == str(offset)
    assert total == count
    assert [r.id for r in recs] == [f"gbif:{k}" for k in keys]
    assert all(r.files == [] for r in recs)
