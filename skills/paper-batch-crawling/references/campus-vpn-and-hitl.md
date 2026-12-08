# Campus VPN Direct-Connect, Rate-Limiting & HITL Protocol

## 1. Campus VPN Direct-Connect Preflight

This skill assumes **direct Campus VPN access** (your machine routes publisher traffic through your university IP range).

Before processing `paywalled_queue.json`:
1. Confirm with the user that Campus VPN is connected (do not assume).
2. Open the **first** article of the largest publisher bucket in the browser.
3. Inspect the page for institutional recognition signals:
   - **Access active**: Banner such as `"Access provided by <University>"`, `"Full text access"`, or an active `"Download PDF"` / `"View PDF"` button.
   - **Access missing**: `"Purchase PDF"`, `"Buy this article"`, `"Get Access"`, `"Rent or buy"`, or `"Sign in via your institution"` with no direct PDF option.
4. If access is missing on a mainstream journal your university normally subscribes to, **stop and ask the user to connect/verify Campus VPN** before touching any more papers.
5. If institutional banner IS present on other papers from that publisher, yet one specific paper still asks to buy, that specific journal/year is outside the subscription — mark it `paywalled_no_access` via `ingest_download.py mark` and continue.

---

## 2. Anti-IP-Ban Throttling (Protecting Your Campus Network)

Publishers actively monitor university IP blocks for automated scraping and can temporarily suspend an entire campus's access. Enforce these limits strictly during Tier 2 / Tier 3:

- **One publisher bucket at a time, strictly serial (concurrency = 1)**: Never open multiple concurrent download tabs for the same publisher.
- **Polite human-paced delay**: Wait **3–8 seconds** (randomized) between papers on the same publisher (`5–10s` for ACS, ACM, ScienceDirect, Wiley).
- **Large-batch checkpoint**: For queues with > 25 paywalled papers on a single publisher, pause every 25 papers, report progress via `ingest_download.py status`, and confirm with the user before continuing.
- **Circuit breaker**: If a publisher returns **2 consecutive** `HTTP 403`, `HTTP 429`, `"Access Denied"`, or repeated bot-block pages even after one HITL check, **stop that publisher bucket immediately**. Leave the remaining items as `needs_manual` with reason `"circuit_breaker_rate_limit"` so the campus IP is never flagged.

---

## 3. Human-in-the-Loop (HITL) Verification Protocol

**Hard boundaries (never violate):**
- **Never** attempt to solve, click through, compute, wait out, or bypass CAPTCHAs, Cloudflare Turnstile, "Verify you are human", or anti-bot challenges using scripts, DOM clicks, or pixel automation.
- **Never** use shadow libraries (Sci-Hub, LibGen, Anna's Archive, etc.) or unauthorized paywall bypass services.

**When you encounter a CAPTCHA / Cloudflare Turnstile / institutional SSO / 2FA prompt:**
1. **Pause automation immediately** on that tab (keep the tab open so the user sees it directly).
2. Tell the user clearly:
   - Which publisher bucket triggered the check (e.g. `sciencedirect.com`, 11 papers remaining in bucket).
   - Which exact browser tab needs one manual click/verification or login.
3. Wait for the user to reply that verification is complete.
4. Resume the bucket in the **same browser session** so the freshly issued clearance cookie covers the remaining papers in that bucket.

---

## 4. Safe Download Capture Pattern (`~/Downloads`)

To avoid race conditions or misfiling PDFs downloaded by the browser:
1. Run `uv run scripts/ingest_download.py snapshot --out <out> --downloads-dir ~/Downloads` **before** clicking Download.
2. Click Download in the browser (or save via Tier 3 Computer-Use).
3. Run `uv run scripts/ingest_download.py capture --out <out> --paper-key "<paper_key>" --kind pdf --tier campus_browser --wait-seconds 25`.
4. `capture` automatically:
   - Waits for `.crdownload` / `.part` / `.download` temporary files to finish;
   - Validates `%PDF-` header, readability, and **first-page DOI/title identity**;
   - Refuses to file mismatched PDFs (e.g., if a click accidentally downloaded a citation or wrong article);
   - Moves & renames the verified PDF to `<out>/papers/{year}_{journal}_{first_author}_{short_title}.pdf` and updates `manifest.json`, `references.bib`, and `metadata.csv`.
5. If `--with-supplements` was requested, snapshot again, trigger supplementary file downloads on the same article page, and run `capture --kind supplement` — the script automatically promotes `<out>/papers/{stem}.pdf` into `<out>/papers/{stem}/{stem}.pdf` and stores every supplementary file right alongside it.
