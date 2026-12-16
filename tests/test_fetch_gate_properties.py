"""Property-based tests of the fetch gate's invariants (Hypothesis).

The oracles are independent of ``fetch_gate``'s own code: Zenodo's id format
(``zenodo._RECORD_ID_RE``), the router's prefix table (``sources.resolver_for``), and
the per-family rules the module's docstrings state. Deterministic (``derandomize``, no
example database) and offline: nothing here resolves or fetches.

``test_the_bare_id_rule_is_zenodos_own_id_format`` and
``test_every_id_the_gate_admits_has_a_resolver`` fail on the gate that used
``str.isdigit`` alone (``'²'`` was admitted as a bare Zenodo id).
"""

from __future__ import annotations

import string

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import fetch_gate, sources, zenodo
from data_aggregator_mcp.errors import FetchNotSupportedError
from data_aggregator_mcp.models import DataResource, FileEntry, Link

_PROPS = settings(max_examples=300, derandomize=True, database=None, deadline=None)

# Id prefixes a post-resolve rule judges by "has files", per the module's docstrings.
_FILES_GATED = ("gbif:", "datagov:", "omicsdi:", *fetch_gate.LITERATURE_PREFIXES)
_POST_RESOLVE_GATED = ("datacite:", *_FILES_GATED)
_DISCOVERY_PREFIXES = tuple(
    f"{p}:" for s in sources.SOURCES for p in sorted(s.prefixes) if s.name in sources.DISCOVERY_ONLY
)

# Characters str.isdigit() accepts that are not ASCII digits: superscripts, circled and
# full-width digits, and other scripts' decimal digits.
_UNICODE_DIGITS = st.characters(categories=("Nd", "No"), exclude_characters=string.digits)

_suffix = st.text(max_size=16)
_ids = st.one_of(
    st.text(max_size=24),
    st.from_regex(r"[0-9]{1,12}", fullmatch=True),
    st.text(_UNICODE_DIGITS, min_size=1, max_size=6),
    st.builds(lambda p, s: p + s, st.sampled_from(fetch_gate.FETCHABLE_PREFIXES), _suffix),
    st.builds(lambda p, s: p + s, st.sampled_from(_DISCOVERY_PREFIXES), _suffix),
    # A fetchable prefix in another case, or behind whitespace: neither routes.
    st.builds(lambda p, s: p.upper() + s, st.sampled_from(fetch_gate.FETCHABLE_PREFIXES), _suffix),
    st.builds(lambda p, s: " " + p + s, st.sampled_from(fetch_gate.FETCHABLE_PREFIXES), _suffix),
)
_sources = st.one_of(
    st.sampled_from(fetch_gate.DATACITE_FETCHABLE),
    st.sampled_from(("dryad", "mendeley", "gbif", "datagov", "omicsdi", "pubmed", "Zenodo")),
    st.text(max_size=12),
)
_files = st.lists(
    st.builds(FileEntry, name=st.text(min_size=1, max_size=8), url=st.just("https://x.test/f")),
    max_size=3,
)
_links = st.lists(
    st.builds(
        Link,
        rel=st.sampled_from(("landing_page", "described_in", "part_of")),
        target_id=st.text(max_size=16),
    ),
    max_size=3,
)


@st.composite
def _resources(draw: st.DrawFn) -> DataResource:
    return DataResource(
        id=draw(_ids),
        source=draw(_sources),
        kind="dataset",
        title="t",
        files=draw(_files),
        links=draw(_links),
    )


@st.composite
def _gated_resources(draw: st.DrawFn) -> DataResource:
    """Records whose id a post-resolve rule judges: the case ``_resources`` rarely draws."""
    r = draw(_resources())
    fid = draw(st.sampled_from(_POST_RESOLVE_GATED)) + draw(_suffix)
    return r.model_copy(update={"id": fid})


def _bare_zenodo_id(fid: str) -> bool:
    return zenodo._RECORD_ID_RE.fullmatch(fid) is not None


def _raised(fid: str, resource: DataResource) -> str | None:
    """The message ``ensure_fetchable`` refuses with, or None when it passes."""
    try:
        fetch_gate.ensure_fetchable(fid, resource)
    except FetchNotSupportedError as exc:
        return str(exc.args[0])
    return None


@_PROPS
@given(_ids)
@example("²")
@example("１２３")
@example("12³")
@example("0")
@example("")
def test_the_bare_id_rule_is_zenodos_own_id_format(fid: str) -> None:
    expected = fid.startswith(fetch_gate.FETCHABLE_PREFIXES) or _bare_zenodo_id(fid)
    assert fetch_gate.id_has_backend(fid) is expected


@_PROPS
@given(_ids)
@example("٣")
def test_every_id_the_gate_admits_has_a_resolver(fid: str) -> None:
    """The gate is a subset of what the router can route: an admitted id reaches a
    resolver (by its prefix) or Zenodo's (as a bare record id), never "cannot route"."""
    if fetch_gate.id_has_backend(fid):
        assert sources.resolver_for(fid.partition(":")[0]) is not None or _bare_zenodo_id(fid)


@pytest.mark.parametrize("prefix", sorted(set(_DISCOVERY_PREFIXES)))
def test_no_discovery_only_prefix_has_a_backend(prefix: str) -> None:
    assert not fetch_gate.id_has_backend(prefix + "x1")
    assert fetch_gate.refusal(
        DataResource(id=prefix + "x1", source="s", kind="dataset", title="t")
    ) == fetch_gate.no_backend_message(prefix + "x1")
    # Positive control: every fetchable prefix does.
    for fetchable in fetch_gate.FETCHABLE_PREFIXES:
        assert fetch_gate.id_has_backend(fetchable + "x1")


@_PROPS
@given(st.text(max_size=40))
@example("'; DROP")
@example("a\nb")
def test_the_no_backend_message_quotes_the_id_verbatim(fid: str) -> None:
    msg = fetch_gate.no_backend_message(fid)
    assert msg.startswith(f"'{fid}' has no wired fetch backend. ")
    assert all(p in msg for p in fetch_gate.FETCHABLE_PREFIXES)


@_PROPS
@given(st.one_of(_resources(), _gated_resources()))
@example(DataResource(id="gbif:k", source="gbif", kind="dataset", title="t"))
def test_refusal_is_the_fetch_path_asked_with_the_record_s_own_id(r: DataResource) -> None:
    """``refusal`` gives what fetch(r.id) would: the pre-resolve message for an id with
    no backend, else the post-resolve message (the message itself, not ``str(exc)``'s
    class-tagged form), else None."""
    if not fetch_gate.id_has_backend(r.id):
        assert fetch_gate.refusal(r) == fetch_gate.no_backend_message(r.id)
    else:
        assert fetch_gate.refusal(r) == _raised(r.id, r)


@_PROPS
@given(_resources())
def test_the_gate_does_not_change_the_record(r: DataResource) -> None:
    before = r.model_dump()
    fetch_gate.refusal(r)
    _raised(r.id, r)
    assert r.model_dump() == before


@_PROPS
@given(st.one_of(_resources(), _gated_resources()), _files)
def test_adding_files_never_turns_a_pass_into_a_refusal(r: DataResource, more) -> None:
    if fetch_gate.refusal(r) is None:
        assert fetch_gate.refusal(r.model_copy(update={"files": [*r.files, *more]})) is None


@_PROPS
@given(_resources())
def test_only_the_post_resolve_families_are_refused_after_resolve(r: DataResource) -> None:
    if not r.id.startswith(_POST_RESOLVE_GATED):
        assert _raised(r.id, r) is None


@_PROPS
@given(st.sampled_from(_FILES_GATED), _suffix, _sources, _files, _links)
def test_a_files_gated_id_is_refused_exactly_when_it_has_no_files(
    prefix: str, suffix: str, source: str, files, links
) -> None:
    fid = prefix + suffix
    r = DataResource(id=fid, source=source, kind="dataset", title="t", files=files, links=links)
    message = _raised(fid, r)
    assert (message is not None) is (not files)
    if message is not None:
        assert f"'{fid}'" in message


@_PROPS
@given(_suffix, _sources, _files)
def test_a_datacite_id_is_refused_exactly_when_its_host_repo_cannot_stream(
    suffix: str, source: str, files
) -> None:
    fid = "datacite:" + suffix
    r = DataResource(id=fid, source=source, kind="dataset", title="t", files=files)
    message = _raised(fid, r)
    assert (message is None) is (source in fetch_gate.DATACITE_FETCHABLE)
    if message is not None:
        assert f"(repo: {source})" in message
        assert message.endswith("token/bot-challenge gated.") is (source == "dryad")


@_PROPS
@given(st.text(max_size=16), _links)
def test_an_omicsdi_refusal_names_the_first_landing_page_or_none(suffix: str, links) -> None:
    fid = "omicsdi:" + suffix
    r = DataResource(id=fid, source="omicsdi", kind="dataset", title="t", links=links)
    message = _raised(fid, r)
    assert message is not None
    landings = [lnk.target_id for lnk in links if lnk.rel == "landing_page"]
    tail = " Fetch from the source repo directly: "
    # An empty landing URL is no pointer: the first landing_page link is named only
    # when it has a target.
    if landings and landings[0]:
        assert message.endswith(tail + landings[0])
    else:
        assert tail not in message
