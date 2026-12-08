"""Unit and CLI integration tests for paper-batch-crawling scripts."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ingest_download  # noqa: E402
import paper_core as pc  # noqa: E402


def make_minimal_pdf(text: str = "Sample Paper Title\ndoi: 10.1038/s41586-024-07487-w") -> bytes:
    """Builds a syntactically valid, uncompressed minimal PDF with extractable text > 4 KiB."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    lines = escaped.splitlines()
    stream_cmds = ["BT", "/F1 12 Tf", "50 750 Td"]
    for idx, ln in enumerate(lines):
        if idx > 0:
            stream_cmds.append("0 -18 Td")
        stream_cmds.append(f"({ln}) Tj")
    stream_cmds.append("ET")
    # Pad comment inside stream so file size easily clears min_bytes=4096
    stream_body = ("\n".join(stream_cmds) + "\n" + ("% pad " * 800) + "\n").encode("latin1")

    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"5 0 obj\n<< /Length " + str(len(stream_body)).encode("ascii") + b" >>\nstream\n" + stream_body + b"endstream\nendobj\n",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


class TestInputParsing(unittest.TestCase):
    def test_doi_first_variants(self) -> None:
        cases = [
            ("10.1038/s41586-024-07487-w", "doi", "10.1038/s41586-024-07487-w"),
            ("doi: 10.1126/science.ade2574.", "doi", "10.1126/science.ade2574"),
            ("https://doi.org/10.1016/j.cell.2024.01.001", "doi", "10.1016/j.cell.2024.01.001"),
            ("https://onlinelibrary.wiley.com/doi/full/10.1002/anie.202400123", "doi", "10.1002/anie.202400123"),
            ("https://www.biorxiv.org/content/10.1101/2024.05.01.591234v2.full.pdf", "doi", "10.1101/2024.05.01.591234"),
            ("https://www.medrxiv.org/content/10.1101/2024.05.01.591234.full.pdf", "doi", "10.1101/2024.05.01.591234"),
            ("1. Abramson et al. (2024) doi:10.1038/s41586-024-07487-w.", "doi", "10.1038/s41586-024-07487-w"),
        ]
        for raw, exp_kind, exp_val in cases:
            parsed = pc.parse_paper_input(raw)
            self.assertIsNotNone(parsed, raw)
            assert parsed is not None
            self.assertEqual(parsed.kind, exp_kind, raw)
            self.assertEqual(parsed.value, exp_val, raw)

    def test_arxiv_pmid_pmcid_title(self) -> None:
        a1 = pc.parse_paper_input("https://doi.org/10.48550/arXiv.2401.12345v2")
        assert a1 is not None
        self.assertEqual((a1.kind, a1.value, a1.version), ("arxiv", "2401.12345", "v2"))

        a2 = pc.parse_paper_input("arXiv:hep-th/9901001v1")
        assert a2 is not None
        self.assertEqual((a2.kind, a2.value, a2.version), ("arxiv", "hep-th/9901001", "v1"))

        p1 = pc.parse_paper_input("PMC10987654")
        assert p1 is not None
        self.assertEqual((p1.kind, p1.value), ("pmcid", "PMC10987654"))

        m1 = pc.parse_paper_input("PMID: 38718835")
        assert m1 is not None
        self.assertEqual((m1.kind, m1.value), ("pmid", "38718835"))

        t1 = pc.parse_paper_input("Accurate structure prediction of biomolecular interactions with AlphaFold 3")
        assert t1 is not None
        self.assertEqual(t1.kind, "title")

    def test_unsupported_chinese_hosts(self) -> None:
        self.assertTrue(pc.is_unsupported_chinese_host("https://kns.cnki.net/kcms2/article/abstract?v=123"))
        self.assertTrue(pc.is_unsupported_chinese_host("https://d.wanfangdata.com.cn/periodical/abc"))
        self.assertTrue(pc.is_unsupported_chinese_host("https://qikan.cqvip.com/Qikan/Article/Detail?id=1"))
        self.assertFalse(pc.is_unsupported_chinese_host("https://www.nature.com/articles/s41586-024-07487-w"))

    def test_batch_file_parsers_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            bib = tdir / "refs.bib"
            bib.write_text(
                """
                @article{abramson2024,
                  title = {{Accurate structure prediction with AlphaFold 3}},
                  author = {Abramson, Josh and Adler, Jonas},
                  journal = {Nature},
                  year = {2024},
                  doi = {10.1038/s41586-024-07487-w}
                }
                @article{dup_same_doi,
                  title = {Duplicate entry},
                  doi = {https://doi.org/10.1038/s41586-024-07487-w}
                }
                """,
                encoding="utf-8",
            )
            parsed_bib = pc.load_inputs_from_file(bib)
            self.assertEqual(len(parsed_bib), 1)
            self.assertEqual(parsed_bib[0].value, "10.1038/s41586-024-07487-w")
            self.assertEqual(parsed_bib[0].hint_bib_key, "abramson2024")

            csv_file = tdir / "papers.csv"
            csv_file.write_text(
                "title,doi,year\nPaper A,10.1126/science.ade2574,2023\nPaper B,10.1016/j.cell.2024.01.001,2024\n",
                encoding="utf-8",
            )
            parsed_csv = pc.load_inputs_from_file(csv_file)
            self.assertEqual([p.value for p in parsed_csv], ["10.1126/science.ade2574", "10.1016/j.cell.2024.01.001"])

            ris_file = tdir / "export.ris"
            ris_file.write_text(
                "TY  - JOUR\nTI  - AlphaFold 3\nPY  - 2024\nDO  - 10.1038/s41586-024-07487-w\nER  - \n",
                encoding="utf-8",
            )
            parsed_ris = pc.load_inputs_from_file(ris_file)
            self.assertEqual(len(parsed_ris), 1)
            self.assertEqual(parsed_ris[0].value, "10.1038/s41586-024-07487-w")


class TestNamingAndJournalAbbreviation(unittest.TestCase):
    def test_curated_and_iso4_journal_abbreviations(self) -> None:
        self.assertEqual(pc.abbreviate_journal("Nature Biotechnology"), "Nat-Biotechnol")
        self.assertEqual(pc.abbreviate_journal("Journal of the American Chemical Society"), "JACS")
        self.assertEqual(
            pc.abbreviate_journal("Proceedings of the National Academy of Sciences of the United States of America"),
            "PNAS",
        )
        self.assertEqual(pc.abbreviate_journal("Nature (London)"), "Nature")
        self.assertEqual(pc.abbreviate_journal("International Journal of Molecular Sciences"), "Int-J-Mol-Sci")
        self.assertEqual(pc.abbreviate_journal(None, arxiv_id="2401.12345"), "arXiv")

    def test_paper_stem_and_collision(self) -> None:
        used: set[str] = set()
        meta = {
            "year": 2024,
            "journal": "Nature Biotechnology",
            "authors": ["José García-López", "Jane Doe"],
            "title": "A CRISPR-Cas9 framework for single-cell RNA editing in vivo",
        }
        stem1 = pc.build_paper_stem(meta, used, "doi:10.1038/a")
        self.assertEqual(stem1, "2024_Nat-Biotechnol_Garcia-Lopez_CRISPR-Cas9-Framework-Single-Cell")
        stem2 = pc.build_paper_stem(meta, used, "doi:10.1038/b")
        self.assertTrue(stem2.startswith(stem1 + "_"))
        self.assertNotEqual(stem1, stem2)


class TestHtmlAndStandIn(unittest.TestCase):
    def test_stand_in_detection(self) -> None:
        self.assertEqual(pc.detect_stand_in("<html><title>Just a moment...</title><body>Checking your browser</body></html>"), "bot_check")
        self.assertEqual(pc.detect_stand_in("<h1>403 Forbidden</h1><p>Access denied</p>"), "blocked")
        self.assertEqual(pc.detect_stand_in("<div>You need to enable JavaScript to run this app.</div>"), "shell")
        long_article = "This article mentions enable JavaScript in passing. " + ("science " * 700)
        self.assertIsNone(pc.detect_stand_in(long_article))

    def test_landing_signal_extraction(self) -> None:
        html = """
        <html><head>
          <meta name="citation_doi" content="10.1038/s41586-024-07487-w" />
          <meta name="citation_pdf_url" content="/articles/s41586-024-07487-w.pdf" />
        </head><body>
          <a href="/static/MOESM1_ESM.pdf">Supplementary Information</a>
          <a href="/static/41586_2024_TableS1.xlsx">Extended Data Table 1</a>
          <a href="/export/citation.ris">Download citation</a>
        </body></html>
        """
        sig = pc.extract_landing_signals(html, "https://www.nature.com/articles/s41586-024-07487-w")
        self.assertEqual(sig.doi, "10.1038/s41586-024-07487-w")
        self.assertEqual(sig.pdf_url, "https://www.nature.com/articles/s41586-024-07487-w.pdf")
        self.assertIn("https://www.nature.com/static/MOESM1_ESM.pdf", sig.supplement_urls)
        self.assertIn("https://www.nature.com/static/41586_2024_TableS1.xlsx", sig.supplement_urls)
        self.assertFalse(any(u.endswith(".ris") for u in sig.supplement_urls))


class TestStoragePromotionAndCli(unittest.TestCase):
    def test_flat_to_folder_promotion_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "batch"
            downloads = Path(tmp) / "downloads"
            downloads.mkdir(parents=True)

            # Seed manifest with 2 papers (one will be captured, one remains paywalled)
            manifest = pc.load_manifest(out_dir)
            manifest["with_supplements"] = True
            manifest["papers"]["doi:10.1038/s41586-024-07487-w"] = {
                "raw_input": "10.1038/s41586-024-07487-w",
                "doi": "10.1038/s41586-024-07487-w",
                "title": "Accurate structure prediction of biomolecular interactions with AlphaFold 3",
                "authors": ["Josh Abramson", "Jonas Adler"],
                "year": 2024,
                "journal": "Nature",
                "publisher": "Springer Nature",
                "volume": "630",
                "pages": "493-500",
                "landing_url": "https://www.nature.com/articles/s41586-024-07487-w",
                "publisher_bucket": "nature.com",
                "status": "pending_browser",
            }
            manifest["papers"]["doi:10.1016/j.cell.2024.01.001"] = {
                "raw_input": "10.1016/j.cell.2024.01.001",
                "doi": "10.1016/j.cell.2024.01.001",
                "title": "Cellular architecture mapped by spatial proteomics",
                "authors": ["Alice Smith"],
                "year": 2024,
                "journal": "Cell",
                "publisher": "Elsevier",
                "landing_url": "https://www.sciencedirect.com/science/article/pii/S009286742400001X",
                "publisher_bucket": "sciencedirect.com",
                "status": "pending_browser",
            }
            pc.save_manifest_and_exports(out_dir, manifest)

            # 1. Snapshot ~/Downloads
            with self.assertRaises(SystemExit) as cm:
                ingest_download.main(["snapshot", "--out", str(out_dir), "--downloads-dir", str(downloads)])
            self.assertEqual(cm.exception.code, 0)

            # 2. Simulate browser saving PDF
            pdf_file = downloads / "s41586-024-07487-w.pdf"
            pdf_file.write_bytes(
                make_minimal_pdf(
                    "Accurate structure prediction of biomolecular interactions with AlphaFold 3\n"
                    "doi: 10.1038/s41586-024-07487-w"
                )
            )
            with self.assertRaises(SystemExit) as cm:
                ingest_download.main([
                    "capture",
                    "--out", str(out_dir),
                    "--paper-key", "doi:10.1038/s41586-024-07487-w",
                    "--downloads-dir", str(downloads),
                    "--kind", "pdf",
                    "--tier", "campus_browser",
                    "--wait-seconds", "1",
                ])
            self.assertEqual(cm.exception.code, 0)

            m1 = pc.load_manifest(out_dir)
            entry1 = m1["papers"]["doi:10.1038/s41586-024-07487-w"]
            self.assertEqual(entry1["status"], "downloaded_campus_browser")
            stem = entry1["paper_stem"]
            self.assertEqual(entry1["pdf_path"], f"papers/{stem}.pdf")
            self.assertTrue((out_dir / entry1["pdf_path"]).is_file())

            # 3. Now capture a supplementary file -> must auto-promote flat PDF into papers/{stem}/{stem}.pdf!
            with self.assertRaises(SystemExit) as cm:
                ingest_download.main(["snapshot", "--out", str(out_dir), "--downloads-dir", str(downloads)])
            self.assertEqual(cm.exception.code, 0)

            supp_file = downloads / "Table_S1.xlsx"
            supp_file.write_bytes(b"PK\x03\x04fake-xlsx-payload" * 100)
            with self.assertRaises(SystemExit) as cm:
                ingest_download.main([
                    "capture",
                    "--out", str(out_dir),
                    "--paper-key", "doi:10.1038/s41586-024-07487-w",
                    "--downloads-dir", str(downloads),
                    "--kind", "supplement",
                    "--wait-seconds", "1",
                ])
            self.assertEqual(cm.exception.code, 0)

            m2 = pc.load_manifest(out_dir)
            entry2 = m2["papers"]["doi:10.1038/s41586-024-07487-w"]
            self.assertEqual(entry2["pdf_path"], f"papers/{stem}/{stem}.pdf")
            self.assertFalse((out_dir / "papers" / f"{stem}.pdf").exists())
            self.assertTrue((out_dir / "papers" / stem / f"{stem}.pdf").is_file())
            self.assertEqual(len(entry2["supplements"]), 1)
            supp_rel = entry2["supplements"][0]["path"]
            self.assertTrue(supp_rel.startswith(f"papers/{stem}/supp_01_"))
            self.assertTrue((out_dir / supp_rel).is_file())

            # 4. Verify references.bib & metadata.csv reflect promoted folder path
            bib_text = (out_dir / "references.bib").read_text(encoding="utf-8")
            self.assertIn(f"file = {{papers/{stem}/{stem}.pdf}}", bib_text)
            self.assertIn("doi = {10.1038/s41586-024-07487-w}", bib_text)

            with (out_dir / "metadata.csv").open("r", encoding="utf-8-sig", newline="") as f:
                rows = {r["paper_key"]: r for r in csv.DictReader(f)}
            self.assertEqual(rows["doi:10.1038/s41586-024-07487-w"]["pdf_path"], f"papers/{stem}/{stem}.pdf")
            self.assertEqual(rows["doi:10.1038/s41586-024-07487-w"]["supplements_count"], "1")
            self.assertEqual(rows["doi:10.1038/s41586-024-07487-w"]["journal_abbrev"], "Nature")

            # 5. Verify paywalled_queue.json contains only the remaining Elsevier paper
            queue = json.loads((out_dir / "paywalled_queue.json").read_text(encoding="utf-8"))
            self.assertEqual(queue["total_remaining"], 1)
            self.assertIn("sciencedirect.com", queue["buckets"])

            # 6. Mark remaining paper paywalled_no_access -> queue becomes empty
            with self.assertRaises(SystemExit) as cm:
                ingest_download.main([
                    "mark",
                    "--out", str(out_dir),
                    "--paper-key", "doi:10.1016/j.cell.2024.01.001",
                    "--status", "paywalled_no_access",
                    "--reason", "No campus subscription",
                ])
            self.assertEqual(cm.exception.code, 0)
            queue_after = json.loads((out_dir / "paywalled_queue.json").read_text(encoding="utf-8"))
            self.assertEqual(queue_after["total_remaining"], 0)

    def test_reject_html_disguised_as_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_pdf = Path(tmp) / "fake.pdf"
            fake_pdf.write_bytes(b"<!DOCTYPE html><html><body>Just a moment...</body></html>" * 200)
            res = pc.validate_pdf_file(fake_pdf, expected_doi="10.1038/s41586-024-07487-w")
            self.assertFalse(res.ok)
            self.assertIn("%PDF-", res.error or "")

    def test_oa_fetch_compiles_cleanly(self) -> None:
        oa_script = SCRIPTS_DIR / "oa_fetch.py"
        proc = subprocess.run(
            [sys.executable, "-m", "py_compile", str(oa_script)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class TestOaFetchUnit(unittest.TestCase):
    def test_safe_zip_rejects_traversal(self) -> None:
        try:
            import oa_fetch  # noqa: E402
        except ImportError:
            self.skipTest("httpx not installed in bare python interpreter")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            zpath = tdir / "supps.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("../escape.txt", "bad")
                zf.writestr("/abs/evil.txt", "bad")
                zf.writestr("subdir/Table_S1.csv", "a,b\n1,2\n")
            extracted = oa_fetch.extract_safe_zip(zpath, tdir / "out")
            names = [p.name for p in extracted]
            self.assertEqual(names, ["Table_S1.csv"])
            self.assertFalse((tdir / "escape.txt").exists())

    def test_cli_defaults_and_downloader_preference(self) -> None:
        try:
            import oa_fetch  # noqa: E402
        except ImportError:
            self.skipTest("httpx not installed in bare python interpreter")
        parser = oa_fetch.build_arg_parser()
        args = parser.parse_args(["--dois", "10.1038/s41586-024-07487-w", "--out", "/tmp/out"])
        # Default downloads main PDF only (no supplements) and prefers aria2c via auto
        self.assertFalse(args.with_supplements)
        self.assertEqual(args.downloader, "auto")

        with tempfile.TemporaryDirectory() as tmp:
            http = oa_fetch.PoliteHttpClient()
            dl_auto = oa_fetch.FileDownloader(http, mode="auto", staging_dir=Path(tmp) / "s1")
            dl_httpx = oa_fetch.FileDownloader(http, mode="httpx", staging_dir=Path(tmp) / "s2")
            self.assertEqual(dl_httpx.active_engine_label, "httpx")
            if dl_auto.aria2c_bin:
                self.assertTrue(dl_auto.active_engine_label.startswith("aria2c->"))

    def test_openalex_and_arxiv_parsers(self) -> None:
        try:
            import oa_fetch  # noqa: E402
        except ImportError:
            self.skipTest("httpx not installed in bare python interpreter")
        http = oa_fetch.PoliteHttpClient()
        resolver = oa_fetch.OAResolver(http)
        work = resolver._parse_openalex_work({
            "doi": "https://doi.org/10.1038/s41586-024-07487-w",
            "display_name": "Accurate structure prediction of biomolecular interactions with AlphaFold 3",
            "publication_year": 2024,
            "cited_by_count": 1200,
            "abstract_inverted_index": {"AlphaFold": [0], "predicts": [1], "structures.": [2]},
            "authorships": [{"author": {"display_name": "Josh Abramson"}}],
            "primary_location": {
                "landing_page_url": "https://www.nature.com/articles/s41586-024-07487-w",
                "source": {"display_name": "Nature", "host_organization_name": "Springer Nature"},
            },
            "best_oa_location": {
                "pdf_url": "https://www.nature.com/articles/s41586-024-07487-w.pdf",
                "landing_page_url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC11168924/",
            },
            "biblio": {"volume": "630", "first_page": "493", "last_page": "500"},
        })
        self.assertEqual(work.doi, "10.1038/s41586-024-07487-w")
        self.assertEqual(work.pmcid, "PMC11168924")
        self.assertEqual(work.abstract, "AlphaFold predicts structures.")
        self.assertEqual(work.pages, "493-500")
        self.assertIn("https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC11168924&blobtype=pdf", work.pdf_urls)

        atom = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
          <entry>
            <title>Attention Is All You Need</title>
            <published>2017-06-12T17:57:34Z</published>
            <summary>The dominant sequence transduction models...</summary>
            <author><name>Ashish Vaswani</name></author>
            <arxiv:doi>10.48550/arXiv.1706.03762</arxiv:doi>
          </entry>
        </feed>"""
        arx_work = resolver._parse_arxiv_atom(atom)
        self.assertIsNotNone(arx_work)
        assert arx_work is not None
        self.assertEqual(arx_work.title, "Attention Is All You Need")
        self.assertEqual(arx_work.year, 2017)
        self.assertEqual(arx_work.authors, ["Ashish Vaswani"])


if __name__ == "__main__":
    unittest.main()
