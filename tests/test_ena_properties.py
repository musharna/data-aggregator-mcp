"""Property-based tests of the ENA filereport reader's invariants (Hypothesis).

The invariants, from the module docstring and ``test_ena_answers.py``:

- **No escape.** Any record either fails the check with ``UpstreamEnvelopeError`` or is
  read without an exception: a reader never trips on a value the check let through.
- **On host.** Every URL read is ``https://ftp.sra.ebi.ac.uk/…`` with no userinfo, port,
  query, fragment or ``.``/``..``/empty segment, and its name is its last segment.
- **Aligned.** Equal-length lists are read slot by slot: each file keeps its own size
  and md5, an empty path slot drops that slot only, an empty size or md5 is ``None``.
- **All or nothing.** A report is every run's files in order, or, when any run is
  malformed, ``UpstreamUnavailableError``: never a shorter manifest.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties.py``. No network: answers come from ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import re
import string
import sys
from collections.abc import Iterator

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, ena
from data_aggregator_mcp.errors import UpstreamUnavailableError
from data_aggregator_mcp.models import FileEntry

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_HOST = "ftp.sra.ebi.ac.uk"
_DIGIT_LIMIT = 640  # the floor sys.set_int_max_str_digits accepts
_URL_CHARS = set(string.ascii_letters + string.digits + "._-/:")


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ns(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)


@pytest.fixture(autouse=True)
def pinned_digit_limit() -> Iterator[None]:
    """``int()``'s digit limit at its floor, so a size past it is cheap to generate and
    the boundary is the same whatever ``PYTHONINTMAXSTRDIGITS`` says."""
    before = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(_DIGIT_LIMIT)
    try:
        yield
    finally:
        sys.set_int_max_str_digits(before)


_SEGMENT = st.from_regex(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,11}", fullmatch=True)
_PATH = st.lists(_SEGMENT, min_size=1, max_size=4).map(lambda s: _HOST + "/" + "/".join(s))
# A size is any count int() reads, up to the pinned digit limit (leading zeros count).
_SIZE_TEXT = st.one_of(
    st.integers(min_value=0, max_value=2**63).map(str),
    st.integers(min_value=1, max_value=_DIGIT_LIMIT).map(lambda n: "0" * (n - 1) + "1"),
)
_MD5 = st.from_regex(r"[0-9a-f]{32}", fullmatch=True)
# One slot of a run: (path, size, md5), each possibly absent ("").
_SLOT = st.tuples(
    st.one_of(st.just(""), _PATH), st.one_of(st.just(""), _SIZE_TEXT), st.one_of(st.just(""), _MD5)
)
_RUN = st.lists(_SLOT, min_size=1, max_size=5)


def _record(slots: list[tuple[str, str, str]], run: str = "SRR1") -> dict[str, str]:
    paths, sizes, md5s = zip(*slots, strict=True)
    return {
        "run_accession": run,
        "fastq_ftp": ";".join(paths),
        "fastq_bytes": ";".join(sizes),
        "fastq_md5": ";".join(md5s),
    }


def _expected(slots: list[tuple[str, str, str]]) -> list[FileEntry]:
    return [
        FileEntry(
            name=path.rsplit("/", 1)[1],
            size=int(size) if size else None,
            url="https://" + path,
            checksum="md5:" + md5 if md5 else None,
        )
        for path, size, md5 in slots
        if path
    ]


# What a hostile or broken answer could slip into a well-formed field, by field: another
# host, userinfo, a port, a scheme, a dot or empty segment, a query, fragment or escape,
# whitespace or a non-ASCII look-alike in a path; a sign, exponent, non-ASCII digit or
# too many digits in a size; a capital or non-hex letter in an md5; a stray separator.
_HOSTILE = {
    "fastq_ftp": ["evil.example/", "@evil.example", ":8443", "https://", "/..", "/.", "/../"]
    + ["//", "?x=1", "#f", "%2e", "%", "\\", " ", "\n", "\u2028", "é", "ɡ", ";", ".", "-", "/"],
    "fastq_bytes": ["-", "+", "e", "²", "٣", " ", ";", "9" * (_DIGIT_LIMIT + 1)],
    "fastq_md5": ["A", "F", "g", "é", " ", ";", ""],
}
_WRONG_TYPE = st.one_of(st.none(), st.integers(), st.lists(st.text(max_size=3)))


@st.composite
def _any_record(draw: st.DrawFn) -> dict[str, object]:
    """A well-formed run with one or two hostile pieces put in (or over a character of)
    its fields, or a field of a wrong JSON type, so both sides of the check are reached."""
    run = draw(st.one_of(st.text(max_size=12), st.none(), st.integers()))
    rec: dict[str, object] = dict(_record(draw(_RUN)), run_accession=run)
    for _ in range(draw(st.integers(min_value=1, max_value=2))):
        field = draw(st.sampled_from(sorted(_HOSTILE)))
        value = rec[field]
        if not isinstance(value, str) or draw(st.integers(min_value=0, max_value=9)) == 0:
            rec[field] = draw(_WRONG_TYPE)
            continue
        at = draw(st.integers(min_value=0, max_value=len(value)))
        cut = at + draw(st.integers(min_value=0, max_value=1))  # insert, or overwrite one
        rec[field] = value[:at] + draw(st.sampled_from(_HOSTILE[field])) + value[cut:]
    return rec


def _report(body: object) -> list[FileEntry]:
    # The conftest resets the rate-limit buckets per test, not per example; a drained
    # bucket waits on the real clock (its sleep is bound when the bucket is made).
    _ratelimit.reset()

    async def go() -> list[FileEntry]:
        transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=body))
        async with httpx.AsyncClient(transport=transport) as client:
            return await ena.filereport(client, "SRX1")

    return asyncio.run(go())


def _assert_refused_or_read_in_form(rec: dict) -> bool:
    """The check refuses ``rec`` (False), or every slot is in the documented form and
    each file read is its own slot's path, size and md5 on ftp.sra.ebi.ac.uk (True).
    Nothing but the check's own error may raise."""
    try:
        ena._check_report([rec])
    except _http.UpstreamEnvelopeError:
        return False
    entries = ena._entries_from_record(rec)
    fields = ("fastq_ftp", "fastq_bytes", "fastq_md5")
    slots = list(zip(*(rec[f].split(";") for f in fields), strict=True))
    # Every slot the check passed is in the documented form, read or not: a size is ASCII
    # digits (int() also reads "+1", " 1" and "٣"), an md5 32 lower-case hex digits.
    for _, size, md5 in slots:
        assert size == "" or (size.isascii() and size.isdigit()), size
        assert md5 == "" or re.fullmatch(r"[0-9a-f]{32}", md5), md5
    read = [slot for slot in slots if slot[0]]
    assert len(entries) == len(read)
    for entry, (path, size, md5) in zip(entries, read, strict=True):
        assert entry.url == f"https://{path}"
        url = httpx.URL(entry.url)
        assert (url.scheme, url.host, url.port, url.userinfo) == ("https", _HOST, None, b"")
        assert (url.query, url.fragment) == (b"", "")
        # httpx collapses dot segments, so they are read off the string itself; a URL
        # httpx would rewrite (``..``, an escape) differs from the one it parsed.
        assert entry.url == f"https://{_HOST}{url.raw_path.decode('ascii')}"
        segments = path.removeprefix(f"{_HOST}/").split("/")
        assert all(s not in {"", ".", ".."} for s in segments)
        assert entry.name == segments[-1]
        # No escape, whitespace or non-ASCII look-alike reaches the URL.
        assert set(entry.url) <= _URL_CHARS, entry.url
        assert entry.size == (int(size) if size else None)
        assert entry.checksum == (f"md5:{md5}" if md5 else None)
    return True


@settings(_SETTINGS, max_examples=500)
@given(_any_record())
@example(
    {"run_accession": "R", "fastq_ftp": f"{_HOST}/a", "fastq_bytes": "9" * 641, "fastq_md5": ""}
)
@example(
    {"run_accession": "R", "fastq_ftp": f"{_HOST}/a", "fastq_bytes": "9" * 640, "fastq_md5": ""}
)
def test_any_record_is_refused_by_the_check_or_read_on_host(rec: dict) -> None:
    _assert_refused_or_read_in_form(rec)


# A real run (SRX079566's first) beside one with an empty slot in each list.
_V = f"{_HOST}/vol1/fastq"
_REAL_RUNS = [
    {
        "run_accession": "SRR390728",
        "fastq_ftp": f"{_V}/SRR390/SRR390728/SRR390728_1.fastq.gz;"
        f"{_V}/SRR390/SRR390728/SRR390728_2.fastq.gz",
        "fastq_bytes": "101304405;101858469",
        "fastq_md5": "a04ed1f37028cda9486eec9726237796;3d440434c968624acaa4f787d48efe2f",
    },
    {
        "run_accession": "SRR3",
        "fastq_ftp": f"{_V}/a.fastq.gz;;{_V}/c.fastq.gz",
        "fastq_bytes": "10;20;",
        "fastq_md5": f"{'1' * 32};;{'3' * 32}",
    },
]


@pytest.mark.parametrize("run", _REAL_RUNS, ids=["paired", "empty-slots"])
def test_every_hostile_piece_anywhere_in_a_real_run_is_refused_or_read_in_form(run: dict) -> None:
    """Exhaustive where the Hypothesis test samples: each hostile piece of a field put
    at, and written over, every position of that field. The real run is read whole
    (positive control), and some variants of each field still pass (a ``-`` inside a
    name), so the sweep reaches the reader as well as the check."""
    assert _assert_refused_or_read_in_form(run)
    for field, pieces in _HOSTILE.items():
        value = run[field]
        passed = refused = 0
        for piece in pieces:
            for at in range(len(value) + 1):
                for cut in (at, at + 1):
                    if _assert_refused_or_read_in_form(
                        {**run, field: value[:at] + piece + value[cut:]}
                    ):
                        passed += 1
                    else:
                        refused += 1
        assert passed and refused, (field, passed, refused)


@_SETTINGS
@given(_RUN)
def test_equal_length_lists_are_read_slot_by_slot(slots: list[tuple[str, str, str]]) -> None:
    rec = _record(slots)
    ena._check_report([rec])  # every generated slot keeps the contract
    assert ena._entries_from_record(rec) == _expected(slots)


@_SETTINGS
@given(_RUN, st.integers(min_value=1, max_value=3), st.sampled_from(["fastq_bytes", "fastq_md5"]))
def test_a_ragged_run_is_refused_however_short_or_long(
    slots: list[tuple[str, str, str]], extra: int, field: str
) -> None:
    rec = _record(slots)
    ena._check_report([rec])  # positive control: the aligned run passes
    longer = dict(rec, **{field: rec[field] + ";" * extra})
    with pytest.raises(_http.UpstreamEnvelopeError, match=r" files, \d+ sizes and \d+ md5s$"):
        ena._check_report([longer])
    if len(slots) > 1:
        shorter = dict(rec, **{field: rec[field].rsplit(";", 1)[0]})
        with pytest.raises(_http.UpstreamEnvelopeError, match=r" files, \d+ sizes and \d+ md5s$"):
            ena._check_report([shorter])


@_SETTINGS
@given(st.integers(min_value=0, max_value=_DIGIT_LIMIT + 40), st.sampled_from("0123456789"))
def test_a_size_is_read_exactly_when_int_reads_it(n: int, digit: str) -> None:
    size = digit * n
    rec = _record([(f"{_HOST}/vol1/a.fastq.gz", size, "")])
    if n > _DIGIT_LIMIT:
        with pytest.raises(_http.UpstreamEnvelopeError, match=r"malformed fastq_bytes: "):
            ena._check_report([rec])
    else:
        ena._check_report([rec])
        assert [e.size for e in ena._entries_from_record(rec)] == [int(size) if size else None]


@_SETTINGS
@given(st.lists(_RUN, max_size=4), st.integers(min_value=0, max_value=4))
def test_a_report_is_every_run_in_order_or_an_outage(runs: list, bad_at: int) -> None:
    records = [_record(slots, run=f"SRR{i}") for i, slots in enumerate(runs)]
    assert _report(records) == [e for slots in runs for e in _expected(slots)]
    # One malformed run anywhere sinks the report: a shorter manifest would read as whole.
    broken = list(records)
    broken.insert(min(bad_at, len(broken)), _record([("evil.example/x", "", "")], run="BAD"))
    with pytest.raises(UpstreamUnavailableError, match=r"ENA filereport run 'BAD' has a malformed"):
        _report(broken)
