"""What the Dataverse lister sends and logs, pinned exactly (#88 mutant burn-down).

The answers it reads are in ``test_dataverse_answers.py``; these pin the installation
choice and the messages an operator sees when no listing is possible.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from data_aggregator_mcp import dataverse

_LOGGER = "data_aggregator_mcp.dataverse"


@pytest.fixture(autouse=True)
def no_env_base(monkeypatch):
    monkeypatch.delenv("DATAVERSE_BASE_URL", raising=False)


@pytest.mark.parametrize(
    ("landing", "base"),
    [
        ("https://dataverse.no/citation?persistentId=doi:10.18710/X", "https://dataverse.no"),
        ("http://dataverse.example.org/dataset.xhtml", "http://dataverse.example.org"),
        ("HTTPS://Dataverse.NL/x", "https://Dataverse.NL"),  # urlsplit lower-cases the scheme
        # Not a web URL, or no host: fall through to the DOI's own default (Harvard).
        ("ftp://dataverse.no/x", dataverse.DEFAULT_BASE_URL),
        ("https:///citation?persistentId=x", dataverse.DEFAULT_BASE_URL),
        ("dataverse.no/citation", dataverse.DEFAULT_BASE_URL),
        ("", dataverse.DEFAULT_BASE_URL),
        (None, dataverse.DEFAULT_BASE_URL),
    ],
)
def test_the_installation_is_the_landing_urls_web_host(landing, base):
    assert dataverse._base_url("10.7910/DVN/X", landing) == base


def test_a_landing_url_without_a_host_is_no_installation_for_another_prefix():
    assert dataverse._base_url("10.18710/X", "ftp://dataverse.no/x") is None
    assert dataverse._base_url("10.18710/X", "https://dataverse.no/x") == "https://dataverse.no"


@pytest.mark.parametrize(
    ("env", "base"),
    [
        ("https://darus.uni-stuttgart.de/", "https://darus.uni-stuttgart.de"),
        ("https://data.example.org/dvX//", "https://data.example.org/dvX"),
        ("/https://data.example.org", "/https://data.example.org"),  # only the right end
    ],
)
def test_the_operators_base_url_loses_only_its_trailing_slashes(monkeypatch, env, base):
    monkeypatch.setenv("DATAVERSE_BASE_URL", env)
    assert dataverse._base_url("10.18419/X", None) == base
    # The record's own landing URL still wins over the operator's setting.
    assert dataverse._base_url("10.18419/X", "https://dataverse.no/x") == "https://dataverse.no"


def test_only_harvards_prefix_defaults_to_harvard():
    assert dataverse._base_url("10.7910/DVN/TJCLKP", None) == "https://dataverse.harvard.edu"
    assert dataverse._base_url("10.79101/X", None) is None
    assert dataverse._base_url("10.18710/F79PSN", None) is None


def test_a_malformed_landing_url_is_logged_with_what_was_wrong(caplog):
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        assert dataverse._base_url("10.7910/DVN/X", "https://[::1/x") == dataverse.DEFAULT_BASE_URL
    assert [r.getMessage() for r in caplog.records] == [
        "ignoring malformed landing URL 'https://[::1/x' for 10.7910/DVN/X: Invalid IPv6 URL"
    ]


async def test_an_unknown_installation_is_logged_and_nothing_is_sent(caplog):
    sent: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(500))
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        async with httpx.AsyncClient(transport=transport) as c:
            assert await dataverse.files(c, "10.18710/F79PSN") == []
    assert sent == []
    assert [r.getMessage() for r in caplog.records] == [
        "Dataverse DOI 10.18710/F79PSN: installation unknown (no landing URL, no "
        "DATAVERSE_BASE_URL, not a Harvard 10.7910 DOI); no file listing attempted"
    ]


@pytest.mark.parametrize(
    ("routes", "service"),
    [
        ({"/api/datasets/:persistentId/": 503}, "Dataverse dataset"),
        (
            {"/api/datasets/:persistentId/": 404, "/api/files/:persistentId/": 503},
            "Dataverse file",
        ),
    ],
)
async def test_an_outage_names_the_endpoint_that_failed(monkeypatch, routes, service):
    from data_aggregator_mcp import _http
    from data_aggregator_mcp.errors import UpstreamUnavailableError

    async def _ns(*_a, **_k):
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(routes[request.url.path], text="down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(
            UpstreamUnavailableError,
            match=rf"^\[UpstreamUnavailableError\] {service} exhausted 3 retries \(last HTTP 503\)$",
        ):
            await dataverse.files(c, "10.7910/DVN/X")
    assert {(r.method, r.url.params["persistentId"]) for r in sent} == {
        ("GET", "doi:10.7910/DVN/X")
    }


# A landing URL whose authority urlsplit parses but is no origin httpx can send to: the
# port is not a number or is out of range, a control character sits in the host, or no
# host is named. The base URL was its netloc verbatim, so a non-numeric port or a NUL
# raised a bare httpx.InvalidURL out of the listing (which DataCite's resolve does not
# catch, so the whole resolve failed), and no host or port 99999 was three failed
# connections reported as an outage.
_MALFORMED_LANDINGS = [
    ("https://dataverse.no:abc/x", "Port could not be cast to integer value as 'abc'"),
    ("https://dataverse.no:99999/x", "Port out of range 0-65535"),
    ("https://dataverse.no:0/x", "port 0 names no server"),
    ("https://xn--zz.no/x", "Invalid A-label"),  # idna's IDNAError, raised building the request
    (
        "https://dataverse.no\x00/x",
        "Invalid non-printable ASCII character in URL, '\\x00' at position 20.",
    ),
]


def _one_file_dataset() -> dict:
    return {
        "data": {
            "id": 1,
            "latestVersion": {
                "files": [{"label": "a.csv", "restricted": False, "dataFile": {"id": 7}}]
            },
        }
    }


async def _list(landing: str | None, doi: str = "10.7910/DVN/X"):
    sent: list[httpx.Request] = []
    transport = httpx.MockTransport(
        lambda r: sent.append(r) or httpx.Response(200, json=_one_file_dataset())
    )
    async with httpx.AsyncClient(transport=transport) as c:
        got = await dataverse.files(c, doi, landing_url=landing)
    return got, sent


@pytest.mark.parametrize(("landing", "why"), _MALFORMED_LANDINGS)
async def test_a_landing_url_with_no_sendable_origin_is_malformed_not_a_crash(caplog, landing, why):
    with caplog.at_level(logging.WARNING, logger=_LOGGER):
        got, sent = await _list(landing)
    # Fell through to the DOI's own default and listed it there.
    assert [(f.name, f.url) for f in got] == [
        ("a.csv", "https://dataverse.harvard.edu/api/access/datafile/7")
    ]
    assert [r.url.host for r in sent] == ["dataverse.harvard.edu"]
    assert [r.getMessage() for r in caplog.records] == [
        f"ignoring malformed landing URL {landing!r} for 10.7910/DVN/X: {why}"
    ]
    # Another prefix has no default to fall to: nothing is sent.
    got, sent = await _list(landing, doi="10.18710/X")
    assert (got, sent) == ([], [])
    # Positive control: the same installation with a well-formed port is used as is.
    got, sent = await _list("https://dataverse.no:8443/x")
    assert [f.url for f in got] == ["https://dataverse.no:8443/api/access/datafile/7"]
    assert [(r.url.host, r.url.port) for r in sent] == [("dataverse.no", 8443)]


@pytest.mark.parametrize("landing", ["https://:80/x", "https://@/x", "https://u@:443/x"])
def test_a_landing_url_naming_no_host_is_no_installation(landing):
    assert dataverse._base_url("10.7910/DVN/X", landing) == dataverse.DEFAULT_BASE_URL
    assert dataverse._base_url("10.18710/X", landing) is None


@pytest.mark.parametrize(
    ("landing", "base"),
    [
        ("https://dataverse.no:1/x", "https://dataverse.no:1"),
        ("https://dataverse.no:65535/x", "https://dataverse.no:65535"),
        ("https://[2001:db8::1]:8443/x", "https://[2001:db8::1]:8443"),
        ("https://dataverse.no:/x", "https://dataverse.no:"),  # an empty port is the default
    ],
)
def test_a_landing_urls_port_and_ip_literal_are_kept(landing, base):
    assert dataverse._base_url("10.18710/X", landing) == base


async def test_credentials_in_a_landing_url_are_not_the_installation():
    """The installation is the landing URL's origin. Its user and password are not part of
    it: they were copied into every listed file URL, and httpx sent them as Basic auth."""
    got, sent = await _list("https://user:secret@dataverse.no/x", doi="10.18710/X")
    assert [f.url for f in got] == ["https://dataverse.no/api/access/datafile/7"]
    assert [(str(r.url), r.headers.get("authorization")) for r in sent] == [
        ("https://dataverse.no/api/datasets/:persistentId/?persistentId=doi%3A10.18710%2FX", None)
    ]
    # Positive control: the same landing URL with no credentials names the same origin.
    assert dataverse._base_url("10.18710/X", "https://dataverse.no/x") == "https://dataverse.no"


async def test_a_datacite_resolve_survives_a_landing_url_httpx_cannot_send():
    """The caller: DataCite's resolve catches only NotFoundError from the lister, so the
    bare httpx.InvalidURL failed the whole resolve of a record whose landing URL had a
    non-numeric port. It now resolves, listed from the DOI's own default."""
    from data_aggregator_mcp import datacite

    doi = "10.7910/DVN/X"

    def record(landing: str) -> dict:
        return {
            "data": {
                "id": doi,
                "type": "dois",
                "attributes": {"doi": doi, "titles": [{"title": "t"}], "url": landing},
                "relationships": {"client": {"data": {"id": "gdcc.harvard-dv"}}},
            }
        }

    async def resolve(landing: str):
        def handler(r: httpx.Request) -> httpx.Response:
            if r.url.host == "api.datacite.org":
                return httpx.Response(200, json=record(landing))
            return httpx.Response(200, json=_one_file_dataset())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await datacite.resolve(c, f"datacite:{doi}")

    got = await resolve("https://dataverse.harvard.edu:abc/dataset.xhtml")
    assert [f.url for f in got.files] == ["https://dataverse.harvard.edu/api/access/datafile/7"]
    # Positive control: a well-formed landing URL names the installation listed from.
    got = await resolve("https://dataverse.no/dataset.xhtml")
    assert [f.url for f in got.files] == ["https://dataverse.no/api/access/datafile/7"]
