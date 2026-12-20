"""The wire contract — every source normalizes into DataResource."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    field_serializer,
)

# ASCII digits only: ``\d`` also matches other scripts' digits, which no iD holds.
_ORCID_RE = re.compile(r"^[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]\Z")


def _orcid(value: str | None) -> str | None:
    """Normalize an ORCID to its bare, canonical iD form, or None if
    absent/malformed. Uppercases the checksum char so a lowercase ``x`` is
    accepted and returned canonically.
    """
    if not value:
        return None
    bare = value.rpartition("/")[2].strip().upper()
    return bare if _ORCID_RE.match(bare) else None


def _rel(s: str) -> str:
    """Snake-case a DataCite/Zenodo relation type, e.g. IsSupplementTo →
    is_supplement_to, isPartOf → is_part_of."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", s).lower()


class Creator(BaseModel):
    name: str
    orcid: str | None = None


class FundingRef(BaseModel):
    funder: str
    award: str | None = None


class FileEntry(BaseModel):
    name: str
    size: int | None = None
    mime: str | None = None
    url: str | None = None
    checksum: str | None = None  # "<algo>:<hex>", e.g. "md5:abc123"
    source: str | None = None  # provenance label, e.g. "europepmc" | "unpaywall"


class Link(BaseModel):
    rel: str  # e.g. is_supplement_to, part_of, described_in
    target_id: str


class Mirror(BaseModel):
    """A same-dataset copy folded into this record by content dedup (resolve the
    mirror's id to reach the original deposit). Only populated when a search ran
    with the opt-in ``collapse_mirrors`` flag."""

    source: str
    id: str
    doi: str | None = None


class Taxon(BaseModel):
    taxid: int
    name: str  # canonical NCBI ScientificName


class Metrics(BaseModel):
    """Usage/impact signals, each a separate axis — NO blended score. All
    nullable: a source that does not expose an axis leaves it None."""

    citations: int | None = None
    views: int | None = None
    downloads: int | None = None
    likes: int | None = None


class TrustSignals(BaseModel):
    """Integrity/provenance signals attached on resolve(trust=True). All nullable:
    None = not checked or not determinable (e.g. a DOI Crossref doesn't register) —
    NEVER a negative claim. A *found* Crossref work yields definitive booleans."""

    retracted: bool | None = (
        None  # True = a Crossref retraction is on record; None = unchecked / not a Crossref work
    )
    retraction_doi: str | None = None  # DOI of the retraction notice, when retracted
    concern: bool | None = (
        None  # True = an expression-of-concern is on record (weaker integrity flag)
    )


class FairAssessment(BaseModel):
    """FAIRness assessment attached on resolve(fair=True). PURE-function output:
    a 0–100 overall score plus 0–100 per-dimension sub-scores, grounded in the
    machine-evaluable subset of the RDA FAIR Data Maturity Model. ``assessed`` is
    the count of indicators actually evaluated (transparency — we never score what
    the metadata can't show). ``gaps`` are failed-indicator reasons, each naming its
    RDA indicator id and framed as a metadata-exposure gap, not a value judgement."""

    score: int  # 0–100 overall = round(mean of the 4 dimension scores)
    findable: int  # 0–100
    accessible: int  # 0–100
    interoperable: int  # 0–100
    reusable: int  # 0–100
    assessed: int  # number of indicators evaluated
    gaps: list[str] = Field(default_factory=list)


class LicenseVerdict(BaseModel):
    """Licence-compatibility advisory attached on resolve(use=<intent>). PURE-function
    output: an ALLOW / REVIEW / DENY verdict for an intended use of the resolved record,
    computed from a bundled licence matrix (choosealicense.com flag vocabulary) keyed on
    the normalized SPDX id. ``spdx_id`` is None exactly when the licence was unrecognized
    or absent (→ REVIEW, never a fabricated ALLOW/DENY). ``reason`` names the governing
    clause; ``disclaimer`` states this is a metadata-derived advisory, not legal advice."""

    use: str  # the intended-use intent checked (commercial/redistribute/modify/ml-training)
    verdict: Literal["ALLOW", "REVIEW", "DENY"]
    spdx_id: str | None  # canonical SPDX id of the matched licence; None if unrecognized/absent
    license_raw: str | None  # the input licence string, verbatim
    reason: str  # human-readable, names the governing clause / why REVIEW
    disclaimer: str  # constant not-legal-advice advisory


class DataResource(BaseModel):
    id: str  # source-prefixed canonical id, e.g. "zenodo:123"
    source: str
    kind: str  # dataset | sequencing_run | study | publication | software | other
    title: str
    creators: list[Creator] = Field(default_factory=list)
    funding: list[FundingRef] = Field(default_factory=list)
    year: int | None = None
    description: str | None = None
    # How the samples and data were made, as the source states it (PRIDE's sample and
    # data protocols); on resolve, for sources that publish it apart from the abstract.
    methods: str | None = None
    doi: str | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)  # cross-ids: pmid/pmcid/doi
    accessions: list[str] = Field(default_factory=list)
    organism: list[str] = Field(default_factory=list)
    taxa: list[Taxon] = Field(default_factory=list)
    subjects: list[str] = Field(default_factory=list)
    license: str | None = None
    access: str | None = None  # open | embargoed | restricted | closed | unknown
    files: list[FileEntry] = Field(default_factory=list)
    links: list[Link] = Field(default_factory=list)
    citation: str | None = None  # rendered on resolve when cite= is requested
    metrics: Metrics | None = None  # usage/impact signals, source-dependent
    trust: TrustSignals | None = None  # integrity signals (retraction), on resolve(trust=True)
    fair: FairAssessment | None = None  # RDA-grounded FAIRness score, on resolve(fair=True)
    license_compat: LicenseVerdict | None = (
        None  # licence-compatibility preflight, on resolve(use=<intent>)
    )
    is_latest: bool | None = None  # None = no version info in links[]
    superseded_by: str | None = None  # id of the newer version, when known
    last_updated: str | None = None  # source's modified/updated timestamp (ISO 8601)
    croissant: dict[str, Any] | None = (
        None  # file-level Croissant export, on resolve(format=croissant)
    )
    ro_crate: dict[str, Any] | None = None  # RO-Crate export, on resolve(format=ro-crate)
    provenance: dict[str, Any] | None = (
        None  # RO-Crate provenance dossier, on resolve(format=provenance)
    )
    access_modes: list[str] = Field(default_factory=list)  # best-effort: fetch + operate modes
    mirrors: list[Mirror] = Field(
        default_factory=list
    )  # same-dataset copies folded by opt-in search collapse_mirrors; empty otherwise
    # {stage: message} for an enrichment step that failed on this record (e.g. taxonomy
    # during an NCBI rate limit); the rest of the record is complete. Empty = none failed.
    errors: dict[str, str] = Field(default_factory=dict)
    # {field: note} for a list field this record holds only part of, or none of, for a
    # stated reason that is not a failure (a cap, a host that withdrew the files — so
    # unlike errors it does not keep the record out of the cache), e.g.
    # {"links": "first 100 of 891 SRA runs; ..."}. Empty = every list is complete.
    truncated: dict[str, str] = Field(default_factory=dict)
    # On a search hit from a source that matches only records holding every query word:
    # the query words this hit's title, description, subjects and organism do not show.
    # The source matched them in text the hit leaves out (a protocol, a field past the
    # cut) or through its own synonyms; resolve shows what it holds. OmicsDI's
    # PXD055071 showed only "nutrient stress" while its protocol held "nitrogen
    # depletion", and agents shown it in both R5 runs left it out (2026-10-06).
    unshown_terms: list[str] = Field(default_factory=list)
    # On a search hit: the id of another copy of the same deposit (same DOI, accession or
    # concept) that names more of the search than this one. A deposit ranks by its best
    # copy, and the copy shown is the most fetchable; resolve the named one to see what
    # matched. DataONE's
    # copy of a Dryad deposit has no description, and topped "transcriptome" in Orobanche
    # aegyptiaca on its DataCite twin's species list with nothing to say so (2026-10-12).
    ranked_by_copy: str | None = None
    # On a search hit: the file manifest ``compact`` took off the page. A private
    # attribute, so it is never serialized and the page stays the size it was; it is
    # there so an assessment made from the hit (the search provenance crate's FAIR
    # score) reads the files resolve reads. Read it through ``file_manifest``.
    _dropped_files: tuple[FileEntry, ...] = PrivateAttr(default=())


class TaxonAlternative(BaseModel):
    """Another taxon the organism name matched, not chosen."""

    taxid: int
    name: str  # its scientific name


class TaxonExpansion(BaseModel):
    """Echo of taxon-synonym expansion that fired for a search (transparency)."""

    input: str  # the organism param as given
    taxid: int
    canonical_name: str
    synonyms: list[str]  # names added to the query (excludes the canonical name)
    # The other taxa the name matched ("Drosophila" is also a fungus genus). The chosen
    # one is the taxon whose scientific name the input is, else the one with the most
    # nucleotide records; pass one of these taxa's names instead to search for it.
    alternatives: list[TaxonAlternative] = Field(default_factory=list)


class MeshExpansion(BaseModel):
    """Echo of MeSH-synonym expansion that fired for a search (transparency)."""

    input: str  # the disease param as given
    mesh_ui: str  # e.g. "D001943"
    canonical_name: str
    synonyms: list[str]  # entry terms added to the query (excludes the canonical name)


class TermAlternative(BaseModel):
    """Another ontology term the param matched, not chosen."""

    id: str  # e.g. "UBERON:0002097"
    label: str


class TissueExpansion(BaseModel):
    """Echo of UBERON tissue-synonym expansion that fired for a search (transparency)."""

    input: str  # the tissue param as given
    uberon_id: str  # e.g. "UBERON:0002107"
    canonical_name: str
    synonyms: list[str]  # entry synonyms added to the query (excludes the canonical label)
    # The other terms the param is the label or a synonym of ("skin" is also a synonym
    # of "skin of body"); the chosen one's label is the param if any is, else it is
    # the term OLS ranks first. Pass one of these labels instead to search for it.
    alternatives: list[TermAlternative] = Field(default_factory=list)


class ChemicalExpansion(BaseModel):
    """Echo of ChEBI chemical-synonym expansion that fired for a search (transparency)."""

    input: str  # the chemical param as given
    chebi_id: str  # e.g. "CHEBI:27732"
    canonical_name: str
    synonyms: list[str]  # entry synonyms added to the query (excludes the canonical label)
    # The other terms the param is the label or a synonym of ("skin" is also a synonym
    # of "skin of body"); the chosen one's label is the param if any is, else it is
    # the term OLS ranks first. Pass one of these labels instead to search for it.
    alternatives: list[TermAlternative] = Field(default_factory=list)


class AssayExpansion(BaseModel):
    """Echo of EDAM assay-synonym expansion that fired for a search (transparency)."""

    input: str  # the assay param as given
    edam_id: str  # e.g. "EDAM:topic_3169"
    canonical_name: str
    synonyms: list[str]  # entry synonyms added to the query (excludes the canonical label)


class UnresolvedEntity(BaseModel):
    """Echo of an ontology-typed search param that was supplied but matched NO term,
    so the query ran WITHOUT that expansion.

    Distinct from ``SearchResult.errors``: an entry there means the ontology LOOKUP
    FAILED (HTTP/parse) and the two are mutually exclusive per field. An entry here
    means the lookup SUCCEEDED and legitimately returned no match — the common case
    for a common name the registry does not index (NCBI Taxonomy has no ``yeast``,
    ``oak`` or ``cedar``; UBERON has no bare ``root``).

    Without this echo the response for a silently-dropped param is byte-identical to
    one where the param was never passed, so the caller cannot tell that the filter
    they asked for was not applied.
    """

    field: str  # organism | disease | tissue | chemical | assay
    input: str  # the value the caller supplied, verbatim
    ontology: str  # the registry consulted, e.g. "NCBI Taxonomy"
    note: str  # human-readable consequence


class QueryUnderstanding(BaseModel):
    """Echo of the LLM query-understanding rewrite that fired (transparency, A2.P1).

    The LLM proposes; explicit caller params win; the ontology resolvers then VALIDATE the
    proposed entities. ``applied`` lists the fields the caller left None that were FED into
    this search as parameters — for ontology entities (organism/disease/tissue/chemical/
    assay) this means "passed to the resolver", NOT "resolved": whether it actually expanded
    is shown by the corresponding ``*_expansion`` echo (None there ⇒ the entity did not
    resolve, and was never silently treated as a match). ``overridden`` lists fields the LLM
    proposed but the caller had set explicitly (so the LLM's value was ignored).
    """

    input: str  # the raw query as given
    keyword_core: str | None  # the rewritten keyword query actually used, or None if unchanged
    extracted: dict[str, Any] = Field(default_factory=dict)  # full non-null LLM interpretation
    applied: dict[str, Any] = Field(
        default_factory=dict
    )  # fields fed as params (resolution: see *_expansion)
    overridden: list[str] = Field(default_factory=list)  # fields the explicit caller param won
    confidence: float | None = (
        None  # advisory, UNCALIBRATED LLM self-confidence in [0,1]; None if absent
    )


class QueryExpansion(BaseModel):
    """Transparency echo of A2.P2 multi-query recall expansion (search multi_query=true).

    When enabled and an LLM endpoint is configured, the LLM generates deliberately-diverse
    reformulations of the query; each variant is fanned out across all sources, and the
    deduped union is re-ranked against the ORIGINAL query. ``variants`` lists the RAW variants
    actually fanned out, the original query first. Each variant received the same ontology
    expansion (shown by the ``*_expansion`` echoes); results are the deduped union re-ranked
    against ``input``.
    """

    input: str  # the original user query (the re-rank anchor + variant 0)
    variants: list[str]  # the raw variants fanned out, original first


class JoinHint(BaseModel):
    """One evidence-backed cross-resource relationship hint (B9 `relate`). Metadata-level
    only — names a shared value/relation; never an executed join."""

    kind: Literal["shared_accession", "shared_identifier", "explicit_link", "version_lineage"]
    resources: list[str]  # >=2 distinct input resource ids this hint connects
    key: str  # the shared value or relation (the accession, the doi/pmid, the link rel)
    evidence: str  # what was matched and where
    suggestion: str  # human/agent-readable HINT; never an executed action


class RelateResult(BaseModel):
    """Result of `relate(ids)` — metadata-level join/harmonization hints across a resource
    set. `note` is set (and `hints` empty) when nothing structural was found, distinguishing
    'looked and found nothing' from an error."""

    input_ids: list[str]
    resolved: list[str]  # canonical ids that resolved successfully
    hints: list[JoinHint] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)  # input id -> resolve-failure reason
    note: str | None = None


class SearchResult(BaseModel):
    query: str
    total: int
    count: int
    results: list[DataResource] = Field(default_factory=list)
    errors: dict[str, str] = Field(default_factory=dict)  # {source: message}
    next_cursor: str | None = None
    taxon_expansion: TaxonExpansion | None = None
    mesh_expansion: MeshExpansion | None = None
    tissue_expansion: TissueExpansion | None = None
    chemical_expansion: ChemicalExpansion | None = None
    assay_expansion: AssayExpansion | None = None
    unresolved: list[UnresolvedEntity] = Field(
        default_factory=list
    )  # ontology params supplied but matched nothing (query ran WITHOUT that expansion)
    query_understanding: QueryUnderstanding | None = (
        None  # LLM rewrite echo (search understand=true)
    )
    query_expansion: QueryExpansion | None = (
        None  # multi-query variant echo (search multi_query=true)
    )
    provenance_crate: dict[str, Any] | None = (
        None  # whole-search RO-Crate 1.1 Run Crate, populated only on search(provenance=true)
    )

    @field_serializer("results", mode="wrap")
    def _dense_results(
        self, results: list[DataResource], handler: SerializerFunctionWrapHandler
    ) -> Any:
        return dense(handler(results))


def dense(value: Any) -> Any:
    """``value`` without the null, ``[]`` and ``{}`` entries of its dicts, at any depth.
    The form a search hit is sent in: a hit with no data took 500 characters of empty
    fields, 27% of a real page, so a 50-hit search returned 34 (R4 re-run, 2026-10-06).
    A field left out reads back as its default."""
    if isinstance(value, dict):
        kept = {k: dense(v) for k, v in value.items()}
        return {k: v for k, v in kept.items() if v is not None and v != [] and v != {}}
    if isinstance(value, list):
        return [dense(v) for v in value]
    return value


class FetchResult(BaseModel):
    paths: list[str] = Field(default_factory=list)
    bytes: int = 0
    skipped: list[str] = Field(default_factory=list)
    resumed: list[str] = Field(default_factory=list)
    #: Files whose record DECLARED a checksum we could not compute — an algorithm hashlib
    #: does not provide, such as DANDI's ``dandi-etag``. They were downloaded and are
    #: listed in ``paths``; they were simply never verified against the declared digest.
    #:
    #: Without this the caller cannot tell "declared a checksum we honoured" from
    #: "declared one we silently ignored", because both complete identically — and a
    #: record showing a checksum reasonably reads as a verified download. Files whose
    #: record declares NO checksum are deliberately absent here: that is visible from
    #: ``files[].checksum`` already, and listing every one of them would bury the case
    #: that actually misleads.
    unverified: list[str] = Field(default_factory=list)


SEARCH_DESC_LIMIT = 500

# How many items of each list a search hit keeps. Uncapped, one GBIF hit carried 400k
# characters of links, and a page holding it never reached the agent (the 2026-10-05
# head-to-head). A cut list is named in ``truncated``; resolve returns the whole record.
SEARCH_LIST_LIMITS = {
    "creators": 3,
    "funding": 3,
    "accessions": 10,
    "organism": 3,
    "taxa": 3,
    "subjects": 5,
    "links": 5,
    "mirrors": 5,
}


def compact(r: DataResource) -> DataResource:
    """Search-result form of a resource: drop the file manifest and methods, truncate the
    description and cap each list (``SEARCH_LIST_LIMITS``), naming every cut list in
    ``truncated``. Token-budget rule — callers pull the full record and ``files[]`` via
    ``resolve``. Idempotent, so a hit enriched after compaction can be compacted again.
    Returns a copy; the input is not mutated.
    """
    desc = r.description[:SEARCH_DESC_LIMIT] if r.description else None
    update: dict[str, Any] = {"files": [], "methods": None, "description": desc}
    truncated = dict(r.truncated)
    for field, limit in SEARCH_LIST_LIMITS.items():
        items = getattr(r, field)
        if len(items) > limit:
            update[field] = items[:limit]
            note = f"first {limit} of {len(items)} in this search hit; resolve for all"
            truncated[field] = f"{note} ({truncated[field]})" if field in truncated else note
    if truncated != r.truncated:
        update["truncated"] = truncated
    hit = r.model_copy(update=update)
    if r.files:
        hit._dropped_files = tuple(r.files)
    return hit


def file_manifest(r: DataResource) -> list[FileEntry]:
    """The record's file manifest: ``files[]``, or on a search hit the manifest
    ``compact`` dropped from the page (kept off the wire, see ``DataResource``)."""
    return list(r.files or r._dropped_files)


_ACCESS_ALIASES = {
    "open": "open",
    "embargo": "embargoed",
    "embargoed": "embargoed",
    "restricted": "restricted",
    "closed": "closed",
}


def normalize_access(raw: str | None) -> str | None:
    """Map a source access token to the normalized vocabulary
    {open, embargoed, restricted, closed}; 'unknown' for an unrecognized
    non-empty value; None when absent. Case-insensitive."""
    if not raw or not str(raw).strip():
        return None
    return _ACCESS_ALIASES.get(str(raw).strip().lower(), "unknown")


def local_id(resource_id: str, prefix: str, *, strip: bool = False, upper: bool = False) -> str:
    """Extract the accession from a ``prefix:accession`` resource id.

    Returns the part after the first colon when ``resource_id`` starts with ``prefix:``,
    else ``resource_id`` unchanged (adapters always receive their own correctly-prefixed
    id from the router, so the passthrough is just defensive). ``strip`` trims surrounding
    whitespace; ``upper`` uppercases (e.g. PDB / UniProt accessions). Consolidates the
    id-strip idiom that had drifted across ~14 adapters."""
    out = resource_id.split(":", 1)[1] if resource_id.startswith(f"{prefix}:") else resource_id
    if strip:
        out = out.strip()
    return out.upper() if upper else out


def year_from(*vals: str | None) -> int | None:
    """First 4-digit leading year among a series of date-ish strings, or None. Shared by
    adapters whose upstreams return ISO-ish date strings (dataone/gbif/datagov/nasacmr).
    ``isdecimal``, not ``isdigit``: the digits ``int`` reads (``isdigit`` also holds for
    superscripts, which ``int`` refuses). Year ``0000`` is the JDBC/MySQL zero date
    ("0000-00-00"), a placeholder for "no date", not a year: it yields no year, and the
    next value is consulted."""
    for v in vals:
        if v and isinstance(v, str) and len(v) >= 4 and v[:4].isdecimal() and int(v[:4]):
            return int(v[:4])
    return None


# A tag opens with a letter, "/", "!" or "?" after the "<", as in HTML: "<10 µM and >5"
# holds no tag. Its body holds no "<", so a scan stops at the next one and the match is
# linear; with "[^>]+", every "<" scanned to the end of a text that never closed it.
_HTML_TAG_RE = re.compile(r"<[A-Za-z/!?][^<>]*>")
_WHITESPACE_RE = re.compile(r"\s+")


def strip_html(text: str | None) -> str | None:
    """Reduce an HTML/markup fragment to collapsed plain text (or None). Bounded regex,
    no nested quantifiers — safe on the short description strings adapters pass."""
    if not text:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", _HTML_TAG_RE.sub(" ", text)).strip()
    return cleaned or None


# links[].rel values that say "a NEWER version of me exists" (I am superseded).
_SUPERSEDED_BY_RELS = {"is_previous_version_of", "is_obsoleted_by"}


def derive_version_status(links: list[Link]) -> tuple[bool | None, str | None]:
    """Infer (is_latest, superseded_by) from version relations in links[].

    Links can prove a record is SUPERSEDED (a newer version is named), never that it
    is the LATEST: "latest" is a claim that no newer version exists, which only the
    owner of the whole version set can make (e.g. Zenodo's ``relations.version[].is_last``,
    set by the adapter). A relation to an older version or to the concept
    (is_new_version_of / obsoletes / has_version / is_version_of) is carried by middle
    versions too — Zenodo and Mendeley attach IsVersionOf to EVERY version — so it is
    not evidence of being latest. Returns (None, None) when links name no newer version."""
    for lnk in links:
        if lnk.rel in _SUPERSEDED_BY_RELS:
            return False, lnk.target_id
    return None, None


_TABULAR_EXTS = (".parquet", ".pq", ".csv", ".tsv")


def derive_access_modes(files: list[FileEntry], *, operate: bool, fetchable: bool) -> list[str]:
    """Best-effort Tier-1 capability claim for a resolved record.

    Nothing when the fetch gate refuses the record (``fetchable`` False: fetch and
    operate would both fail); else ``fetch`` when any file has a download url; the operate modes
    (schema/preview/head/sql) when a tabular file is present AND the [operate]
    extra is installed. Format-dependent modes are *claims* — operate verifies
    them per-file and fails loud if the claim does not hold.
    """
    has_url = any(f.url for f in files)
    if not fetchable or not has_url:
        return []
    modes = ["fetch"]
    if operate and any(f.name.lower().endswith(_TABULAR_EXTS) for f in files if f.url):
        modes += ["schema", "preview", "head", "sql"]
    return modes
