---
name: find-datasets
description: Use before the first data-aggregator search whenever a task asks you to find, list or count public datasets, deposits or accessions (on a topic, organism or method, or behind a paper), or to show that none exist. Covers query wording, paging, the paper-to-deposit route, and reading a null result.
---

# Finding datasets with data-aggregator

## Search well

- **Keep queries short and specific.** NCBI omics, Kaggle, DataCite, OmicsDI,
  CELLxGENE, the Metabolomics Workbench and MassIVE match only records holding
  every query word, so each extra word can empty them. `errors.all_words`
  names a source that matched nothing for that reason.
- **Use the expansion parameters instead of piling up synonyms.** `organism=`
  (NCBI Taxonomy), `disease=` (MeSH), `tissue=` (UBERON), `chemical=` (ChEBI)
  and `assay=` (EDAM) each add the synonyms for you. A term the registry does
  not know shows up in `unresolved[]`, and the search runs without it. Try the
  scientific name (`Panthera uncia`, not "snow leopard").
- **Search a group through its members.** `organism=` adds a name's synonyms,
  not the taxa under it: `organism=Annelida` finds only records that say
  "Annelida". For a group, list its genera, the well-studied ones and the
  rarer ones, and search each by name (`Platynereis`, `Capitella`, `Owenia`).
- **Cross every organism with every method.** When a task names several
  organisms, methods or sample types, run one short search per combination
  (`Platynereis ATAC-seq`, `Platynereis RNA-seq`, `Owenia ATAC-seq`, ...),
  not one per organism or one per method. Then add the targets studies name:
  a transcription factor or histone mark for ChIP-seq, a gene for knockdowns.
- **Page while `errors.next_page` is present.** It counts hits already fetched
  that name every query word. An agent that stops at page 1 misses them.
  `total` sums each source's own count; it is not a count of distinct hits.

## The data behind a paper

Many deposits never say what the paper says, so a text search can miss them.
Go through the paper instead:

1. `resolve` the paper (DOI, `pubmed:<id>`, or a search hit of kind
   publication).
2. Read its `links[]`: accessions the paper names (BioProject, NGDC, SRA,
   GEO, BioStudies, GWAS Catalog, ProteomeXchange `PXD`, MetaboLights
   `MTBLS`) arrive as `references` links.
3. `resolve` each linked accession for its record and `files[]`.

Use this route for any topic search too: when `search` returns papers, resolve
the most relevant few and follow their links. It finds studies that a dataset
search alone does not reach.

## Before saying "no data exists"

A null is a claim about where you looked. Before reporting one:

- Check `errors{}`. A failed source is reported there, and its silence is not
  a "no".
- Check `unresolved[]` and `errors.all_words`: was a filter dropped, or did
  one word empty a source?
- Retry with the scientific name, fewer words, or an expansion parameter.
- Try the paper route above.
- Say which sources you searched and with what queries.

## Getting the files

- `resolve` first: it returns the full `files[]` manifest and sizes.
- For a large table, `operate` (`schema`, `peek`, `sql`) reads a remote
  Parquet/CSV/TSV without downloading it.
- `fetch` refuses selections over `max_bytes` (about 2 GB by default) unless
  `force=true`. Pick files rather than fetching everything.
- Some backends are manifest-only (Dryad) or unverified (no checksum). The
  `fetch` description lists which; `list_sources` shows each source's status.
- `relate` takes 2-10 ids and returns join hints (shared accessions, DOIs,
  version lineage). It does not read columns or merge anything.
