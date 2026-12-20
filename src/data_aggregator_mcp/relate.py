"""B9 `relate` — pure, deterministic cross-resource join/harmonization hint detection.

`detect(resources)` reasons over the NORMALIZED metadata of already-resolved
DataResources and returns evidence-backed JoinHints for four strong structural signals.
NO network, NO file I/O, NO executed joins — it names a shared value and stops (the
HINTS-only boundary). The handler (`router.relate`) does the resolve fan-out.

Matching is exact-string on `_norm`-canonicalized ids. `_norm` folds DOI resolver/
scheme forms (``https://doi.org/10.x``, ``doi:10.x``, ``info:doi/10.x``, bare ``10.x``)
together, so a DOI matches across representations. A `superseded_by` cycle (contradictory upstream
metadata) is detected and reported as a contradiction rather than an asserted order.

A target id given only as a source-specific *record* URL (e.g.
``https://zenodo.org/records/2`` instead of ``zenodo:2`` or its DOI) is mapped to the
owning resource via ``_url_to_id`` — a deterministic per-source landing-page WHITELIST
(``_URL_ID_RULES``). A URL from a source not in the whitelist still passes through
unmatched: a miss is a best-effort false negative, never a wrong hint.
"""

from __future__ import annotations

import re

from data_aggregator_mcp.models import DataResource, JoinHint

# DOI resolver / scheme forms that all denote the same DOI. Stripped (after
# lower-casing) so a bare DOI, a `doi:`-scheme DOI, and a resolver-URL DOI compare
# equal. No source uses `doi:` as an id prefix (ids are `<source>:<localpart>`, e.g.
# `zenodo:2`, `datacite:10.x`), so this never collides with ids or accessions.
_DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi.org/",
    "dx.doi.org/",
    "doi:",
    "info:doi/",  # the RFC 4452 URI form, which router.resolve also accepts
)


def _norm(value: str | None) -> str | None:
    """Case-insensitive, stripped, DOI-canonicalized key for exact-match comparison;
    None if empty. DOI resolver/scheme prefixes are removed so the same DOI matches
    across its bare / `doi:` / `https://doi.org/` representations, including the
    `doi: 10.x` that PubMed citations write (the space after the prefix is stripped)."""
    if not value:
        return None
    s = value.strip().lower()
    for prefix in _DOI_PREFIXES:
        if s.startswith(prefix):
            s = s[len(prefix) :].strip()
            break
    return s or None


# Deterministic landing-page-URL -> `<source>:<localpart>` rules. A WHITELIST (never a
# regex-all): each pattern is anchored, bounded, and maps to a confirmed id scheme, so a
# target id given only as a record URL (e.g. ``https://zenodo.org/records/2``) resolves to
# the owning resource id (``zenodo:2``). Unknown URLs pass through unchanged (a miss stays a
# best-effort false negative, never a wrong hint). DOI resolver URLs are intentionally absent
# here — ``_norm`` already canonicalizes those.
_URL_ID_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:https?://)?(?:www\.)?zenodo\.org/records?/(\d+)"), "zenodo:{0}"),
    # PubMed's own form, and the NCBI form it still answers with a redirect.
    (
        re.compile(
            r"^(?:https?://)?(?:pubmed\.ncbi\.nlm\.nih\.gov|(?:www\.)?ncbi\.nlm\.nih\.gov/pubmed)/(\d+)"
        ),
        "pubmed:{0}",
    ),
    (
        re.compile(
            r"^(?:https?://)?(?:www\.)?ncbi\.nlm\.nih\.gov/geo/query/acc\.cgi\?acc=([A-Za-z0-9]+)"
        ),
        "geo:{0}",
    ),
    (
        re.compile(r"^(?:https?://)?(?:www\.)?ncbi\.nlm\.nih\.gov/bioproject/([A-Za-z0-9]+)"),
        "bioproject:{0}",
    ),
    (re.compile(r"^(?:https?://)?(?:www\.)?ncbi\.nlm\.nih\.gov/sra/([A-Za-z0-9]+)"), "sra:{0}"),
    (re.compile(r"^(?:https?://)?(?:www\.)?ebi\.ac\.uk/gwas/studies/([A-Za-z0-9]+)"), "gwas:{0}"),
    (re.compile(r"^(?:https?://)?(?:www\.)?openml\.org/d/(\d+)"), "openml:{0}"),
    # Where /d/<id> redirects: a search page whose `type=data` and `id` parameters may come
    # in any order (`type=task&id=…` is a task, not a dataset, so `type=data` is required).
    (
        re.compile(
            r"^(?:https?://)?(?:www\.)?openml\.org/search\?(?=(?:[^#&]*&)*type=data(?:[&#]|$))"
            r"(?:[^#&]*&)*id=(\d+)(?:[&#]|$)"
        ),
        "openml:{0}",
    ),
    # A four-character PDB id; an entry cited before release is under `unreleased/`.
    (
        re.compile(
            r"^(?:https?://)?(?:www\.)?rcsb\.org/structure/(?:unreleased/)?(\d[A-Za-z0-9]{3})(?![A-Za-z0-9])"
        ),
        "pdb:{0}",
    ),
    (re.compile(r"^(?:https?://)?(?:www\.)?dandiarchive\.org/dandiset/(\d+)"), "dandi:{0}"),
    (re.compile(r"^(?:https?://)?huggingface\.co/datasets/([^/\s?#]+)/([^/\s?#]+)"), "hf:{0}/{1}"),
    # Dryad's landing page names the deposit by its DOI, which joins it as a DOI does.
    # `stash/dataset/` and `resource/` are the older forms it redirects to, and the DOI's
    # slash may come encoded (`doi:10.5061%2Fdryad.x`, live 2026-10-17).
    (
        re.compile(
            r"^(?:https?://)?(?:www\.)?datadryad\.org/(?:stash/dataset|dataset|resource)/doi:"
            r"(10\.\d{4,9})(?:/|%2[Ff])([^\s?#]+)"
        ),
        "{0}/{1}",
    ),
)


# A URL's scheme and host (everything before the path, query or fragment). RFC 3986 makes
# both case-insensitive, so `HTTPS://Zenodo.org/records/2` is the page the rules name; the
# path is case-sensitive and keeps its case.
_SCHEME_AND_HOST = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://)?[^/?#]*")


def _url_to_id(value: str | None) -> str | None:
    """Canonicalize a known source landing-page URL to its ``<source>:<localpart>`` id, or
    to the DOI a page names its record by. The scheme and host match in any case. Non-URL
    values and unrecognized URLs are returned unchanged."""
    if not value:
        return value
    s = _SCHEME_AND_HOST.sub(lambda m: m.group(0).lower(), value.strip(), count=1)
    for pattern, template in _URL_ID_RULES:
        m = pattern.match(s)
        if m:
            return template.format(*m.groups())
    return value


def detect(resources: list[DataResource]) -> list[JoinHint]:
    """All hints across `resources`. Order: accession, identifier, link, lineage."""
    hints: list[JoinHint] = []
    hints.extend(_shared_accession(resources))
    hints.extend(_shared_identifier(resources))
    hints.extend(_explicit_link(resources))
    hints.extend(_version_lineage(resources))
    return hints


# The `identifiers` schemes that name a work (a paper or a deposit), so that two
# resources sharing one are the same work or a paper-data pair. Values are compared
# within a scheme only: PubMed 9606 and NCBI taxon 9606 are different things. Other
# `identifiers` entries are not work ids: UniProt's `taxid` and `gene` are shared by
# every protein of a species or gene, and BioStudies' cross-reference accessions are
# also in `accessions`, which the accession detector joins on.
_WORK_ID_SCHEMES = ("doi", "pmid", "pmcid")


def _shared_identifier(resources: list[DataResource]) -> list[JoinHint]:
    by_id: dict[tuple[str, str], list[str]] = {}
    display: dict[tuple[str, str], str] = {}
    for r in resources:
        # A list in a fixed order (the `doi` field, then each scheme), not a set: the
        # order of the hints and the form each key is shown in must not depend on
        # PYTHONHASHSEED. A value given twice is counted once by the `ids` check below.
        given = [("doi", r.doi), *((s, r.identifiers.get(s)) for s in _WORK_ID_SCHEMES)]
        for scheme, v in [(s, v) for s, v in given if v]:
            n = _norm(v)
            if not n:
                continue
            display.setdefault((scheme, n), v)
            ids = by_id.setdefault((scheme, n), [])
            if r.id not in ids:  # one resource counts once per value -> no self-hint
                ids.append(r.id)
    hints: list[JoinHint] = []
    for (scheme, n), ids in by_id.items():
        if len(ids) >= 2:
            shown = display[(scheme, n)]
            hints.append(
                JoinHint(
                    kind="shared_identifier",
                    resources=ids,
                    key=shown,
                    evidence=f"{scheme} {shown!r} shared by {len(ids)} resources",
                    suggestion=f"same work or paper-data link via {scheme} {shown}",
                )
            )
    return hints


def _shared_accession(resources: list[DataResource]) -> list[JoinHint]:
    by_acc: dict[str, list[str]] = {}
    display: dict[str, str] = {}
    for r in resources:
        for acc in r.accessions:
            n = _norm(acc)
            if not n:
                continue
            display.setdefault(n, acc)
            ids = by_acc.setdefault(n, [])
            if r.id not in ids:
                ids.append(r.id)
    hints: list[JoinHint] = []
    for n, ids in by_acc.items():
        if len(ids) >= 2:
            hints.append(
                JoinHint(
                    kind="shared_accession",
                    resources=ids,
                    key=display[n],
                    evidence=f"accession {display[n]!r} present on {len(ids)} resources",
                    suggestion=f"joinable on accession {display[n]}",
                )
            )
    return hints


def _own_addresses(r: DataResource) -> set[str]:
    """What names `r` itself: its id and its DOI, normalized. A link or successor naming
    one of these is a self-reference, whichever record `_address_map` gave the address
    to: a twin record of the same deposit (its Zenodo and its DataCite record) shares
    the DOI, and the first writer may be the twin."""
    return {n for n in (_norm(r.id), _norm(r.doi)) if n}


def _address_map(addresses: list[tuple[str, str | None]]) -> dict[str, str]:
    """Map each ``(owner id, address)`` pair's address, normalized, to the OWNING resource
    id. First writer wins on a collision (shared doi is handled by the identifier
    detector, not here)."""
    addr: dict[str, str] = {}
    for owner, a in addresses:
        n = _norm(a)
        if n:
            addr.setdefault(n, owner)
    return addr


def _explicit_link(resources: list[DataResource]) -> list[JoinHint]:
    # A link may name its target by id, DOI or accession.
    addr = _address_map([(r.id, a) for r in resources for a in (r.id, r.doi, *r.accessions)])
    hints: list[JoinHint] = []
    seen: set[tuple[str, str, str]] = set()
    for r in resources:
        own = _own_addresses(r)
        for link in r.links:
            n = _norm(_url_to_id(link.target_id))
            if not n or n in own:
                continue
            target = addr.get(n)
            # `r` may be the first holder of an accession it links to
            if not target or target == r.id:
                continue
            dedup = (r.id, target, link.rel)
            if dedup in seen:
                continue
            seen.add(dedup)
            hints.append(
                JoinHint(
                    kind="explicit_link",
                    resources=[r.id, target],
                    key=link.rel,
                    evidence=f"{r.id} links to {target} via {link.rel!r} (target_id={link.target_id!r})",
                    suggestion=f"{r.id} {link.rel} {target} (declared in source metadata)",
                )
            )
    return hints


def _version_lineage(resources: list[DataResource]) -> list[JoinHint]:
    # A newer version is named by id or DOI, never by an accession it shares with others.
    addr = _address_map([(r.id, a) for r in resources for a in (r.id, r.doi)])
    # Collect resolved directed edges older -> newer (newer is claimed newer than older,
    # via older.superseded_by). A well-formed version graph is a DAG; a cycle means
    # contradictory upstream metadata, which we report as such rather than inventing a
    # direction.
    edges: list[tuple[str, str, str]] = []  # (older, newer, raw_key)
    succ: dict[str, str] = {}  # older -> newer; superseded_by names one resource
    for r in resources:
        raw = r.superseded_by
        if not raw:
            continue
        n = _norm(_url_to_id(raw))
        if not n or n in _own_addresses(r):
            continue
        newer = addr.get(n)  # the resource r.superseded_by points to
        if not newer:
            continue
        edges.append((r.id, newer, raw))
        succ[r.id] = newer

    def _reaches(start: str, target: str) -> bool:
        """True if `target` is reachable from `start` following superseded_by edges —
        i.e. start's lineage loops back to target, so the pair sits on a cycle. Each
        resource has one successor, so the walk is a chain; a chain that has not met
        `target` within len(succ) steps never will (it ended, or loops elsewhere)."""
        node = start
        for _ in succ:
            if node not in succ:
                return False
            node = succ[node]
            if node == target:
                return True
        return False

    hints: list[JoinHint] = []
    seen: set[tuple[str, str]] = set()
    for older, newer, raw in edges:
        a, b = sorted((older, newer))
        if (a, b) in seen:
            continue
        seen.add((a, b))
        if _reaches(newer, older):  # newer transitively claims older is newer -> cycle
            hints.append(
                JoinHint(
                    kind="version_lineage",
                    resources=[a, b],  # sorted; no direction is meaningful in a cycle
                    key=raw,
                    evidence=f"{older} and {newer} sit on a superseded_by cycle "
                    "(each is transitively claimed newer than the other)",
                    suggestion=f"contradictory version metadata linking {a} and {b} - "
                    "resolve upstream; a newer/older direction cannot be inferred",
                )
            )
        else:
            hints.append(
                JoinHint(
                    kind="version_lineage",
                    resources=[newer, older],  # [newer, older]
                    key=raw,
                    evidence=f"{older}.superseded_by -> {newer}",
                    suggestion=f"{newer} is a newer version of {older} - dedupe, don't join, these",
                )
            )
    return hints
