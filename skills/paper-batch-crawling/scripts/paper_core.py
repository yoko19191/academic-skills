"""Shared core domain logic for the paper-batch-crawling skill.

Provides:
- DOI-first batch input parsing (.txt, .md, .csv, .tsv, .bib, .ris, .json, .jsonl)
- Identifier normalization (DOI, arXiv, PMID, PMCID, bioRxiv/medRxiv, URL, Title)
- Concise journal abbreviation & deterministic `{year}_{journal}_{first_author}_{short_title}` naming
- HTML stand-in detection (bot-check / blocked / JS shell) and landing-page signal extraction
- PDF validation & first-page identity verification (pypdf with pdftotext/basic fallback)
- Atomic manifest state management + auto-promotion of flat PDF -> folder when supplements arrive
- Standardized BibTeX (`references.bib`), CSV (`metadata.csv`), and publisher-bucketed `paywalled_queue.json`
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlparse

# ---------------------------------------------------------------------------
# Constants & Regexes
# ---------------------------------------------------------------------------

ARXIV_DOI_RE = re.compile(
    r"^(?:https?://(?:dx\.|www\.)?doi\.org/|doi:\s*)?10\.48550/arxiv\.(.+)$",
    re.IGNORECASE,
)
ARXIV_NEW_RE = re.compile(r"^(\d{4}\.\d{4,5})(v\d+)?$", re.IGNORECASE)
ARXIV_OLD_RE = re.compile(r"^([a-z-]+(?:\.[a-z]{2})?/\d{7})(v\d+)?$", re.IGNORECASE)
ARXIV_URL_RE = re.compile(
    r"^https?://(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/(.+?)(?:\.pdf)?/?(?:[?#].*)?$",
    re.IGNORECASE,
)

DOI_PREFIX_RE = re.compile(r"^(?:doi\s*[:：]\s*|https?://(?:dx\.|www\.)?doi\.org/)", re.IGNORECASE)
BARE_DOI_RE = re.compile(r"^(10\.\d{4,9}/[^\s\"'<>]+)$", re.IGNORECASE)
INLINE_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>]+)", re.IGNORECASE)

RXIV_URL_RE = re.compile(
    r"^https?://(?:www\.)?(?:bio|med)rxiv\.org/content/(10\.1101/\d+(?:\.\d+)*)(?:v\d+)?(?:[./?#].*)?$",
    re.IGNORECASE,
)

PMCID_RE = re.compile(r"^(PMC\d{4,10})$", re.IGNORECASE)
PMC_URL_RE = re.compile(
    r"^https?://(?:www\.)?(?:ncbi\.nlm\.nih\.gov/pmc/articles|pmc\.ncbi\.nlm\.nih\.gov/articles|europepmc\.org/article/PMC)/(PMC\d{4,10})",
    re.IGNORECASE,
)
PMID_PREFIX_RE = re.compile(r"^pmid\s*[:：\s]\s*(\d{4,10})$", re.IGNORECASE)
PMID_URL_RE = re.compile(
    r"^https?://(?:(?:www\.|pubmed\.)?ncbi\.nlm\.nih\.gov/(?:pubmed/)?|europepmc\.org/article/MED/)(\d{4,10})(?:/?(?:[?#].*)?)?$",
    re.IGNORECASE,
)
BARE_PMID_RE = re.compile(r"^\d{6,9}$")

EXCLUDED_DOI_URL_RE = re.compile(
    r"(?:unpaywall|oadoi|mailto:|redirect|/(?:share|login|sign|personalize|oauth))",
    re.IGNORECASE,
)
EMBEDDED_DOI_URL_RE = re.compile(
    r"/(?:doi/(?:(?:abs|full|pdf|epdf|pdfplus|book|chapter)/)?|(?:article|articles|chapter|chapters|content)/)(10\.\d{4,9}/[^?#\s\"'<>]+)",
    re.IGNORECASE,
)
DOI_PATH_SUFFIX_RE = re.compile(
    r"/(?:abstract|full|pdf|epdf|pdfplus|metrics|references|html|meta|suppl|figures?)$",
    re.IGNORECASE,
)

UNSUPPORTED_CHINESE_HOSTS = (
    "cnki.net",
    "wanfangdata.com.cn",
    "cqvip.com",
    "vipexam.cn",
)

# First-page PDF identity stamps (ported from tumbleweed paper-identity.ts)
ARXIV_STAMP_RE = re.compile(r"\barXiv:\s?(\d{4}\.\d{4,5})(v\d+)?\b", re.IGNORECASE)
ARXIV_OLD_STAMP_RE = re.compile(r"\barXiv:\s?([a-z-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?\b", re.IGNORECASE)
LABELLED_DOI_RE = re.compile(
    r"(?:\bdoi\b\s*[:：]?\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/[^\s\"'<>,;]+)",
    re.IGNORECASE,
)
PMCID_STAMP_RE = re.compile(r"\b(PMC\d{4,10})\b", re.IGNORECASE)
LABELLED_PMID_RE = re.compile(r"\bPMID\s*[:：]?\s*(\d{4,10})\b", re.IGNORECASE)

TITLE_MATCH_MIN = 0.65

# Stand-in page detection (ported from tumbleweed page-check.ts)
STAND_IN_MAX_CHARS = 3_500
SHELL_PATTERNS = [
    re.compile(r"enable javascript", re.IGNORECASE),
    re.compile(r"javascript (?:is )?(?:required|disabled|turned off)", re.IGNORECASE),
    re.compile(r"requires javascript", re.IGNORECASE),
    re.compile(r"you need to enable javascript to run this app", re.IGNORECASE),
    re.compile(r"website fallback message", re.IGNORECASE),
    re.compile(r"(?:启用|开启|打开)\s*javascript", re.IGNORECASE),
]
BOT_CHECK_PATTERNS = [
    re.compile(r"just a moment\.\.\.", re.IGNORECASE),
    re.compile(r"checking (?:if the site connection is secure|your browser)", re.IGNORECASE),
    re.compile(r"verify (?:that )?you are (?:a )?human", re.IGNORECASE),
    re.compile(r"attention required!? \| cloudflare", re.IGNORECASE),
    re.compile(r"enable javascript and cookies to continue", re.IGNORECASE),
    re.compile(r"ddos protection by", re.IGNORECASE),
    re.compile(r"are you a robot", re.IGNORECASE),
    re.compile(r"正在检查(?:您的)?浏览器"),
    re.compile(r"请完成安全验证"),
]
BLOCKED_PATTERNS = [
    re.compile(r"^#*\s*access denied\b", re.IGNORECASE | re.MULTILINE),
    re.compile(r"you(?:'ve| have) been (?:incorrectly )?blocked", re.IGNORECASE),
    re.compile(r"^#*\s*403 forbidden\b", re.IGNORECASE | re.MULTILINE),
    re.compile(r"your (?:request|access) (?:has been|was) (?:blocked|denied)", re.IGNORECASE),
    re.compile(r"访问被拒绝|拒绝访问"),
]

# Curated journal abbreviations for concise filenames
JOURNAL_ABBREV_MAP: dict[str, str] = {
    # Nature portfolio
    "nature": "Nature",
    "nature biotechnology": "Nat-Biotechnol",
    "nature methods": "Nat-Methods",
    "nature medicine": "Nat-Med",
    "nature genetics": "Nat-Genet",
    "nature communications": "Nat-Commun",
    "nature structural & molecular biology": "Nat-Struct-Mol-Biol",
    "nature structural and molecular biology": "Nat-Struct-Mol-Biol",
    "nature chemical biology": "Nat-Chem-Biol",
    "nature machine intelligence": "Nat-Mach-Intell",
    "nature computational science": "Nat-Comput-Sci",
    "nature protocols": "Nat-Protoc",
    "nature chemistry": "Nat-Chem",
    "nature physics": "Nat-Phys",
    "nature materials": "Nat-Mater",
    "nature nanotechnology": "Nat-Nanotechnol",
    "nature immunology": "Nat-Immunol",
    "nature neuroscience": "Nat-Neurosci",
    "nature cell biology": "Nat-Cell-Biol",
    "nature metabolism": "Nat-Metab",
    "nature cancer": "Nat-Cancer",
    "nature microbiology": "Nat-Microbiol",
    "nature biomedical engineering": "Nat-Biomed-Eng",
    "nature reviews drug discovery": "Nat-Rev-Drug-Discov",
    "nature reviews genetics": "Nat-Rev-Genet",
    "nature reviews molecular cell biology": "Nat-Rev-Mol-Cell-Biol",
    "nature reviews immunology": "Nat-Rev-Immunol",
    "nature reviews cancer": "Nat-Rev-Cancer",
    "nature reviews microbiology": "Nat-Rev-Microbiol",
    "nature reviews chemistry": "Nat-Rev-Chem",
    "nature reviews materials": "Nat-Rev-Mater",
    "nature reviews physics": "Nat-Rev-Phys",
    "nature reviews methods primers": "Nat-Rev-Methods",
    "scientific reports": "Sci-Rep",
    "communications biology": "Commun-Biol",
    "communications chemistry": "Commun-Chem",
    # Science / AAAS
    "science": "Science",
    "science advances": "Sci-Adv",
    "science translational medicine": "Sci-Transl-Med",
    "science immunology": "Sci-Immunol",
    "science signaling": "Sci-Signal",
    "science robotics": "Sci-Robot",
    # Cell Press
    "cell": "Cell",
    "cell stem cell": "Cell-Stem-Cell",
    "cell metabolism": "Cell-Metab",
    "cell systems": "Cell-Syst",
    "cell reports": "Cell-Rep",
    "cell reports medicine": "Cell-Rep-Med",
    "cell host & microbe": "Cell-Host-Microbe",
    "cell host and microbe": "Cell-Host-Microbe",
    "cell chemical biology": "Cell-Chem-Biol",
    "cell genomics": "Cell-Genom",
    "molecular cell": "Mol-Cell",
    "developmental cell": "Dev-Cell",
    "cancer cell": "Cancer-Cell",
    "immunity": "Immunity",
    "neuron": "Neuron",
    "current biology": "Curr-Biol",
    "structure": "Structure",
    "chem": "Chem",
    "matter": "Matter",
    "joule": "Joule",
    "iscience": "iScience",
    "trends in biotechnology": "Trends-Biotechnol",
    "trends in biochemical sciences": "Trends-Biochem-Sci",
    "trends in cell biology": "Trends-Cell-Biol",
    "trends in genetics": "Trends-Genet",
    # General / Medical / Bio
    "proceedings of the national academy of sciences": "PNAS",
    "proceedings of the national academy of sciences of the united states of america": "PNAS",
    "pnas": "PNAS",
    "new england journal of medicine": "NEJM",
    "the new england journal of medicine": "NEJM",
    "lancet": "Lancet",
    "the lancet": "Lancet",
    "the lancet oncology": "Lancet-Oncol",
    "jama": "JAMA",
    "bmj": "BMJ",
    "nucleic acids research": "NAR",
    "genome research": "Genome-Res",
    "genome biology": "Genome-Biol",
    "genome medicine": "Genome-Med",
    "bioinformatics": "Bioinformatics",
    "briefings in bioinformatics": "Brief-Bioinform",
    "plos biology": "PLOS-Biol",
    "plos computational biology": "PLOS-Comput-Biol",
    "plos genetics": "PLOS-Genet",
    "plos one": "PLOS-ONE",
    "elife": "eLife",
    "embo journal": "EMBO-J",
    "the embo journal": "EMBO-J",
    "embo reports": "EMBO-Rep",
    "molecular systems biology": "Mol-Syst-Biol",
    "journal of biological chemistry": "JBC",
    "journal of molecular biology": "JMB",
    "protein science": "Protein-Sci",
    "biophysical journal": "Biophys-J",
    "annual review of biochemistry": "Annu-Rev-Biochem",
    "annual review of genetics": "Annu-Rev-Genet",
    "annual review of immunology": "Annu-Rev-Immunol",
    "journal of clinical investigation": "JCI",
    "journal of experimental medicine": "JEM",
    "blood": "Blood",
    "gastroenterology": "Gastroenterology",
    "circulation": "Circulation",
    # Chemistry & Materials
    "journal of the american chemical society": "JACS",
    "angewandte chemie international edition": "Angew-Chem",
    "angewandte chemie": "Angew-Chem",
    "chemical reviews": "Chem-Rev",
    "chemical society reviews": "Chem-Soc-Rev",
    "chemical science": "Chem-Sci",
    "journal of medicinal chemistry": "J-Med-Chem",
    "acs nano": "ACS-Nano",
    "acs central science": "ACS-Cent-Sci",
    "acs catalysis": "ACS-Catal",
    "acs chemical biology": "ACS-Chem-Biol",
    "journal of chemical information and modeling": "JCIM",
    "journal of chemical theory and computation": "JCTC",
    "journal of organic chemistry": "JOC",
    "organic letters": "Org-Lett",
    "nano letters": "Nano-Lett",
    "analytical chemistry": "Anal-Chem",
    "biochemistry": "Biochemistry",
    "advanced materials": "Adv-Mater",
    "advanced functional materials": "Adv-Funct-Mater",
    "advanced energy materials": "Adv-Energy-Mater",
    "advanced science": "Adv-Sci",
    "small": "Small",
    "accounts of chemical research": "Acc-Chem-Res",
    "energy & environmental science": "Energy-Environ-Sci",
    # Physics & CS / ML
    "physical review letters": "PRL",
    "physical review x": "PRX",
    "physical review a": "PRA",
    "physical review b": "PRB",
    "physical review d": "PRD",
    "physical review e": "PRE",
    "reviews of modern physics": "Rev-Mod-Phys",
    "journal of chemical physics": "JCP",
    "journal of machine learning research": "JMLR",
    "transactions on machine learning research": "TMLR",
    "ieee transactions on pattern analysis and machine intelligence": "IEEE-TPAMI",
    "ieee transactions on medical imaging": "IEEE-TMI",
    "ieee transactions on visualization and computer graphics": "IEEE-TVCG",
    "advances in neural information processing systems": "NeurIPS",
    "neural information processing systems": "NeurIPS",
    "international conference on machine learning": "ICML",
    "international conference on learning representations": "ICLR",
    "ieee/cvf conference on computer vision and pattern recognition": "CVPR",
    "conference on computer vision and pattern recognition": "CVPR",
    "international conference on computer vision": "ICCV",
    "european conference on computer vision": "ECCV",
    "proceedings of the acl": "ACL",
    "communications of the acm": "CACM",
    # Preprints
    "arxiv": "arXiv",
    "biorxiv": "bioRxiv",
    "medrxiv": "medRxiv",
    "chemrxiv": "ChemRxiv",
    "ssrn": "SSRN",
    "research square": "Res-Sq",
}

ISO4_WORD_ABBREV: dict[str, str] = {
    "journal": "J",
    "international": "Int",
    "american": "Am",
    "european": "Eur",
    "british": "Br",
    "society": "Soc",
    "proceedings": "Proc",
    "transactions": "Trans",
    "review": "Rev",
    "reviews": "Rev",
    "letter": "Lett",
    "letters": "Lett",
    "biotechnology": "Biotechnol",
    "molecular": "Mol",
    "biology": "Biol",
    "biological": "Biol",
    "chemistry": "Chem",
    "chemical": "Chem",
    "biochemistry": "Biochem",
    "biochemical": "Biochem",
    "physics": "Phys",
    "physical": "Phys",
    "computational": "Comput",
    "computing": "Comput",
    "computer": "Comput",
    "medicine": "Med",
    "medical": "Med",
    "clinical": "Clin",
    "genetics": "Genet",
    "genetic": "Genet",
    "genomics": "Genomics",
    "engineering": "Eng",
    "science": "Sci",
    "sciences": "Sci",
    "scientific": "Sci",
    "communications": "Commun",
    "communication": "Commun",
    "research": "Res",
    "systems": "Syst",
    "system": "Syst",
    "materials": "Mater",
    "applied": "Appl",
    "annual": "Annu",
    "national": "Natl",
    "academy": "Acad",
    "quarterly": "Q",
    "bulletin": "Bull",
    "archives": "Arch",
    "annals": "Ann",
    "frontiers": "Front",
    "advances": "Adv",
    "advanced": "Adv",
    "current": "Curr",
    "experimental": "Exp",
    "general": "Gen",
    "structural": "Struct",
    "neuroscience": "Neurosci",
    "immunology": "Immunol",
    "microbiology": "Microbiol",
    "pharmacology": "Pharmacol",
    "oncology": "Oncol",
    "cardiology": "Cardiol",
    "environmental": "Environ",
    "technology": "Technol",
    "information": "Inf",
    "artificial": "Artif",
    "intelligence": "Intell",
    "learning": "Learn",
    "software": "Softw",
    "electronics": "Electron",
    "biomedical": "Biomed",
    "pharmaceutical": "Pharm",
    "therapeutics": "Ther",
    "diagnostics": "Diagn",
    "cellular": "Cell",
    "developmental": "Dev",
    "evolutionary": "Evol",
    "statistical": "Stat",
    "mathematical": "Math",
    "theoretical": "Theor",
    "analytical": "Anal",
    "organic": "Org",
    "inorganic": "Inorg",
    "synthetic": "Synth",
    "reports": "Rep",
    "methods": "Methods",
    "protocols": "Protoc",
    "conference": "Conf",
    "symposium": "Symp",
    "workshop": "Worksh",
}

STOP_WORDS = frozenset({
    "a", "an", "the", "of", "in", "on", "for", "to", "and", "or",
    "with", "by", "from", "via", "at", "as", "into", "using", "toward",
    "towards", "over", "under", "between", "through", "about", "its",
})

JOURNAL_STOP_WORDS = frozenset({"of", "the", "in", "and", "for", "on", "de", "la", "et", "der", "und"})

PUBLISHER_BUCKETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sciencedirect.com", ("sciencedirect.com", "elsevier.com")),
    ("nature.com", ("nature.com",)),
    ("link.springer.com", ("springer.com", "springernature.com", "biomedcentral.com")),
    ("onlinelibrary.wiley.com", ("wiley.com", "wiley.org")),
    ("ieeexplore.ieee.org", ("ieee.org",)),
    ("pubs.acs.org", ("acs.org",)),
    ("tandfonline.com", ("tandfonline.com", "taylorfrancis.com")),
    ("academic.oup.com", ("oup.com",)),
    ("cambridge.org", ("cambridge.org",)),
    ("journals.sagepub.com", ("sagepub.com",)),
    ("science.org", ("science.org", "sciencemag.org")),
    ("cell.com", ("cell.com", "thelancet.com")),
    ("pnas.org", ("pnas.org",)),
    ("pubs.rsc.org", ("rsc.org",)),
    ("journals.aps.org", ("aps.org",)),
    ("pubs.aip.org", ("aip.org",)),
    ("dl.acm.org", ("acm.org",)),
    ("nejm.org", ("nejm.org",)),
    ("jamanetwork.com", ("jamanetwork.com",)),
    ("annualreviews.org", ("annualreviews.org",)),
    ("mdpi.com", ("mdpi.com",)),
    ("frontiersin.org", ("frontiersin.org",)),
)

# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PaperInput:
    raw: str
    kind: str  # doi | arxiv | pmid | pmcid | url | title
    value: str
    version: str | None = None
    hint_url: str | None = None
    hint_title: str | None = None
    hint_year: int | None = None
    hint_bib_key: str | None = None


@dataclass(frozen=True)
class LandingSignals:
    pdf_url: str | None = None
    doi: str | None = None
    pmid: str | None = None
    supplement_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class PdfValidationResult:
    ok: bool
    bytes_size: int = 0
    sha256: str | None = None
    page_count: int | None = None
    verification_mode: str = "basic"  # pypdf | pdftotext | basic
    identity_status: str = "unverified"  # verified_id | verified_title | scanned_unverified | mismatch | unverified
    title_score: float | None = None
    detected_doi: str | None = None
    detected_arxiv: str | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Environment / .env Helper
# ---------------------------------------------------------------------------


def load_dotenv_files(extra_paths: list[Path] | None = None) -> None:
    """Loads key=value pairs from ~/.env and optional local .env without overriding existing env."""
    candidates: list[Path] = [Path.home() / ".env", Path.cwd() / ".env"]
    if extra_paths:
        candidates.extend(extra_paths)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key or key in os.environ:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            os.environ[key] = val


# ---------------------------------------------------------------------------
# Identifier Normalization & Input Parsing
# ---------------------------------------------------------------------------


def is_unsupported_chinese_host(url_or_text: str) -> bool:
    try:
        host = urlparse(url_or_text).hostname or ""
    except ValueError:
        host = ""
    host_l = host.lower()
    if any(host_l == h or host_l.endswith(f".{h}") for h in UNSUPPORTED_CHINESE_HOSTS):
        return True
    lowered = url_or_text.lower()
    return any(h in lowered for h in UNSUPPORTED_CHINESE_HOSTS)


def clean_doi(raw: str) -> str | None:
    cleaned = DOI_PREFIX_RE.sub("", raw.strip())
    cleaned = unquote(cleaned).rstrip(".,;)]}>\"'").strip().lower()
    m = BARE_DOI_RE.match(cleaned)
    return m.group(1) if m else None


def normalize_doi(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    if ARXIV_DOI_RE.match(value.strip()):
        return None
    return clean_doi(value)


def normalize_arxiv(value: str | None) -> tuple[str, str | None] | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    m_doi = ARXIV_DOI_RE.match(text)
    if m_doi:
        candidate = m_doi.group(1)
    else:
        m_url = ARXIV_URL_RE.match(text)
        if m_url:
            candidate = unquote(m_url.group(1))
        else:
            candidate = re.sub(r"^arxiv\s*[:：]\s*", "", text, flags=re.IGNORECASE)
    candidate = re.sub(r"\.pdf$", "", candidate.strip(), flags=re.IGNORECASE)
    m = ARXIV_NEW_RE.match(candidate) or ARXIV_OLD_RE.match(candidate)
    if not m:
        return None
    base = m.group(1).lower()
    ver = m.group(2).lower() if m.group(2) else None
    return base, ver


def normalize_pmcid(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    m = PMCID_RE.match(text) or PMC_URL_RE.match(text)
    return m.group(1).upper() if m else None


def normalize_pmid(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    m = PMID_PREFIX_RE.match(text) or PMID_URL_RE.match(text)
    raw_num = m.group(1) if m else (text if BARE_PMID_RE.match(text) else None)
    if not raw_num:
        return None
    stripped = raw_num.lstrip("0")
    return stripped or None


def extract_doi_from_url(raw_url: str) -> str | None:
    if EXCLUDED_DOI_URL_RE.search(raw_url):
        return None
    m_rxiv = RXIV_URL_RE.match(raw_url.strip())
    if m_rxiv:
        return clean_doi(m_rxiv.group(1))
    decoded = unquote(raw_url)
    m = EMBEDDED_DOI_URL_RE.search(decoded)
    if not m:
        return None
    candidate = m.group(1).rstrip("/")
    while DOI_PATH_SUFFIX_RE.search(candidate):
        candidate = DOI_PATH_SUFFIX_RE.sub("", candidate)
    candidate = re.sub(r"\.pdf$", "", candidate, flags=re.IGNORECASE)
    return clean_doi(candidate)


def extract_pmcid_from_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not (host.endswith("ncbi.nlm.nih.gov") or host.endswith("europepmc.org")):
        return None
    qs = parse_qs(parsed.query)
    for accid in qs.get("accid", []):
        if PMCID_RE.match(accid):
            return accid.upper()
    m = re.search(r"/(?:pmc/articles|articles|article/PMC)/(PMC\d{4,10})(?:/|$)", parsed.path, re.IGNORECASE)
    return m.group(1).upper() if m else None


def pmc_pdf_urls_from(raw_url: str | None) -> list[str]:
    pmcid = extract_pmcid_from_url(raw_url)
    if not pmcid:
        return []
    return [
        f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf",
        f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/",
    ]


def parse_paper_input(
    raw: str,
    *,
    hint_title: str | None = None,
    hint_year: int | None = None,
    hint_bib_key: str | None = None,
) -> PaperInput | None:
    """Classifies one user input string into a canonical PaperInput (DOI-preferred)."""
    text = raw.strip()
    if not text:
        return None

    # Markdown link: [label](target) -> extract target
    md_link = re.match(r"^\[([^\]]+)\]\((https?://[^)]+)\)$", text)
    if md_link:
        hint_title = hint_title or md_link.group(1).strip()
        text = md_link.group(2).strip()

    # 1. arXiv DOI or arXiv ID / URL
    arx = normalize_arxiv(text)
    if arx and (
        ARXIV_DOI_RE.match(text)
        or ARXIV_URL_RE.match(text)
        or re.match(r"^(?:arxiv\s*[:：]\s*)?(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]{2})?/\d{7})(?:v\d+)?$", text, re.IGNORECASE)
    ):
        return PaperInput(
            raw=raw.strip(),
            kind="arxiv",
            value=arx[0],
            version=arx[1],
            hint_title=hint_title,
            hint_year=hint_year,
            hint_bib_key=hint_bib_key,
        )

    # 2. bioRxiv / medRxiv URL -> DOI
    m_rxiv = RXIV_URL_RE.match(text)
    if m_rxiv:
        doi = clean_doi(m_rxiv.group(1))
        if doi:
            return PaperInput(
                raw=raw.strip(),
                kind="doi",
                value=doi,
                hint_url=text,
                hint_title=hint_title,
                hint_year=hint_year,
                hint_bib_key=hint_bib_key,
            )

    # 3. Direct DOI (bare, doi:, doi.org/)
    doi = clean_doi(text)
    if doi:
        return PaperInput(
            raw=raw.strip(),
            kind="doi",
            value=doi,
            hint_title=hint_title,
            hint_year=hint_year,
            hint_bib_key=hint_bib_key,
        )

    # 4. PMCID / PMC URL
    pmcid = normalize_pmcid(text)
    if pmcid:
        return PaperInput(
            raw=raw.strip(),
            kind="pmcid",
            value=pmcid,
            hint_title=hint_title,
            hint_year=hint_year,
            hint_bib_key=hint_bib_key,
        )

    # 5. PMID / PubMed URL
    pmid = normalize_pmid(text)
    if pmid:
        return PaperInput(
            raw=raw.strip(),
            kind="pmid",
            value=pmid,
            hint_title=hint_title,
            hint_year=hint_year,
            hint_bib_key=hint_bib_key,
        )

    # 6. HTTP(S) URL (extract embedded DOI if present, unless unsupported Chinese DB)
    if re.match(r"^https?://", text, re.IGNORECASE):
        parsed = urlparse(text)
        if parsed.username or parsed.password:
            return None
        clean_url = parsed._replace(fragment="").geturl()
        if not is_unsupported_chinese_host(clean_url):
            embedded_doi = extract_doi_from_url(clean_url)
            if embedded_doi:
                return PaperInput(
                    raw=raw.strip(),
                    kind="doi",
                    value=embedded_doi,
                    hint_url=clean_url,
                    hint_title=hint_title,
                    hint_year=hint_year,
                    hint_bib_key=hint_bib_key,
                )
        return PaperInput(
            raw=raw.strip(),
            kind="url",
            value=clean_url,
            hint_title=hint_title,
            hint_year=hint_year,
            hint_bib_key=hint_bib_key,
        )

    # 7. Prose line containing an inline DOI (e.g., "1. Smith et al. (2024) doi:10.1038/...")
    m_inline = INLINE_DOI_RE.search(text)
    if m_inline:
        inline_doi = clean_doi(m_inline.group(1))
        if inline_doi:
            return PaperInput(
                raw=raw.strip(),
                kind="doi",
                value=inline_doi,
                hint_title=hint_title,
                hint_year=hint_year,
                hint_bib_key=hint_bib_key,
            )

    # 8. Title fallback
    if " " in text and len(text) >= 8:
        return PaperInput(
            raw=raw.strip(),
            kind="title",
            value=text,
            hint_title=hint_title or text,
            hint_year=hint_year,
            hint_bib_key=hint_bib_key,
        )

    return None


def canonical_key(
    *,
    doi: str | None = None,
    arxiv_id: str | None = None,
    pmcid: str | None = None,
    pmid: str | None = None,
    url: str | None = None,
    title: str | None = None,
) -> str:
    """Deterministic key prioritizing DOI > arXiv > PMCID > PMID > URL > Title."""
    norm_doi = normalize_doi(doi)
    if norm_doi:
        return f"doi:{norm_doi}"
    arx = normalize_arxiv(arxiv_id)
    if arx:
        return f"arxiv:{arx[0]}"
    norm_pmc = normalize_pmcid(pmcid)
    if norm_pmc:
        return f"pmcid:{norm_pmc}"
    norm_pmid = normalize_pmid(pmid)
    if norm_pmid:
        return f"pmid:{norm_pmid}"
    if url:
        digest = hashlib.sha1(url.strip().encode("utf-8")).hexdigest()[:12]
        return f"url:{digest}"
    basis = re.sub(r"[^a-z0-9]+", " ", (title or "unknown").lower()).strip()
    digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:12]
    return f"title:{digest}"


def key_for_input(inp: PaperInput) -> str:
    if inp.kind == "doi":
        return canonical_key(doi=inp.value)
    if inp.kind == "arxiv":
        return canonical_key(arxiv_id=inp.value)
    if inp.kind == "pmcid":
        return canonical_key(pmcid=inp.value)
    if inp.kind == "pmid":
        return canonical_key(pmid=inp.value)
    if inp.kind == "url":
        return canonical_key(url=inp.value)
    return canonical_key(title=inp.value)


# ---------------------------------------------------------------------------
# Batch File Parsers (.bib, .ris, .csv, .tsv, .json, .jsonl, .txt, .md)
# ---------------------------------------------------------------------------


def parse_bibtex_entries(source: str) -> list[dict[str, Any]]:
    """Balanced-brace BibTeX parser (ported from tumbleweed bibtex.ts)."""
    entries: list[dict[str, Any]] = []
    i = 0
    n = len(source)
    while i < n:
        at = source.find("@", i)
        if at == -1:
            break
        m = re.match(r"@([a-zA-Z]+)\s*([{(])", source[at:])
        if not m:
            i = at + 1
            continue
        entry_type = m.group(1).lower()
        open_ch = m.group(2)
        close_ch = "}" if open_ch == "{" else ")"
        body_start = at + m.end()
        depth = 1
        pos = body_start
        while pos < n and depth > 0:
            ch = source[pos]
            if ch == "\\" and pos + 1 < n:
                pos += 2
                continue
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
            pos += 1
        if depth != 0:
            break
        i = pos
        if entry_type in ("comment", "preamble", "string"):
            continue
        inner = source[body_start : pos - 1]
        comma_idx = inner.find(",")
        if comma_idx == -1:
            continue
        key = inner[:comma_idx].strip()
        if not key:
            continue
        fields = _parse_bib_fields(inner[comma_idx + 1 :])
        entries.append({"key": key, "entry_type": entry_type, "fields": fields})
    return entries


def _clean_bib_val(raw: str) -> str:
    val = re.sub(r"\s+", " ", raw).strip()
    while len(val) >= 2 and ((val[0] == "{" and val[-1] == "}") or (val[0] == '"' and val[-1] == '"')):
        val = val[1:-1].strip()
    return val


def _parse_bib_fields(body: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    i = 0
    n = len(body)
    while i < n:
        while i < n and body[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        m = re.match(r"([a-zA-Z0-9_-]+)\s*=\s*", body[i:])
        if not m:
            i += 1
            continue
        name = m.group(1).lower()
        i += m.end()
        if i >= n:
            break
        delim = body[i]
        if delim == "{":
            depth = 1
            start = i + 1
            i += 1
            while i < n and depth > 0:
                if body[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if body[i] == "{":
                    depth += 1
                elif body[i] == "}":
                    depth -= 1
                i += 1
            value = body[start : max(start, i - 1)]
        elif delim == '"':
            start = i + 1
            i += 1
            brace_depth = 0
            while i < n:
                if body[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if body[i] == "{":
                    brace_depth += 1
                elif body[i] == "}" and brace_depth > 0:
                    brace_depth -= 1
                elif body[i] == '"' and brace_depth == 0:
                    i += 1
                    break
                i += 1
            value = body[start : max(start, i - 1)]
        else:
            start = i
            while i < n and body[i] != ",":
                i += 1
            value = body[start:i]
        fields[name] = _clean_bib_val(value)
    return fields


def _safe_int_year(raw: Any) -> int | None:
    if raw is None:
        return None
    m = re.search(r"\b(1[89]\d{2}|20\d{2}|2100)\b", str(raw))
    return int(m.group(1)) if m else None


def load_inputs_from_file(path: Path) -> list[PaperInput]:
    """Loads PaperInput records from .txt, .md, .csv, .tsv, .bib, .ris, .json, or .jsonl."""
    text = path.read_text(encoding="utf-8-sig")
    suffix = path.suffix.lower()
    raw_items: list[PaperInput] = []

    if suffix == ".bib":
        for entry in parse_bibtex_entries(text):
            f = entry["fields"]
            hint_title = f.get("title")
            hint_year = _safe_int_year(f.get("year"))
            hint_key = entry["key"]
            target = f.get("doi") or f.get("pmid") or f.get("eprint") or f.get("arxivid") or f.get("url") or hint_title
            if target:
                inp = parse_paper_input(
                    target,
                    hint_title=hint_title,
                    hint_year=hint_year,
                    hint_bib_key=hint_key,
                )
                if inp:
                    raw_items.append(inp)
    elif suffix == ".ris":
        rec: dict[str, str] = {}
        for line in text.splitlines():
            m = re.match(r"^([A-Z0-9]{2})\s{2}-\s?(.*)$", line)
            if not m:
                continue
            tag, val = m.group(1), m.group(2).strip()
            if tag == "ER":
                target = rec.get("DO") or rec.get("UR") or rec.get("TI") or rec.get("T1")
                if target:
                    inp = parse_paper_input(
                        target,
                        hint_title=rec.get("TI") or rec.get("T1"),
                        hint_year=_safe_int_year(rec.get("PY") or rec.get("Y1")),
                    )
                    if inp:
                        raw_items.append(inp)
                rec = {}
            elif tag not in rec and val:
                rec[tag] = val
    elif suffix in (".csv", ".tsv"):
        delimiter = "\t" if suffix == ".tsv" else ","
        reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
        if reader.fieldnames:
            norm_cols = {c.strip().lower(): c for c in reader.fieldnames if c}
            for row in reader:
                def _get(*names: str) -> str | None:
                    for nm in names:
                        col = norm_cols.get(nm)
                        if col and row.get(col) and row[col].strip():
                            return row[col].strip()
                    return None

                target = (
                    _get("doi")
                    or _get("arxiv", "arxiv_id")
                    or _get("pmcid")
                    or _get("pmid")
                    or _get("url", "link")
                    or _get("ref", "reference", "id", "identifier")
                    or _get("title")
                )
                if target:
                    inp = parse_paper_input(
                        target,
                        hint_title=_get("title"),
                        hint_year=_safe_int_year(_get("year")),
                        hint_bib_key=_get("bib_key", "citekey", "key"),
                    )
                    if inp:
                        raw_items.append(inp)
    elif suffix in (".json", ".jsonl"):
        if suffix == ".jsonl":
            objs = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            parsed = json.loads(text)
            objs = parsed if isinstance(parsed, list) else [parsed]
        for obj in objs:
            if isinstance(obj, str):
                inp = parse_paper_input(obj)
                if inp:
                    raw_items.append(inp)
            elif isinstance(obj, dict):
                target = (
                    obj.get("doi")
                    or obj.get("arxiv")
                    or obj.get("arxiv_id")
                    or obj.get("pmcid")
                    or obj.get("pmid")
                    or obj.get("url")
                    or obj.get("ref")
                    or obj.get("title")
                )
                if target:
                    inp = parse_paper_input(
                        str(target),
                        hint_title=obj.get("title"),
                        hint_year=_safe_int_year(obj.get("year")),
                        hint_bib_key=obj.get("bib_key"),
                    )
                    if inp:
                        raw_items.append(inp)
    else:
        for line in text.splitlines():
            cleaned = line.strip()
            if not cleaned or cleaned.startswith("#") or cleaned.startswith("//"):
                continue
            cleaned = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", cleaned).strip()
            if not cleaned:
                continue
            inp = parse_paper_input(cleaned)
            if inp:
                raw_items.append(inp)

    return deduplicate_inputs(raw_items)


def deduplicate_inputs(inputs: list[PaperInput]) -> list[PaperInput]:
    seen: set[str] = set()
    out: list[PaperInput] = []
    for inp in inputs:
        k = key_for_input(inp)
        if k not in seen:
            seen.add(k)
            out.append(inp)
    return out


# ---------------------------------------------------------------------------
# Journal Abbreviation & Concise Filename Engine
# ---------------------------------------------------------------------------


def _ascii_clean(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    return norm.encode("ascii", "ignore").decode("ascii")


def abbreviate_journal(venue: str | None, *, arxiv_id: str | None = None, max_chars: int = 24) -> str:
    """Returns a concise, filesystem-safe journal abbreviation (e.g., Nat-Biotechnol, JACS, PNAS)."""
    if not venue or not venue.strip():
        return "arXiv" if arxiv_id else "UnknownVenue"

    cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", venue).strip()
    cleaned = cleaned.split(":", 1)[0].strip()
    key = re.sub(r"\s+", " ", cleaned).lower()
    if key in JOURNAL_ABBREV_MAP:
        return JOURNAL_ABBREV_MAP[key]
    key_no_the = re.sub(r"^the\s+", "", key)
    if key_no_the in JOURNAL_ABBREV_MAP:
        return JOURNAL_ABBREV_MAP[key_no_the]

    ascii_v = _ascii_clean(cleaned)
    words = [w for w in re.split(r"[^A-Za-z0-9]+", ascii_v) if w]
    if not words:
        return "arXiv" if arxiv_id else "UnknownVenue"

    tokens: list[str] = []
    for idx, w in enumerate(words):
        lw = w.lower()
        if idx > 0 and lw in JOURNAL_STOP_WORDS:
            continue
        if lw == "the" and idx == 0 and len(words) > 1:
            continue
        if lw in ISO4_WORD_ABBREV:
            tokens.append(ISO4_WORD_ABBREV[lw])
        elif w.isupper() and 2 <= len(w) <= 6:
            tokens.append(w)
        else:
            tokens.append(w[:1].upper() + w[1:])

    if not tokens:
        tokens = [words[0][:1].upper() + words[0][1:]]

    # Cap cleanly at hyphen boundary
    selected: list[str] = []
    total = 0
    for tok in tokens:
        add_len = len(tok) + (1 if selected else 0)
        if selected and total + add_len > max_chars:
            break
        selected.append(tok)
        total += add_len
    result = "-".join(selected)
    if len(result) > max_chars:
        result = result[:max_chars].rstrip("-")
    return result or "UnknownVenue"


def first_author_surname(authors: list[str] | None) -> str:
    if not authors:
        return "Anon"
    first = authors[0].strip()
    if not first:
        return "Anon"
    if "," in first:
        surname = first.split(",", 1)[0].strip()
    else:
        parts = [p for p in re.split(r"\s+", first) if p]
        surname = parts[-1] if parts else "Anon"
    ascii_s = _ascii_clean(surname)
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", ascii_s).strip("-")
    if not cleaned:
        return "Anon"
    return cleaned[:1].upper() + cleaned[1:] if cleaned.islower() else cleaned


def short_title_slug(title: str | None, *, max_words: int = 5, max_chars: int = 48) -> str:
    if not title or not title.strip():
        return "Untitled"
    ascii_t = _ascii_clean(title)
    raw_words = [w for w in re.split(r"[^A-Za-z0-9]+", ascii_t) if w]
    if not raw_words:
        return "Untitled"

    chosen: list[str] = []
    for idx, w in enumerate(raw_words):
        if idx == 0 and w.lower() in ("a", "an", "the") and len(raw_words) > 1:
            continue
        if w.lower() in STOP_WORDS and len(chosen) >= 1 and len(raw_words) > max_words:
            continue
        tok = w if (w.isupper() or any(c.isupper() for c in w[1:])) else (w[:1].upper() + w[1:].lower())
        chosen.append(tok)
        if len(chosen) >= max_words:
            break

    if not chosen:
        chosen = [raw_words[0][:1].upper() + raw_words[0][1:].lower()]

    out: list[str] = []
    total = 0
    for tok in chosen:
        add_len = len(tok) + (1 if out else 0)
        if out and total + add_len > max_chars:
            break
        out.append(tok)
        total += add_len
    slug = "-".join(out)
    return slug[:max_chars].rstrip("-") or "Untitled"


def build_paper_stem(meta: dict[str, Any], used_stems: set[str], paper_key: str) -> str:
    """Formats `{year}_{journal}_{first_author}_{short_title}` with collision suffix if needed."""
    year = str(meta["year"]) if meta.get("year") else "nd"
    journal = abbreviate_journal(meta.get("journal") or meta.get("venue"), arxiv_id=meta.get("arxiv_id"))
    author = first_author_surname(meta.get("authors") or [])
    title_part = short_title_slug(meta.get("title"))
    base = f"{year}_{journal}_{author}_{title_part}"
    if base not in used_stems:
        used_stems.add(base)
        return base
    suffix = hashlib.sha1(paper_key.encode("utf-8")).hexdigest()[:6]
    candidate = f"{base}_{suffix}"
    counter = 2
    while candidate in used_stems:
        candidate = f"{base}_{suffix}_{counter}"
        counter += 1
    used_stems.add(candidate)
    return candidate


# ---------------------------------------------------------------------------
# Stand-in Detection & Landing Page Signal Extraction
# ---------------------------------------------------------------------------


def detect_stand_in(text: str, title: str = "") -> str | None:
    """Detects Cloudflare/bot-check, 403 block, or JS-shell HTML stand-in pages."""
    stripped = re.sub(r"<[^>]+>", " ", text)
    stripped = re.sub(r"\s+", " ", stripped).strip()
    if not stripped:
        return "shell"
    if len(stripped) > STAND_IN_MAX_CHARS:
        return None
    combined = f"{title}\n{stripped}"
    for p in BOT_CHECK_PATTERNS:
        if p.search(combined):
            return "bot_check"
    for p in BLOCKED_PATTERNS:
        if p.search(combined):
            return "blocked"
    for p in SHELL_PATTERNS:
        if p.search(combined):
            return "shell"
    return None


DOI_META_NAMES = frozenset({
    "citation_doi",
    "doi",
    "dc.doi",
    "dc.identifier",
    "dc.identifier.doi",
    "bepress_citation_doi",
    "dcsext.wt_doi",
    "prism.doi",
})

SUPP_EXT_RE = re.compile(
    r"\.(?:pdf|xlsx?|csv|tsv|zip|tar\.gz|tgz|docx?|pptx?|txt|fa|fasta|pdb|cif|mp4|mov)(?:[?#]|$)",
    re.IGNORECASE,
)
SUPP_HREF_HINT_RE = re.compile(
    r"(?:moesm\d+|mmc\d+|suppl|supporting[-_]?info|supplement|additional[-_]?file|data-supplement|esm\d+)",
    re.IGNORECASE,
)
SUPP_TEXT_HINT_RE = re.compile(
    r"(?:supplement|supporting\s+information|additional\s+file|extended\s+data|source\s+data|electronic\s+supplementary|appendix)",
    re.IGNORECASE,
)
SUPP_EXCLUDE_RE = re.compile(
    r"(?:citation|ris|bibtex|enw|permissions|rightslink|metrics|reprints|mailto:|javascript:|#)",
    re.IGNORECASE,
)


class _AcademicHtmlParser(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.pdf_url: str | None = None
        self.doi: str | None = None
        self.pmid: str | None = None
        self.supp_urls: list[str] = []
        self._in_a = False
        self._cur_href: str | None = None
        self._cur_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs}
        if t == "meta":
            name = (attr_map.get("name") or attr_map.get("property") or "").lower()
            content = attr_map.get("content", "")
            if not name or not content:
                return
            if name == "citation_pdf_url" and self.pdf_url is None:
                self.pdf_url = urljoin(self.base_url, content)
            elif name == "citation_pmid" and self.pmid is None:
                if re.match(r"^\d{4,10}$", content):
                    self.pmid = content
            elif name == "pbcontext" and self.doi is None:
                m = re.search(r"article:article:(10\.\d{4,9}/[^;\s\"'<>]+)", content, re.IGNORECASE)
                if m:
                    self.doi = clean_doi(m.group(1))
            elif name in DOI_META_NAMES and self.doi is None:
                scheme = attr_map.get("scheme", "").lower()
                if scheme and scheme != "doi":
                    return
                self.doi = clean_doi(content)
        elif t == "a":
            href = attr_map.get("href", "")
            if href and not SUPP_EXCLUDE_RE.search(href):
                self._in_a = True
                self._cur_href = urljoin(self.base_url, href)
                self._cur_text = []
                # Immediate href-based supplement match
                if SUPP_HREF_HINT_RE.search(href) and SUPP_EXT_RE.search(href):
                    self._add_supp(self._cur_href)

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._cur_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_a:
            text = " ".join(self._cur_text).strip()
            if self._cur_href and text and SUPP_TEXT_HINT_RE.search(text) and SUPP_EXT_RE.search(self._cur_href):
                self._add_supp(self._cur_href)
            self._in_a = False
            self._cur_href = None
            self._cur_text = []

    def _add_supp(self, url: str) -> None:
        if url.startswith(("http://", "https://")) and url not in self.supp_urls:
            self.supp_urls.append(url)


def extract_landing_signals(html: str, base_url: str) -> LandingSignals:
    """Extracts citation_pdf_url, DOI, PMID, and supplementary file links from landing HTML."""
    parser = _AcademicHtmlParser(base_url)
    try:
        parser.feed(html)
    except Exception:
        pass

    pdf_url = parser.pdf_url
    doi = parser.doi
    pmid = parser.pmid
    supp_urls = list(parser.supp_urls)

    host = (urlparse(base_url).hostname or "").lower()

    if doi is None:
        if "sciencedirect.com" in host:
            m = re.search(r"SDM\.doi\s*=\s*['\"](10\.\d{4,9}/[^'\"]+)['\"]", html, re.IGNORECASE) or re.search(
                r"https?://(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s\"'<>]+)", html, re.IGNORECASE
            )
            if m:
                doi = clean_doi(m.group(1))
        elif host == "ieeexplore.ieee.org":
            m = re.search(r'"doi"\s*:\s*"(10\.\d{4,9}/[^"]+)"', html, re.IGNORECASE)
            if m:
                doi = clean_doi(m.group(1))
        elif host == "www.nber.org":
            m = re.search(r"Document Object Identifier \(DOI\):\s*(10\.\d{4,9}/[^<\s]+)", html, re.IGNORECASE)
            if m:
                doi = clean_doi(m.group(1))
        elif host == "psycnet.apa.org":
            m = re.search(r'href="/doi/(10\.\d{4,9}/[^"]+)"', html, re.IGNORECASE)
            if m:
                doi = clean_doi(m.group(1))

    if pdf_url is None:
        if host == "ieeexplore.ieee.org":
            m = re.search(r'"pdfPath"\s*:\s*"([^"]+?\.pdf)"', html, re.IGNORECASE)
            if m:
                pdf_url = urljoin("https://ieeexplore.ieee.org", m.group(1))
        elif host == "www.frontiersin.org":
            m = re.search(r'href=["\']([^"\']*/articles/[^"\']+/pdf)["\']', html, re.IGNORECASE)
            if m:
                pdf_url = urljoin(base_url, m.group(1).replace("&amp;", "&"))
        elif host == "www.nature.com":
            m = re.search(r'href=["\'](/articles/[^"\']+\.pdf)["\']', html, re.IGNORECASE)
            if m:
                pdf_url = urljoin(base_url, m.group(1).replace("&amp;", "&"))
        elif "link.springer.com" in host:
            m = re.search(r'href=["\'](/content/pdf/[^"\']+\.pdf)["\']', html, re.IGNORECASE)
            if m:
                pdf_url = urljoin(base_url, m.group(1).replace("&amp;", "&"))

    return LandingSignals(
        pdf_url=pdf_url,
        doi=doi,
        pmid=pmid,
        supplement_urls=tuple(supp_urls[:20]),
    )


# ---------------------------------------------------------------------------
# PDF Validation & First-Page Identity Verification
# ---------------------------------------------------------------------------


def is_pdf_bytes(data: bytes) -> bool:
    return len(data) >= 5 and b"%PDF-" in data[:1024]


def _identity_tokens(text: str) -> list[str]:
    norm = unicodedata.normalize("NFKD", text.lower())
    cleaned = re.sub(r"[^a-z0-9]+", " ", norm)
    return [t for t in cleaned.split() if len(t) > 2]


def title_coverage(title: str, page_text: str) -> float:
    wanted = _identity_tokens(title)
    if not wanted:
        return 0.0
    page_set = set(_identity_tokens(page_text))
    return sum(1 for t in wanted if t in page_set) / len(wanted)


def identifiers_in_text(text: str) -> dict[str, str | None]:
    arx_m = ARXIV_STAMP_RE.search(text) or ARXIV_OLD_STAMP_RE.search(text)
    doi_m = LABELLED_DOI_RE.search(text)
    pmc_m = PMCID_STAMP_RE.search(text)
    pmid_m = LABELLED_PMID_RE.search(text)
    return {
        "arxiv_id": arx_m.group(1).lower() if arx_m else None,
        "doi": clean_doi(doi_m.group(1)) if doi_m else None,
        "pmcid": pmc_m.group(1).upper() if pmc_m else None,
        "pmid": pmid_m.group(1) if pmid_m else None,
    }


def _extract_first_pages_text(path: Path) -> tuple[str | None, int | None, str, str | None]:
    """Returns (text_first_2_pages, page_count, mode, error)."""
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(str(path))
        if reader.is_encrypted:
            return None, None, "pypdf", "PDF is encrypted/password-protected"
        pages = len(reader.pages)
        if pages == 0:
            return None, 0, "pypdf", "PDF has 0 pages"
        chunks: list[str] = []
        for idx in range(min(2, pages)):
            try:
                chunks.append(reader.pages[idx].extract_text() or "")
            except Exception:
                continue
        return "\n".join(chunks), pages, "pypdf", None
    except ImportError:
        pass
    except Exception as exc:
        return None, None, "pypdf", f"Unreadable PDF: {str(exc)[:160]}"

    # Fallback: poppler pdftotext
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        try:
            proc = subprocess.run(
                [pdftotext, "-f", "1", "-l", "2", str(path), "-"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout, None, "pdftotext", None
        except Exception:
            pass

    return None, None, "basic", None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def validate_pdf_file(
    path: Path,
    *,
    expected_doi: str | None = None,
    expected_arxiv: str | None = None,
    expected_title: str | None = None,
    min_bytes: int = 4_096,
    max_bytes: int = 150 * 1024 * 1024,
) -> PdfValidationResult:
    """Validates PDF binary structure and verifies first-page identity against expected metadata."""
    if not path.is_file():
        return PdfValidationResult(ok=False, error="File does not exist")

    size = path.stat().st_size
    if size < min_bytes:
        return PdfValidationResult(ok=False, bytes_size=size, error=f"File too small ({size} bytes)")
    if size > max_bytes:
        return PdfValidationResult(ok=False, bytes_size=size, error=f"File exceeds limit ({size} bytes)")

    with path.open("rb") as f:
        head = f.read(1024)
    if not is_pdf_bytes(head):
        return PdfValidationResult(ok=False, bytes_size=size, error="Missing %PDF- header (likely HTML error page)")

    digest = sha256_file(path)
    text, page_count, mode, err = _extract_first_pages_text(path)
    if err:
        return PdfValidationResult(
            ok=False,
            bytes_size=size,
            sha256=digest,
            page_count=page_count,
            verification_mode=mode,
            error=err,
        )

    if text is None:
        return PdfValidationResult(
            ok=True,
            bytes_size=size,
            sha256=digest,
            page_count=page_count,
            verification_mode=mode,
            identity_status="unverified",
        )

    compact_len = len(re.sub(r"\s+", "", text))
    if compact_len < 40:
        return PdfValidationResult(
            ok=True,
            bytes_size=size,
            sha256=digest,
            page_count=page_count,
            verification_mode=mode,
            identity_status="scanned_unverified",
        )

    ids = identifiers_in_text(text)
    norm_exp_doi = normalize_doi(expected_doi)
    norm_exp_arx = normalize_arxiv(expected_arxiv)
    exp_arx_base = norm_exp_arx[0] if norm_exp_arx else None

    score = title_coverage(expected_title, text) if expected_title else None

    if norm_exp_doi and ids["doi"] == norm_exp_doi:
        return PdfValidationResult(
            ok=True,
            bytes_size=size,
            sha256=digest,
            page_count=page_count,
            verification_mode=mode,
            identity_status="verified_id",
            title_score=score,
            detected_doi=ids["doi"],
            detected_arxiv=ids["arxiv_id"],
        )

    if exp_arx_base and ids["arxiv_id"] == exp_arx_base:
        return PdfValidationResult(
            ok=True,
            bytes_size=size,
            sha256=digest,
            page_count=page_count,
            verification_mode=mode,
            identity_status="verified_id",
            title_score=score,
            detected_doi=ids["doi"],
            detected_arxiv=ids["arxiv_id"],
        )

    if score is not None and score >= TITLE_MATCH_MIN:
        return PdfValidationResult(
            ok=True,
            bytes_size=size,
            sha256=digest,
            page_count=page_count,
            verification_mode=mode,
            identity_status="verified_title",
            title_score=round(score, 3),
            detected_doi=ids["doi"],
            detected_arxiv=ids["arxiv_id"],
        )

    # Explicit mismatch when expected metadata exists but neither ID nor title matched
    if expected_title or norm_exp_doi or exp_arx_base:
        return PdfValidationResult(
            ok=False,
            bytes_size=size,
            sha256=digest,
            page_count=page_count,
            verification_mode=mode,
            identity_status="mismatch",
            title_score=round(score, 3) if score is not None else None,
            detected_doi=ids["doi"],
            detected_arxiv=ids["arxiv_id"],
            error=(
                f"PDF identity mismatch (title_score={score:.2f}, detected_doi={ids['doi']})"
                if score is not None
                else f"PDF identity mismatch (detected_doi={ids['doi']})"
            ),
        )

    return PdfValidationResult(
        ok=True,
        bytes_size=size,
        sha256=digest,
        page_count=page_count,
        verification_mode=mode,
        identity_status="unverified",
    )


# ---------------------------------------------------------------------------
# Publisher Bucketing & Manifest / Storage Operations
# ---------------------------------------------------------------------------


def classify_publisher_bucket(url: str | None, publisher: str | None = None) -> str:
    if url:
        host = (urlparse(url).hostname or "").lower()
        for bucket, domains in PUBLISHER_BUCKETS:
            if any(host == d or host.endswith(f".{d}") for d in domains):
                return bucket
        if host and host not in ("doi.org", "dx.doi.org"):
            return host
    if publisher:
        p = publisher.lower()
        if "elsevier" in p:
            return "sciencedirect.com"
        if "springer" in p or "nature" in p:
            return "link.springer.com"
        if "wiley" in p:
            return "onlinelibrary.wiley.com"
        if "ieee" in p:
            return "ieeexplore.ieee.org"
        if "american chemical society" in p or "acs" in p:
            return "pubs.acs.org"
        if "taylor" in p and "francis" in p:
            return "tandfonline.com"
        if "oxford" in p:
            return "academic.oup.com"
        if "cambridge" in p:
            return "cambridge.org"
        if "sage" in p:
            return "journals.sagepub.com"
        if "aaas" in p or "american association for the advancement of science" in p:
            return "science.org"
    return "other"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_manifest(out_dir: Path) -> dict[str, Any]:
    path = out_dir / "manifest.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "schema_version": 1,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "with_supplements": False,
        "papers": {},
    }


def save_manifest_and_exports(out_dir: Path, manifest: dict[str, Any]) -> None:
    """Atomically saves manifest.json and regenerates references.bib, metadata.csv, paywalled_queue.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest["updated_at"] = utc_now_iso()
    _atomic_write_text(out_dir / "manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    _atomic_write_text(out_dir / "references.bib", build_bibtex_document(manifest))
    _write_metadata_csv(out_dir / "metadata.csv", manifest)
    _atomic_write_text(
        out_dir / "paywalled_queue.json",
        json.dumps(build_paywalled_queue(manifest), indent=2, ensure_ascii=False) + "\n",
    )


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding=encoding)
    os.replace(tmp, path)


def _ensure_stem(manifest: dict[str, Any], paper_key: str) -> str:
    entry = manifest["papers"][paper_key]
    if entry.get("paper_stem"):
        return entry["paper_stem"]
    used = {p["paper_stem"] for k, p in manifest["papers"].items() if k != paper_key and p.get("paper_stem")}
    stem = build_paper_stem(entry, used, paper_key)
    entry["paper_stem"] = stem
    return stem


def store_paper_pdf(
    out_dir: Path,
    manifest: dict[str, Any],
    paper_key: str,
    src_file: Path,
    *,
    move: bool = False,
) -> Path:
    """Stores a validated main PDF into papers/{stem}.pdf (or papers/{stem}/{stem}.pdf if folder exists)."""
    stem = _ensure_stem(manifest, paper_key)
    papers_root = out_dir / "papers"
    papers_root.mkdir(parents=True, exist_ok=True)

    entry = manifest["papers"][paper_key]
    has_folder = bool(entry.get("supplements")) or (papers_root / stem).is_dir()
    if has_folder:
        dest_dir = papers_root / stem
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{stem}.pdf"
    else:
        dest = papers_root / f"{stem}.pdf"

    if src_file.resolve() != dest.resolve():
        if move:
            shutil.move(str(src_file), str(dest))
        else:
            shutil.copy2(str(src_file), str(dest))

    entry["pdf_path"] = str(dest.relative_to(out_dir))
    return dest


def sanitize_supplement_filename(orig_name: str, index: int) -> str:
    base = Path(orig_name).name
    stem = Path(base).stem
    ext = Path(base).suffix.lower()
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", _ascii_clean(stem)).strip("._-") or "material"
    safe_stem = safe_stem[:60]
    safe_ext = re.sub(r"[^a-z0-9.]", "", ext)[:12] or ".bin"
    return f"supp_{index:02d}_{safe_stem}{safe_ext}"


def store_supplement_file(
    out_dir: Path,
    manifest: dict[str, Any],
    paper_key: str,
    src_file: Path,
    *,
    orig_name: str | None = None,
    source_url: str | None = None,
    move: bool = False,
) -> tuple[Path, bool]:
    """Stores a supplement file alongside the paper PDF inside papers/{stem}/, promoting flat PDF if needed.

    Returns (dest_path, added_new) where added_new is False if identical SHA-256 already stored.
    """
    stem = _ensure_stem(manifest, paper_key)
    papers_root = out_dir / "papers"
    dest_dir = papers_root / stem
    dest_dir.mkdir(parents=True, exist_ok=True)

    entry = manifest["papers"][paper_key]
    # Promote flat papers/{stem}.pdf -> papers/{stem}/{stem}.pdf
    flat_pdf = papers_root / f"{stem}.pdf"
    nested_pdf = dest_dir / f"{stem}.pdf"
    if flat_pdf.is_file() and not nested_pdf.exists():
        shutil.move(str(flat_pdf), str(nested_pdf))
        entry["pdf_path"] = str(nested_pdf.relative_to(out_dir))
    elif entry.get("pdf_path"):
        existing_pdf = out_dir / entry["pdf_path"]
        if existing_pdf.is_file() and existing_pdf.parent != dest_dir:
            shutil.move(str(existing_pdf), str(nested_pdf))
            entry["pdf_path"] = str(nested_pdf.relative_to(out_dir))

    digest = sha256_file(src_file)
    supps: list[dict[str, Any]] = entry.setdefault("supplements", [])
    for existing in supps:
        if existing.get("sha256") == digest:
            if move and src_file.is_file() and src_file.resolve() != (out_dir / existing["path"]).resolve():
                src_file.unlink(missing_ok=True)
            return out_dir / existing["path"], False

    idx = len(supps) + 1
    filename = sanitize_supplement_filename(orig_name or src_file.name, idx)
    dest = dest_dir / filename
    while dest.exists():
        idx += 1
        filename = sanitize_supplement_filename(orig_name or src_file.name, idx)
        dest = dest_dir / filename

    if src_file.resolve() != dest.resolve():
        if move:
            shutil.move(str(src_file), str(dest))
        else:
            shutil.copy2(str(src_file), str(dest))

    supps.append({
        "path": str(dest.relative_to(out_dir)),
        "orig_name": orig_name or src_file.name,
        "bytes": dest.stat().st_size,
        "sha256": digest,
        "source_url": source_url,
    })
    return dest, True


# ---------------------------------------------------------------------------
# BibTeX, Metadata CSV, and Paywalled Queue Exporters
# ---------------------------------------------------------------------------


def _bib_ascii_token(raw: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _ascii_clean(raw).lower())


def _first_title_word(title: str | None) -> str:
    words = [w for w in re.split(r"[^a-z0-9]+", (title or "").lower()) if w]
    for w in words:
        if w not in STOP_WORDS:
            return _bib_ascii_token(w) or "paper"
    return _bib_ascii_token(words[0]) if words else "paper"


def generate_bib_key(entry: dict[str, Any], used_keys: set[str]) -> str:
    hint = re.sub(r"[^a-zA-Z0-9_:-]", "", (entry.get("bib_key") or entry.get("hint_bib_key") or "").strip())
    if hint and hint not in used_keys:
        used_keys.add(hint)
        return hint
    surname = _bib_ascii_token(first_author_surname(entry.get("authors"))) or "unknown"
    year = str(entry["year"]) if entry.get("year") else "nd"
    word = _first_title_word(entry.get("title"))
    base = f"{surname}{year}{word}"
    if base not in used_keys:
        used_keys.add(base)
        return base
    for ch in "abcdefghijklmnopqrstuvwxyz":
        cand = f"{base}{ch}"
        if cand not in used_keys:
            used_keys.add(cand)
            return cand
    n = 2
    while f"{base}-{n}" in used_keys:
        n += 1
    cand = f"{base}-{n}"
    used_keys.add(cand)
    return cand


def _escape_bib(val: str) -> str:
    return val.replace("{", "").replace("}", "").replace("\n", " ").strip()


def build_bibtex_document(manifest: dict[str, Any]) -> str:
    used_keys: set[str] = set()
    blocks: list[str] = []
    for paper_key, entry in manifest.get("papers", {}).items():
        bib_key = generate_bib_key(entry, used_keys)
        entry["bib_key"] = bib_key
        is_preprint_only = bool(entry.get("arxiv_id")) and not entry.get("journal")
        entry_type = "misc" if is_preprint_only else "article"
        lines = [f"@{entry_type}{{{bib_key},"]
        title = entry.get("title") or entry.get("raw_input") or paper_key
        lines.append(f"  title = {{{_escape_bib(title)}}},")
        authors = entry.get("authors") or []
        if authors:
            lines.append(f"  author = {{{' and '.join(_escape_bib(a) for a in authors)}}},")
        if entry.get("journal"):
            lines.append(f"  journal = {{{_escape_bib(str(entry['journal']))}}},")
        if entry.get("year"):
            lines.append(f"  year = {{{entry['year']}}},")
        if entry.get("volume"):
            lines.append(f"  volume = {{{_escape_bib(str(entry['volume']))}}},")
        if entry.get("issue"):
            lines.append(f"  number = {{{_escape_bib(str(entry['issue']))}}},")
        if entry.get("pages"):
            lines.append(f"  pages = {{{_escape_bib(str(entry['pages']))}}},")
        if entry.get("publisher"):
            lines.append(f"  publisher = {{{_escape_bib(str(entry['publisher']))}}},")
        if entry.get("doi"):
            lines.append(f"  doi = {{{_escape_bib(str(entry['doi']))}}},")
        if entry.get("pmid"):
            lines.append(f"  pmid = {{{_escape_bib(str(entry['pmid']))}}},")
        if entry.get("arxiv_id"):
            lines.append(f"  eprint = {{{_escape_bib(str(entry['arxiv_id']))}}},")
            lines.append("  archivePrefix = {arXiv},")
        url = entry.get("landing_url") or (f"https://doi.org/{entry['doi']}" if entry.get("doi") else None)
        if url:
            lines.append(f"  url = {{{_escape_bib(url)}}},")
        if entry.get("pdf_path"):
            lines.append(f"  file = {{{_escape_bib(str(entry['pdf_path']))}}},")
        lines.append("}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


CSV_COLUMNS = [
    "paper_key",
    "bib_key",
    "status",
    "download_tier",
    "downloader",
    "doi",
    "arxiv_id",
    "pmid",
    "pmcid",
    "title",
    "first_author",
    "authors",
    "year",
    "journal",
    "journal_abbrev",
    "publisher",
    "publisher_bucket",
    "volume",
    "issue",
    "pages",
    "cited_by",
    "is_retracted",
    "oa_source",
    "pdf_path",
    "supplements_count",
    "supplements_paths",
    "source_url",
    "landing_url",
    "sha256",
    "page_count",
    "identity_status",
    "title_score",
    "error_reason",
]


def _write_metadata_csv(path: Path, manifest: dict[str, Any]) -> None:
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for paper_key, entry in manifest.get("papers", {}).items():
            authors = entry.get("authors") or []
            supps = entry.get("supplements") or []
            writer.writerow({
                "paper_key": paper_key,
                "bib_key": entry.get("bib_key") or "",
                "status": entry.get("status") or "",
                "download_tier": entry.get("download_tier") or "",
                "downloader": entry.get("downloader") or "",
                "doi": entry.get("doi") or "",
                "arxiv_id": entry.get("arxiv_id") or "",
                "pmid": entry.get("pmid") or "",
                "pmcid": entry.get("pmcid") or "",
                "title": entry.get("title") or "",
                "first_author": first_author_surname(authors) if authors else "",
                "authors": "; ".join(authors),
                "year": entry.get("year") or "",
                "journal": entry.get("journal") or "",
                "journal_abbrev": abbreviate_journal(entry.get("journal"), arxiv_id=entry.get("arxiv_id")),
                "publisher": entry.get("publisher") or "",
                "publisher_bucket": entry.get("publisher_bucket") or "",
                "volume": entry.get("volume") or "",
                "issue": entry.get("issue") or "",
                "pages": entry.get("pages") or "",
                "cited_by": "" if entry.get("cited_by") is None else entry["cited_by"],
                "is_retracted": "true" if entry.get("is_retracted") else "false",
                "oa_source": entry.get("oa_source") or "",
                "pdf_path": entry.get("pdf_path") or "",
                "supplements_count": len(supps),
                "supplements_paths": "; ".join(s.get("path", "") for s in supps),
                "source_url": entry.get("source_url") or "",
                "landing_url": entry.get("landing_url") or "",
                "sha256": entry.get("sha256") or "",
                "page_count": "" if entry.get("page_count") is None else entry["page_count"],
                "identity_status": entry.get("identity_status") or "",
                "title_score": "" if entry.get("title_score") is None else entry["title_score"],
                "error_reason": entry.get("error_reason") or "",
            })
    os.replace(tmp, path)


DONE_STATUSES = frozenset({"downloaded_oa", "downloaded_campus_browser", "downloaded_campus_cua"})
TERMINAL_SKIP_STATUSES = frozenset({"unsupported_publisher", "paywalled_no_access"})


def build_paywalled_queue(manifest: dict[str, Any]) -> dict[str, Any]:
    """Groups remaining papers needing Tier 2/3 browser/CUA download by publisher host."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    with_supps = bool(manifest.get("with_supplements"))

    for paper_key, entry in manifest.get("papers", {}).items():
        status = entry.get("status", "pending")
        if status in TERMINAL_SKIP_STATUSES:
            continue
        needs_pdf = status not in DONE_STATUSES
        needs_supps = with_supps and entry.get("supplements_status") == "pending_browser"
        if not needs_pdf and not needs_supps:
            continue

        target_url = (
            entry.get("landing_url")
            or (f"https://doi.org/{entry['doi']}" if entry.get("doi") else None)
            or entry.get("raw_input")
        )
        bucket = entry.get("publisher_bucket") or classify_publisher_bucket(target_url, entry.get("publisher"))
        buckets.setdefault(bucket, []).append({
            "paper_key": paper_key,
            "paper_stem": entry.get("paper_stem"),
            "doi": entry.get("doi"),
            "title": entry.get("title"),
            "year": entry.get("year"),
            "journal": entry.get("journal"),
            "target_url": f"https://doi.org/{entry['doi']}" if entry.get("doi") else target_url,
            "landing_url": entry.get("landing_url"),
            "candidate_pdf_urls": entry.get("candidate_pdf_urls", []),
            "candidate_supplement_urls": entry.get("candidate_supplement_urls", []),
            "needs_pdf": needs_pdf,
            "needs_supplements": needs_supps,
            "last_error": entry.get("error_reason"),
        })

    # Order largest publisher buckets first to maximize session/cookie reuse
    ordered = dict(sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0])))
    total_remaining = sum(len(v) for v in ordered.values())
    return {
        "updated_at": utc_now_iso(),
        "total_remaining": total_remaining,
        "with_supplements": with_supps,
        "buckets": ordered,
    }


def summarize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    total_supps = 0
    for entry in manifest.get("papers", {}).values():
        st = entry.get("status", "unknown")
        counts[st] = counts.get(st, 0) + 1
        total_supps += len(entry.get("supplements") or [])
    queue = build_paywalled_queue(manifest)
    return {
        "total": len(manifest.get("papers", {})),
        "counts": counts,
        "total_supplements": total_supps,
        "remaining_for_browser": queue["total_remaining"],
        "remaining_buckets": {k: len(v) for k, v in queue["buckets"].items()},
    }
