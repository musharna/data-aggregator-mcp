"""Croissant export — file-level subset of the Croissant 1.1 metadata format.

This renders the dataset + its FileObjects (the file-level layer) as a
Croissant **1.1**-conformant manifest (it carries the ``conformsTo`` version
marker and dataset-level PROV-O provenance). It does NOT emit RecordSet/Field
structures: those describe tabular column semantics, which require reading file
internals (a later operate-on-data capability). The output is therefore a valid
schema.org Dataset with Croissant FileObject distributions plus dataset-level
provenance, not a RecordSet-complete 1.1 manifest. A file whose source gives no
MIME type or checksum is still listed, without them; the Croissant validator
(mlcroissant) reports such a file as incomplete. Pure transform — never does
I/O (in particular it never calls the async ``citation.render``; it only reuses
an already-populated ``r.citation``).
"""

from __future__ import annotations

import copy
import re
from typing import Any
from urllib.parse import quote

from data_aggregator_mcp.models import Creator, DataResource, Link

# The @context of MLCommons' own Croissant 1.1 examples (mlcommons/croissant
# datasets/1.1/zenodo-head-mri/metadata.json, 2026-10-02), so `conformsTo`,
# `citeAs` and `md5` are the Croissant terms (dct:conformsTo, cr:citeAs, cr:md5)
# rather than schema.org names, and mlcroissant can load the manifest (it reads
# `@language`). tests/test_croissant_observed.py holds the copy it is checked against.
_CONTEXT = {
    "@language": "en",
    "@vocab": "https://schema.org/",
    "citeAs": "cr:citeAs",
    "column": "cr:column",
    "conformsTo": "dct:conformsTo",
    "containedIn": "cr:containedIn",
    "cr": "http://mlcommons.org/croissant/",
    "rai": "http://mlcommons.org/croissant/RAI/",
    "data": {"@id": "cr:data", "@type": "@json"},
    "dataType": {"@id": "cr:dataType", "@type": "@vocab"},
    "dct": "http://purl.org/dc/terms/",
    "examples": {"@id": "cr:examples", "@type": "@json"},
    "extract": "cr:extract",
    "field": "cr:field",
    "fileProperty": "cr:fileProperty",
    "fileObject": "cr:fileObject",
    "fileSet": "cr:fileSet",
    "format": "cr:format",
    "includes": "cr:includes",
    "isLiveDataset": "cr:isLiveDataset",
    "jsonPath": "cr:jsonPath",
    "key": "cr:key",
    "md5": "cr:md5",
    "parentField": "cr:parentField",
    "path": "cr:path",
    "recordSet": "cr:recordSet",
    "references": "cr:references",
    "regex": "cr:regex",
    "repeated": "cr:repeated",
    "replace": "cr:replace",
    "samplingRate": "cr:samplingRate",
    "sc": "https://schema.org/",
    "separator": "cr:separator",
    "source": "cr:source",
    "subField": "cr:subField",
    "transform": "cr:transform",
    "prov": "http://www.w3.org/ns/prov#",
    # odrl prefix reserved for B3's license-compatibility policy (odrl:Offer).
    # B2 emits no odrl: keys; the prefix is declared now so B3 needs no context change.
    "odrl": "http://www.w3.org/ns/odrl/2/",
}

_CONFORMS_TO = "http://mlcommons.org/croissant/1.1"

# FileEntry.checksum is "<algo>:<digest>"; these algos are FileObject properties.
_CHECKSUM_KEYS = ("sha256", "md5")

# Conservative derivation rels: "this entity came FROM that target". Mapping any
# other rel (is_supplement_to/cites/part_of/...) to prov:wasDerivedFrom would
# overstate provenance — the cardinal honesty failure for a provenance feature.
_DERIVATION_RELS = {"is_derived_from", "is_version_of", "is_new_version_of"}

# source string -> human-readable publisher name; raw source used as fallback.
_SOURCE_DISPLAY = {
    "zenodo": "Zenodo",
    "datacite": "DataCite",
    "dryad": "Dryad",
    "geo": "NCBI GEO",
    "sra": "NCBI SRA",
    "pubmed": "PubMed",
    "europepmc": "Europe PMC",
    "dataone": "DataONE",
    "huggingface": "Hugging Face",
    "openalex": "OpenAlex",
}


def _file_id(name: str) -> str:
    """The @id for a file named ``name``: its percent-encoded name.

    A file name is not an IRI (spaces, `#`, `?`); mlcroissant refuses an @id with
    whitespace, which failed the whole manifest. ``/`` is kept (``data/train.parquet``)
    unless the name holds a ``.`` or ``..`` segment or an empty one (``a//b``): those
    resolve away against the manifest's base (``./a.csv`` is ``a.csv``), so such a
    name has its ``/`` and its dot-only segments encoded too. A clean name's @id never
    holds ``%2F`` or ``%2E`` (``quote`` encodes neither ``/`` nor ``.``), so the two
    forms cannot collide. A lone surrogate (from a ``\\ud800`` JSON escape) is encoded
    as its bytes rather than raising.
    """
    iri = quote(name, errors="surrogatepass")
    if "//" in iri or any(segment in (".", "..") for segment in iri.split("/")):
        iri = quote(name, safe="", errors="surrogatepass")
        if iri in (".", ".."):
            iri = "%2E" * len(iri)
    return iri


def _file_ids(names: list[str]) -> list[str]:
    """One distinct @id per file, in order. JSON-LD merges nodes sharing an @id
    (mlcroissant loaded two files named ``a.csv`` as one, dropping a file), and an
    empty @id is the manifest itself. So a file whose @id is empty or already taken
    gets ``#<its 1-based position>`` appended: no :func:`_file_id` holds a ``#``
    (``quote`` encodes it), and positions are distinct."""
    ids: list[str] = []
    seen: set[str] = set()
    for position, name in enumerate(names, 1):
        file_id = _file_id(name)
        if not file_id or file_id in seen:
            file_id = f"{file_id}#{position}"
        seen.add(file_id)
        ids.append(file_id)
    return ids


def _file_object(
    file_id: str,
    name: str,
    url: str | None,
    mime: str | None,
    size: int | None,
    checksum: str | None,
) -> dict[str, Any]:
    obj: dict[str, Any] = {"@type": "cr:FileObject", "@id": file_id, "name": name}
    if url:
        obj["contentUrl"] = url
    if mime:
        obj["encodingFormat"] = mime
    if size is not None:
        obj["contentSize"] = f"{size} B"  # schema.org contentSize is Text
    # The digest is everything after the first colon. An algorithm with no digest
    # ("md5:") is no checksum: md5 "" would claim the file's digest is the empty string.
    algo, _, digest = (checksum or "").partition(":")
    if algo in _CHECKSUM_KEYS and digest:
        obj[algo] = digest
    return obj


def _agent(creator: Creator) -> dict[str, Any]:
    """A PROV agent (Person) for ``prov:wasAttributedTo``. Adds an ``@id`` ORCID
    URL only when the creator carries an ORCID (already-validated bare form)."""
    person: dict[str, Any] = {"@type": "Person"}
    if creator.orcid:
        person["@id"] = f"https://orcid.org/{creator.orcid}"
    person["name"] = creator.name
    return person


# What an IRI may not hold (RFC 3987: controls, space, "<>\"{}|\\^`"), plus any Unicode
# whitespace: mlcroissant refuses an @id with whitespace and fails the whole manifest,
# a JSON-LD processor drops the triple, and pyld writes "<" or ">" into N-Quads as is,
# which an RDF parser refuses. Each such character is percent-encoded; the rest of
# the identifier (non-ASCII letters, "%", a URL's own "?" and "#") is kept.
_NOT_IRI = re.compile(r'[\s\x00-\x1f\x7f"<>\\^`{|}]')
# In a doi.org URL a "#" or "?" in the DOI would start a fragment or a query, naming
# ANOTHER DOI (as `_http.doi_path` says for requests); "(", ")", ";" and ":" are legal
# IRI characters and kept, so a common DOI's URL is the one everyone else writes.
_NOT_DOI_PATH = re.compile(r'[\s\x00-\x1f\x7f"<>\\^`{|}#?]')


def _encode(pattern: re.Pattern[str], text: str) -> str:
    # Neither pattern matches "/" or a surrogate, so quote's defaults encode each match.
    return pattern.sub(lambda m: quote(m.group()), text)


def _doi_url(doi: str) -> str:
    """The doi.org URL of ``doi``: an IRI that names that DOI and no other."""
    return f"https://doi.org/{_encode(_NOT_DOI_PATH, doi)}"


def _target_id(target_id: str) -> str:
    """Resolve a link target to an @id. A DOI (``10.…``) gets the doi.org
    prefix; ANY OTHER identifier (a URL, a bare accession like ``GSE12345``, a
    PMID, …) is emitted verbatim — fabricating a ``doi.org`` URL for a non-DOI
    would assert a false DOI, the cardinal provenance-honesty failure for a
    provenance feature. Either way a character an IRI may not hold is
    percent-encoded (see ``_NOT_IRI``)."""
    if target_id.startswith("10."):  # DOI
        return _doi_url(target_id)
    return _encode(_NOT_IRI, target_id)


def _derived_from(links: list[Link]) -> list[dict[str, str]]:
    """``prov:wasDerivedFrom`` entries from the conservative derivation rels
    only (see ``_DERIVATION_RELS``). Returns [] when no derivation link exists."""
    return [{"@id": _target_id(lnk.target_id)} for lnk in links if lnk.rel in _DERIVATION_RELS]


def render(r: DataResource) -> dict[str, Any]:
    """Render ``r`` as a file-level Croissant 1.1 JSON-LD object."""
    out: dict[str, Any] = {
        # A copy: the manifest is the caller's to extend, and a shared dict would
        # carry one caller's change into every manifest rendered after it.
        "@context": copy.deepcopy(_CONTEXT),
        "@type": "Dataset",
        "conformsTo": _CONFORMS_TO,
        "name": r.title,
    }
    if r.description:
        out["description"] = r.description
    if r.doi:
        out["identifier"] = _doi_url(r.doi)
    if r.subjects:
        out["keywords"] = list(r.subjects)
    if r.license:
        out["license"] = r.license
        # B2: a license POINTER only — no fabricated odrl:Offer/permissions.
        # B3 (license-compatibility) upgrades this to a full odrl:Offer policy.
        out["usageInfo"] = r.license
    if r.year:
        out["datePublished"] = str(r.year)
    if r.last_updated:
        out["dateModified"] = r.last_updated
    named = [c for c in r.creators if c.name and c.name.strip()]
    if named:
        out["creator"] = [{"@type": "Person", "name": c.name} for c in named]
        out["prov:wasAttributedTo"] = [_agent(c) for c in named]
    derived = _derived_from(r.links)
    if derived:
        out["prov:wasDerivedFrom"] = derived
    out["publisher"] = {
        "@type": "Organization",
        "name": _SOURCE_DISPLAY.get(r.source, r.source),
    }
    # citeAs reuses an already-populated bibtex citation only (pure transform —
    # never renders one here); a CSL-text citation is not a citeAs and is omitted.
    if r.citation and r.citation.startswith("@"):
        out["citeAs"] = r.citation
    out["distribution"] = [
        _file_object(file_id, f.name, f.url, f.mime, f.size, f.checksum)
        for file_id, f in zip(_file_ids([f.name for f in r.files]), r.files, strict=True)
    ]
    return out
