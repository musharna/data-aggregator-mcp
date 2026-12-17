"""What a hit names, as the default ranking reads it (``_relevance``)."""

from __future__ import annotations

from data_aggregator_mcp._ontology import FacetGroup
from data_aggregator_mcp._relevance import (
    MatchTiers,
    _text,
    holding_words,
    query_phrase,
    query_terms,
)
from data_aggregator_mcp.models import DataResource, Taxon

_ORGANISM = FacetGroup(
    input="Orobanche aegyptiaca", terms=("Phelipanche aegyptiaca", "Orobanche aegyptiaca")
)
_TISSUE = FacetGroup(input="liver", terms=("liver", "iecur"))


def _rec(title: str = "", **kw) -> DataResource:
    return DataResource(id="x:1", source="x", kind="dataset", title=title, **kw)


def test_query_terms_drop_operators_and_stop_words_and_keep_phrases() -> None:
    assert query_terms('"single cell" AND liver OR NOT the mouse-brain') == [
        "single cell",
        "liver",
        "mouse brain",
    ]
    # Lower-case "and" is a stop word, upper-case AND an operator; repeats count once.
    assert query_terms("drought and Drought (stress)") == ["drought", "stress"]
    assert query_terms("") == []


def test_a_facet_counts_once_whichever_of_its_names_a_hit_uses() -> None:
    tiers = MatchTiers("transcriptome", [_ORGANISM, _TISSUE])
    assert tiers.score(_rec("Phelipanche aegyptiaca transcriptome")) == (1, 1, 1, 1)
    assert tiers.score(_rec("Orobanche aegyptiaca and Phelipanche aegyptiaca")) == (1, 0, 0, 0)
    assert tiers.score(_rec("Orobanche aegyptiaca iecur transcriptomes")) == (2, 1, 1, 1)
    assert tiers.score(_rec("")) == (0, 0, 0, 0)


def test_names_are_whole_words_not_substrings() -> None:
    tiers = MatchTiers("rna", [_ORGANISM])
    # The live false hit: a cobra matched "aegyptia" upstream.
    assert tiers.score(_rec("first records of Walterinnesia aegyptia")) == (0, 0, 0, 0)
    assert tiers.score(_rec("RNase activity")) == (0, 0, 0, 0)
    # Positive controls: punctuation, case, hyphens and a plural "s" still match.
    assert tiers.score(_rec("(PHELIPANCHE AEGYPTIACA), RNA-seq")) == (1, 1, 1, 1)
    assert tiers.score(_rec("small RNAs")) == (0, 1, 1, 1)


def test_every_text_field_a_search_hit_carries_is_read() -> None:
    tiers = MatchTiers("drought", [_ORGANISM])
    hits = [
        _rec(description="Phelipanche aegyptiaca under drought"),
        _rec(subjects=["Phelipanche aegyptiaca", "drought"]),
        _rec(organism=["Phelipanche aegyptiaca"], title="drought"),
        _rec(taxa=[Taxon(taxid=1, name="Phelipanche aegyptiaca")], title="drought"),
    ]
    # the title tier reads the title alone; the others read every field
    assert [tiers.score(h) for h in hits] == [
        (1, 0, 1, 1),
        (1, 0, 1, 1),
        (1, 1, 1, 1),
        (1, 1, 1, 1),
    ]


def test_no_query_and_no_facets_score_every_hit_the_same() -> None:
    tiers = MatchTiers("", [])
    assert {tiers.score(_rec(t)) for t in ("a", "liver", "")} == {(0, 0, 0, 0)}


def test_the_query_as_written_outranks_its_words_scattered() -> None:
    """The live tie: Antarctic logs name "snow" and "leopard" (seals), a museum's whole
    collection names snow leopard in its description, a study names it in its title."""
    tiers = MatchTiers("snow leopard", [])
    log = _rec(
        "Log of biological observations at Casey, 1974",
        description="Snow petrels nested near the hut; leopard seals hauled out on the ice.",
    )
    collection = _rec(
        "Mammalogy collection", description="Specimens include snow leopards and wolves."
    )
    study = _rec("Prey preference of snow leopard (Panthera uncia) in South Gobi")
    assert tiers.score(log) == (0, 0, 0, 2)
    assert tiers.score(collection) == (0, 0, 1, 2)  # plural "s" still names it
    assert tiers.score(study) == (0, 1, 1, 2)
    ranked = sorted([log, collection, study], key=tiers.score, reverse=True)
    assert ranked == [study, collection, log]


def test_a_facet_still_outranks_the_phrase() -> None:
    tiers = MatchTiers(
        "snow leopard", [FacetGroup(input="Panthera uncia", terms=("Panthera uncia",))]
    )
    named = _rec("Camera traps in Mongolia", organism=["Panthera uncia"])
    phrase_only = _rec("Snow leopard tourism survey")
    assert tiers.score(named) > tiers.score(phrase_only)


def test_query_phrase_keeps_stop_words_and_drops_operators_and_quotes() -> None:
    assert (
        query_phrase('Seals of Antarctica AND "Weddell sea"') == "seals of antarctica weddell sea"
    )
    assert query_phrase("snow-leopard") == "snow leopard"
    assert query_phrase("") == ""


def test_unshown_lists_the_query_terms_a_hit_does_not_name_in_query_order() -> None:
    tiers = MatchTiers('Chlamydomonas "nitrogen starvation" proteomics', [])
    hit = _rec("Extracellular vesicles in Chlamydomonas", description="A proteomics study.")
    assert tiers.unshown(hit) == ["nitrogen starvation"]
    # Every field the ranking reads counts; "proteomic" does not name "proteomics".
    assert tiers.unshown(_rec("x", subjects=["nitrogen starvation"], description="proteomic")) == [
        "chlamydomonas",
        "proteomics",
    ]
    # Positive control: a hit naming every term (one as a plural) leaves none, and so does
    # an empty query.
    assert tiers.unshown(_rec("Chlamydomonas proteomics under nitrogen starvations")) == []
    assert MatchTiers("", []).unshown(hit) == []


def test_a_hit_without_a_description_is_read_from_its_other_fields_alone() -> None:
    assert _text(_rec("Soil moisture", subjects=["drought"])) == " soil moisture drought "
    # Control: a description is read between the title and the subjects.
    hit = _rec("Soil moisture", description="Sahel plots", subjects=["drought"])
    assert _text(hit) == " soil moisture sahel plots drought "


def test_a_word_with_a_combining_accent_is_one_word_in_either_unicode_form() -> None:
    """A "Müller" written as ``u`` + U+0308 (NFD, as macOS file names and some exports
    write it) is the same word as the precomposed "Müller" (NFC) a query is typed in.
    Read with the accent as a word break, the NFD title was the words "mu" and "ller":
    the query named nothing in it, and "ller" named it as a whole word."""
    nfd = "Müller lab field notes"
    nfc = "Müller lab field notes"
    assert MatchTiers("Müller", []).score(_rec(nfd)) == (0, 1, 1, 1)
    assert MatchTiers("Müller", []).score(_rec(nfc)) == (0, 1, 1, 1)
    assert MatchTiers("ller", []).score(_rec(nfd)) == (0, 0, 0, 0)
    # A mark with no precomposed form (the dot casefolding leaves on Turkish "İ") is part
    # of its word too: "stanbul" is not a word of "İstanbul".
    assert MatchTiers("stanbul", []).score(_rec("İstanbul")) == (0, 0, 0, 0)
    assert MatchTiers("İSTANBUL", []).score(_rec("İstanbul")) == (0, 1, 1, 1)
    # Positive controls: punctuation still breaks words, and the same form still matches.
    assert MatchTiers("Müller", []).score(_rec("(Müller), lab")) == (0, 1, 1, 1)
    assert MatchTiers("lab", []).score(_rec(nfd)) == (0, 1, 1, 1)
    assert query_terms("Müller") == query_terms("Müller") == ["müller"]


def _holding(names: list[str], words: dict[str, set[str]], terms: list[str]) -> list[str]:
    return holding_words(names, lambda n, t: t in words[n], terms, some_words=True)


def test_hits_holding_words_as_rare_keep_their_order() -> None:
    """Rarity was a sum of float logs, so word sets as rare by the documented measure
    did not tie: "x" held by 1 hit and "y" by 10 is as rare as "a" by 2 and "b" by 5,
    but log 1 + log 10 rounds above log 2 + log 5, and the {a, b} hit jumped the {x, y}
    hit listed before it."""
    words = {"xy": {"x", "y"}, "ab": {"a", "b"}, "a0": {"a"}}
    words |= {f"b{i}": {"b"} for i in range(4)} | {f"y{i}": {"y"} for i in range(9)}
    terms = ["x", "y", "a", "b", "z"]
    rest = [n for n in words if n not in ("xy", "ab")]
    assert _holding(["xy", "ab", *rest], words, terms)[:2] == ["xy", "ab"]
    assert _holding(["ab", "xy", *rest], words, terms)[:2] == ["ab", "xy"]
    # Positive control: a rarer pair still comes first, whichever was listed first.
    words["ab"] = {"a", "x2"}
    words["x2"] = {"x2"}  # "x2" held by 2 hits, "a" by 2: rarer than {x, y}
    for order in (["xy", "ab", *rest, "x2"], ["ab", "xy", *rest, "x2"]):
        assert _holding(order, words, [*terms, "x2"])[:2] == ["ab", "xy"]
