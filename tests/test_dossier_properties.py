"""Property-based tests of the dossier's invariants (Hypothesis).

``tests/test_dossier.py`` and ``tests/test_dossier_observed.py`` check each signal on a
handful of records written out by hand. These drive ``dossier.render`` and
``dossier.assessment_entities`` with generated records and hold the module's contract
over all of them: pure and deterministic for one instant, an assessment present exactly
when its signal is, an unchecked integrity signal never reported clean, every
reference resolving to one entity, the identifier chain keeping every identifier and
link in order, prefixed assessments of different hits never sharing an ``@id``, and each
ad hoc term defined once exactly when it is used.

Files are generated with distinct ``https://`` URLs: a file's ``@id`` is its URL or its
raw name (``ro_crate.render``), so a file named ``#retraction`` or listed twice puts a
duplicate ``@id`` in any crate built on that graph, the plain RO-Crate export included.
That is ``ro_crate``'s id scheme, not the dossier's, and is left out of these properties.

Deterministic (``derandomize=True``, no example database) and bounded, so it is part of
the ordinary suite.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import __version__, dossier, ro_crate
from data_aggregator_mcp.models import (
    Creator,
    DataResource,
    FairAssessment,
    FileEntry,
    Link,
    TrustSignals,
)

_PROPS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_text = st.text(max_size=16)
_opt_text = st.none() | _text
_tristate = st.none() | st.booleans()

_files = st.lists(st.integers(0, 50), unique=True, max_size=3).flatmap(
    lambda ns: st.tuples(
        *[
            st.builds(
                FileEntry,
                name=_text,
                url=st.just(f"https://files.example.org/{n}"),
                mime=_opt_text,
                size=st.none() | st.integers(0, 10**12),
            )
            for n in ns
        ]
    ).map(list)
)

_orcids = st.none() | st.sampled_from(["0000-0002-1825-0097", "0000-0001-5109-3700"])

_records = st.builds(
    DataResource,
    id=_text,
    source=_text,
    kind=_text,
    title=_text,
    description=_opt_text,
    doi=_opt_text,
    year=st.none() | st.integers(1, 9999),
    license=st.none() | st.sampled_from(["cc-by-4.0", "CC0-1.0", "MIT", "see paper", ""]) | _text,
    last_updated=_opt_text,
    is_latest=_tristate,
    superseded_by=_opt_text,
    identifiers=st.dictionaries(_text, _text, max_size=4),
    accessions=st.lists(_text, max_size=4),
    links=st.lists(st.builds(Link, rel=_text, target_id=_text), max_size=4),
    # a shared ORCID iD among them folds two creators into one Person (ro_crate)
    creators=st.lists(st.builds(Creator, name=_text, orcid=_orcids), max_size=3),
    files=_files,
    trust=st.none()
    | st.builds(TrustSignals, retracted=_tristate, concern=_tristate, retraction_doi=_opt_text),
    fair=st.none()
    | st.builds(
        FairAssessment,
        score=st.integers(0, 100),
        findable=st.integers(0, 100),
        accessible=st.integers(0, 100),
        interoperable=st.integers(0, 100),
        reusable=st.integers(0, 100),
        assessed=st.integers(0, 50),
        gaps=st.lists(_text, max_size=3),
    ),
)

_utc_clocks = st.datetimes(
    min_value=datetime(1971, 1, 1), max_value=datetime(9998, 12, 31), timezones=st.just(UTC)
)


def _render(r: DataResource, now: datetime) -> dict[str, Any]:
    return dossier.render(r, now=now)


def _by_id(crate: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {ent["@id"]: ent for ent in crate["@graph"]}


def _references(value: Any) -> list[str]:
    """Every ``{"@id": ...}`` reference inside ``value`` (an entity's property value)."""
    if isinstance(value, dict):
        if set(value) == {"@id"}:
            return [value["@id"]]
        return [ref for v in value.values() for ref in _references(v)]
    if isinstance(value, list):
        return [ref for v in value for ref in _references(v)]
    return []


def _dangling(crate: dict[str, Any]) -> set[str]:
    """Referenced @ids with no entity in the graph (``conformsTo`` names the spec)."""
    ids = {ent["@id"] for ent in crate["@graph"]}
    refs = {
        ref
        for ent in crate["@graph"]
        for key, value in ent.items()
        if key not in ("@id", "conformsTo")
        for ref in _references(value)
    }
    return refs - ids


def _duplicates(crate: dict[str, Any]) -> dict[str, int]:
    counts = Counter(ent["@id"] for ent in crate["@graph"])
    return {eid: n for eid, n in counts.items() if n > 1}


# --- purity -------------------------------------------------------------------------


@_PROPS
@given(_records, _utc_clocks)
def test_render_is_pure_deterministic_and_plain_json(r: DataResource, now: datetime) -> None:
    before = r.model_dump()
    crate = _render(r, now)
    assert r.model_dump() == before
    assert _render(r, now) == crate
    # plain JSON: a round trip changes nothing (no tuple, set or model left inside)
    assert json.loads(json.dumps(crate)) == crate


@_PROPS
@given(_records, _utc_clocks, st.integers(-12, 14))
def test_render_depends_on_the_instant_not_the_zone_it_is_written_in(
    r: DataResource, now: datetime, hours: int
) -> None:
    elsewhere = now.astimezone(timezone(timedelta(hours=hours)))
    assert _render(r, elsewhere) == _render(r, now)
    action = _by_id(_render(r, now))[dossier.ASSESSMENT_ID]
    assert action["endTime"] == now.strftime("%Y-%m-%dT%H:%M:%SZ")
    # control: a different instant is a different crate
    assert _render(r, now + timedelta(seconds=1)) != _render(r, now)


# --- honesty: an assessment exactly when its signal is there -------------------------

_ORDER = ["#version-currency", "#licence", "#fair", "#retraction", "#identifier-chain"]


def _expected_results(r: DataResource) -> list[str]:
    present = {
        "#version-currency": r.is_latest is not None,
        "#licence": bool(r.license),
        "#fair": r.fair is not None,
        "#retraction": r.trust is not None,
        "#identifier-chain": True,
    }
    return [eid for eid in _ORDER if present[eid]]


@_PROPS
@given(_records, _utc_clocks)
def test_an_assessment_is_present_exactly_when_its_signal_is(
    r: DataResource, now: datetime
) -> None:
    crate = _render(r, now)
    g = _by_id(crate)
    expected = _expected_results(r)
    action = g[dossier.ASSESSMENT_ID]
    assert [ref["@id"] for ref in action["result"]] == expected
    for eid in _ORDER:
        assert (eid in g) == (eid in expected), eid
    assessments, _pieces = dossier.assessment_entities(r, "")
    assert [ent["@id"] for ent in assessments] == expected


_RETRACTION_TEXT = {
    None: "retraction status unknown / not checked",
    False: "no retraction on record (Crossref)",
    True: "RETRACTED: a retraction is on record (Crossref)",
}
_CONCERN_TEXT = {
    None: "expression-of-concern status unknown / not checked",
    False: "no expression of concern on record (Crossref)",
    True: "an expression of concern is on record (Crossref)",
}


@_PROPS
@given(_records.filter(lambda r: r.trust is not None), _utc_clocks)
def test_an_unchecked_integrity_signal_is_never_reported_clean(
    r: DataResource, now: datetime
) -> None:
    assert r.trust is not None
    ent = _by_id(_render(r, now))["#retraction"]
    text = ent["value"]
    # the notice is named only for a retraction on record, in the text and as a field
    doi = r.trust.retraction_doi
    notice = f"; retraction notice {doi}" if r.trust.retracted and doi else ""
    assert (
        text == _RETRACTION_TEXT[r.trust.retracted] + notice + "; " + _CONCERN_TEXT[r.trust.concern]
    )
    assert ent.get("retraction_doi") == (doi or None)
    assert ent["retracted"] is r.trust.retracted
    assert ent["concern"] is r.trust.concern
    if r.trust.retracted is None:
        assert "no retraction" not in text
        assert "not retracted" not in text.lower()
    if r.trust.concern is None:
        assert "no expression of concern" not in text


@_PROPS
@given(_records.filter(lambda r: r.is_latest is not None), _utc_clocks)
def test_version_currency_reports_the_flag_it_was_given(r: DataResource, now: datetime) -> None:
    ent = _by_id(_render(r, now))["#version-currency"]
    assert ent["is_latest"] is r.is_latest
    assert ent.get("superseded_by") == (r.superseded_by or None)
    if r.is_latest:
        assert ent["value"] == "this record is the latest known version"
    else:
        assert ent["value"].startswith("this record is superseded by a newer version")


@_PROPS
@given(_records.filter(lambda r: bool(r.license)), _utc_clocks)
def test_a_licence_is_kept_verbatim_beside_its_spdx_id(r: DataResource, now: datetime) -> None:
    ent = _by_id(_render(r, now))["#licence"]
    assert ent["license_raw"] == r.license
    spdx = ent["normalized_spdx"]
    assert ent["value"].endswith(
        "normalized SPDX: " + (spdx if spdx is not None else "unrecognized")
    )


@_PROPS
@given(_records.filter(lambda r: r.fair is not None), _utc_clocks)
def test_the_fair_assessment_carries_each_score_under_its_own_name(
    r: DataResource, now: datetime
) -> None:
    fa = r.fair
    assert fa is not None
    ent = _by_id(_render(r, now))["#fair"]
    fields = {k: v for k, v in ent.items() if k not in ("@id", "@type", "name", "value")}
    assert fields == {
        "score": fa.score,
        "findable": fa.findable,
        "accessible": fa.accessible,
        "interoperable": fa.interoperable,
        "reusable": fa.reusable,
        "assessed": fa.assessed,
        "gaps": fa.gaps,
    }
    # the text names each sub-score beside its own letter
    text = ent["value"]
    assert text.startswith(f"FAIR score {fa.score}/100 ")
    for label, sub in (
        ("F", fa.findable),
        ("A", fa.accessible),
        ("I", fa.interoperable),
        ("R", fa.reusable),
    ):
        assert f"{label}={sub}" in text.replace("(", " ").replace(")", " ").split()
    assert text.endswith(f"; {fa.assessed} indicators evaluated")


# --- graph shape --------------------------------------------------------------------


@_PROPS
@given(_records, _utc_clocks)
def test_every_reference_resolves_and_every_id_is_unique(r: DataResource, now: datetime) -> None:
    crate = _render(r, now)
    assert _dangling(crate) == set()
    assert _duplicates(crate) == {}
    g = _by_id(crate)
    root = g["./"]
    assert root["mentions"] == {"@id": dossier.ASSESSMENT_ID}
    if r.last_updated:
        assert root["dateModified"] == r.last_updated
    else:
        assert "dateModified" not in root
    assert g[dossier.AGENT_ID]["version"] == __version__
    # one Person per ORCID iD, one per creator without one; the root names each once
    people = list(
        dict.fromkeys(
            f"https://orcid.org/{c.orcid}" if c.orcid else f"#author-{i}"
            for i, c in enumerate(r.creators)
        )
    )
    assert [ref["@id"] for ref in root.get("author", [])] == people
    assert all(g[pid]["@type"] == "Person" for pid in people)
    # controls: a reference to nothing and a repeated @id are both reported
    graph = crate["@graph"]
    assert _dangling(dict(crate, **{"@graph": [*graph, {"@id": "#x", "p": {"@id": "#y"}}]})) == {
        "#y"
    }
    assert (
        _duplicates(dict(crate, **{"@graph": [*graph, {"@id": "#fair"}, {"@id": "#fair"}]})) != {}
    )


@_PROPS
@given(_records, _utc_clocks)
def test_the_identifier_chain_keeps_every_identifier_and_link_in_order(
    r: DataResource, now: datetime
) -> None:
    g = _by_id(_render(r, now))
    chain = g["#identifier-chain"]
    assert chain["source"] == r.source
    assert chain["canonical_id"] == r.id
    assert chain.get("doi") == (r.doi or None)
    assert chain.get("accessions", []) == r.accessions
    ids = [g[ref["@id"]] for ref in chain.get("identifiers", [])]
    assert [(e["propertyID"], e["value"]) for e in ids] == list(r.identifiers.items())
    links = [g[ref["@id"]] for ref in chain.get("links", [])]
    assert [(e["name"], e["value"]) for e in links] == [(lk.rel, lk.target_id) for lk in r.links]
    # an empty list or mapping is left out, never written as []
    for key, held in (
        ("identifiers", r.identifiers),
        ("links", r.links),
        ("accessions", r.accessions),
    ):
        assert (key in chain) == bool(held)


@_PROPS
@given(_records, st.lists(st.integers(0, 120), min_size=2, max_size=4, unique=True))
def test_prefixed_assessments_of_different_hits_never_share_an_id(
    r: DataResource, hits: list[int]
) -> None:
    """``run_crate`` puts every hit's assessments in one graph under ``hit-<i>-``."""
    seen: dict[str, int] = {}
    for i in hits:
        prefix = f"hit-{i}-"
        assessments, pieces = dossier.assessment_entities(r, prefix)
        for ent in [*assessments, *pieces]:
            assert ent["@id"].startswith("#" + prefix)
            assert ent["@id"] not in seen, (ent["@id"], seen[ent["@id"]], i)
            seen[ent["@id"]] = i
    # the unprefixed ids are the dossier's own: the prefix is the only difference
    plain, plain_pieces = dossier.assessment_entities(r, "")
    first, first_pieces = dossier.assessment_entities(r, f"hit-{hits[0]}-")
    strip = len(f"hit-{hits[0]}-")
    assert [e["@id"] for e in plain + plain_pieces] == [
        "#" + e["@id"][1 + strip :] for e in first + first_pieces
    ]


@_PROPS
@given(_records, _utc_clocks)
def test_each_ad_hoc_term_is_defined_once_exactly_when_used(r: DataResource, now: datetime) -> None:
    crate = _render(r, now)
    graph = crate["@graph"]
    definitions = [ent for ent in graph if ent["@type"] == "rdf:Property"]
    others = [ent for ent in graph if ent["@type"] != "rdf:Property"]
    used = {key for ent in others for key in ent if key in ro_crate.TERMS}
    defined = [ent["rdfs:label"] for ent in definitions]
    assert sorted(defined) == sorted(used)
    assert len(defined) == len(set(defined))
    assert crate["@context"] == ro_crate.context()
