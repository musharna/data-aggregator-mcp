"""Property-based tests of ``uniprot``'s invariants (Hypothesis).

The module's contract, as its readers and guards state it:

- ``_is_entry`` admits exactly what ``_normalize`` reads: every body it admits normalises
  to a record named ``uniprot:<accession>``, and every well-typed entry is admitted.
- ``search`` answers each row that is an entry, in order, and drops the rest; only a
  page none of whose rows is an entry is malformed. Its total is the ``x-total-results``
  count when that header is ASCII digits, else the page length.
- ``resolve`` sends only an ASCII accession of 1-15 ``[A-Z0-9_]`` as the last path segment
  of the entry URL, or refuses before the network.
- ``_inactive_message`` names each real merge target once and nothing else.

Deterministic (``derandomize=True``, no example database), bounded, no network: every
request goes to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, uniprot
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_txt = st.text(max_size=12)
_opt_txt = st.none() | _txt

# --- well-typed entries: the shape the readers document ----------------------------------

_named = st.none() | st.fixed_dictionaries({}, optional={"value": _opt_txt})
_ENTRY_TYPES = [
    "UniProtKB reviewed (Swiss-Prot)",
    "UniProtKB unreviewed (TrEMBL)",
    "",
    "Inactive",
]
_entries = st.fixed_dictionaries(
    {"primaryAccession": st.text(min_size=1, max_size=12)},
    optional={
        "uniProtkbId": _opt_txt,
        "entryType": st.none() | st.sampled_from(_ENTRY_TYPES) | _txt,
        "organism": st.none()
        | st.fixed_dictionaries(
            {},
            optional={
                "scientificName": _opt_txt,
                "taxonId": st.none() | st.integers(-(10**12), 10**12),
            },
        ),
        "entryAudit": st.none()
        | st.fixed_dictionaries({}, optional={"lastAnnotationUpdateDate": _opt_txt}),
        "genes": st.none()
        | st.lists(
            st.none() | st.fixed_dictionaries({}, optional={"geneName": _named}), max_size=3
        ),
        "proteinDescription": st.none()
        | st.fixed_dictionaries(
            {},
            optional={
                "recommendedName": st.none()
                | st.fixed_dictionaries({}, optional={"fullName": _named}),
                "submissionNames": st.none()
                | st.lists(
                    st.none() | st.fixed_dictionaries({}, optional={"fullName": _named}),
                    max_size=3,
                ),
            },
        ),
    },
)

# --- any JSON built from the keys the readers read, at any depth and type ---------------

_KEYS = [
    *("primaryAccession", "uniProtkbId", "entryType", "proteinDescription"),
    *("recommendedName", "submissionNames", "fullName", "value", "organism"),
    *("scientificName", "taxonId", "genes", "geneName", "entryAudit"),
    *("lastAnnotationUpdateDate", "inactiveReason", "inactiveReasonType"),
    *("deletedReason", "mergeDemergeTo"),
]
_json = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-3, 3)
    | st.floats(allow_nan=False)
    | st.sampled_from(["P01308", "Inactive", "UniProtKB reviewed (Swiss-Prot)", ""])
    | _txt,
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.sampled_from(_KEYS), inner, max_size=6)
    ),
    max_leaves=25,
)
# A junk value that names an accession, so the reader goes past its first test.
_junk_entries = st.fixed_dictionaries(
    {"primaryAccession": st.just("P01308")},
    optional={k: _json for k in _KEYS if k != "primaryAccession"},
)
# Every place ``_normalize`` reads, so one field of a well-typed entry can be mistyped.
_PATHS: list[tuple[str | int, ...]] = [
    ("primaryAccession",),
    ("uniProtkbId",),
    ("entryType",),
    ("organism",),
    ("organism", "scientificName"),
    ("organism", "taxonId"),
    ("entryAudit",),
    ("entryAudit", "lastAnnotationUpdateDate"),
    ("genes",),
    ("genes", 0),
    ("genes", 0, "geneName"),
    ("genes", 0, "geneName", "value"),
    ("proteinDescription",),
    ("proteinDescription", "recommendedName"),
    ("proteinDescription", "recommendedName", "fullName"),
    ("proteinDescription", "recommendedName", "fullName", "value"),
    ("proteinDescription", "submissionNames"),
    ("proteinDescription", "submissionNames", 0),
    ("proteinDescription", "submissionNames", 0, "fullName"),
    ("proteinDescription", "submissionNames", 0, "fullName", "value"),
]


def _set(obj: Any, path: tuple[str | int, ...], value: Any) -> Any:
    """``obj`` with ``value`` at ``path``, the containers on the way made if missing."""
    if not path:
        return value
    head, rest = path[0], path[1:]
    if isinstance(head, int):
        items = obj if isinstance(obj, list) and obj else [{}]
        return [_set(items[0], rest, value), *items[1:]]
    fields = obj if isinstance(obj, dict) else {}
    return {**fields, head: _set(fields.get(head), rest, value)}


_one_field_mistyped = st.builds(_set, _entries, st.sampled_from(_PATHS), _json)


def _check_record(entry: dict) -> None:
    """What every record ``_normalize`` returns holds, whatever the entry."""
    acc = entry["primaryAccession"]
    r = uniprot._normalize(entry)
    assert (r.id, r.source, r.kind) == (f"uniprot:{acc}", "uniprot", "dataset")
    assert isinstance(r.title, str) and r.title  # a name, the entry name or the accession
    assert [(link.rel, link.target_id) for link in r.links] == [
        ("landing_page", f"https://www.uniprot.org/uniprotkb/{acc}/entry")
    ]
    assert set(r.identifiers) <= {"taxid", "gene"}
    assert all(isinstance(v, str) and v for v in r.identifiers.values())
    organism = (entry.get("organism") or {}).get("scientificName")
    curation = uniprot._curation(entry.get("entryType"))
    assert r.subjects == [s for s in (organism, curation) if s]


@_SETTINGS
@given(_entries)
def test_every_well_typed_entry_is_admitted_and_normalises(entry: dict) -> None:
    assert uniprot._is_entry(entry)
    _check_record(entry)


@_SETTINGS
@given(_junk_entries | _json)
def test_whatever_is_entry_admits_normalises(body: Any) -> None:
    """The guard is no wider than the reader: nothing it admits raises in ``_normalize``.
    Positive control: the property above, where every case is admitted."""
    if uniprot._is_entry(body):
        _check_record(body)


@settings(_SETTINGS, max_examples=600)
@given(_one_field_mistyped)
def test_an_entry_with_one_field_mistyped_is_refused_or_normalises(body: dict) -> None:
    """The same property, aimed: a well-typed entry with one field the reader reads set
    to any JSON value. Each guard clause is reached on its own, so dropping one fails
    here (hand-mutated: organism, scientificName, gene, both name wrappers)."""
    if uniprot._is_entry(body):
        _check_record(body)


@_SETTINGS
@given(
    st.none()
    | _txt
    | st.sampled_from([*_ENTRY_TYPES, "Swiss", "Prot", "reviewed", "TrEMB", "trembl"])
)
def test_curation_is_one_of_two_labels_or_none(entry_type: str | None) -> None:
    got = uniprot._curation(entry_type)
    assert got in {None, "Swiss-Prot", "TrEMBL"}
    if entry_type and "Swiss-Prot" in entry_type:
        assert got == "Swiss-Prot"
    elif entry_type and "TrEMBL" in entry_type:
        assert got == "TrEMBL"
    else:
        assert got is None


# --- the inactive message -----------------------------------------------------------------

_reasons = st.fixed_dictionaries(
    {},
    optional={
        "inactiveReasonType": st.none() | st.text(alphabet="DELTMRG_ ", max_size=8),
        # no ";" or ":": the oracle reads the targets off the end of the message
        "deletedReason": st.none() | st.text(alphabet="abc xyzé", max_size=12),
        "mergeDemergeTo": st.none() | st.lists(st.none() | st.sampled_from(["", "P2", "P3"])),
    },
)


@_SETTINGS
@given(_reasons)
def test_the_inactive_message_names_each_real_target_once(reason: dict) -> None:
    assert uniprot._is_inactive_stub({"inactiveReason": reason})
    msg = uniprot._inactive_message("P1", reason)
    kind = reason.get("inactiveReasonType") or "unknown reason"
    assert msg.startswith(f"UniProtKB entry P1 is inactive ({kind})")
    targets = reason.get("mergeDemergeTo") or []
    real = [t for i, t in enumerate(targets) if t and t not in targets[:i]]
    if real:
        assert msg.endswith("; now " + ", ".join(f"uniprot:{t}" for t in real))
    else:
        assert "; now" not in msg
    assert msg.count("uniprot:") == len(real)  # nothing else named: no uniprot:None


async def test_an_inactive_stub_with_no_reason_is_refused_as_unknown() -> None:
    """``_is_inactive_stub``'s absent-reason arm, through resolve; positive control: the
    reasoned stub in ``test_uniprot_observed`` names its reason."""
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json={"entryType": "Inactive"}))
    async with httpx.AsyncClient(transport=transport) as c:
        with pytest.raises(NotFoundError) as err:
            await uniprot.resolve(c, "uniprot:P1")
    assert str(err.value) == "[NotFoundError] UniProtKB entry P1 is inactive (unknown reason)"


# --- what reaches the network ----------------------------------------------------------------


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _run(body: Any, call: Any, headers: list[tuple[bytes, bytes]] | None = None) -> Any:
    """``call(client)`` against a server answering every request with ``body``; returns
    (result or the raised error, the requests sent)."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=json.dumps(body).encode(), headers=headers or [])

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            try:
                return await call(c)
            except (NotFoundError, UpstreamUnavailableError) as err:
                return err

    # Pacing is not under test, and its buckets hold the real asyncio.sleep.
    with (
        mock.patch.object(_http.asyncio, "sleep", _no_sleep),
        mock.patch.object(_ratelimit, "acquire", _no_sleep),
    ):
        return asyncio.run(go()), sent


_ids = (
    st.text(max_size=20)
    | st.text(alphabet="Pp0123456789_/.%?#:ßı ", max_size=16)
    | st.sampled_from(["uniprot:P01308", "uniprot:ins_human", "uniprot:../x", "P0/1"])
)


@_SETTINGS
@given(st.sampled_from(["", "uniprot:"]), _ids)
def test_resolve_sends_only_a_safe_accession_or_nothing(prefix: str, rid: str) -> None:
    out, sent = _run({"primaryAccession": "P01308"}, lambda c: uniprot.resolve(c, prefix + rid))
    if isinstance(out, NotFoundError):
        assert "malformed UniProt id" in str(out) and sent == []
        return
    (request,) = sent
    assert (request.url.scheme, request.url.host) == ("https", "rest.uniprot.org")
    assert dict(request.url.params) == {"format": "json"}
    segments = request.url.raw_path.split(b"?")[0].split(b"/")
    assert segments[:2] == [b"", b"uniprotkb"] and len(segments) == 3
    assert re.fullmatch(rb"[A-Z0-9_]{1,15}", segments[2])
    assert [f.url for f in out.files] == [
        f"https://rest.uniprot.org/uniprotkb/{segments[2].decode()}.fasta"
    ]


_good_row = st.sampled_from(
    [
        {"primaryAccession": "P01308"},
        {"primaryAccession": "Q9XYZ1", "organism": {"taxonId": 3702}},
        {"primaryAccession": "A0A123", "entryType": "UniProtKB unreviewed (TrEMBL)"},
    ]
)
_headers = st.none() | st.text(alphabet="0123456789²³¹١ ,-a", max_size=6)


@_SETTINGS
@given(st.lists(_good_row | _junk_entries | _json, max_size=6), _headers)
def test_search_answers_the_entries_in_order_and_drops_the_rest(
    rows: list[Any], header: str | None
) -> None:
    hdrs = [] if header is None else [(b"x-total-results", header.encode())]
    out, sent = _run({"results": rows}, lambda c: uniprot.search(c, "insulin"), hdrs)
    entries = [r for r in rows if uniprot._is_entry(r)]
    if rows and not entries:  # nothing to answer: malformed, retried, then an outage
        assert isinstance(out, UpstreamUnavailableError), out
        assert "unparseable 200 body" in str(out)
        assert len(sent) == uniprot.MAX_RETRIES
        return
    total, recs = out
    assert len(sent) == 1
    assert [r.id for r in recs] == [f"uniprot:{e['primaryAccession']}" for e in entries]
    assert total == (int(header) if header and re.fullmatch(r"[0-9]+", header) else len(recs))


@_SETTINGS
@given(st.integers(1, 200), st.integers(-3, 3))  # the tool schema's size is at least 1
def test_search_asks_for_at_most_25_rows_and_only_page_one(size: int, offset: int) -> None:
    out, sent = _run({"results": []}, lambda c: uniprot.search(c, "x", size=size, offset=offset))
    assert out == (0, [])
    if offset:
        assert sent == []  # a cursor API: no row offset to ask for
    else:
        (request,) = sent
        assert request.url.params["size"] == str(min(size, uniprot.MAX_SIZE))
