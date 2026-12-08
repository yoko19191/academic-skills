# International Publisher Playbook (Campus VPN Tier 2/3)

Scope: **International academic publishers only.** Chinese databases (**CNKI 知网 / Wanfang 万方 / VIP 维普**) are explicitly excluded; `oa_fetch.py` marks them `unsupported_publisher`.

Always process one publisher bucket completely before moving to the next so cookies, TLS sessions, and verified human checks are reused cleanly.

---

## Quick Publisher Reference

| Bucket Host | Typical Access & PDF Path | Supplementary Materials Hint (only if `--with-supplements`) | Common Quirks & Tier 3 Trigger |
| --- | --- | --- | --- |
| **`sciencedirect.com`** (Elsevier) | Article page -> `View PDF` or `Download full issue` / `Download PDF` button (`a.pdf-download-btn-link` or ARIA link `"View PDF"`). | Scroll to `Appendix A. Supplementary data` -> links matching `mmc*.pdf`, `mmc*.xlsx`, `mmc*.docx`, `mmc*.zip`. | Often opens PDF inside ScienceDirect's PDF viewer or Chrome PDF Viewer; if click renders inline without downloading, click toolbar Download or escalate to Tier 3 (`Cmd+S`). Frequent Cloudflare Turnstile on first article (HITL once per session). |
| **`cell.com`** (Cell Press / Lancet) | Article page -> `Download PDF` link (`/action/showPdf?pii=...`). | `Supplemental information` section -> `mmc*.pdf` / `mmc*.xlsx`. | Shares Elsevier/Cloudflare session behavior; first page may include a Cell Press cover/header. |
| **`nature.com`** | Direct PDF URL is usually `<article_url>.pdf` (e.g. `/articles/s41586-024-xxxxx.pdf`). Button: `"Download PDF"`. | Section `"Supplementary information"` / `"Extended Data"` / `"Source Data"` -> links containing `MOESM*`. | Frequently works directly in Tier 1 over Campus VPN without needing a browser! |
| **`link.springer.com`** (Springer / BMC) | Direct PDF URL: `/content/pdf/<doi>.pdf`. Button: `"Download PDF"`. | `"Electronic supplementary material"` / `"Additional file"` -> `MOESM*` files. | Usually fast and clean over Campus VPN; check `"Access provided by ..."` banner at top. |
| **`onlinelibrary.wiley.com`** | Prefer `/doi/pdfdirect/<doi>?download=true` or `"PDF"` button over `/doi/epdf/` (ReadCube). | Accordion `"Supporting Information"` -> `/action/downloadSupplement?...`. | `/doi/epdf/` loads ReadCube's canvas/iframe viewer (hard for DOM clicks). Always try replacing `/epdf/` with `/pdfdirect/` + `?download=true` first; use Tier 3 `cua-driver` only if forced through ReadCube viewer. |
| **`ieeexplore.ieee.org`** | Article page -> `"PDF"` button opens `/stamp/stamp.jsp?tp=&arnumber=<id>`, which embeds the actual PDF inside an `<iframe>`. | `"Media"` or `"Supplemental"` tab on the article page. | Do not save the outer `stamp.jsp` HTML! Either navigate to the inner `iframe[src]` PDF URL or use Chrome PDF Viewer Save via Tier 3. |
| **`pubs.acs.org`** | Direct PDF path `/doi/pdf/<doi>` or `"PDF"` button. | `"Supporting Information"` section -> `si_001.pdf`, `si_002.xlsx`, etc. | Strict Cloudflare Turnstile check — pause for HITL verification once, then proceed slowly (`5–8s` interval). |
| **`tandfonline.com`** | `/doi/pdf/<doi>?download=true` or `"Download PDF"` button. | `"Supplemental"` tab (`/doi/suppl/<doi>`). | Often prepends a 1-page institutional download cover sheet (handled by 2-page identity verification). |
| **`academic.oup.com`** (Oxford) | `"PDF"` button on article toolbar (often redirects to signed Silverchair PDF URL). | `"Supplementary data"` section at bottom of article. | Signed PDF links expire quickly — download immediately once resolved. |
| **`cambridge.org`** | `"Download PDF"` button on article page. | `"Supplementary materials"` tab. | Clean institutional banner `"Access provided by ..."`. |
| **`science.org`** (AAAS) | `/doi/pdf/<doi>?download=true` or `"GET PDF"` button. | `"Supplementary Materials"` section -> `science.<id>_sm.pdf`, `data_s1.xlsx`. | Cloudflare check common; pause for HITL once per batch. |
| **`pnas.org`** | `/doi/pdf/<doi>?download=true` or `"PDF"` button. | `"Supporting Information"` section (`pnas.*.sapp.pdf`). | Articles older than 6 months are often OA (handled in Tier 1). |
| **`journals.sagepub.com`** | `/doi/pdf/<doi>?download=true` or `"Download PDF"`. | `"Supplemental Material"` section. | Watch for institutional access banner; Atypon platform (similar to Wiley/T&F). |
| **`pubs.rsc.org`** | `"Article PDF"` button (`/en/content/articlepdf/...`). | `"Supplementary information"` (`ESI`) PDF/ZIP links. | Straightforward HTML links once on Campus VPN. |
| **`journals.aps.org`** / **`pubs.aip.org`** / **`dl.acm.org`** | `"PDF"` button (`/pdf/<doi>` or `/doi/pdf/<doi>`). | `"Supplemental Material"` link on article page. | ACM DL often prepends a cover page and strictly rate-limits — keep `5–8s` pacing. |

---

## Fast-Path Download Tip (Using `aria2c` / `curl` Inside Campus VPN)

When a publisher page (e.g., Springer, Nature, Oxford, or signed CDN link) exposes a direct cookie-free or signed PDF URL that you discovered in the browser, you may download it with `aria2c` / `curl` into a temp file and ingest via:

```bash
uv run scripts/ingest_download.py import-file \
  --out <out> --paper-key "<paper_key>" --file /tmp/paper.pdf --tier campus_browser --move
```

If the PDF URL requires browser session cookies (Elsevier, ACS, Wiley, IEEE, Science), click the download button inside the browser instead and run `ingest_download.py capture`.
