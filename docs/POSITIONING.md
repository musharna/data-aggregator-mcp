# Why data-aggregator-mcp

Many MCP servers in the research space sit at one of two extremes. **Single-source
servers** wrap one repository well — DataCite, PubMed, ClinicalTrials.gov, a
preprint index — with no way to ask one question across archives, omics, and the
literature at once. **Breadth gateways** proxy many APIs, one raw
tool each, but hand back each source's native payload: no shared model, no dedup, no
cross-source joins. And **deep-research agents** are tuned to find _papers_, then
frequently fabricate a download when the actual bytes aren't reachable.

This server occupies the middle that neither extreme covers: **a normalized,
multi-domain data layer.** One search fans out across research-data archives,
omics registries, and the literature; results come back as one `DataResource`
model, deduplicated by DOI; and `fetch` verifies the bytes against a checksum
where the source publishes one, and raises instead of returning a path when the
bytes can't be reached. Many sources publish no checksum (GEO, HuggingFace,
PRIDE, CELLxGENE, PDB, UniProt, BioStudies, NeuroVault, GBIF, data.gov and
others); those downloads are not verified, and the only content check is an
HTML sniff on files declared as PDF or XML.

## The shape

Six tools, one model:

- **`search`** — fan out across all sources (or a chosen subset), get back
  compact `DataResource` records, deduplicated by DOI. Can attach a whole-search
  Run Crate (`provenance_crate`) recording how the result set was produced.
- **`resolve`** — the full record for one id: file manifest, paper↔data links,
  normalized access/license, citation in any CSL style, open-access full text,
  trust signals, FAIR assessment, and optional Croissant / RO-Crate /
  provenance-dossier export.
- **`fetch`** — stream files to disk with checksum verification where the source
  exposes one, optional archive unpacking, and an HTML sniff on files declared
  as PDF or XML.
- **`operate`** — read the schema, preview rows, or run a read-only SQL `SELECT`
  against a remote Parquet/CSV/TSV **without downloading it** (Parquet footer +
  DuckDB httpfs range reads). Optional `[operate]` extra.
- **`relate`** — take a handful of resolved ids and report how they connect —
  shared accession, shared cross-identifier, explicit link, or version lineage —
  naming the literal shared value as evidence. Metadata hints only.
- **`list_sources`** — what's wired, each source's fetch guarantees, and an
  optional health probe.

Plus MCP **prompts** (`find_data`, `data_behind_paper`, `search_resolve_fetch`)
and MCP **resources** (`dataresource://catalog`, `dataresource://record/{id}`).

Sources (23 wired, as `list_sources` lists them): **Zenodo**, **DataCite** (Dryad /
Figshare / Dataverse / OSF / OpenNeuro / Mendeley), **NCBI omics** (GEO / SRA /
BioProject) + **ENA**, **BioStudies** (EBI, incl. ArrayExpress),
**literature** (PubMed / OpenAIRE / EuropePMC / Unpaywall),
**HuggingFace** datasets, **DataONE** (eco/environmental federation,
checksum-verified fetch via Member Nodes), **GBIF** (biodiversity
occurrence / checklist / sampling-event datasets, DOI-normalized, Darwin Core
Archive fetch), **data.gov** (US government open-data catalog via its DCAT-US
catalog API; no key needed), **NASA CMR** (Earthdata earth-science
collection discovery; keyless), **OmicsDI** (proteomics / metabolomics,
with direct PRIDE / MetaboLights fetch), **DANDI** (neurophysiology),
**CZ CELLxGENE** (single-cell), **OpenML**, **RCSB PDB**, **UniProtKB**, the
**GWAS Catalog**, **NGDC** (China's BioProject), the **Metabolomics Workbench**,
**MassIVE**, **Kaggle**, **OSF** (projects, including those with no DOI) and
**NeuroVault** (brain-map collections).

## What it combines

A search on 2026-07-21 of the official MCP registry (`search=dataset`), Glama's
`research-and-data` category, and the web for bio/dataset MCP servers found no
other server offering these six capabilities together. The search results were
not saved, it covered only those listings, and servers may have been published
since; read it as a dated observation, not a survey of every server that exists.

1. **Normalized multi-domain unification + cross-source dedup.** Every source —
   archive, omics registry, or paper — lands in the same `DataResource` shape, and
   the same DOI from two sources collapses to one record, with the _fetchable_
   copy winning over bare metadata. A gateway that returns each API's raw payload
   structurally cannot do this.
2. **Taxonomy synonym query-expansion.** `organism="Orobanche aegyptiaca"` also
   matches records filed under `Phelipanche aegyptiaca` via NCBI Taxonomy — a
   species rename doesn't cost you results. Servers found in the 2026-07-21 search
   filtered by organism; none of them expanded the query across synonyms.
3. **Bidirectional paper↔data bridge.** Resolve a paper and get links to the GEO /
   SRA / BioProject / DataCite records it produced; resolve a dataset and get back
   to its literature. Multi-repo and MCP-native.
4. **Checksum-verified fetch where possible; no invented paths.** Fetch verifies
   MD5 / SHA-256 where the source publishes one. Many sources publish none, and
   those downloads are not verified (see the Checksum column in
   [sources.md](sources.md)); for them the only content check is an HTML sniff on files
   declared as PDF or XML, which rejects a paywall page served as a "PDF". When
   bytes aren't reachable, it raises — it does not invent a path, which is the
   failure seen in deep-research tools that report a download that never
   happened.
5. **FAIR assessment + research-object packaging.** `resolve` can attach an
   RDA-grounded FAIRness score (Maturity Model v1.0, with per-indicator RDA ids
   and actionable gaps), and export the record as Croissant, RO-Crate, or a
   `format="provenance"` dossier that composes version-currency, licence/SPDX,
   FAIRness, and retraction signals into one machine-readable artifact — with a
   whole-search Run Crate available on `search`. No other MCP server
   found in the 2026-07-21 search combined RO-Crate packaging, FAIR scoring, and
   checksum-verified fetch.
6. **Query the data without downloading it.** `operate` runs schema / preview /
   read-only SQL against remote columnar files via range reads — so an agent can
   decide whether a 40 GB table is worth fetching before it fetches it.

## Versus the alternatives

|                                                             | Multi-domain (archive+omics+lit) | Normalized model + DOI dedup | Taxonomy expansion | Paper↔data bridge |    Verified fetch     |   FAIR / RO-Crate   |
| ----------------------------------------------------------- | :------------------------------: | :--------------------------: | :----------------: | :---------------: | :-------------------: | :-----------------: |
| **data-aggregator-mcp**                                     |                ✅                |              ✅              |         ✅         |        ✅         | partial (checksummed sources) |         ✅          |
| Single-source servers (datacite-, pubmed-, clinicaltrials-) |          ❌ one source           |             n/a              |         ❌         |        ❌         |        varies         |         ❌          |
| Breadth gateways (many APIs as raw tools)                   |           ✅ by count            |  ❌ raw per-source payloads  |         ❌         |        ❌         |          ❌           |         ❌          |
| Biomedical knowledgebase hubs (e.g. BioContextAI, 20+ DBs)  |        ✅ annotation DBs         |              ❌              |         ❌         |      partial      | ❌ answers, not bytes |         ❌          |
| ML-dataset / Croissant tools (e.g. Eclair)                  |         ❌ no omics/lit          |    ❌ not DOI-normalized     |         ❌         |        ❌         |       downloads       | partial (Croissant) |
| Multi-source bio (e.g. BioMCP)                              |     partial, clinical-biased     |              ❌              |         ❌         |      partial      |   ❌ dataset fetch    |         ❌          |

Competitor characterizations are from the 2026-07-21 search above (results not
saved; they may be out of date); the named tools
are real and good at what they do — the table contrasts _axes_, not quality. In
particular, BioContextAI-class hubs are excellent at _answering biomedical
questions_ from annotation databases; they are not trying to hand you verified
bytes, which is what this server is for.

## Where the frontier is (honest gaps)

This is a discovery-and-fetch layer, not the whole stack. Today it does **not**:

- **Ship a managed, authenticated deployment.** Streamable HTTP now works
  (`--transport http`, with DNS-rebinding protection on by default), so a remote
  MCP client can reach it — but you host it yourself. There is no OAuth/token
  layer, no multi-tenancy, and `fetch(dest=…)` writes to the _server's_ disk, so
  a shared instance is not yet a safe default.
- **Support the MCP Tasks extension.** A multi-GB `fetch` blocks the tool call
  rather than running as a long-lived task. Tracking the 2026-07-28 spec revision.
- **Reason semantically at index scale.** `rank=semantic` re-ranks an
  already-fetched keyword window against a remote embeddings endpoint; it is not
  embedding recall over a full index.
- **Cover several major repositories.** ClinicalTrials.gov, GDC/TCGA, ENCODE, and
  Ensembl are not wired. GBIF (biodiversity) and data.gov (US government open data)
  now extend reach beyond the molecular-omics core, and NASA CMR (Earthdata) adds
  earth-science discovery — though CMR is discovery-only here, since granule download
  needs an Earthdata login this server does not wire. Kaggle is searched too, also
  discovery-only, and OSF projects with no DOI are searched through SHARE, and
  NeuroVault's brain-map collections through its own collection table. The `DataResource` model is domain-general, and the wiring is broadening,
  though still weighted toward the life sciences.
- **Elicit clarification on a free-text query.** An ambiguous `query` string is
  expanded and searched, never queried back to the user. Elicitation is wired only
  for the narrower case where an explicit ontology param (`organism`, `tissue`, …)
  matches no term in its registry: a form-capable client is asked for a replacement,
  and every client gets the `unresolved[]` echo either way. Terms that resolve are
  not second-guessed — a live probe found the top-hit heuristic already picks
  correctly on the rare genuinely-ambiguous term.

For citation-graph _traversal_, pair it with an OpenAlex MCP — that boundary is
deliberate, not an oversight.

## Who it's for

Agents and pipelines that need to **find the right dataset across domains and
actually get the bytes** — with the cross-source dedup, taxonomy reach, and
paper↔data links that a normalized model makes possible, and the integrity,
FAIR, and provenance guarantees that make an automated fetch safe to trust.

```bash
uvx data-aggregator-mcp
```
