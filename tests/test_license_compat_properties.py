"""Property-based tests for ``license_compat``'s main invariants.

Each property states something the module promises for every input, not for the inputs a
table thought of. The tables in ``test_license_compat.py`` pin exact answers; these pin the
shape every answer must have. Every property carries a positive control, so a property that
holds only because the generator never reached the interesting path fails.
"""

from __future__ import annotations

import re
import string

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import license_compat as lc

# Same settings as tests/test_fuzz_properties.py: the same examples every run, so a red run
# is a reproducible one.
_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_INTENTS = sorted(lc.INTENTS)
_KNOWN_IDS = sorted({*lc.LICENSE_MATRIX, *lc._CC_PORTED_IDS})

# Licence-ish text: ids, prose words and URL pieces mixed with arbitrary text, so the
# generator reaches the recognizing branches and not only the "unrecognized" one.
_PIECES = st.sampled_from(
    [
        *_KNOWN_IDS,
        "CC",
        "cc",
        "BY",
        "by",
        "NC",
        "ND",
        "SA",
        "Creative Commons",
        "Attribution",
        "Non Commercial",
        "NonCommercial",
        "No Derivatives",
        "Share Alike",
        "4.0",
        "3.0",
        "2.5",
        "2.1",
        "International",
        "IGO",
        "https://",
        "creativecommons.org",
        "/licenses/",
        "/publicdomain/zero/1.0",
        "opendatacommons.org",
        "nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "evil.example.com",
        "spdx:",
        "MIT",
        "Apache License 2.0",
        " ",
        "-",
        "/",
        ",",
        "@",
        "#",
        "(",
        ")",
    ]
)
_LICENCE_TEXT = st.one_of(
    st.none(),
    st.text(max_size=40),
    # A field holding only whitespace states nothing; the generator rarely makes one alone.
    st.text(" \t\n\u00a0", max_size=4),
    st.lists(_PIECES | st.text(max_size=4), max_size=8).map("".join),
)


# --- check -------------------------------------------------------------------------------


@_FAST
@given(_LICENCE_TEXT, st.sampled_from(_INTENTS))
@example("CC-BY-NC-4.0", "commercial")
@example("GPL-3.0", "redistribute")
@example("MIT", "commercial")
def test_a_verdict_is_grounded_in_a_bundled_profile(licence: str | None, use: str) -> None:
    """ALLOW and DENY come only from a bundled profile, and say exactly what it says: DENY
    iff a permission the intent needs is withheld, naming each one; REVIEW otherwise when a
    copyleft condition binds a redistribute/ml-training use; ALLOW otherwise. Nothing is
    decided without an id."""
    v = lc.check(licence, use)
    assert v.use == use
    assert v.disclaimer == lc.DISCLAIMER
    if v.spdx_id is None or lc._profile_id(v.spdx_id) not in lc.LICENSE_MATRIX:
        assert v.verdict == "REVIEW", v
        return
    profile = lc.LICENSE_MATRIX[lc._profile_id(v.spdx_id)]
    missing = [p for p in lc.INTENTS[use] if p not in profile.permissions]
    copyleft = use in lc._COPYLEFT_SENSITIVE_INTENTS and any(
        c in profile.conditions for c in lc._COPYLEFT_CONDITIONS
    )
    expected = "DENY" if missing else "REVIEW" if copyleft else "ALLOW"
    assert v.verdict == expected, v
    for p in missing:
        assert lc._PERMISSION_LABELS[p] in v.reason


def test_the_grounding_property_reaches_every_verdict() -> None:
    """Positive control for the property above: each verdict it checks exists."""
    assert lc.check("MIT", "commercial").verdict == "ALLOW"
    assert lc.check("CC-BY-NC-4.0", "commercial").verdict == "DENY"
    assert lc.check("GPL-3.0", "redistribute").verdict == "REVIEW"
    assert lc.check("no idea", "commercial").verdict == "REVIEW"


@_FAST
@given(_LICENCE_TEXT, st.sampled_from(_INTENTS), st.sampled_from(["CC0-1.0", "CC-BY-NC-4.0"]))
@example("  ", "commercial", "CC0-1.0")
@example("Public", "commercial", "CC0-1.0")
def test_a_source_default_stands_in_only_for_a_record_that_states_nothing(
    licence: str | None, use: str, default: str
) -> None:
    """A licence the record states always wins, whatever it is; a record that states
    nothing (absent, empty or whitespace) is assessed from the source's default, and the
    verdict does not pretend the record said it."""
    with_default = lc.check(licence, use, source_default=default, source_policy="policy")
    if licence is None or not licence.strip():
        from_default = lc.check(default, use)
        assert with_default.verdict == from_default.verdict
        assert with_default.spdx_id == from_default.spdx_id == default
        assert with_default.license_raw is None
        assert "source's published blanket policy (policy)" in with_default.reason
    else:
        assert with_default == lc.check(licence, use)


# --- normalize_spdx ----------------------------------------------------------------------


@_FAST
@given(_LICENCE_TEXT)
def test_an_identified_licence_is_one_the_module_knows(licence: str | None) -> None:
    """normalize_spdx only ever answers an id it holds a profile for, or a port SPDX names;
    and an id it answers reads back as itself."""
    spdx = lc.normalize_spdx(licence)
    if spdx is not None:
        assert spdx in lc.LICENSE_MATRIX or spdx in lc._CC_PORTED_IDS, spdx
        assert lc.normalize_spdx(spdx) == spdx


@pytest.mark.parametrize("spdx", _KNOWN_IDS)
def test_every_known_id_reads_back_as_itself(spdx: str) -> None:
    """Positive control: the idempotence above is reachable for every id."""
    assert lc.normalize_spdx(spdx) == spdx
    assert lc.normalize_spdx(f"  spdx:{spdx.lower()}  ") == spdx


_ASCII_LICENCE = st.lists(
    _PIECES.filter(str.isascii) | st.text(string.printable, max_size=4), max_size=8
).map("".join)


@_FAST
@given(_ASCII_LICENCE, st.sampled_from(["", " ", "\t", "\n "]))
def test_case_and_surrounding_whitespace_do_not_change_the_answer(licence: str, pad: str) -> None:
    """Identification reads the lowercased, stripped text; an ASCII licence in any case,
    with any surrounding whitespace, is the same licence."""
    expected = lc.normalize_spdx(licence)
    assert lc.normalize_spdx(licence.upper()) == expected
    assert lc.normalize_spdx(pad + licence + pad) == expected
    assert lc.identify_cc_family(licence.upper()) == lc.identify_cc_family(licence)


# --- the host check ----------------------------------------------------------------------

_STEWARD_PATHS = [
    "creativecommons.org/licenses/by/4.0/",
    "creativecommons.org/publicdomain/zero/1.0/",
    "opendatacommons.org/licenses/by/1-0/",
    "www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
]
# Another URL, then anything without whitespace, then a steward URL: whatever sits between
# them, the steward URL is inside the other one. The other URL may have a path, a bare host,
# or a host the scanner cannot read as one (localhost).
_OTHER_URLS = [
    "https://evil.example.com/",
    "https://evil.example.com",
    "evil.example.com",
    "https://localhost",
]
_JUNK = st.text(
    st.characters(blacklist_categories=["Cs"]).filter(lambda c: not c.isspace()),
    max_size=6,
)


def _on_a_steward(host: str) -> bool:
    return any(
        host == d or host.endswith("." + d)
        for d in ("creativecommons.org", "opendatacommons.org", "nationalarchives.gov.uk")
    )


@_FAST
@given(
    st.sampled_from(_OTHER_URLS),
    _JUNK,
    st.sampled_from(_STEWARD_PATHS),
    st.sampled_from(["", "https://"]),
)
@example("https://evil.example.com/", ",", _STEWARD_PATHS[0], "")
@example("https://evil.example.com/", "\\", _STEWARD_PATHS[0], "")
@example("https://evil.example.com/", ":8080/", _STEWARD_PATHS[0], "")
@example("https://", "\u00e9", _STEWARD_PATHS[0], "")
@example("evil.example.com", ":", _STEWARD_PATHS[0], "")
@example("evil.example.com", "(", _STEWARD_PATHS[0], "")
@example("https://localhost", "(", _STEWARD_PATHS[0], "")
@example("https://evil.example.com/", "x)(", _STEWARD_PATHS[0], "")
def test_a_steward_url_inside_another_url_is_never_read(
    other: str, junk: str, steward: str, scheme: str
) -> None:
    """Whatever follows another URL without a break, a licence steward's URL after it is
    part of that URL: no steward host is seen, no licence is read, nothing is allowed.

    Left out: a host with no path followed by junk that carries the host on (nothing, or a
    host character). Then the two make ONE host, and ``evil.example.comwww.nationalarchives
    .gov.uk`` is a real subdomain of the steward's, so reading it as the steward is right."""
    if not other.endswith("/") and re.match(r"[a-z0-9.-]|\Z", junk, re.I):
        return
    text = f"{other}{junk}{scheme}{steward}"
    assert not any(_on_a_steward(h) for h in lc.url_hosts(text)), text
    assert lc.normalize_spdx(text) is None, text
    assert lc.identify_cc_family(text) is None, text
    assert all(lc.check(text, use).verdict != "ALLOW" for use in _INTENTS)


@pytest.mark.parametrize("steward", _STEWARD_PATHS)
@pytest.mark.parametrize("opening", ["", " ", "(", '"', "<", "Licence: ", "`"])
def test_a_steward_url_standing_alone_is_read(steward: str, opening: str) -> None:
    """Positive control for the property above: the same URLs, standing on their own."""
    assert lc.normalize_spdx(f"{opening}https://{steward}") is not None
    assert lc.normalize_spdx(f"{opening}{steward}") is not None


# --- prose -------------------------------------------------------------------------------

_ELEMENT_WORDS = {
    "nc": [("Non", "Commercial"), ("Non", "commercial")],
    "nd": [("No", "Derivatives"), ("No", "Derivs")],
    "sa": [("Share", "Alike")],
}


@_FAST
@given(
    st.sampled_from(sorted(lc._CC_VALID_ELEMENTS)),
    st.sampled_from(["", " ", "-", "‑"]),
    st.sampled_from([" ", "-"]),
    st.sampled_from(["1.0", "2.0", "2.5", "3.0", "4.0"]),
    st.data(),
)
def test_every_spelled_out_restriction_is_read(
    elements: tuple[str, ...], inner: str, between: str, version: str, data: st.DataObject
) -> None:
    """A CC licence named in words is read with every element it names, however the
    words of an element are joined: a dropped restriction widens the grant."""
    words = ["Attribution"]
    for e in elements[1:]:
        first, second = data.draw(st.sampled_from(_ELEMENT_WORDS[e]))
        words.append(f"{first}{inner}{second}")
    licence = f"Creative Commons {between.join(words)} {version}"
    expected = "CC-" + "-".join(e.upper() for e in elements) + f"-{version}"
    assert lc.normalize_spdx(licence) == expected, licence
    assert lc.identify_cc_family(licence.removesuffix(f" {version}")) == expected.removesuffix(
        f"-{version}"
    )


@_FAST
@given(st.integers(0, 99), st.integers(0, 99), st.none() | _LICENCE_TEXT)
@example(2, 1, "JP")
@example(5, 0, None)
def test_a_versioned_licence_never_names_a_versionless_family(
    major: int, minor: int, rest: str | None
) -> None:
    """``identify_cc_family`` names a family only when no version is stated; any stated
    version, mappable or not, is never answered as "no version"."""
    licence = f"CC BY-NC {major}.{minor} {rest or ''}"
    assert lc.identify_cc_family(licence) is None, licence
    assert "no version" not in lc.check(licence, "modify").reason


def test_a_versionless_family_is_still_named() -> None:
    """Positive control for the property above."""
    assert lc.identify_cc_family("CC BY-NC") == "CC-BY-NC"
    assert "with no version" in lc.check("CC BY-NC", "modify").reason


# --- the excerpt -------------------------------------------------------------------------


@_FAST
@given(st.none() | st.text(max_size=200))
def test_an_excerpt_is_one_bounded_line_or_none_for_nothing(licence: str | None) -> None:
    excerpt = lc._stated_licence_excerpt(licence)
    if licence is None or not licence.split():
        assert excerpt is None
        return
    assert excerpt is not None
    assert excerpt.startswith("'") and excerpt.endswith("'")
    assert len(excerpt) <= lc._STATED_EXCERPT_CAP + 2
    assert not any(c.isspace() and c != " " for c in excerpt)
    body = excerpt[1:-1]
    if len(" ".join(licence.split())) <= lc._STATED_EXCERPT_CAP:
        assert body == " ".join(licence.split())
    else:
        assert body.endswith("…")
