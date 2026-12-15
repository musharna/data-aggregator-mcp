"""Invariants of the resources module, driven with generated ids and URIs (Hypothesis).

Deterministic (``derandomize=True``, no example database) and bounded, so it runs in the
ordinary suite. No network: nothing here resolves a record.

The id alphabet leans on the characters a URL parser treats specially ("." and "/" make dot
segments, "%" makes escapes, ":" and "@" are authority delimiters), beside any text at all.
"""

from __future__ import annotations

from urllib.parse import unquote

from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import AnyUrl

from data_aggregator_mcp import resources

_SETTINGS = settings(max_examples=300, derandomize=True, database=None, deadline=None)

_TRICKY = "./%:@2eE~-_xé "
_ids = st.text(min_size=1, max_size=30) | st.text(alphabet=_TRICKY, min_size=1, max_size=12)

# Characters an id may hold when sent UNencoded in the path and still be read back as sent:
# none ends the path ("?" "#"), none is an escape ("%"), none is dropped by the parser's input
# clean-up (tabs, newlines, and C0 controls or spaces at the ends of the URI).
_UNENCODED = st.text(alphabet="./:@ab1~-_;,=+!$&'()*[]<>é\\", min_size=1, max_size=16)
_SUFFIXES = st.sampled_from(["?", "#", "?v=2", "#x", "?a#b"])


@_SETTINGS
@given(_ids)
def test_every_non_empty_id_round_trips_through_its_record_uri(rid: str) -> None:
    uri = resources.record_uri(rid)
    assert uri.startswith("dataresource://record/")
    assert resources.parse_record_id(uri) == rid
    assert resources.is_catalog(uri) is False


@_SETTINGS
@given(_ids)
def test_a_record_uri_is_one_path_segment_of_unreserved_or_escaped_characters(rid: str) -> None:
    # RFC 6570 simple expansion of {id}: nothing but ALPHA / DIGIT / "-._~" and %XX
    encoded = resources.record_uri(rid).removeprefix("dataresource://record/")
    assert encoded and all(c.isascii() and (c.isalnum() or c in "-._~%") for c in encoded)
    assert unquote(encoded) == rid


@_SETTINGS
@given(_UNENCODED)
def test_an_id_sent_unencoded_is_read_as_sent(rid: str) -> None:
    assert resources.parse_record_id("dataresource://record/" + rid) == rid


@_SETTINGS
@given(_ids.filter(lambda r: r not in {".", ".."}))
def test_a_string_and_a_parsed_uri_name_the_same_id(rid: str) -> None:
    # "." and ".." are left out: an AnyUrl arrives with that one segment already resolved away
    uri = resources.record_uri(rid)
    assert resources.parse_record_id(AnyUrl(uri)) == resources.parse_record_id(uri) == rid


@_SETTINGS
@given(_ids, _SUFFIXES)
def test_a_record_uri_with_any_query_or_fragment_names_no_record(rid: str, suffix: str) -> None:
    uri = resources.record_uri(rid)
    assert resources.parse_record_id(uri + suffix) is None
    assert resources.parse_record_id(uri) == rid  # control


@_SETTINGS
# No ":" or "@" in the tail: "catalog:" has an empty port, the same URI as "catalog" (RFC 3986
# 6.2.3), and "catalog::" or "catalog@" is no URL at all, which the parser refuses by raising.
@given(st.text(alphabet="/.%?#ab", max_size=8))
def test_the_catalog_is_exactly_the_catalog_uri(tail: str) -> None:
    uri = resources.CATALOG_URI + tail
    assert resources.is_catalog(uri) is (tail == "")
    assert resources.parse_record_id(uri) is None
