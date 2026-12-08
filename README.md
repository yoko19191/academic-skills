# Academic Skills

Reusable Agent Skills for academic research workflows.

## Available Skills

### `paper-batch-crawling` ([SKILL.md](skills/paper-batch-crawling/SKILL.md))

Resumable 3-Tier batch paper downloader built in Python (`uv`):

- **Tier 1 — Multi-source OA aggregation** (`scripts/oa_fetch.py`): Resolves metadata and downloads Open Access PDFs across OpenAlex, Crossref, Unpaywall, NCBI IDConv / Europe PMC, Semantic Scholar, arXiv (with `429` cooldown + fallbacks), bioRxiv/medRxiv, Open Access Button, CORE, and landing-page `citation_pdf_url`, preferring `aria2c` -> `curl` -> `httpx`.
- **Tier 2 — Browser-Use + Campus VPN**: Groups remaining paywalled international publisher articles by domain (`paywalled_queue.json`) for serial, polite, HITL-safe downloading over direct Campus VPN access. Adapts generically to available browser tools, recommending [`ego-lite`](https://lite.ego.app/) or `browser-use` when none is installed.
- **Tier 3 — Computer-Use Fallback**: Escalates only for non-DOM save barriers (Chrome PDF Viewer, native Save-As dialogs, encapsulated web readers), adapting generically and recommending [`cua-driver`](https://cua.ai/docs/cua-driver) when missing.
- **Unified Verification & Standardized Outputs** (`scripts/ingest_download.py`, `scripts/paper_core.py`):
  - Validates `%PDF-` header, readability, and first-page DOI/title identity;
  - Names PDFs `{year}_{journal}_{first_author}_{short_title}.pdf` with concise journal abbreviations;
  - Downloads main PDFs only by default (`--with-supplements` opts in and automatically places main PDF + supplements inside the same per-paper folder);
  - Exports standardized `references.bib`, `metadata.csv`, and resumable `manifest.json`.
- **Scope**: International academic publishers (excludes CNKI / Wanfang / VIP and shadow libraries).

## Quick CLI Example

Optional: copy `.env.example` to `.env` (or `~/.env`) and set `UNPAYWALL_EMAIL` to unlock Unpaywall and polite API pools.

```bash
# Tier 1 OA batch fetch (main PDFs only, prefers aria2c)
uv run skills/paper-batch-crawling/scripts/oa_fetch.py \
  --dois 10.1038/s41586-024-07487-w 10.1126/science.ade2574 \
  --out ./paper_batch

# Opt in to supplementary materials (stored alongside each paper's PDF in its own folder)
uv run skills/paper-batch-crawling/scripts/oa_fetch.py \
  --input ./dois.txt \
  --out ./paper_batch \
  --with-supplements

# Check status / remaining publisher buckets
uv run skills/paper-batch-crawling/scripts/ingest_download.py status --out ./paper_batch
```

## Running Tests

```bash
python3 -m unittest discover -s skills/paper-batch-crawling/scripts/tests -v
```
