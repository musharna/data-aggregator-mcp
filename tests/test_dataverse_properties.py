"""Properties of the Dataverse file lister over generated input (Hypothesis).

The invariants the module docstring and `_entry`/`_downloadable` state, checked over
generated landing URLs, DOIs, file lists and answers rather than the captured ones in
``test_dataverse_answers.py``:

- whatever the record's landing URL, the lister picks an installation httpx can send to
  (a web origin, no credentials) or none, and never raises;
- the DOI it asks for is the DOI it was given, whatever its characters;
- a file is listed iff it is not restricted, not under an embargo that ends after today
  and not past a retention that ended before today, in the answer's order, at its own
  download URL, under its folder, with a checksum ``fetch`` can verify;
- any answer is a listing or ``UpstreamUnavailableError``, never a bare error.

Deterministic (``derandomize=True``, no example database); no network (MockTransport).
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import date, timedelta
from urllib.parse import urlsplit

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, dataverse
from data_aggregator_mcp.errors import UpstreamUnavailableError

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
_TODAY = date(2026, 6, 15)
_H = dataverse.DEFAULT_BASE_URL


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    monkeypatch.setattr(_http._ratelimit, "acquire", _ns)
    monkeypatch.setattr(dataverse, "_today", lambda: _TODAY)
    monkeypatch.delenv("DATAVERSE_BASE_URL", raising=False)


def _run(doi: str, answer, *, landing: str | None = None):
    """``files(doi)`` against a server giving ``answer(request)``; (listing, requests)."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        status, body = answer(request)
        return httpx.Response(status, json=body)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await dataverse.files(c, doi, landing_url=landing)

    return asyncio.run(go()), sent


def _dataset(files: list) -> dict:
    return {"data": {"id": 1, "latestVersion": {"files": files}}}


_ONE_FILE = _dataset([{"label": "a.csv", "restricted": False, "dataFile": {"id": 7}}])

# --- the installation ---------------------------------------------------------------

_hosts = st.one_of(
    st.sampled_from(
        [
            "dataverse.no",
            "Dataverse.NO",
            "bücher.example",
            "xn--bcher-kva.example",
            "xn--zz.no",
            "xn--",
            "[::1]",
            "[::1",
            "[2001:db8::1]",
            "a b",
            "a\x00b",
            "a\nb",
            "",
            "%41",
        ]
    ),
    st.text(max_size=12),
)
_ports = st.one_of(
    st.just(""),
    st.integers(min_value=-2, max_value=70000).map(lambda p: f":{p}"),
    st.text(max_size=4).map(lambda p: f":{p}"),
)
_landings = st.one_of(
    st.none(),
    st.text(max_size=40),
    st.builds(
        "{}://{}{}{}{}".format,
        st.sampled_from(["https", "http", "HTTPS", "ftp", ""]),
        st.sampled_from(["", "u@", "u:p@", "@", ":@"]),
        _hosts,
        _ports,
        st.sampled_from(["", "/", "/dataset.xhtml?persistentId=doi:10.7910/X#f"]),
    ),
)


@_SETTINGS
@given(landing=_landings)
@example(landing="https://dataverse.no:abc/x")
@example(landing="https://xn--zz.no/x")
@example(landing="https://u:p@dataverse.no/x")
def test_any_landing_url_gives_a_sendable_origin_or_none(landing):
    for doi in ("10.7910/DVN/X", "10.18710/X"):  # with, and without, a default installation
        base = dataverse._base_url(doi, landing)
        if base is None:
            assert not doi.startswith("10.7910/")
            continue
        # Built exactly as `files` builds the request: this raised for a bad port or host.
        request = httpx.Request("GET", f"{base}/api/datasets/:persistentId/")
        assert request.url.scheme in ("http", "https")
        assert request.url.host
        assert request.url.userinfo == b""
        parts = urlsplit(base)
        assert (parts.path, parts.query, parts.fragment) == ("", "", "")


@_SETTINGS
@given(landing=_landings)
@example(landing="https://dataverse.no:abc/x")
@example(landing="https://xn--zz.no/x")
def test_any_landing_url_lists_from_one_installation_and_never_raises(landing):
    got, sent = _run("10.7910/DVN/X", lambda _r: (200, _ONE_FILE), landing=landing)
    assert len(sent) == 1
    # The file is downloaded from the installation that was asked for it.
    [entry] = got
    url = httpx.URL(entry.url)
    asked = sent[0].url
    assert (url.scheme, url.host, url.port) == (asked.scheme, asked.host, asked.port)
    assert (url.path, url.query) == ("/api/access/datafile/7", b"")


@_SETTINGS
@given(suffix=st.text(max_size=30))
@example(suffix="DVN/a b&c=d#e?f%2F")
@example(suffix="DVN/é中\x00")
def test_the_doi_asked_for_is_the_doi_given(suffix):
    doi = f"10.7910/{suffix}"
    got, sent = _run(doi, lambda _r: (200, _ONE_FILE))
    assert [(r.url.host, r.url.path, r.url.params["persistentId"]) for r in sent] == [
        ("dataverse.harvard.edu", "/api/datasets/:persistentId/", f"doi:{doi}")
    ]
    assert [f.name for f in got] == ["a.csv"]


# --- the listing --------------------------------------------------------------------

_days = st.integers(min_value=-3, max_value=3).map(lambda d: (_TODAY + timedelta(d)).isoformat())
_checksums = st.one_of(
    st.fixed_dictionaries(
        {
            "type": st.sampled_from(["MD5", "SHA-1", "SHA-256", "SHA-512"]),
            "value": st.text(alphabet="0123456789abcdef", min_size=1, max_size=8),
        }
    ),
    st.none(),
    st.fixed_dictionaries(
        {},
        optional={
            "type": st.sampled_from(["MD5", "SHA-1", "SHA-256", "SHA-512", ""]),
            "value": st.sampled_from(["0123abcd", ""]),
        },
    ),
)
_names = st.text(min_size=1, max_size=12)
_data_files = st.fixed_dictionaries(
    {"id": st.integers(min_value=-(2**63), max_value=2**63)},
    optional={
        "filesize": st.none() | st.integers(min_value=0, max_value=2**53),
        "originalFileName": st.none() | st.text(max_size=12),
        "originalFileSize": st.none() | st.integers(min_value=0, max_value=2**53),
        "checksum": _checksums,
        "embargo": st.none() | st.fixed_dictionaries({"dateAvailable": _days}),
        "retention": st.none() | st.fixed_dictionaries({"dateUnavailable": _days}),
    },
)
_files = st.fixed_dictionaries(
    {"label": _names, "restricted": st.booleans(), "dataFile": _data_files},
    optional={"directoryLabel": st.none() | st.text(max_size=8)},
)


def _downloadable(f: dict) -> bool:
    """The rule as the module docstring states it (Dataverse answers 403 otherwise)."""
    df = f["dataFile"]
    embargo, retention = df.get("embargo"), df.get("retention")
    return not (
        f["restricted"]
        or (embargo is not None and embargo["dateAvailable"] > _TODAY.isoformat())
        or (retention is not None and retention["dateUnavailable"] < _TODAY.isoformat())
    )


_SHA1 = {"type": "SHA-1", "value": "0123abcd"}


@_SETTINGS
@given(listed=st.lists(_files, max_size=8))
@example(listed=[{"label": "a", "restricted": False, "dataFile": {"id": 1, "checksum": _SHA1}}])
def test_a_file_is_listed_iff_downloadable_in_order_at_its_own_url(listed):
    got, _ = _run("10.7910/DVN/X", lambda _r: (200, _dataset(listed)))
    kept = [f for f in listed if _downloadable(f)]
    assert len(got) == len(kept)
    for entry, f in zip(got, kept, strict=True):
        df = f["dataFile"]
        original = df.get("originalFileName")
        url = f"{_H}/api/access/datafile/{df['id']}"
        assert entry.url == (f"{url}?format=original" if original else url)
        # Name, size and url all describe the same bytes: the original, when there is one.
        stem = original or f["label"]
        folder = f.get("directoryLabel")
        assert entry.name == (f"{folder}/{stem}" if folder else stem)
        assert entry.size == (df.get("originalFileSize") if original else df.get("filesize"))
        checksum = df.get("checksum") or {}
        if checksum.get("type") and checksum.get("value"):
            algo, _, value = entry.checksum.partition(":")
            assert algo in hashlib.algorithms_guaranteed  # what fetch verifies with
            assert value == checksum["value"]
        else:
            assert entry.checksum is None


@_SETTINGS
@given(f=_files)
def test_a_file_doi_lists_its_file_by_the_same_rule(f):
    def answer(request: httpx.Request):
        if request.url.path == "/api/datasets/:persistentId/":
            return 404, {"status": "ERROR"}
        return 200, {"data": f}

    got, sent = _run("10.7910/DVN/X/Y", answer)
    assert [r.url.path for r in sent] == [
        "/api/datasets/:persistentId/",
        "/api/files/:persistentId/",
    ]
    assert len(got) == int(_downloadable(f))


@pytest.mark.parametrize(
    ("embargo_ends", "retention_ends", "listed"),
    [
        (-1, None, True),  # embargo ended yesterday
        (0, None, True),  # ... or ends today: available today
        (1, None, False),  # ends tomorrow: still embargoed
        (None, 1, True),  # retention ends tomorrow
        (None, 0, True),  # ... or today: still available today
        (None, -1, False),  # ended yesterday: gone
        (-1, 1, True),
        (1, -1, False),
    ],
)
def test_the_embargo_and_retention_boundaries_are_dataverses(embargo_ends, retention_ends, listed):
    df: dict = {"id": 7}
    if embargo_ends is not None:
        df["embargo"] = {"dateAvailable": (_TODAY + timedelta(embargo_ends)).isoformat()}
    if retention_ends is not None:
        df["retention"] = {"dateUnavailable": (_TODAY + timedelta(retention_ends)).isoformat()}
    f = {"label": "a.csv", "restricted": False, "dataFile": df}
    got, _ = _run("10.7910/DVN/X", lambda _r: (200, _dataset([f])))
    assert [g.name for g in got] == (["a.csv"] if listed else [])
    # Positive control and the restricted rule: the same file restricted is never listed.
    got, _ = _run("10.7910/DVN/X", lambda _r: (200, _dataset([{**f, "restricted": True}])))
    assert got == []


# --- any answer ---------------------------------------------------------------------

_json = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=8),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner),
    max_leaves=12,
)


def _near_valid() -> st.SearchStrategy:
    """A well-formed answer with one field replaced by arbitrary JSON."""

    def corrupt(listed: list, field: str, value: object) -> dict:
        body = _dataset(listed)
        target = body["data"]["latestVersion"]["files"][0] if listed else body["data"]
        node = target["dataFile"] if field.startswith("dataFile.") and listed else target
        node[field.removeprefix("dataFile.")] = value
        return body

    fields = st.sampled_from(
        ["label", "restricted", "directoryLabel", "dataFile", "id", "latestVersion"]
        + [f"dataFile.{k}" for k in ("id", *dataverse._DATAFILE_FIELDS)]
    )
    return st.builds(corrupt, st.lists(_files, min_size=0, max_size=2), fields, _json)


@_SETTINGS
@given(dataset=st.one_of(_json, _near_valid()), file=_json)
@example(dataset=_dataset([{"label": "a", "restricted": False, "dataFile": {"id": True}}]), file={})
def test_any_answer_is_a_listing_or_an_upstream_error(dataset, file):
    def answer(request: httpx.Request):
        if request.url.path == "/api/datasets/:persistentId/":
            return 200, dataset
        return 200, file

    try:
        got, _ = _run("10.7910/DVN/X", answer)
    except UpstreamUnavailableError:
        return
    assert isinstance(got, list)
