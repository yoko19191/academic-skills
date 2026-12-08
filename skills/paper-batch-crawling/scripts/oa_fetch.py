#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "httpx>=0.27",
#   "pypdf>=5.0",
# ]
# ///
"""Tier 1 multi-source Open Access batch paper fetcher with aria2c acceleration.

Distilled from tumbleweed-scientific-monorepo's OA resolution pipeline
(OpenAlex, Crossref, Unpaywall, NCBI IDConv/Europe PMC, Semantic Scholar,
arXiv with 429 cooldown, bioRxiv/medRxiv, Open Access Button, CORE, and
landing-page citation_pdf_url probing) adapted for local batch execution over
system proxy / Campus VPN with aria2c acceleration and httpx fallback.

Default mode downloads main PDFs ONLY. Pass `--with-supplements` to also fetch
supplementary materials and group them into the same folder as each paper PDF.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shutil
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paper_core import (  # noqa: E402
    DONE_STATUSES,
    PaperInput,
    build_paper_stem,
    canonical_key,
    classify_publisher_bucket,
    clean_doi,
    deduplicate_inputs,
    detect_stand_in,
    extract_doi_from_url,
    extract_landing_signals,
    extract_pmcid_from_url,
    is_pdf_bytes,
    is_unsupported_chinese_host,
    key_for_input,
    load_dotenv_files,
    load_inputs_from_file,
    load_manifest,
    normalize_arxiv,
    normalize_doi,
    normalize_pmcid,
    normalize_pmid,
    parse_paper_input,
    pmc_pdf_urls_from,
    save_manifest_and_exports,
    store_paper_pdf,
    store_supplement_file,
    summarize_manifest,
    title_coverage,
    utc_now_iso,
    validate_pdf_file,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

OPENALEX_WORKS = "https://api.openalex.org/works"
OPENALEX_FIELDS = ",".join([
    "id",
    "doi",
    "title",
    "display_name",
    "publication_year",
    "publication_date",
    "cited_by_count",
    "abstract_inverted_index",
    "authorships",
    "primary_location",
    "best_oa_location",
    "open_access",
    "locations",
    "is_retracted",
    "biblio",
    "type",
])
CROSSREF_BASE = "https://api.crossref.org/works"
UNPAYWALL_BASE = "https://api.unpaywall.org/v2"
EUROPEPMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
NCBI_IDCONV_BASE = "https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/"
S2_BASE = "https://api.semanticscholar.org/graph/v1/paper"
S2_FIELDS = "title,abstract,url,year,venue,citationCount,externalIds,openAccessPdf,authors.name"
BIORXIV_BASE = "https://api.biorxiv.org/details"
OABTN_BASE = "https://api.openaccessbutton.org/find"
CORE_BASE = "https://api.core.ac.uk/v3/works"
ARXIV_API_BASE = "https://export.arxiv.org/api/query"
ARXIV_ABS_BASE = "https://arxiv.org/abs/"

SENSITIVE_HEADERS = ("authorization", "x-api-key", "api-key", "cookie")
RATE_SENSITIVE_HOSTS = (
    "arxiv.org",
    "export.arxiv.org",
    "ncbi.nlm.nih.gov",
    "eutils.ncbi.nlm.nih.gov",
    "pmc.ncbi.nlm.nih.gov",
    "europepmc.org",
    "www.ebi.ac.uk",
)

DEFAULT_TIMEOUT_S = 20.0
DOWNLOAD_TIMEOUT_S = 60.0
LANDING_PROBE_MAX_BYTES = 256 * 1024
MAX_ZIP_ENTRIES = 64
MAX_ZIP_UNPACKED_BYTES = 200 * 1024 * 1024

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _strip_tags(text: str | None) -> str | None:
    if not text:
        return None
    cleaned = re.sub(r"<[^>]+>", " ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def _year_from_val(val: Any) -> int | None:
    if isinstance(val, int) and 1800 <= val <= 2100:
        return val
    if isinstance(val, str):
        m = re.search(r"\b(1[89]\d{2}|20\d{2}|2100)\b", val)
        if m:
            return int(m.group(1))
    return None


def _from_inverted_index(inv: dict[str, list[int]] | None) -> str | None:
    if not inv or not isinstance(inv, dict):
        return None
    pairs: list[tuple[int, str]] = []
    for word, positions in inv.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int):
                pairs.append((pos, word))
    if not pairs:
        return None
    pairs.sort(key=lambda p: p[0])
    return " ".join(w for _, w in pairs).strip() or None


def _dedupe_urls(urls: list[str | None]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if not u or not isinstance(u, str):
            continue
        u = u.strip()
        if not re.match(r"^https?://", u, re.IGNORECASE):
            continue
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def expand_oa_pdf_urls(urls: list[str | None]) -> list[str]:
    expanded: list[str | None] = []
    for url in urls:
        if not url or not re.match(r"^https?://", url, re.IGNORECASE):
            continue
        pmc_direct = pmc_pdf_urls_from(url)
        if pmc_direct and not re.search(r"/pdf/?$", url, re.IGNORECASE) and not re.search(
            r"[?&](?:blobtype=pdf|pdf=render)\b", url, re.IGNORECASE
        ):
            expanded.extend(pmc_direct)
        else:
            expanded.append(url)
    return _dedupe_urls(expanded)


def upgrade_to_https(url: str) -> str:
    try:
        parsed = urlparse(url)
        if parsed.scheme == "http":
            netloc = parsed.netloc[:-3] if parsed.netloc.endswith(":80") else parsed.netloc
            return parsed._replace(scheme="https", netloc=netloc).geturl()
    except ValueError:
        pass
    return url


def _redact_secrets(msg: str) -> str:
    msg = re.sub(r"([?&](?:api_key|key|token)=)[^&\s]+", r"\1[REDACTED]", msg, flags=re.IGNORECASE)
    msg = re.sub(r"(Bearer\s+)\S+", r"\1[REDACTED]", msg, flags=re.IGNORECASE)
    return msg


# ---------------------------------------------------------------------------
# Polite Async HTTP Client with Per-Host Pacing, Cache & arXiv Cooldown
# ---------------------------------------------------------------------------


@dataclass
class ArxivCooldown:
    until: float = 0.0
    strikes: int = 0


class PoliteHttpClient:
    """Async HTTP client with per-host pacing, cross-origin credential stripping, and safe caching."""

    def __init__(
        self,
        *,
        contact_email: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_cache_entries: int = 500,
    ) -> None:
        self.contact_email = contact_email
        self.user_agent = (
            f"PaperBatchCrawling/1.0 (mailto:{contact_email})"
            if contact_email
            else "PaperBatchCrawling/1.0"
        )
        self.timeout_s = timeout_s
        self.max_cache_entries = max_cache_entries
        self._cache: dict[str, tuple[float, str]] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_last: dict[str, float] = {}
        self.arxiv_cooldown = ArxivCooldown()
        # trust_env=True respects system proxy and Campus VPN routing
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s, connect=15.0),
            follow_redirects=False,
            trust_env=True,
            headers={"User-Agent": self.user_agent},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _pace(self, url: str, min_interval_s: float) -> None:
        if min_interval_s <= 0:
            return
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            last = self._host_last.get(host, 0.0)
            wait = min_interval_s - (now - last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._host_last[host] = time.monotonic()

    async def request_with_safe_redirects(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout_s: float | None = None,
        max_redirects: int = 6,
    ) -> httpx.Response:
        """Follows redirects manually and strips auth/API-key headers on cross-origin hops."""
        cur_url = url
        cur_headers = {"User-Agent": self.user_agent, **(headers or {})}
        timeout = httpx.Timeout(timeout_s or self.timeout_s, connect=15.0)
        for _ in range(max_redirects + 1):
            resp = await self._client.get(cur_url, headers=cur_headers, timeout=timeout)
            if resp.status_code not in (301, 302, 303, 307, 308):
                return resp
            loc = resp.headers.get("location")
            if not loc:
                return resp
            await resp.aclose()
            prev_origin = (urlparse(cur_url).scheme, urlparse(cur_url).netloc)
            cur_url = urljoin(cur_url, loc)
            next_origin = (urlparse(cur_url).scheme, urlparse(cur_url).netloc)
            if next_origin != prev_origin:
                cur_headers = {
                    k: v for k, v in cur_headers.items() if k.lower() not in SENSITIVE_HEADERS
                }
        raise httpx.TooManyRedirects(f"Exceeded {max_redirects} redirects for {url}")

    async def get_text(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        min_interval_s: float = 0.1,
        retries: int = 1,
        timeout_s: float | None = None,
        allow_html: bool = False,
        cache_ttl_s: float = 300.0,
    ) -> str | None:
        now = time.monotonic()
        if cache_ttl_s > 0 and url in self._cache:
            exp, body = self._cache[url]
            if exp > now:
                return body
            self._cache.pop(url, None)

        await self._pace(url, min_interval_s)
        for attempt in range(retries + 1):
            try:
                resp = await self.request_with_safe_redirects(
                    url, headers=headers, timeout_s=timeout_s
                )
            except Exception:
                if attempt < retries:
                    await asyncio.sleep(1.0 * (2**attempt))
                    continue
                return None

            if resp.status_code == 404:
                return None
            if resp.status_code in (429, 408) or 500 <= resp.status_code <= 599:
                if attempt < retries:
                    retry_after = resp.headers.get("retry-after")
                    delay = 1.5 * (2**attempt) + random.uniform(0, 0.3)
                    if retry_after and retry_after.isdigit():
                        delay = min(float(retry_after), 15.0)
                    if delay <= 15.0:
                        await asyncio.sleep(delay)
                        continue
                if resp.status_code == 429:
                    raise _RateLimitError(url, resp.status_code)
                return None
            if not (200 <= resp.status_code < 300):
                return None

            body = resp.text
            if not body.strip():
                return None
            if not allow_html and re.match(r"^\s*(?:<!doctype\s+html|<html)\b", body, re.IGNORECASE):
                return None

            if cache_ttl_s > 0:
                if len(self._cache) >= self.max_cache_entries:
                    self._cache.pop(next(iter(self._cache)))
                self._cache[url] = (time.monotonic() + cache_ttl_s, body)
            return body
        return None

    async def get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        min_interval_s: float = 0.1,
        retries: int = 1,
        timeout_s: float | None = None,
    ) -> Any:
        merged = {"Accept": "application/json", **(headers or {})}
        text = await self.get_text(
            url,
            headers=merged,
            min_interval_s=min_interval_s,
            retries=retries,
            timeout_s=timeout_s,
            allow_html=False,
        )
        if not text:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None
        if isinstance(data, dict) and (data.get("STATUS") == "ERROR" or isinstance(data.get("error"), str)):
            return None
        return data

    async def probe_landing_html(
        self,
        url: str,
        *,
        timeout_s: float = 12.0,
    ) -> tuple[str, str] | None:
        """Fetches up to 256 KiB of a landing page HTML. Returns (final_url, html) or None."""
        await self._pace(url, 0.25)
        try:
            headers = {
                "User-Agent": self.user_agent,
                "Accept": "text/html, application/xhtml+xml;q=0.9, application/pdf;q=0.5",
            }
            cur_url = url
            async with self._client.stream(
                "GET",
                cur_url,
                headers=headers,
                follow_redirects=True,
                timeout=httpx.Timeout(timeout_s, connect=10.0),
            ) as resp:
                if not (200 <= resp.status_code < 300):
                    return None
                ctype = resp.headers.get("content-type", "")
                if "html" not in ctype.lower():
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) >= LANDING_PROBE_MAX_BYTES:
                        break
                html = bytes(buf[:LANDING_PROBE_MAX_BYTES]).decode("utf-8", errors="replace")
                return str(resp.url), html
        except Exception:
            return None


class _RateLimitError(Exception):
    def __init__(self, url: str, status: int) -> None:
        super().__init__(f"HTTP {status} for {url}")
        self.status = status


# ---------------------------------------------------------------------------
# Downloader Engine: aria2c Preferred + httpx Streaming Fallback
# ---------------------------------------------------------------------------


@dataclass
class DownloadOutcome:
    ok: bool
    path: Path | None = None
    final_url: str | None = None
    downloader: str = ""
    is_html: bool = False
    html_text: str | None = None
    error: str | None = None


class FileDownloader:
    """Downloads PDFs & supplements preferring aria2c, then curl, then httpx streaming fallback."""

    def __init__(
        self,
        http: PoliteHttpClient,
        *,
        mode: str = "auto",  # auto | aria2c | curl | httpx
        staging_dir: Path,
    ) -> None:
        self.http = http
        self.mode = mode
        self.aria2c_bin = shutil.which("aria2c")
        self.curl_bin = shutil.which("curl")
        self.prefer_aria2c = mode in ("auto", "aria2c") and self.aria2c_bin is not None
        self.prefer_curl = mode in ("auto", "curl") and self.curl_bin is not None
        self.staging_dir = staging_dir
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    @property
    def active_engine_label(self) -> str:
        chain: list[str] = []
        if self.prefer_aria2c:
            chain.append("aria2c")
        if self.prefer_curl:
            chain.append("curl")
        chain.append("httpx")
        return "->".join(chain)

    async def download_to_file(
        self,
        url: str,
        dest: Path,
        *,
        max_bytes: int,
        is_supplement: bool = False,
        accept_pdf_or_html: bool = True,
    ) -> DownloadOutcome:
        target = upgrade_to_https(url)
        host = (urlparse(target).hostname or "").lower()
        await self.http._pace(target, 0.5 if any(host.endswith(h) for h in RATE_SENSITIVE_HOSTS) else 0.15)

        if self.prefer_aria2c and self.aria2c_bin:
            out = await self._download_aria2c(
                target,
                dest,
                max_bytes=max_bytes,
                is_supplement=is_supplement,
                accept_pdf_or_html=accept_pdf_or_html,
            )
            if out.ok or out.is_html:
                return out

        if self.prefer_curl and self.curl_bin:
            out = await self._download_curl(
                target,
                dest,
                max_bytes=max_bytes,
                is_supplement=is_supplement,
                accept_pdf_or_html=accept_pdf_or_html,
            )
            if out.ok or out.is_html:
                return out

        return await self._download_httpx(
            target,
            dest,
            max_bytes=max_bytes,
            accept_pdf_or_html=accept_pdf_or_html,
        )

    async def _download_aria2c(
        self,
        url: str,
        dest: Path,
        *,
        max_bytes: int,
        is_supplement: bool,
        accept_pdf_or_html: bool,
    ) -> DownloadOutcome:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        Path(f"{dest}.aria2").unlink(missing_ok=True)

        host = (urlparse(url).hostname or "").lower()
        rate_sensitive = any(host == h or host.endswith(f".{h}") for h in RATE_SENSITIVE_HOSTS)
        if rate_sensitive:
            conns = "1"
        elif is_supplement:
            conns = "4"
        else:
            conns = "2"

        accept = "application/pdf, text/html;q=0.8, */*;q=0.5" if accept_pdf_or_html else "*/*"
        cmd = [
            self.aria2c_bin or "aria2c",
            "--dir",
            str(dest.parent),
            "--out",
            dest.name,
            "-x",
            conns,
            "-s",
            conns,
            "-k",
            "1M",
            "--max-tries=2",
            "--retry-wait=3",
            "--connect-timeout=15",
            "--timeout=60",
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
            "--summary-interval=0",
            "--console-log-level=warn",
            "--user-agent",
            self.http.user_agent,
            "--header",
            f"Accept: {accept}",
        ]
        if is_supplement:
            cmd.append("--continue=true")
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or os.environ.get("ALL_PROXY")
        if proxy:
            cmd.extend(["--all-proxy", proxy])
        cmd.append(url)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=DOWNLOAD_TIMEOUT_S + 15.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                dest.unlink(missing_ok=True)
                return DownloadOutcome(ok=False, downloader="aria2c", error="aria2c timeout")
        except Exception as exc:
            return DownloadOutcome(ok=False, downloader="aria2c", error=_redact_secrets(str(exc)[:160]))

        if proc.returncode != 0 or not dest.is_file():
            dest.unlink(missing_ok=True)
            err_tail = (stderr.decode("utf-8", errors="replace").strip().splitlines() or ["aria2c failed"])[-1]
            return DownloadOutcome(ok=False, downloader="aria2c", error=_redact_secrets(err_tail[:180]))

        size = dest.stat().st_size
        if size > max_bytes:
            dest.unlink(missing_ok=True)
            return DownloadOutcome(ok=False, downloader="aria2c", error=f"exceeded max size ({size} bytes)")
        if size == 0:
            dest.unlink(missing_ok=True)
            return DownloadOutcome(ok=False, downloader="aria2c", error="empty download")

        with dest.open("rb") as f:
            head = f.read(1024)

        if not is_supplement and not is_pdf_bytes(head):
            head_str = head.decode("utf-8", errors="ignore").lstrip().lower()
            if head_str.startswith(("<!doctype html", "<html", "<head", "<meta")) or b"<html" in head.lower():
                html_text = dest.read_bytes()[: 512 * 1024].decode("utf-8", errors="replace")
                dest.unlink(missing_ok=True)
                return DownloadOutcome(
                    ok=False,
                    final_url=url,
                    downloader="aria2c",
                    is_html=True,
                    html_text=html_text,
                    error="HTML landing page instead of PDF",
                )
            dest.unlink(missing_ok=True)
            return DownloadOutcome(ok=False, downloader="aria2c", error="non-PDF response")

        return DownloadOutcome(ok=True, path=dest, final_url=url, downloader="aria2c")

    async def _download_curl(
        self,
        url: str,
        dest: Path,
        *,
        max_bytes: int,
        is_supplement: bool,
        accept_pdf_or_html: bool,
    ) -> DownloadOutcome:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        accept = "application/pdf, text/html;q=0.8, */*;q=0.5" if accept_pdf_or_html else "*/*"
        cmd = [
            self.curl_bin or "curl",
            "-sSL",
            "--fail",
            "--connect-timeout",
            "15",
            "--max-time",
            str(int(DOWNLOAD_TIMEOUT_S)),
            "--max-filesize",
            str(max_bytes),
            "--retry",
            "1",
            "--retry-delay",
            "2",
            "-A",
            self.http.user_agent,
            "-H",
            f"Accept: {accept}",
            "-w",
            "\n%{url_effective}\n%{content_type}",
            "-o",
            str(dest),
            url,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=DOWNLOAD_TIMEOUT_S + 15.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                dest.unlink(missing_ok=True)
                return DownloadOutcome(ok=False, downloader="curl", error="curl timeout")
        except Exception as exc:
            return DownloadOutcome(ok=False, downloader="curl", error=_redact_secrets(str(exc)[:160]))

        if proc.returncode != 0 or not dest.is_file():
            dest.unlink(missing_ok=True)
            err_tail = (stderr.decode("utf-8", errors="replace").strip().splitlines() or ["curl failed"])[-1]
            return DownloadOutcome(ok=False, downloader="curl", error=_redact_secrets(err_tail[:180]))

        meta_lines = stdout.decode("utf-8", errors="replace").strip().splitlines()
        final_url = meta_lines[0].strip() if len(meta_lines) >= 1 and meta_lines[0].strip() else url
        ctype = meta_lines[1].strip().lower() if len(meta_lines) >= 2 else ""

        size = dest.stat().st_size
        if size == 0 or size > max_bytes:
            dest.unlink(missing_ok=True)
            return DownloadOutcome(ok=False, final_url=final_url, downloader="curl", error="invalid size")

        with dest.open("rb") as f:
            head = f.read(1024)
        if not is_supplement and not is_pdf_bytes(head):
            if "html" in ctype or b"<html" in head.lower() or head.lstrip().lower().startswith(b"<!doctype html"):
                html_text = dest.read_bytes()[: 512 * 1024].decode("utf-8", errors="replace")
                dest.unlink(missing_ok=True)
                return DownloadOutcome(
                    ok=False,
                    final_url=final_url,
                    downloader="curl",
                    is_html=True,
                    html_text=html_text,
                    error="HTML landing page instead of PDF",
                )
            dest.unlink(missing_ok=True)
            return DownloadOutcome(ok=False, final_url=final_url, downloader="curl", error="non-PDF response")

        return DownloadOutcome(ok=True, path=dest, final_url=final_url, downloader="curl")

    async def _download_httpx(
        self,
        url: str,
        dest: Path,
        *,
        max_bytes: int,
        accept_pdf_or_html: bool,
    ) -> DownloadOutcome:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.unlink(missing_ok=True)
        accept = "application/pdf, text/html;q=0.8, */*;q=0.5" if accept_pdf_or_html else "*/*"
        exceeded = False
        try:
            async with self.http._client.stream(
                "GET",
                url,
                headers={"User-Agent": self.http.user_agent, "Accept": accept},
                follow_redirects=True,
                timeout=httpx.Timeout(DOWNLOAD_TIMEOUT_S, connect=15.0),
            ) as resp:
                final_url = str(resp.url)
                if not (200 <= resp.status_code < 300):
                    return DownloadOutcome(
                        ok=False,
                        final_url=final_url,
                        downloader="httpx",
                        error=f"HTTP {resp.status_code}",
                    )
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return DownloadOutcome(
                        ok=False,
                        final_url=final_url,
                        downloader="httpx",
                        error=f"exceeded max size ({declared} bytes)",
                    )
                total = 0
                head = bytearray()
                with dest.open("wb") as f:
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            exceeded = True
                            break
                        if len(head) < 1024:
                            head.extend(chunk[: 1024 - len(head)])
                        f.write(chunk)
                ctype = (resp.headers.get("content-type") or "").lower()
        except Exception as exc:
            dest.unlink(missing_ok=True)
            return DownloadOutcome(ok=False, downloader="httpx", error=_redact_secrets(str(exc)[:180]))

        if exceeded:
            dest.unlink(missing_ok=True)
            return DownloadOutcome(
                ok=False,
                final_url=final_url,
                downloader="httpx",
                error=f"exceeded max size ({max_bytes} bytes)",
            )

        if total == 0:
            dest.unlink(missing_ok=True)
            return DownloadOutcome(ok=False, final_url=final_url, downloader="httpx", error="empty body")

        if accept_pdf_or_html and not is_pdf_bytes(bytes(head)):
            if "html" in ctype or b"<html" in bytes(head).lower() or bytes(head).lstrip().lower().startswith(b"<!doctype html"):
                html_text = dest.read_bytes()[: 512 * 1024].decode("utf-8", errors="replace")
                dest.unlink(missing_ok=True)
                return DownloadOutcome(
                    ok=False,
                    final_url=final_url,
                    downloader="httpx",
                    is_html=True,
                    html_text=html_text,
                    error="HTML landing page instead of PDF",
                )
            dest.unlink(missing_ok=True)
            return DownloadOutcome(
                ok=False,
                final_url=final_url,
                downloader="httpx",
                error=f"unsupported content-type ({ctype or 'unknown'})",
            )

        return DownloadOutcome(ok=True, path=dest, final_url=final_url, downloader="httpx")


# ---------------------------------------------------------------------------
# Multi-Source Metadata & OA URL Resolver
# ---------------------------------------------------------------------------


@dataclass
class ResolvedWork:
    doi: str | None = None
    arxiv_id: str | None = None
    arxiv_version: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    journal: str | None = None
    publisher: str | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    cited_by: int | None = None
    abstract: str | None = None
    is_retracted: bool = False
    landing_url: str | None = None
    pdf_urls: list[str] = field(default_factory=list)
    supplement_urls: list[str] = field(default_factory=list)
    metadata_source: str | None = None

    def merge_from(self, other: ResolvedWork) -> None:
        self.doi = self.doi or other.doi
        self.arxiv_id = self.arxiv_id or other.arxiv_id
        self.arxiv_version = self.arxiv_version or other.arxiv_version
        self.pmid = self.pmid or other.pmid
        self.pmcid = self.pmcid or other.pmcid
        if not self.title and other.title:
            self.title = other.title
        if not self.authors and other.authors:
            self.authors = list(other.authors)
        self.year = self.year or other.year
        self.journal = self.journal or other.journal
        self.publisher = self.publisher or other.publisher
        self.volume = self.volume or other.volume
        self.issue = self.issue or other.issue
        self.pages = self.pages or other.pages
        if self.cited_by is None and other.cited_by is not None:
            self.cited_by = other.cited_by
        if (len(other.abstract or "")) > (len(self.abstract or "")):
            self.abstract = other.abstract
        self.is_retracted = self.is_retracted or other.is_retracted
        self.landing_url = self.landing_url or other.landing_url
        self.pdf_urls = expand_oa_pdf_urls([*self.pdf_urls, *other.pdf_urls])
        self.supplement_urls = _dedupe_urls([*self.supplement_urls, *other.supplement_urls])
        self.metadata_source = self.metadata_source or other.metadata_source


class OAResolver:
    """Aggregates metadata & OA PDF candidates across OpenAlex, Crossref, Unpaywall, Europe PMC, S2, arXiv, bioRxiv, CORE, OABtn."""

    def __init__(
        self,
        http: PoliteHttpClient,
        *,
        email: str | None = None,
        openalex_api_key: str | None = None,
        s2_api_key: str | None = None,
        ncbi_api_key: str | None = None,
        core_api_key: str | None = None,
    ) -> None:
        self.http = http
        self.email = email
        self.openalex_api_key = openalex_api_key
        self.s2_api_key = s2_api_key
        self.ncbi_api_key = ncbi_api_key
        self.core_api_key = core_api_key

    def _openalex_qs(self) -> str:
        parts: list[str] = []
        if self.email:
            parts.append(f"mailto={quote(self.email)}")
        if self.openalex_api_key:
            parts.append(f"api_key={quote(self.openalex_api_key)}")
        return "&".join(parts)

    async def resolve(self, inp: PaperInput, *, with_supplements: bool = False) -> ResolvedWork:
        if inp.kind == "arxiv":
            return await self._resolve_arxiv(inp.value, inp.version, with_supplements=with_supplements)
        if inp.kind == "doi":
            work = await self._resolve_doi(inp.value, hint_url=inp.hint_url, with_supplements=with_supplements)
            return work
        if inp.kind == "pmcid":
            return await self._resolve_pmcid(inp.value, with_supplements=with_supplements)
        if inp.kind == "pmid":
            return await self._resolve_pmid(inp.value, with_supplements=with_supplements)
        if inp.kind == "url":
            return await self._resolve_url(inp.value, with_supplements=with_supplements)
        return await self._resolve_title(inp.value, with_supplements=with_supplements)

    # -- OpenAlex --

    def _parse_openalex_work(self, w: dict[str, Any]) -> ResolvedWork:
        raw_doi = normalize_doi(w.get("doi"))
        arx_pair = normalize_arxiv(w.get("doi"))
        locs = [w.get("best_oa_location"), w.get("primary_location"), *(w.get("locations") or [])]
        for loc in locs:
            if not isinstance(loc, dict) or arx_pair:
                continue
            arx_pair = normalize_arxiv(loc.get("landing_page_url")) or normalize_arxiv(loc.get("pdf_url"))

        arxiv_id = arx_pair[0] if arx_pair else None
        pmc_landing_pdfs: list[str] = []
        for loc in locs:
            if isinstance(loc, dict):
                pmc_landing_pdfs.extend(pmc_pdf_urls_from(loc.get("landing_page_url")))
        oa_url = (w.get("open_access") or {}).get("oa_url")
        pmc_landing_pdfs.extend(pmc_pdf_urls_from(oa_url))

        pdf_candidates: list[str | None] = []
        if arxiv_id:
            pdf_candidates.append(f"https://arxiv.org/pdf/{arxiv_id}")
        for loc in locs:
            if isinstance(loc, dict):
                pdf_candidates.append(loc.get("pdf_url"))
        pdf_candidates.append(oa_url)
        pdf_candidates.extend(pmc_landing_pdfs)

        primary = w.get("primary_location") or {}
        src = primary.get("source") or {}
        biblio = w.get("biblio") or {}
        fp, lp = biblio.get("first_page"), biblio.get("last_page")
        pages = f"{fp}-{lp}" if fp and lp and fp != lp else (fp or lp)

        authors = [
            a["author"]["display_name"].strip()
            for a in (w.get("authorships") or [])
            if isinstance(a, dict)
            and isinstance(a.get("author"), dict)
            and isinstance(a["author"].get("display_name"), str)
            and a["author"]["display_name"].strip()
        ]
        landing = primary.get("landing_page_url") or (f"https://doi.org/{raw_doi}" if raw_doi else None)
        pdf_urls = expand_oa_pdf_urls(pdf_candidates)
        pmcid = next((extract_pmcid_from_url(u) for u in [*pdf_urls, landing] if extract_pmcid_from_url(u)), None)

        return ResolvedWork(
            doi=raw_doi,
            arxiv_id=arxiv_id,
            pmcid=pmcid,
            title=_strip_tags(w.get("display_name") or w.get("title")),
            authors=authors,
            year=_year_from_val(w.get("publication_year") or w.get("publication_date")),
            journal=src.get("display_name") if isinstance(src, dict) else None,
            publisher=src.get("host_organization_name") if isinstance(src, dict) else None,
            volume=biblio.get("volume"),
            issue=biblio.get("issue"),
            pages=pages,
            cited_by=w.get("cited_by_count") if isinstance(w.get("cited_by_count"), int) else None,
            abstract=_from_inverted_index(w.get("abstract_inverted_index")),
            is_retracted=bool(w.get("is_retracted")),
            landing_url=landing,
            pdf_urls=pdf_urls,
            metadata_source="openalex",
        )

    async def _fetch_openalex(self, selector: str) -> ResolvedWork | None:
        qs = self._openalex_qs()
        url = f"{OPENALEX_WORKS}/{selector}?select={OPENALEX_FIELDS}" + (f"&{qs}" if qs else "")
        data = await self.http.get_json(url, min_interval_s=0.12)
        if not isinstance(data, dict):
            return None
        return self._parse_openalex_work(data)

    # -- Crossref --

    def _parse_crossref_work(self, w: dict[str, Any]) -> ResolvedWork:
        doi = normalize_doi(w.get("DOI"))
        titles = [t for t in [*(w.get("title") or [])[:1], *(w.get("subtitle") or [])[:1]] if t]
        title = _strip_tags(": ".join(titles))
        authors: list[str] = []
        for a in w.get("author") or []:
            if not isinstance(a, dict):
                continue
            name = a.get("name") or " ".join(p for p in [a.get("given"), a.get("family")] if p)
            if name and name.strip():
                authors.append(name.strip())
        date_parts = (w.get("issued") or {}).get("date-parts") or []
        year = _year_from_val(date_parts[0][0]) if date_parts and date_parts[0] else None
        container = (w.get("container-title") or [None])[0]
        pdfs = [
            lnk["URL"]
            for lnk in (w.get("link") or [])
            if isinstance(lnk, dict)
            and "pdf" in (lnk.get("content-type") or "").lower()
            and lnk.get("URL")
        ]
        retracted = any(
            (u.get("type") or "").lower() == "retraction" or "retract" in (u.get("label") or "").lower()
            for u in (w.get("update-to") or [])
            if isinstance(u, dict)
        ) or bool((w.get("relation") or {}).get("is-retracted-by"))

        return ResolvedWork(
            doi=doi,
            title=title,
            authors=authors,
            year=year,
            journal=container,
            publisher=w.get("publisher"),
            volume=w.get("volume"),
            issue=w.get("issue"),
            pages=w.get("page"),
            cited_by=w.get("is-referenced-by-count") if isinstance(w.get("is-referenced-by-count"), int) else None,
            abstract=_strip_tags(w.get("abstract")),
            is_retracted=retracted,
            landing_url=w.get("URL") or (f"https://doi.org/{doi}" if doi else None),
            pdf_urls=expand_oa_pdf_urls(pdfs),
            metadata_source="crossref",
        )

    async def _fetch_crossref(self, doi: str) -> ResolvedWork | None:
        qs = f"?mailto={quote(self.email)}" if self.email else ""
        url = f"{CROSSREF_BASE}/{quote(doi, safe='')}{qs}"
        data = await self.http.get_json(url, min_interval_s=0.1)
        msg = data.get("message") if isinstance(data, dict) else None
        if not isinstance(msg, dict):
            return None
        return self._parse_crossref_work(msg)

    # -- Unpaywall --

    async def _fetch_unpaywall(self, doi: str) -> list[str]:
        if not self.email:
            return []
        url = f"{UNPAYWALL_BASE}/{quote(doi, safe='')}?email={quote(self.email)}"
        data = await self.http.get_json(url, min_interval_s=0.15)
        if not isinstance(data, dict):
            return []
        locs = [data.get("best_oa_location"), *(data.get("oa_locations") or [])]
        urls: list[str | None] = []
        for loc in locs:
            if not isinstance(loc, dict):
                continue
            urls.append(loc.get("url_for_pdf"))
            urls.extend(pmc_pdf_urls_from(loc.get("url")))
        return expand_oa_pdf_urls(urls)

    # -- NCBI ID Converter --

    async def _fetch_ncbi_idconv(self, doi: str) -> tuple[str | None, str | None, list[str]]:
        email_q = f"&email={quote(self.email)}" if self.email else ""
        url = f"{NCBI_IDCONV_BASE}?idtype=doi&format=json&tool=paper-batch-crawling&ids={quote(doi)}{email_q}"
        data = await self.http.get_json(url, min_interval_s=0.35 if not self.ncbi_api_key else 0.12, timeout_s=10.0)
        if not isinstance(data, dict) or data.get("status") != "ok":
            return None, None, []
        rec = (data.get("records") or [{}])[0]
        pmcid = normalize_pmcid(rec.get("pmcid"))
        pmid = normalize_pmid(rec.get("pmid"))
        if not pmcid:
            return None, pmid, []
        return pmcid, pmid, [
            f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf",
            f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/",
        ]

    # -- Semantic Scholar --

    async def _fetch_s2(self, doi: str) -> ResolvedWork | None:
        url = f"{S2_BASE}/DOI:{quote(doi, safe='')}?fields={quote(S2_FIELDS)}"
        headers = {"x-api-key": self.s2_api_key} if self.s2_api_key else None
        try:
            data = await self.http.get_json(
                url,
                headers=headers,
                min_interval_s=0.15 if self.s2_api_key else 1.0,
                retries=0,
                timeout_s=10.0,
            )
        except _RateLimitError:
            return None
        if not isinstance(data, dict):
            return None
        ext = data.get("externalIds") or {}
        norm_doi = normalize_doi(ext.get("DOI")) or doi
        arx = normalize_arxiv(ext.get("ArXiv"))
        pmcid = normalize_pmcid(ext.get("PubMedCentral"))
        if not pmcid and isinstance(ext.get("PubMedCentral"), str) and ext["PubMedCentral"].isdigit():
            pmcid = f"PMC{ext['PubMedCentral']}"
        oa_pdf = (data.get("openAccessPdf") or {}).get("url")
        pdfs: list[str | None] = [oa_pdf]
        if oa_pdf:
            pdfs.extend(pmc_pdf_urls_from(oa_pdf))
        if arx:
            pdfs.append(f"https://arxiv.org/pdf/{arx[0]}")
        if pmcid:
            pdfs.append(f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf")
            pdfs.append(f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/")
        authors = [
            a["name"].strip()
            for a in (data.get("authors") or [])
            if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip()
        ]
        return ResolvedWork(
            doi=norm_doi,
            arxiv_id=arx[0] if arx else None,
            pmid=normalize_pmid(ext.get("PubMed")),
            pmcid=pmcid,
            title=_strip_tags(data.get("title")),
            authors=authors,
            year=_year_from_val(data.get("year")),
            journal=data.get("venue") or None,
            cited_by=data.get("citationCount") if isinstance(data.get("citationCount"), int) else None,
            abstract=_strip_tags(data.get("abstract")),
            landing_url=data.get("url"),
            pdf_urls=expand_oa_pdf_urls(pdfs),
            metadata_source="semantic-scholar",
        )

    # -- Fallback OA: Open Access Button, CORE, bioRxiv/medRxiv --

    async def _fetch_oabtn(self, doi: str) -> list[str]:
        data = await self.http.get_json(f"{OABTN_BASE}?id={quote(doi)}", timeout_s=8.0, retries=0)
        if isinstance(data, dict) and isinstance(data.get("url"), str) and data["url"].strip():
            return expand_oa_pdf_urls([data["url"]])
        return []

    async def _fetch_core(self, doi: str) -> list[str]:
        headers = {"Authorization": f"Bearer {self.core_api_key}"} if self.core_api_key else None
        data = await self.http.get_json(
            f"{CORE_BASE}/{quote(doi, safe='')}", headers=headers, timeout_s=8.0, retries=0
        )
        if not isinstance(data, dict):
            return []
        fulltext = [
            u for u in (data.get("sourceFulltextUrls") or [])
            if isinstance(u, str) and re.search(r"(/|\.)pdf\b", u, re.IGNORECASE)
        ]
        return expand_oa_pdf_urls([data.get("downloadUrl"), *fulltext])

    async def _fetch_rxiv(self, doi: str, *, with_supplements: bool) -> ResolvedWork | None:
        if not doi.startswith("10.1101/"):
            return None
        for server in ("biorxiv", "medrxiv"):
            data = await self.http.get_json(f"{BIORXIV_BASE}/{server}/{quote(doi)}", timeout_s=10.0, retries=0)
            coll = (data.get("collection") or []) if isinstance(data, dict) else []
            if not coll:
                continue
            p = coll[-1]  # Latest version
            ver = p.get("version") or "1"
            landing = f"https://www.{server}.org/content/{doi}v{ver}"
            supp_urls: list[str] = []
            if with_supplements:
                probed = await self.http.probe_landing_html(f"{landing}.supplementary-material")
                if probed:
                    sigs = extract_landing_signals(probed[1], probed[0])
                    supp_urls.extend(sigs.supplement_urls)
            authors = [a.strip() for a in (p.get("authors") or "").split(";") if a.strip()]
            return ResolvedWork(
                doi=doi,
                title=_strip_tags(p.get("title")),
                authors=authors,
                year=_year_from_val(p.get("date")),
                journal="bioRxiv" if server == "biorxiv" else "medRxiv",
                publisher="Cold Spring Harbor Laboratory",
                abstract=_strip_tags(p.get("abstract")),
                landing_url=landing,
                pdf_urls=[f"{landing}.full.pdf"],
                supplement_urls=supp_urls,
                metadata_source=server,
            )
        return None

    # -- arXiv (with 429 cooldown + OpenAlex & /abs fallbacks) --

    async def _resolve_arxiv(self, arxiv_id: str, version: str | None, *, with_supplements: bool) -> ResolvedWork:
        full_id = f"{arxiv_id}{version or ''}"
        work = ResolvedWork(
            arxiv_id=arxiv_id,
            arxiv_version=version,
            journal="arXiv",
            landing_url=f"{ARXIV_ABS_BASE}{full_id}",
            pdf_urls=[f"https://arxiv.org/pdf/{full_id}"],
            metadata_source="arxiv",
        )

        # 1. Try export.arxiv.org Atom API with cooldown guard
        now = time.monotonic()
        if now >= self.http.arxiv_cooldown.until:
            try:
                xml_text = await self.http.get_text(
                    f"{ARXIV_API_BASE}?id_list={quote(full_id)}&max_results=1",
                    min_interval_s=3.0,
                    retries=0,
                    timeout_s=10.0,
                )
                if xml_text and "<entry" in xml_text:
                    self.http.arxiv_cooldown.strikes = 0
                    parsed = self._parse_arxiv_atom(xml_text)
                    if parsed:
                        work.merge_from(parsed)
            except _RateLimitError:
                self.http.arxiv_cooldown.strikes += 1
                cool = min(60.0 * (2 ** (self.http.arxiv_cooldown.strikes - 1)), 600.0)
                self.http.arxiv_cooldown.until = time.monotonic() + cool

        # 2. Fallback: OpenAlex doi:10.48550/arXiv.<id>
        if not work.title:
            oa = await self._fetch_openalex(f"doi:10.48550/arXiv.{arxiv_id}")
            if oa:
                work.merge_from(oa)

        # 3. Fallback: arxiv.org/abs/<id> HTML meta tags (+ ancillary check)
        if not work.title or with_supplements:
            probed = await self.http.probe_landing_html(f"{ARXIV_ABS_BASE}{full_id}")
            if probed:
                _, html = probed
                if not work.title:
                    m_t = re.search(r'<meta\s+name="citation_title"\s+content="([^"]+)"', html, re.IGNORECASE)
                    if m_t:
                        work.title = _strip_tags(m_t.group(1))
                    if not work.authors:
                        work.authors = re.findall(
                            r'<meta\s+name="citation_author"\s+content="([^"]+)"', html, re.IGNORECASE
                        )
                    if not work.year:
                        m_d = re.search(r'<meta\s+name="citation_date"\s+content="([^"]+)"', html, re.IGNORECASE)
                        if m_d:
                            work.year = _year_from_val(m_d.group(1))
                if with_supplements:
                    anc_links = re.findall(r'href="(/src/[^"]+/anc/[^"]+)"', html, re.IGNORECASE)
                    work.supplement_urls = _dedupe_urls(
                        [*work.supplement_urls, *(urljoin("https://arxiv.org", u) for u in anc_links)]
                    )

        work.pdf_urls = expand_oa_pdf_urls([f"https://arxiv.org/pdf/{full_id}", *work.pdf_urls])
        return work

    def _parse_arxiv_atom(self, xml_text: str) -> ResolvedWork | None:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return None
        ns = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
        entry = root.find("a:entry", ns)
        if entry is None:
            return None
        title = _strip_tags(entry.findtext("a:title", default="", namespaces=ns))
        if title == "Error":
            return None
        authors = [
            (a.findtext("a:name", default="", namespaces=ns) or "").strip()
            for a in entry.findall("a:author", ns)
        ]
        authors = [a for a in authors if a]
        pub = entry.findtext("a:published", default="", namespaces=ns)
        doi = normalize_doi(entry.findtext("arxiv:doi", default="", namespaces=ns))
        abstract = _strip_tags(entry.findtext("a:summary", default="", namespaces=ns))
        return ResolvedWork(
            doi=doi,
            title=title,
            authors=authors,
            year=_year_from_val(pub),
            abstract=abstract,
            metadata_source="arxiv",
        )

    # -- DOI Resolution Waterfall --

    async def _resolve_doi(
        self,
        doi: str,
        *,
        hint_url: str | None = None,
        with_supplements: bool = False,
    ) -> ResolvedWork:
        work = ResolvedWork(doi=doi, landing_url=hint_url or f"https://doi.org/{doi}")

        oa_task = self._fetch_openalex(f"doi:{quote(doi, safe='')}")
        unp_task = self._fetch_unpaywall(doi)
        idconv_task = self._fetch_ncbi_idconv(doi)
        oa, unp_pdfs, (pmcid, pmid, pmc_pdfs) = await asyncio.gather(oa_task, unp_task, idconv_task)

        if oa:
            work.merge_from(oa)
        if pmcid:
            work.pmcid = work.pmcid or pmcid
        if pmid:
            work.pmid = work.pmid or pmid
        work.pdf_urls = expand_oa_pdf_urls([*work.pdf_urls, *unp_pdfs, *pmc_pdfs])

        # Crossref enrichment when fields or PDFs are missing
        needs_cr = not work.title or not work.journal or not work.authors or not work.volume or not work.pages
        if needs_cr or not work.pdf_urls:
            cr = await self._fetch_crossref(doi)
            if cr:
                work.merge_from(cr)

        # bioRxiv/medRxiv direct check for 10.1101/ DOIs
        if doi.startswith("10.1101/"):
            rxiv = await self._fetch_rxiv(doi, with_supplements=with_supplements)
            if rxiv:
                work.merge_from(rxiv)

        # Fallback OA sources when no PDF URL discovered yet
        if not work.pdf_urls:
            s2, oabtn, core = await asyncio.gather(
                self._fetch_s2(doi),
                self._fetch_oabtn(doi),
                self._fetch_core(doi),
            )
            if s2:
                work.merge_from(s2)
            work.pdf_urls = expand_oa_pdf_urls([*work.pdf_urls, *oabtn, *core])

        # Landing page probe: resolves real publisher URL (for accurate Tier 2 bucketing),
        # extracts citation_pdf_url (Tier 1.5 Campus VPN fast path), and supplement links
        probe_target = hint_url or work.landing_url or f"https://doi.org/{doi}"
        if probe_target and (not work.pdf_urls or with_supplements or "doi.org" in probe_target):
            probed = await self.http.probe_landing_html(probe_target)
            if probed:
                final_url, html = probed
                if not is_unsupported_chinese_host(final_url):
                    work.landing_url = final_url
                sigs = extract_landing_signals(html, final_url)
                if sigs.pdf_url:
                    work.pdf_urls = expand_oa_pdf_urls([*work.pdf_urls, sigs.pdf_url])
                if with_supplements and sigs.supplement_urls:
                    work.supplement_urls = _dedupe_urls([*work.supplement_urls, *sigs.supplement_urls])

        return work

    # -- PMCID & PMID --

    async def _resolve_pmcid(self, pmcid: str, *, with_supplements: bool) -> ResolvedWork:
        url = f"{EUROPEPMC_BASE}/search?query={quote(f'PMCID:{pmcid}')}&format=json&resultType=core&pageSize=1"
        data = await self.http.get_json(url, min_interval_s=0.15)
        hit = (((data or {}).get("resultList") or {}).get("result") or [None])[0]
        render = f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf"
        pmc_pdf = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/"
        work = ResolvedWork(pmcid=pmcid, pdf_urls=[render, pmc_pdf], metadata_source="europepmc")
        if isinstance(hit, dict):
            work.merge_from(self._parse_epmc_hit(hit))
            if work.doi:
                doi_work = await self._resolve_doi(work.doi, with_supplements=with_supplements)
                work.merge_from(doi_work)
        work.pdf_urls = expand_oa_pdf_urls([render, pmc_pdf, *work.pdf_urls])
        return work

    async def _resolve_pmid(self, pmid: str, *, with_supplements: bool) -> ResolvedWork:
        oa_task = self._fetch_openalex(f"pmid:{pmid}")
        epmc_url = (
            f"{EUROPEPMC_BASE}/search?query={quote(f'EXT_ID:{pmid} AND SRC:MED')}"
            "&format=json&resultType=core&pageSize=1"
        )
        epmc_task = self.http.get_json(epmc_url, min_interval_s=0.15)
        oa, epmc_data = await asyncio.gather(oa_task, epmc_task)
        work = ResolvedWork(pmid=pmid, landing_url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/")
        if oa:
            work.merge_from(oa)
        hit = (((epmc_data or {}).get("resultList") or {}).get("result") or [None])[0]
        if isinstance(hit, dict):
            work.merge_from(self._parse_epmc_hit(hit))
        if work.doi:
            doi_work = await self._resolve_doi(work.doi, with_supplements=with_supplements)
            work.merge_from(doi_work)
        return work

    def _parse_epmc_hit(self, hit: dict[str, Any]) -> ResolvedWork:
        pmcid = normalize_pmcid(hit.get("pmcid"))
        doi = normalize_doi(hit.get("doi"))
        jinfo = hit.get("journalInfo") or {}
        journal = (jinfo.get("journal") or {}).get("title") or hit.get("journalTitle")
        authors = [a.strip() for a in (hit.get("authorString") or "").rstrip(".").split(",") if a.strip()]
        pdfs: list[str] = []
        if pmcid and hit.get("isOpenAccess") == "Y":
            pdfs.append(f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf")
            pdfs.append(f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/")
        pub_types = [t.lower() for t in ((hit.get("pubTypeList") or {}).get("pubType") or [])]
        retracted = any("retract" in t for t in pub_types)
        return ResolvedWork(
            doi=doi,
            pmid=normalize_pmid(hit.get("pmid")),
            pmcid=pmcid,
            title=_strip_tags((hit.get("title") or "").rstrip(".")),
            authors=authors,
            year=_year_from_val(hit.get("pubYear") or hit.get("firstPublicationDate")),
            journal=journal,
            volume=jinfo.get("volume"),
            issue=jinfo.get("issue"),
            pages=hit.get("pageInfo"),
            cited_by=hit.get("citedByCount") if isinstance(hit.get("citedByCount"), int) else None,
            abstract=_strip_tags(hit.get("abstractText")),
            is_retracted=retracted,
            pdf_urls=pdfs,
            metadata_source="europepmc",
        )

    # -- URL & Title --

    async def _resolve_url(self, raw_url: str, *, with_supplements: bool) -> ResolvedWork:
        looks_pdf = bool(re.search(r"\.pdf(?:[?#].*)?$", raw_url, re.IGNORECASE))
        embedded = extract_doi_from_url(raw_url)
        if embedded:
            work = await self._resolve_doi(embedded, hint_url=raw_url, with_supplements=with_supplements)
            if looks_pdf:
                work.pdf_urls = expand_oa_pdf_urls([raw_url, *work.pdf_urls])
            return work
        if looks_pdf:
            return ResolvedWork(landing_url=raw_url, pdf_urls=[raw_url], metadata_source="url")

        probed = await self.http.probe_landing_html(raw_url)
        if not probed:
            return ResolvedWork(landing_url=raw_url, pdf_urls=[raw_url], metadata_source="url")
        final_url, html = probed
        sigs = extract_landing_signals(html, final_url)
        if sigs.doi:
            work = await self._resolve_doi(sigs.doi, hint_url=final_url, with_supplements=with_supplements)
            if sigs.pdf_url:
                work.pdf_urls = expand_oa_pdf_urls([sigs.pdf_url, *work.pdf_urls])
            return work
        if sigs.pmid:
            work = await self._resolve_pmid(sigs.pmid, with_supplements=with_supplements)
            if sigs.pdf_url:
                work.pdf_urls = expand_oa_pdf_urls([sigs.pdf_url, *work.pdf_urls])
            return work
        return ResolvedWork(
            landing_url=final_url,
            pdf_urls=expand_oa_pdf_urls([sigs.pdf_url, final_url]),
            supplement_urls=list(sigs.supplement_urls) if with_supplements else [],
            metadata_source="url",
        )

    async def _resolve_title(self, title: str, *, with_supplements: bool) -> ResolvedWork:
        qs = self._openalex_qs()
        oa_url = f"{OPENALEX_WORKS}?search={quote(title)}&per-page=3&select={OPENALEX_FIELDS}" + (
            f"&{qs}" if qs else ""
        )
        data = await self.http.get_json(oa_url, min_interval_s=0.15)
        for item in (data or {}).get("results") or []:
            cand = self._parse_openalex_work(item)
            if cand.title and title_coverage(title, cand.title) >= 0.6:
                if cand.doi:
                    full = await self._resolve_doi(cand.doi, with_supplements=with_supplements)
                    full.merge_from(cand)
                    return full
                if cand.arxiv_id:
                    full = await self._resolve_arxiv(cand.arxiv_id, None, with_supplements=with_supplements)
                    full.merge_from(cand)
                    return full
                return cand
        return ResolvedWork(title=title, metadata_source="title")


# ---------------------------------------------------------------------------
# Safe Europe PMC Supplementary ZIP Extraction
# ---------------------------------------------------------------------------


def extract_safe_zip(zip_path: Path, dest_dir: Path) -> list[Path]:
    """Safely unpacks an OA supplementary ZIP (rejects traversal, symlinks, encrypted, oversized)."""
    extracted: list[Path] = []
    dest_dir.mkdir(parents=True, exist_ok=True)
    total_unpacked = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_ZIP_ENTRIES:
            infos = infos[:MAX_ZIP_ENTRIES]
        for info in infos:
            if info.flag_bits & 0x1:  # encrypted
                continue
            # Reject symlinks (Unix mode 0120000)
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                continue
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts or "\x00" in name:
                continue
            if total_unpacked + info.file_size > MAX_ZIP_UNPACKED_BYTES:
                continue
            safe_name = Path(name).name
            if not safe_name or safe_name.startswith("."):
                continue
            target = dest_dir / safe_name
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            total_unpacked += target.stat().st_size
            extracted.append(target)
    return extracted


# ---------------------------------------------------------------------------
# Batch Orchestrator
# ---------------------------------------------------------------------------


async def process_one_paper(
    inp: PaperInput,
    out_dir: Path,
    manifest: dict[str, Any],
    manifest_lock: asyncio.Lock,
    resolver: OAResolver,
    downloader: FileDownloader,
    *,
    with_supplements: bool,
    force: bool,
    max_pdf_bytes: int,
    max_supp_bytes: int,
) -> None:
    initial_key = key_for_input(inp)

    # Unsupported Chinese DBs explicitly excluded by scope
    if is_unsupported_chinese_host(inp.raw) or (inp.hint_url and is_unsupported_chinese_host(inp.hint_url)):
        async with manifest_lock:
            manifest["papers"][initial_key] = {
                "raw_input": inp.raw,
                "status": "unsupported_publisher",
                "error_reason": "CNKI / Wanfang / VIP are out of scope for paper-batch-crawling",
                "updated_at": utc_now_iso(),
            }
        return

    # Resume check: skip already downloaded & verified PDF unless --force or supplements still needed
    async with manifest_lock:
        existing = manifest["papers"].get(initial_key)
        if existing and not force and existing.get("status") in DONE_STATUSES:
            pdf_rel = existing.get("pdf_path")
            if pdf_rel and (out_dir / pdf_rel).is_file():
                if not with_supplements or existing.get("supplements_status") in ("done", "none_found"):
                    return

    resolved = await resolver.resolve(inp, with_supplements=with_supplements)

    # Re-key if non-DOI input (title/PMID/URL) resolved to a canonical DOI or arXiv ID
    final_key = canonical_key(
        doi=resolved.doi,
        arxiv_id=resolved.arxiv_id,
        pmcid=resolved.pmcid,
        pmid=resolved.pmid,
        url=resolved.landing_url or (inp.value if inp.kind == "url" else None),
        title=resolved.title or inp.hint_title or inp.value,
    )

    if resolved.landing_url and is_unsupported_chinese_host(resolved.landing_url):
        async with manifest_lock:
            manifest["papers"][final_key] = {
                "raw_input": inp.raw,
                "doi": resolved.doi,
                "title": resolved.title,
                "status": "unsupported_publisher",
                "error_reason": "Resolved to CNKI / Wanfang / VIP (out of scope)",
                "updated_at": utc_now_iso(),
            }
        return

    # Populate metadata entry
    async with manifest_lock:
        if initial_key != final_key and initial_key in manifest["papers"] and final_key not in manifest["papers"]:
            manifest["papers"][final_key] = manifest["papers"].pop(initial_key)
        entry = manifest["papers"].setdefault(final_key, {"raw_input": inp.raw})
        entry.update({
            "raw_input": entry.get("raw_input") or inp.raw,
            "doi": resolved.doi or entry.get("doi"),
            "arxiv_id": resolved.arxiv_id or entry.get("arxiv_id"),
            "pmid": resolved.pmid or entry.get("pmid"),
            "pmcid": resolved.pmcid or entry.get("pmcid"),
            "title": resolved.title or entry.get("title") or inp.hint_title,
            "authors": resolved.authors or entry.get("authors") or [],
            "year": resolved.year or entry.get("year") or inp.hint_year,
            "journal": resolved.journal or entry.get("journal"),
            "publisher": resolved.publisher or entry.get("publisher"),
            "volume": resolved.volume or entry.get("volume"),
            "issue": resolved.issue or entry.get("issue"),
            "pages": resolved.pages or entry.get("pages"),
            "cited_by": resolved.cited_by if resolved.cited_by is not None else entry.get("cited_by"),
            "abstract": resolved.abstract or entry.get("abstract"),
            "is_retracted": resolved.is_retracted or entry.get("is_retracted", False),
            "landing_url": resolved.landing_url or entry.get("landing_url"),
            "hint_bib_key": inp.hint_bib_key or entry.get("hint_bib_key"),
            "candidate_pdf_urls": resolved.pdf_urls,
            "candidate_supplement_urls": resolved.supplement_urls,
            "publisher_bucket": classify_publisher_bucket(
                resolved.landing_url or (f"https://doi.org/{resolved.doi}" if resolved.doi else None),
                resolved.publisher,
            ),
            "updated_at": utc_now_iso(),
        })
        if not entry.get("paper_stem"):
            used_stems = {p["paper_stem"] for k, p in manifest["papers"].items() if k != final_key and p.get("paper_stem")}
            entry["paper_stem"] = build_paper_stem(entry, used_stems, final_key)
        already_have_pdf = (
            not force
            and entry.get("status") in DONE_STATUSES
            and entry.get("pdf_path")
            and (out_dir / entry["pdf_path"]).is_file()
        )

    # Attempt Tier 1 OA PDF download across candidate URLs
    refusals: list[str] = []
    if not already_have_pdf:
        pdf_saved = False
        safe_stage_name = re.sub(r"[^A-Za-z0-9._-]+", "_", final_key)[:80]
        for idx, cand_url in enumerate(resolved.pdf_urls):
            stage_path = downloader.staging_dir / f"{safe_stage_name}_{idx}.pdf.part"
            outcome = await downloader.download_to_file(
                cand_url, stage_path, max_bytes=max_pdf_bytes, is_supplement=False
            )
            # If HTML landing page returned, try 1-hop citation_pdf_url
            if outcome.is_html and outcome.html_text:
                stand_in = detect_stand_in(outcome.html_text)
                if stand_in:
                    refusals.append(f"{urlparse(cand_url).hostname}: {stand_in}")
                    continue
                sigs = extract_landing_signals(outcome.html_text, outcome.final_url or cand_url)
                if sigs.pdf_url and sigs.pdf_url != cand_url:
                    outcome = await downloader.download_to_file(
                        sigs.pdf_url, stage_path, max_bytes=max_pdf_bytes, is_supplement=False
                    )
                else:
                    refusals.append(f"{urlparse(cand_url).hostname}: landing_page_no_pdf")
                    continue

            if not outcome.ok or not outcome.path:
                refusals.append(f"{urlparse(cand_url).hostname}: {outcome.error or 'download_failed'}")
                continue

            val = validate_pdf_file(
                outcome.path,
                expected_doi=resolved.doi,
                expected_arxiv=resolved.arxiv_id,
                expected_title=resolved.title or inp.hint_title,
                max_bytes=max_pdf_bytes,
            )
            if not val.ok:
                outcome.path.unlink(missing_ok=True)
                refusals.append(f"{urlparse(cand_url).hostname}: {val.error}")
                continue

            async with manifest_lock:
                entry = manifest["papers"][final_key]
                store_paper_pdf(out_dir, manifest, final_key, outcome.path, move=True)
                entry.update({
                    "status": "downloaded_oa",
                    "download_tier": "tier1_oa",
                    "downloader": outcome.downloader,
                    "oa_source": urlparse(outcome.final_url or cand_url).hostname,
                    "source_url": outcome.final_url or cand_url,
                    "sha256": val.sha256,
                    "page_count": val.page_count,
                    "identity_status": val.identity_status,
                    "title_score": val.title_score,
                    "error_reason": None,
                    "updated_at": utc_now_iso(),
                })
            pdf_saved = True
            break

        if not pdf_saved:
            async with manifest_lock:
                entry = manifest["papers"][final_key]
                entry["status"] = "pending_browser"
                entry["error_reason"] = (
                    "; ".join(refusals[:4]) if refusals else "No open-access PDF URL found"
                )
                entry["updated_at"] = utc_now_iso()

    # Optional OA Supplementary Materials (ONLY when --with-supplements is set)
    if with_supplements:
        supp_added = 0
        # 1. Europe PMC supplementary ZIP if PMCID is known
        pmcid = resolved.pmcid
        if pmcid:
            epmc_supp_url = f"{EUROPEPMC_BASE}/{pmcid}/supplementaryFiles"
            zip_stage = downloader.staging_dir / f"{pmcid}_supps.zip"
            z_out = await downloader.download_to_file(
                epmc_supp_url,
                zip_stage,
                max_bytes=max_supp_bytes,
                is_supplement=True,
                accept_pdf_or_html=False,
            )
            if z_out.ok and z_out.path and zipfile.is_zipfile(z_out.path):
                with tempfile.TemporaryDirectory(dir=downloader.staging_dir) as tmpdir:
                    for extracted in extract_safe_zip(z_out.path, Path(tmpdir)):
                        async with manifest_lock:
                            _, added = store_supplement_file(
                                out_dir,
                                manifest,
                                final_key,
                                extracted,
                                orig_name=extracted.name,
                                source_url=epmc_supp_url,
                                move=True,
                            )
                            if added:
                                supp_added += 1
                z_out.path.unlink(missing_ok=True)
            elif z_out.path:
                z_out.path.unlink(missing_ok=True)

        # 2. Direct supplement links discovered on bioRxiv / arXiv / OA landing pages
        for s_idx, s_url in enumerate(resolved.supplement_urls[:12]):
            orig = Path(urlparse(s_url).path).name or f"supplement_{s_idx + 1}.bin"
            s_stage = downloader.staging_dir / f"supp_{s_idx}_{re.sub(r'[^A-Za-z0-9._-]+', '_', orig)[:60]}"
            s_out = await downloader.download_to_file(
                s_url,
                s_stage,
                max_bytes=max_supp_bytes,
                is_supplement=True,
                accept_pdf_or_html=False,
            )
            if s_out.ok and s_out.path:
                # Reject tiny HTML login walls saved as supplements
                head = s_out.path.read_bytes()[:512].lstrip().lower()
                if head.startswith((b"<!doctype html", b"<html")):
                    s_out.path.unlink(missing_ok=True)
                    continue
                async with manifest_lock:
                    _, added = store_supplement_file(
                        out_dir,
                        manifest,
                        final_key,
                        s_out.path,
                        orig_name=orig,
                        source_url=s_out.final_url or s_url,
                        move=True,
                    )
                    if added:
                        supp_added += 1

        async with manifest_lock:
            entry = manifest["papers"][final_key]
            if supp_added > 0 or entry.get("supplements"):
                entry["supplements_status"] = "done"
            elif entry.get("status") != "downloaded_oa":
                entry["supplements_status"] = "pending_browser"
            else:
                entry["supplements_status"] = "none_found"


async def run_batch(args: argparse.Namespace) -> dict[str, Any]:
    load_dotenv_files()
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    inputs: list[PaperInput] = []
    for fpath in args.input or []:
        inputs.extend(load_inputs_from_file(Path(fpath).expanduser().resolve()))
    for raw in [*(args.dois or []), *(args.refs or [])]:
        parsed = parse_paper_input(raw)
        if parsed:
            inputs.append(parsed)
    inputs = deduplicate_inputs(inputs)
    if not inputs:
        raise SystemExit("No valid paper identifiers found in inputs.")

    manifest = load_manifest(out_dir)
    if args.with_supplements:
        manifest["with_supplements"] = True

    email = (
        args.email
        or os.environ.get("UNPAYWALL_EMAIL")
        or os.environ.get("OPENALEX_MAILTO")
        or os.environ.get("CROSSREF_MAILTO")
        or os.environ.get("USER_EMAIL")
    )
    http = PoliteHttpClient(contact_email=email)
    resolver = OAResolver(
        http,
        email=email,
        openalex_api_key=os.environ.get("OPENALEX_API_KEY"),
        s2_api_key=os.environ.get("SEMANTIC_SCHOLAR_API_KEY"),
        ncbi_api_key=os.environ.get("NCBI_API_KEY"),
        core_api_key=os.environ.get("CORE_API_KEY"),
    )
    staging_dir = out_dir / ".staging"
    downloader = FileDownloader(http, mode=args.downloader, staging_dir=staging_dir)
    manifest_lock = asyncio.Lock()
    sem = asyncio.Semaphore(max(1, min(args.concurrency, 8)))

    async def _worker(item: PaperInput) -> None:
        async with sem:
            await process_one_paper(
                item,
                out_dir,
                manifest,
                manifest_lock,
                resolver,
                downloader,
                with_supplements=args.with_supplements,
                force=args.force,
                max_pdf_bytes=int(args.max_pdf_mb * 1024 * 1024),
                max_supp_bytes=int(args.max_supp_mb * 1024 * 1024),
            )
            async with manifest_lock:
                save_manifest_and_exports(out_dir, manifest)

    try:
        await asyncio.gather(*(_worker(item) for item in inputs))
    finally:
        await http.close()
        shutil.rmtree(staging_dir, ignore_errors=True)

    save_manifest_and_exports(out_dir, manifest)
    summary = summarize_manifest(manifest)
    summary["downloader_engine"] = downloader.active_engine_label
    summary["out_dir"] = str(out_dir)
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Tier 1 OA batch paper fetcher with aria2c acceleration and publisher-bucketed paywall queue."
    )
    p.add_argument("-i", "--input", action="append", help="Input file (.txt, .md, .csv, .tsv, .bib, .ris, .json, .jsonl). Repeatable.")
    p.add_argument("--dois", nargs="+", help="One or more DOIs (preferred identifier).")
    p.add_argument("--refs", nargs="+", help="One or more mixed references (DOI, arXiv, PMID, PMCID, URL, title).")
    p.add_argument("-o", "--out", required=True, help="Output directory for manifest, references.bib, metadata.csv, and papers/.")
    p.add_argument("--with-supplements", action="store_true", help="Also fetch supplementary materials and place them in the same folder as the paper PDF (default: main PDF only).")
    p.add_argument("--downloader", choices=("auto", "aria2c", "curl", "httpx"), default="auto", help="Download backend (default: auto, prefers aria2c -> curl -> httpx).")
    p.add_argument("--concurrency", type=int, default=4, help="Concurrent papers to resolve/download (1..8, default: 4).")
    p.add_argument("--email", help="Contact email for Unpaywall / OpenAlex / Crossref polite pools.")
    p.add_argument("--max-pdf-mb", type=float, default=100.0, help="Max PDF file size in MB (default: 100).")
    p.add_argument("--max-supp-mb", type=float, default=150.0, help="Max single supplement size in MB (default: 150).")
    p.add_argument("--force", action="store_true", help="Re-attempt papers already downloaded in manifest.json.")
    p.add_argument("--json-summary", action="store_true", help="Print compact JSON summary to stdout.")
    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    summary = asyncio.run(run_batch(args))
    if args.json_summary:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(f"Output directory : {summary['out_dir']}")
        print(f"Downloader       : {summary['downloader_engine']}")
        print(f"Total papers     : {summary['total']}")
        print(f"Status breakdown : {json.dumps(summary['counts'], ensure_ascii=False)}")
        if summary["total_supplements"]:
            print(f"Supplements saved: {summary['total_supplements']}")
        print(f"Remaining (Tier2): {summary['remaining_for_browser']} {json.dumps(summary['remaining_buckets'], ensure_ascii=False)}")
        print("Artifacts written: manifest.json, references.bib, metadata.csv, paywalled_queue.json")


if __name__ == "__main__":
    main()
