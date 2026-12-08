---
name: paper-batch-crawling
description: Batch download academic papers from DOI lists, BibTeX, CSV, or mixed references using a multi-source Open Access aggregator (accelerated by aria2c/curl) plus Campus VPN browser-use and computer-use escalation for paywalled international publishers, exporting standardized BibTeX, metadata.csv, and optional supplementary materials. Use when the user asks to batch download, harvest, or crawl multiple papers/PDFs, download paywalled articles over a campus VPN, or build a local paper folder with standardized names, .bib, and metadata.csv.
license: MIT
metadata:
  version: "1.0.0"
  tags: [academic, papers, pdf, batch-download, open-access, campus-vpn, bibtex]
---

# Paper Batch Crawling

## Overview

A manifest-driven, resumable **3-Tier escalation workflow** for batch downloading scholarly papers:

1. **Tier 1 (Deterministic OA Script)** — Resolves metadata and downloads Open Access PDFs across OpenAlex, Crossref, Unpaywall, Europe PMC/PMC, Semantic Scholar, arXiv, bioRxiv/medRxiv, Open Access Button, CORE, and landing-page `citation_pdf_url`, preferring `aria2c` -> `curl` -> `httpx`.
2. **Tier 2 (Browser-Use + Campus VPN)** — Processes remaining paywalled papers **grouped by publisher domain** over direct Campus VPN access, reusing live browser sessions with polite serial pacing and HITL pauses on bot checks.
3. **Tier 3 (Computer-Use Fallback)** — Escalates to GUI automation *only* when DOM/CDP cannot finish the save (e.g., Chrome built-in PDF Viewer toolbar, native Save-As dialog, encapsulated web readers).

Every PDF passes a unified validation gate (`%PDF-` header, readability, first-page DOI/title identity check) and is archived with concise naming `{year}_{journal}_{first_author}_{short_title}.pdf` alongside standardized `references.bib` and `metadata.csv`.

## When to Use / When Not to Use

**Use when:**
- Downloading a batch of papers (preferred input: **DOI list**, or `.bib`, `.ris`, `.csv`, `.tsv`, `.txt`, `.md`, JSON, arXiv/PMID/PMCID/URLs/titles).
- Mixing Open Access and paywalled international journal articles accessible via **Campus VPN**.
- Needing consistent `{year}_{journal}_{first_author}_{short_title}.pdf` naming, `references.bib`, `metadata.csv`, and (when requested) **Supplementary Materials**.

**Do NOT use when:**
- Target papers are in Chinese databases (**CNKI 知网 / Wanfang 万方 / VIP 维普** — explicitly out of scope).
- The user only wants literature search / abstracts without downloading PDFs.
- The user asks to bypass paywalls without institutional access, use shadow libraries (Sci-Hub / LibGen), or solve/bypass CAPTCHAs.

## Prerequisites & Defaults

- **Runtime**: `uv` (runs PEP 723 Python scripts cleanly) and **`aria2c` preferred** (`curl` / `httpx` automatic fallback). Check once: `which uv aria2c curl`.
- **Optional credentials** (`~/.env` or local `.env`, see [templates/config.example.env](templates/config.example.env)): `UNPAYWALL_EMAIL` (strongly recommended for Unpaywall + polite pools), `OPENALEX_API_KEY`, `SEMANTIC_SCHOLAR_API_KEY`, `NCBI_API_KEY`, `CORE_API_KEY`.
- **Main PDF only by default**: Do **not** pass `--with-supplements` unless the user asks for supplementary materials.
- **Folder layout**:
  - Main PDF only -> `<out>/papers/{year}_{journal}_{first_author}_{short_title}.pdf`
  - With supplementary materials -> `<out>/papers/{stem}/{stem}.pdf` + `<out>/papers/{stem}/supp_01_<orig_name>.<ext>` (auto-promoted when supplements arrive).

## Ordered Workflow

### Step 1: Run Tier 1 OA Batch Fetcher

Normalize inputs (prefer DOIs), resolve full metadata, download all OA PDFs (preferring `aria2c`), and generate `manifest.json`, `references.bib`, `metadata.csv`, and publisher-bucketed `paywalled_queue.json`:

```bash
uv run scripts/oa_fetch.py \
  --input /path/to/dois.txt \
  --out /path/to/output_dir \
  --downloader auto \
  --json-summary
```

- Pass `--dois 10.1038/... 10.1126/...` for inline DOIs.
- Add `--with-supplements` **only** if the user requested supplementary materials.
- Re-running the same command on `<out>` automatically resumes and skips already verified papers.

**Completion criterion**: `manifest.json`, `references.bib`, `metadata.csv`, and `paywalled_queue.json` exist in `<out>`, and stdout summary reports counts.

### Step 2: Check Remaining Queue

Inspect `remaining_for_browser` from Step 1 (or run `uv run scripts/ingest_download.py status --out <out> --json`).
- If `remaining_for_browser == 0`, **skip directly to Step 5**.
- Otherwise, list remaining publisher buckets and report Tier 1 OA results to the user before touching the browser.

**Completion criterion**: You know the exact remaining count and publisher buckets.

### Step 3: Campus VPN Preflight & Tool Detection

Read [references/tool-adaptation.md](references/tool-adaptation.md) and [references/campus-vpn-and-hitl.md](references/campus-vpn-and-hitl.md).

1. **Detect Browser-Use capability (generic first)**: Check whether any browser automation tool is available (`ego-browser` / `ego-lite`, `agent-browser`, Playwright / Chrome DevTools MCP, `browser-use`, or host browser subagent).
   - **If NO browser-use tool is available**: Stop cleanly, report Tier 1 progress + remaining paywalled count, and instruct the user to install/enable **`ego-lite`** (`https://lite.ego.app/`) or **`browser-use`** as fallback, then resume from `<out>/manifest.json`.
2. **Confirm Campus VPN direct connect**: Confirm the user's Campus VPN is connected before driving paywalled sites. Probe the **first** item of the largest publisher bucket to verify institutional access is active (unlocked PDF download, not "Buy article" / "Purchase PDF"). If no institutional access appears, pause and ask the user to connect Campus VPN first.

**Completion criterion**: Active browser-use backend is selected (or missing-tool pause issued) and Campus VPN institutional access is verified.

### Step 4: Process Paywalled Queue by Publisher Bucket (Tier 2 -> Tier 3)

Open [references/publishers.md](references/publishers.md) for the specific publisher bucket you are processing. Inspect bucket items via:

```bash
uv run scripts/ingest_download.py status --out <out> --bucket sciencedirect.com
```

For each publisher bucket, process papers **serially (1 at a time, 3–8 s random interval)**:

1. **Snapshot Downloads** before triggering download:
   ```bash
   uv run scripts/ingest_download.py snapshot --out <out> --downloads-dir ~/Downloads
   ```
2. **Navigate & trigger PDF download** via Browser-Use (`target_url` / `https://doi.org/<doi>`).
   - **HITL Stop Rule**: If a Cloudflare Turnstile, CAPTCHA, or institutional login/2FA appears, **never attempt to solve or bypass it**. Pause immediately, tell the user which tab needs manual verification/login, wait for confirmation, and then reuse that verified session for the rest of the bucket.
   - **Circuit Breaker**: If the same publisher returns 2 consecutive `403`/`429` blocks or repeated bot-block pages, stop that bucket to protect the campus IP and mark remaining items `needs_manual`.
3. **Escalate to Tier 3 Computer-Use ONLY if needed** (Chrome built-in PDF Viewer toolbar, native Save-As dialog, encapsulated ePDF reader):
   - Detect available computer-use tool (e.g., `cua-driver` MCP/CLI). Prefer Accessibility Tree (`element_token`) over pixel clicks.
   - **If NO computer-use tool is available**: Instruct the user to install/enable **`cua-driver`** (`https://cua.ai/docs/cua-driver`) for computer-use (or manually press `Cmd+S` in the open tab so capture proceeds).
4. **Capture, verify, and archive** via `ingest_download.py`:
   ```bash
   uv run scripts/ingest_download.py capture \
     --out <out> --paper-key "<paper_key>" --kind pdf --tier campus_browser
   ```
   - Use `--tier campus_cua` if saved via Tier 3, or `import-file --file <path>` if saved to a known path.
   - If the user asked for **supplementary materials**, grab supplementary links from the *same* article page right after the main PDF, then run `ingest_download.py capture --out <out> --paper-key "<paper_key>" --kind supplement` (automatically moves main PDF and supplements into `<out>/papers/{stem}/`).
   - If the campus subscription does not cover a paper, record it honestly:
     ```bash
     uv run scripts/ingest_download.py mark --out <out> --paper-key "<paper_key>" \
       --status paywalled_no_access --reason "Institution does not subscribe to this journal/year"
     ```

**Completion criterion**: Every item in `paywalled_queue.json` is either archived and verified, or explicitly marked `paywalled_no_access` / `needs_manual` / `failed`.

### Step 5: Finalize & Report

Run final status & export verification:

```bash
uv run scripts/ingest_download.py status --out <out> --json
```

Deliver a concise summary to the user covering: total papers, OA vs Campus Browser vs Campus CUA downloaded counts, supplements count (if requested), any unsubscribed/manual/unsupported items with reasons, and clickable paths to `<out>/papers/`, `<out>/references.bib`, and `<out>/metadata.csv`.

**Completion criterion**: Final counts match disk files and `references.bib` / `metadata.csv` are up to date.

## Common Pitfalls & Fixes

| Pitfall | Symptom | Fix |
| --- | --- | --- |
| Campus VPN dropped mid-batch | Publisher switches from "Download PDF" to "Purchase PDF" | Pause immediately; ask user to reconnect Campus VPN; resume from `manifest.json` |
| Chrome PDF Viewer intercepts PDF | Clicking PDF opens inline viewer instead of saving to `~/Downloads` | Extract direct PDF URL or escalate to Tier 3 (`cua-driver`) to trigger Save (`Cmd+S`) / toolbar download |
| Publisher cover sheet lowers match | `capture` reports identity mismatch on Elsevier/Wiley cover page | `validate_pdf_file` inspects pages 1–2; if cover spans 2 pages, verify visually and pass `--force-identity` |
| `.crdownload` race in `~/Downloads` | Partial file ingested or missing | Always run `snapshot` before clicking and `capture --wait-seconds 25` (waits for `.crdownload`/`.part` to clear) |
| Campus IP rate-limit warning | Consecutive `403`/`429` on one publisher | Stop that publisher bucket immediately; never run parallel browser tabs against one publisher |
| arXiv API `429` | `export.arxiv.org` rate-limits large arXiv lists | Handled automatically (`60s -> 10m` cooldown + OpenAlex & `/abs` fallback); keep `aria2c` at `-x 1 -s 1` for arXiv |
| Supplements added after flat PDF | PDF sits outside paper folder | Always ingest supplements via `ingest_download.py` — it auto-promotes `papers/{stem}.pdf` into `papers/{stem}/{stem}.pdf` |

## Verification Checklist

Before reporting completion:
- [ ] `uv run scripts/ingest_download.py status --out <out> --json` shows accurate final breakdown.
- [ ] Every `downloaded_*` entry in `manifest.json` points to an existing, non-empty PDF under `<out>/papers/` named `{year}_{journal}_{first_author}_{short_title}.pdf`.
- [ ] Every paper with supplementary materials has both its main PDF and `supp_*` files inside the same `<out>/papers/{stem}/` folder.
- [ ] `<out>/references.bib` and `<out>/metadata.csv` exist, are non-empty, and reflect the final archived file paths.
- [ ] Any failed, unsubscribed, or CNKI/Wanfang-excluded items are explicitly listed with reasons.
