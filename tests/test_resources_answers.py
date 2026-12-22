"""Which URIs name a resource here, and which only look like one (#88 mutation burn-down).

A resource is named by scheme, host and path alone. Anything else in the URI makes it a
different URI, which this server does not serve. Reading it as the bare URI resolved a record
the caller did not name (``dataresource://record/pdb%3A1bg2?v=2`` read pdb:1BG2 over stdio), and
cut an id sent unencoded at its first ``#`` or ``?``: Wiley SICI DOIs end in ``#`` (7 of 500
sampled 1996-2000 Wiley DOIs), and ``…;2-#`` was resolved as ``…;2-``.

URIs are passed as ``str`` (what mcp 2.x hands the handler) and as ``AnyUrl``.
"""

from __future__ import annotations

import os
from urllib.parse import unquote

import pytest
from pydantic import AnyUrl

from data_aggregator_mcp import resources

_EXTRA = ["?v=2", "?", "#x", "#"]
_USERINFO = ["u@", ":p@", "u:p@"]
_SICI_DOI = "10.1002/(sici)1099-1573(199903)13:2<163::aid-ptr405>3.0.co;2-#"


@pytest.mark.parametrize("extra", _EXTRA)
def test_a_record_uri_with_a_query_or_fragment_names_no_record(extra: str) -> None:
    uri = resources.record_uri("pdb:1bg2")
    assert resources.parse_record_id(uri) == "pdb:1bg2"
    assert resources.parse_record_id(AnyUrl(uri)) == "pdb:1bg2"
    assert resources.parse_record_id(uri + extra) is None
    assert resources.parse_record_id(AnyUrl(uri + extra)) is None


def test_an_unencoded_id_is_refused_rather_than_cut_at_its_hash() -> None:
    assert resources.parse_record_id(resources.record_uri(_SICI_DOI)) == _SICI_DOI
    assert resources.parse_record_id("dataresource://record/" + _SICI_DOI) is None


@pytest.mark.parametrize("userinfo", _USERINFO)
def test_a_record_uri_with_userinfo_names_no_record(userinfo: str) -> None:
    assert resources.parse_record_id("dataresource://record/zenodo%3A1") == "zenodo:1"
    assert resources.parse_record_id(f"dataresource://{userinfo}record/zenodo%3A1") is None


def test_a_record_uri_with_a_port_names_no_record() -> None:
    assert resources.parse_record_id("dataresource://record/zenodo%3A1") == "zenodo:1"
    assert resources.parse_record_id("dataresource://record:80/zenodo%3A1") is None


@pytest.mark.parametrize("extra", _EXTRA)
def test_the_catalog_uri_with_a_query_or_fragment_is_not_the_catalog(extra: str) -> None:
    assert resources.is_catalog(resources.CATALOG_URI) is True
    assert resources.is_catalog(AnyUrl(resources.CATALOG_URI)) is True
    assert resources.is_catalog(resources.CATALOG_URI + extra) is False
    assert resources.is_catalog(AnyUrl(resources.CATALOG_URI + extra)) is False


@pytest.mark.parametrize("authority", [*(u + "catalog" for u in _USERINFO), "catalog:80"])
def test_the_catalog_uri_with_userinfo_or_a_port_is_not_the_catalog(authority: str) -> None:
    assert resources.is_catalog("dataresource://catalog") is True
    assert resources.is_catalog(f"dataresource://{authority}") is False


def test_a_uri_is_parsed_only_when_it_arrives_as_a_string() -> None:
    """mcp 2.x hands a handler a ``str`` and 1.x an ``AnyUrl``; ``_as_url`` parses the first
    and hands the second back as it came. Every caller reads only fields, which a re-parse
    leaves the same (pydantic wraps the same core URL), so this is the helper's own contract,
    pinned where it is visible: the object returned."""
    parsed = AnyUrl("dataresource://record/zenodo%3A1")
    assert resources._as_url(parsed) is parsed
    from_str = resources._as_url("dataresource://record/zenodo%3A1")
    assert type(from_str) is AnyUrl
    assert str(from_str) == "dataresource://record/zenodo%3A1"


_LIVE = os.environ.get("DATA_AGGREGATOR_MCP_LIVE") == "1"
_live_only = pytest.mark.skipif(not _LIVE, reason="set DATA_AGGREGATOR_MCP_LIVE=1 to run")


@_live_only
async def test_live_a_uri_with_more_than_host_and_path_is_refused_over_stdio() -> None:
    # The real server over a stdio session, beside the same record read through its bare URI.
    # On the old code each refused URI below answered pdb:1BG2 or the catalog, and the
    # unencoded SICI DOI was looked up as "...;2-".
    import json
    import sys

    from mcp import ClientSession, MCPError
    from mcp.client.stdio import StdioServerParameters, stdio_client

    bare = resources.record_uri("pdb:1bg2")
    refused = [
        bare + "?v=2",
        bare + "#x",
        bare.replace("://", "://u:p@", 1),
        bare.replace("record/", "record:80/", 1),
        resources.CATALOG_URI + "?v=2",
        "dataresource://record/" + _SICI_DOI,
    ]
    errors = {}
    # the whole environment, PYTHONPATH included, so the server runs the code this test imports
    # (stdio_client passes only a short allow-list of variables by default)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "data_aggregator_mcp"], env=dict(os.environ)
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        record = await session.read_resource(bare)
        for uri in refused:
            with pytest.raises(MCPError) as caught:
                await session.read_resource(uri)
            errors[uri] = str(caught.value)
    rec = json.loads(record.contents[0].text)
    assert rec["id"].lower() == "pdb:1bg2" and rec["source"] == "pdb"
    assert errors == {u: f"not a readable data-aggregator resource: {u}" for u in refused}


# The id is the path the caller sent, not the path a URL parser rewrote. pydantic's parser
# (the WHATWG URL standard) resolves "." and ".." segments, and their "%2e" spellings, so an
# id sent unencoded with such a segment was read as a different id: ``…/record/10.1/a/../b``
# resolved ``10.1/b`` and ``…/record/x/.`` resolved ``x/``; ``record_uri(".")`` built a URI that
# named no record. And ``lstrip("/")`` took every leading slash, not only the one between host
# and path, so ``…/record//x`` read ``x`` while its encoded twin ``…/record/%2Fx`` reads ``/x``.
_SENT_UNENCODED = ["10.1/a/../b", "x/.", "./x", "../x", "a/%2e%2E/b", "/x", "//x", "x//", "a/./b"]


@pytest.mark.parametrize("rid", _SENT_UNENCODED)
def test_an_unencoded_id_is_read_as_sent_not_as_the_parser_resolved_it(rid: str) -> None:
    assert resources.parse_record_id("dataresource://record/" + rid) == unquote(rid)
    # positive control: the encoded id is read the same, and a plain unencoded DOI still is
    assert resources.parse_record_id(resources.record_uri(unquote(rid))) == unquote(rid)
    assert resources.parse_record_id("dataresource://record/10.5061/dryad.x") == "10.5061/dryad.x"


@pytest.mark.parametrize("rid", [".", "..", "%2e", ".%2E"])
def test_a_dot_id_round_trips_through_its_record_uri(rid: str) -> None:
    assert resources.parse_record_id(resources.record_uri(rid)) == rid
    assert resources.parse_record_id(resources.record_uri("zenodo:1")) == "zenodo:1"  # control


def test_only_the_url_standards_trimming_is_still_applied_to_the_id() -> None:
    """The parser trims C0 controls and spaces from both ends of the URI, and that stays. It
    also drops tabs and newlines inside it, which let a line-wrapped paste through but read
    ``zenodo:1<TAB>23`` as another record's id; those are refused."""
    assert resources.parse_record_id(" dataresource://record/zenodo%3A1 \x00") == "zenodo:1"
    assert resources.parse_record_id("dataresource://record/zenodo:123\r\n") == "zenodo:123"
    assert resources.parse_record_id("dataresource://record/zenodo:1\n2\t3\r") is None
    assert resources.parse_record_id("\tdataresource://rec\nord/x") is None
    assert resources.parse_record_id("DATARESOURCE://record/x") == "x"
    # an id spelled with a space or a non-ASCII letter is read as sent, unencoded or not
    assert resources.parse_record_id("dataresource://record/a b") == "a b"
    assert resources.parse_record_id("dataresource://record/é") == "é"


def test_a_uri_already_parsed_is_read_from_its_parsed_path() -> None:
    # An AnyUrl (mcp 1.x) arrives with its dot segments resolved; nothing else is left to read.
    # Its leading slash alone is the separator: "//x" names "/x" here too.
    assert resources.parse_record_id(AnyUrl("dataresource://record//x")) == "/x"
    assert resources.parse_record_id(AnyUrl("dataresource://record/x")) == "x"
    assert resources.parse_record_id(AnyUrl("dataresource://record")) is None


def test_an_unencoded_id_holding_a_scheme_separator_is_read_whole() -> None:
    # the path starts after the URI's own "://", not after the last one in the id
    doi_url = "https://doi.org/10.5061/dryad.x"
    assert resources.parse_record_id("dataresource://record/" + doi_url) == doi_url
    assert resources.parse_record_id(resources.record_uri(doi_url)) == doi_url


async def test_a_client_reading_an_unencoded_dot_segment_id_resolves_that_id(monkeypatch) -> None:
    """Over the MCP wire (an in-process ``mcp.Client`` on the real server object, JSON-RPC
    through its memory transport), the id handed to ``router.resolve`` is the id sent."""
    from mcp import Client

    from data_aggregator_mcp import server
    from data_aggregator_mcp.models import DataResource

    asked: list[str] = []

    async def fake_resolve(client: object, rid: str) -> DataResource:
        asked.append(rid)
        return DataResource(id=rid, source="datacite", kind="dataset", title="t")

    monkeypatch.setattr("data_aggregator_mcp.router.resolve", fake_resolve)
    async with Client(server.server) as client:
        await client.read_resource("dataresource://record/10.1/a/../b")
        await client.read_resource("dataresource://record//x")
        await client.read_resource(resources.record_uri("datacite:10.5061/dryad.x"))
    assert asked == ["10.1/a/../b", "/x", "datacite:10.5061/dryad.x"]
