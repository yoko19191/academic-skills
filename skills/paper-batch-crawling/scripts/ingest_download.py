#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "pypdf>=5.0",
# ]
# ///
"""Tier 2/3 download capture, PDF identity verification, archival, and manifest sync helper.

Used after Browser-Use or Computer-Use triggers a publisher PDF or supplement download:
- `snapshot`: record ~/Downloads baseline before clicking a Download button
- `capture`: wait for newly completed file(s) in ~/Downloads, verify PDF identity, archive & update exports
- `import-file`: verify & archive a specific local file path (PDF or supplement)
- `mark`: mark a paper paywalled_no_access / needs_manual / failed with reason
- `status`: concise progress summary or next items in a publisher bucket
- `export`: regenerate references.bib, metadata.csv, and paywalled_queue.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paper_core import (  # noqa: E402
    build_paywalled_queue,
    load_manifest,
    save_manifest_and_exports,
    store_paper_pdf,
    store_supplement_file,
    summarize_manifest,
    utc_now_iso,
    validate_pdf_file,
)

IN_PROGRESS_SUFFIXES = (".crdownload", ".part", ".download", ".aria2", ".tmp")
IGNORED_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}
IGNORED_SUPP_EXTS = {".ris", ".enw", ".ciw", ".nbib", ".crdownload", ".part", ".download", ".aria2", ".tmp"}


def scan_downloads_dir(downloads_dir: Path) -> dict[str, dict[str, int]]:
    snap: dict[str, dict[str, int]] = {}
    if not downloads_dir.is_dir():
        return snap
    for p in downloads_dir.iterdir():
        if not p.is_file() or p.name in IGNORED_FILES or p.name.startswith("."):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        snap[p.name] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    return snap


def _has_in_progress(downloads_dir: Path) -> bool:
    if not downloads_dir.is_dir():
        return False
    for p in downloads_dir.iterdir():
        if p.name.lower().endswith(IN_PROGRESS_SUFFIXES):
            return True
    return False


def wait_for_new_files(
    downloads_dir: Path,
    *,
    baseline: dict[str, dict[str, int]] | None,
    since_epoch: float | None,
    wait_seconds: float,
    poll_interval: float = 0.5,
) -> list[Path]:
    """Waits until new completed file(s) appear in downloads_dir and stabilize in size."""
    deadline = time.monotonic() + max(0.0, wait_seconds)
    prev_sizes: dict[str, int] = {}
    stable_ticks = 0

    while True:
        current = scan_downloads_dir(downloads_dir)
        in_prog = _has_in_progress(downloads_dir)
        candidates: list[Path] = []
        for name, info in current.items():
            if name.lower().endswith(IN_PROGRESS_SUFFIXES):
                continue
            if baseline is not None:
                old = baseline.get(name)
                if old is not None and old["mtime_ns"] == info["mtime_ns"] and old["size"] == info["size"]:
                    continue
            elif since_epoch is not None:
                if (info["mtime_ns"] / 1e9) < since_epoch:
                    continue
            if info["size"] > 0:
                candidates.append(downloads_dir / name)

        if candidates and not in_prog:
            cur_sizes = {p.name: current[p.name]["size"] for p in candidates}
            if cur_sizes == prev_sizes:
                stable_ticks += 1
            else:
                prev_sizes = cur_sizes
                stable_ticks = 0
            if stable_ticks >= 1 or time.monotonic() >= deadline:
                candidates.sort(key=lambda p: current[p.name]["mtime_ns"], reverse=True)
                return candidates

        if time.monotonic() >= deadline:
            candidates.sort(key=lambda p: current.get(p.name, {}).get("mtime_ns", 0), reverse=True)
            return candidates
        time.sleep(poll_interval)


def ingest_one_pdf(
    out_dir: Path,
    manifest: dict[str, Any],
    paper_key: str,
    src_path: Path,
    *,
    tier: str,
    source_url: str | None,
    move: bool,
    force_identity: bool,
    max_pdf_bytes: int,
) -> dict[str, Any]:
    if paper_key not in manifest.get("papers", {}):
        return {"ok": False, "error": f"Unknown paper_key: {paper_key}"}

    entry = manifest["papers"][paper_key]
    val = validate_pdf_file(
        src_path,
        expected_doi=entry.get("doi"),
        expected_arxiv=entry.get("arxiv_id"),
        expected_title=entry.get("title"),
        max_bytes=max_pdf_bytes,
    )

    if not val.ok:
        # Allow override ONLY for identity mismatch (never for corrupt/non-PDF files)
        if val.identity_status == "mismatch" and force_identity and val.sha256:
            identity_status = "forced_override"
        else:
            return {
                "ok": False,
                "paper_key": paper_key,
                "file": str(src_path),
                "identity_status": val.identity_status,
                "title_score": val.title_score,
                "detected_doi": val.detected_doi,
                "expected_doi": entry.get("doi"),
                "expected_title": entry.get("title"),
                "error": val.error,
            }
    else:
        identity_status = val.identity_status

    dest = store_paper_pdf(out_dir, manifest, paper_key, src_path, move=move)
    status_name = "downloaded_campus_cua" if tier == "campus_cua" else "downloaded_campus_browser"
    entry.update({
        "status": status_name,
        "download_tier": f"tier3_{tier}" if tier == "campus_cua" else f"tier2_{tier}",
        "downloader": tier,
        "source_url": source_url or entry.get("landing_url") or entry.get("source_url"),
        "sha256": val.sha256,
        "page_count": val.page_count,
        "identity_status": identity_status,
        "title_score": val.title_score,
        "error_reason": None,
        "updated_at": utc_now_iso(),
    })
    save_manifest_and_exports(out_dir, manifest)
    return {
        "ok": True,
        "paper_key": paper_key,
        "status": status_name,
        "pdf_path": str(dest.relative_to(out_dir)),
        "sha256": val.sha256,
        "page_count": val.page_count,
        "identity_status": identity_status,
        "title_score": val.title_score,
    }


def ingest_supplements(
    out_dir: Path,
    manifest: dict[str, Any],
    paper_key: str,
    files: list[Path],
    *,
    source_url: str | None,
    move: bool,
) -> dict[str, Any]:
    if paper_key not in manifest.get("papers", {}):
        return {"ok": False, "error": f"Unknown paper_key: {paper_key}"}

    stored: list[str] = []
    skipped_dupes = 0
    for fpath in files:
        if not fpath.is_file():
            continue
        if fpath.suffix.lower() in IGNORED_SUPP_EXTS:
            continue
        dest, added = store_supplement_file(
            out_dir,
            manifest,
            paper_key,
            fpath,
            orig_name=fpath.name,
            source_url=source_url,
            move=move,
        )
        if added:
            stored.append(str(dest.relative_to(out_dir)))
        else:
            skipped_dupes += 1

    entry = manifest["papers"][paper_key]
    if stored or entry.get("supplements"):
        entry["supplements_status"] = "done"
    entry["updated_at"] = utc_now_iso()
    save_manifest_and_exports(out_dir, manifest)
    return {
        "ok": True,
        "paper_key": paper_key,
        "pdf_path": entry.get("pdf_path"),
        "stored_supplements": stored,
        "skipped_duplicates": skipped_dupes,
        "total_supplements_for_paper": len(entry.get("supplements") or []),
    }


def cmd_snapshot(args: argparse.Namespace) -> int:
    downloads_dir = Path(args.downloads_dir).expanduser().resolve()
    snap = {
        "captured_at": time.time(),
        "downloads_dir": str(downloads_dir),
        "files": scan_downloads_dir(downloads_dir),
    }
    if args.out_file:
        out_path = Path(args.out_file).expanduser().resolve()
    elif args.out:
        out_path = Path(args.out).expanduser().resolve() / ".downloads_snapshot.json"
    else:
        print(json.dumps(snap, indent=2, ensure_ascii=False))
        return 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snap, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "snapshot_file": str(out_path), "file_count": len(snap["files"])}))
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).expanduser().resolve()
    downloads_dir = Path(args.downloads_dir).expanduser().resolve()
    manifest = load_manifest(out_dir)

    baseline: dict[str, dict[str, int]] | None = None
    since_epoch: float | None = args.since_epoch
    snap_path = Path(args.snapshot).expanduser().resolve() if args.snapshot else (out_dir / ".downloads_snapshot.json")
    if since_epoch is None and snap_path.is_file():
        snap_data = json.loads(snap_path.read_text(encoding="utf-8"))
        baseline = snap_data.get("files")

    new_files = wait_for_new_files(
        downloads_dir,
        baseline=baseline,
        since_epoch=since_epoch,
        wait_seconds=args.wait_seconds,
    )
    if not new_files:
        print(json.dumps({"ok": False, "error": f"No new completed files appeared in {downloads_dir} within {args.wait_seconds}s"}))
        return 1

    if args.kind == "pdf":
        pdfs = [p for p in new_files if p.suffix.lower() == ".pdf"]
        target = pdfs[0] if pdfs else new_files[0]
        res = ingest_one_pdf(
            out_dir,
            manifest,
            args.paper_key,
            target,
            tier=args.tier,
            source_url=args.source_url,
            move=not args.keep_original,
            force_identity=args.force_identity,
            max_pdf_bytes=int(args.max_pdf_mb * 1024 * 1024),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["ok"] else 2

    res = ingest_supplements(
        out_dir,
        manifest,
        args.paper_key,
        new_files,
        source_url=args.source_url,
        move=not args.keep_original,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["ok"] else 2


def cmd_import_file(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).expanduser().resolve()
    manifest = load_manifest(out_dir)
    files = [Path(f).expanduser().resolve() for f in args.file]
    if args.kind == "pdf":
        res = ingest_one_pdf(
            out_dir,
            manifest,
            args.paper_key,
            files[0],
            tier=args.tier,
            source_url=args.source_url,
            move=args.move,
            force_identity=args.force_identity,
            max_pdf_bytes=int(args.max_pdf_mb * 1024 * 1024),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["ok"] else 2

    res = ingest_supplements(
        out_dir,
        manifest,
        args.paper_key,
        files,
        source_url=args.source_url,
        move=args.move,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["ok"] else 2


def cmd_mark(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).expanduser().resolve()
    manifest = load_manifest(out_dir)
    if args.paper_key not in manifest.get("papers", {}):
        print(json.dumps({"ok": False, "error": f"Unknown paper_key: {args.paper_key}"}))
        return 1
    entry = manifest["papers"][args.paper_key]
    if args.status:
        entry["status"] = args.status
    if args.supplements_status:
        entry["supplements_status"] = args.supplements_status
    if args.reason is not None:
        entry["error_reason"] = args.reason
    entry["updated_at"] = utc_now_iso()
    save_manifest_and_exports(out_dir, manifest)
    print(json.dumps({"ok": True, "paper_key": args.paper_key, "status": entry.get("status"), "error_reason": entry.get("error_reason")}))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).expanduser().resolve()
    manifest = load_manifest(out_dir)
    if args.bucket:
        queue = build_paywalled_queue(manifest)
        items = queue["buckets"].get(args.bucket, [])
        print(json.dumps({"bucket": args.bucket, "count": len(items), "items": items}, indent=2, ensure_ascii=False))
        return 0
    summary = summarize_manifest(manifest)
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        print(f"Total papers     : {summary['total']}")
        print(f"Status breakdown : {json.dumps(summary['counts'], ensure_ascii=False)}")
        print(f"Supplements saved: {summary['total_supplements']}")
        print(f"Remaining queue  : {summary['remaining_for_browser']} {json.dumps(summary['remaining_buckets'], ensure_ascii=False)}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).expanduser().resolve()
    manifest = load_manifest(out_dir)
    save_manifest_and_exports(out_dir, manifest)
    print(json.dumps({"ok": True, "out_dir": str(out_dir), "exported": ["manifest.json", "references.bib", "metadata.csv", "paywalled_queue.json"]}))
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Capture, verify, and archive Tier 2/3 paper downloads.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="Record ~/Downloads state before triggering a browser download.")
    p_snap.add_argument("--downloads-dir", default="~/Downloads")
    p_snap.add_argument("-o", "--out", help="Output dir (writes .downloads_snapshot.json there).")
    p_snap.add_argument("--out-file", help="Explicit snapshot JSON path.")
    p_snap.set_defaults(func=cmd_snapshot)

    p_cap = sub.add_parser("capture", help="Wait for newly downloaded file(s) in ~/Downloads, verify, and archive.")
    p_cap.add_argument("-o", "--out", required=True)
    p_cap.add_argument("--paper-key", required=True)
    p_cap.add_argument("--downloads-dir", default="~/Downloads")
    p_cap.add_argument("--snapshot", help="Snapshot JSON path (default: <out>/.downloads_snapshot.json).")
    p_cap.add_argument("--since-epoch", type=float, help="Alternative to snapshot: accept files modified after Unix timestamp.")
    p_cap.add_argument("--kind", choices=("pdf", "supplement"), default="pdf")
    p_cap.add_argument("--tier", choices=("campus_browser", "campus_cua"), default="campus_browser")
    p_cap.add_argument("--source-url", help="Resolved publisher URL where download originated.")
    p_cap.add_argument("--wait-seconds", type=float, default=25.0)
    p_cap.add_argument("--max-pdf-mb", type=float, default=150.0)
    p_cap.add_argument("--force-identity", action="store_true", help="Override first-page identity mismatch after manual visual verification.")
    p_cap.add_argument("--keep-original", action="store_true", help="Copy instead of moving out of ~/Downloads.")
    p_cap.set_defaults(func=cmd_capture)

    p_imp = sub.add_parser("import-file", help="Verify and archive an explicit local file path.")
    p_imp.add_argument("-o", "--out", required=True)
    p_imp.add_argument("--paper-key", required=True)
    p_imp.add_argument("--file", nargs="+", required=True)
    p_imp.add_argument("--kind", choices=("pdf", "supplement"), default="pdf")
    p_imp.add_argument("--tier", choices=("campus_browser", "campus_cua"), default="campus_browser")
    p_imp.add_argument("--source-url")
    p_imp.add_argument("--max-pdf-mb", type=float, default=150.0)
    p_imp.add_argument("--move", action="store_true", help="Move instead of copy.")
    p_imp.add_argument("--force-identity", action="store_true")
    p_imp.set_defaults(func=cmd_import_file)

    p_mark = sub.add_parser("mark", help="Update a paper's status in manifest.json.")
    p_mark.add_argument("-o", "--out", required=True)
    p_mark.add_argument("--paper-key", required=True)
    p_mark.add_argument("--status", choices=("paywalled_no_access", "needs_manual", "failed", "pending_browser"))
    p_mark.add_argument("--supplements-status", choices=("done", "none_found", "pending_browser"))
    p_mark.add_argument("--reason")
    p_mark.set_defaults(func=cmd_mark)

    p_st = sub.add_parser("status", help="Inspect current batch progress or list items in a publisher bucket.")
    p_st.add_argument("-o", "--out", required=True)
    p_st.add_argument("--bucket", help="Inspect pending items for one publisher bucket (e.g. sciencedirect.com).")
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_exp = sub.add_parser("export", help="Regenerate references.bib, metadata.csv, and paywalled_queue.json.")
    p_exp.add_argument("-o", "--out", required=True)
    p_exp.set_defaults(func=cmd_export)

    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
