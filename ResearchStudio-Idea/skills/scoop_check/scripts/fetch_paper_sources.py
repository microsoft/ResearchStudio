#!/usr/bin/env python3
"""Read a selected paper using explicit DOI-bound full-text alternatives.

The caller supplies a paper record, or an index URL already obtained through a
source handoff. No search, source URL guessing, account access, or paid API is
performed. The original PDF is tried first. Alternative sources must match the
selected DOI and title, and retain their version/licence/hash provenance.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 32 * 1024 * 1024


def normalize_doi(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", str(value or "").strip(), flags=re.I).lower().rstrip(".,;")


def title_key(value):
    normalized = unicodedata.normalize("NFKD", str(value)).casefold()
    return "".join(char for char in normalized if char.isalnum())


def record_doi(record):
    return normalize_doi(record.get("doi") or record.get("doi_url"))


def get_bytes(url):
    if urllib.parse.urlsplit(url).scheme not in {"http", "https"}:
        raise ValueError("Source URL must use HTTP or HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "ResearchStudio-fulltext/1.0"})
    with urllib.request.urlopen(request, timeout=40) as response:
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError("Source exceeds 32 MiB limit")
        return body, response.headers.get("Content-Type", ""), response.geturl(), response.status


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "nav"}:
            self.skip += 1
        if not self.skip and tag in {"p", "div", "h1", "h2", "h3", "li", "br", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "nav"} and self.skip:
            self.skip -= 1
        if not self.skip and tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def pdf_text(body):
    with tempfile.TemporaryDirectory(prefix="researchstudio-fulltext-") as scratch:
        pdf = Path(scratch) / "source.pdf"
        text = Path(scratch) / "source.txt"
        pdf.write_bytes(body)
        if shutil.which("pdftotext"):
            for options in (["-layout"], []):
                result = subprocess.run(["pdftotext", *options, str(pdf), str(text)], capture_output=True, timeout=60)
                if result.returncode == 0 and text.is_file() and text.stat().st_size:
                    return text.read_text(encoding="utf-8", errors="replace")
        try:
            import fitz
            with fitz.open(stream=body, filetype="pdf") as document:
                return "\n\n".join(page.get_text() for page in document)
        except ImportError:
            import pdfplumber
            with pdfplumber.open(pdf) as document:
                return "\n\n".join(page.extract_text() or "" for page in document.pages)


def decode_source(body, content_type, kind):
    if body.startswith(b"%PDF-"):
        return pdf_text(body), "application/pdf"
    if kind in {"primary_pdf", "fulltext_pdf"}:
        raise ValueError("Expected PDF bytes; response is not a PDF")
    if "text/plain" in content_type or kind == "fulltext_text":
        if "text/plain" not in content_type:
            raise ValueError("fulltext_text response must have text/plain Content-Type")
        return body.decode("utf-8-sig"), "text/plain"
    if "html" in content_type:
        parser = ArticleText()
        parser.feed(body.decode("utf-8", errors="replace"))
        return "".join(parser.parts), "text/html"
    raise ValueError("Unsupported full-text content type: " + content_type)


def select_record(payload, doi):
    if isinstance(payload, dict) and "papers" in payload and "works" in payload:
        raise ValueError("Source handoff has ambiguous papers and works containers")
    rows = payload.get("papers", payload.get("works", [payload])) if isinstance(payload, dict) else payload
    if isinstance(rows, dict):
        rows = [dict(v, doi=k) for k, v in rows.items()]
    matches = [row for row in rows if isinstance(row, dict) and record_doi(row) == doi]
    if len(matches) != 1:
        raise ValueError("Source handoff must contain exactly one record for selected DOI")
    if not matches[0].get("title"):
        raise ValueError("Source handoff record needs the paper title")
    return matches[0]


def alternatives(record, doi):
    result = []
    # Prefer supplied readable article text before re-downloading a PDF.
    for kind in ("fulltext_text", "fulltext_html", "fulltext_pdf"):
        source = record.get(kind)
        if not source or not isinstance(source, dict) or not source.get("url"):
            continue
        if source.get("doi") and normalize_doi(source["doi"]) != doi:
            raise ValueError(kind + " DOI does not match selected paper")
        if kind == "fulltext_text" and source.get("content_type") != "text/plain":
            raise ValueError("fulltext_text metadata must declare text/plain")
        result.append({"kind": kind, **source})
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf_url")
    parser.add_argument("pdf_name")
    parser.add_argument("--doi")
    parser.add_argument("--paper-json", type=Path)
    parser.add_argument("--source-index")
    args = parser.parse_args(argv)
    if not args.paper_json and not args.source_index:
        parser.error("supply --paper-json or --source-index for source handoff")
    if args.source_index and not args.doi:
        parser.error("--source-index requires the selected paper's --doi")
    if Path(args.pdf_name).name != args.pdf_name or args.pdf_name in {"", ".", ".."} or "/" in args.pdf_name or "\\" in args.pdf_name:
        parser.error("pdf_name must be a filename, not a path")
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if not project:
        parser.error("CLAUDE_PROJECT_DIR must be set")
    output = Path(project) / "papers"
    output.mkdir(parents=True, exist_ok=True)
    receipt = {"at_utc": datetime.now(timezone.utc).isoformat(), "attempts": [], "source_handoff": str(args.paper_json or args.source_index), "status": "failed"}
    doi = normalize_doi(args.doi)
    record = None
    receipt["doi"] = doi
    sources = [{"url": args.pdf_url, "kind": "primary_pdf"}]
    seen = set()
    alternatives_added = False
    try:
        if args.paper_json:
            payload = json.loads(args.paper_json.read_text(encoding="utf-8"))
            doi = doi or record_doi(payload)
            record = select_record(payload, doi)
            receipt["doi"] = doi
        else:
            raw, ctype, final_url, status = get_bytes(args.source_index)
            record = select_record(json.loads(raw), doi)
            receipt["index_read"] = {"url": args.source_index, "final_url": final_url, "http": status, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        while sources:
            source = sources.pop(0)
            url = source["url"]
            if url in seen:
                continue
            seen.add(url)
            attempt = {"url": url, "kind": source["kind"]}
            receipt["attempts"].append(attempt)
            try:
                raw, ctype, final_url, status = get_bytes(url)
                digest = hashlib.sha256(raw).hexdigest()
                attempt.update(http=status, final_url=final_url, content_type=ctype, bytes=len(raw), sha256=digest)
                if source.get("sha256") and source["sha256"].lower() != digest:
                    raise ValueError("Source SHA-256 does not match handoff metadata")
                text, extracted_type = decode_source(raw, ctype, source["kind"])
                if not text.strip() or len(text) < 200:
                    raise ValueError("No substantial full text was extracted")
                # In explicit handoff mode retain the selected identity in the
                # front matter; a DOI found only in references is insufficient.
                header = text[:16000]
                if not doi or doi not in normalize_doi(header):
                    raise ValueError("Selected DOI was not found in source front matter")
                if title_key(record["title"]) not in title_key(header):
                    raise ValueError("Selected title was not found in source front matter")
                text_path = output / (args.pdf_name + ".txt")
                text_path.write_text(text, encoding="utf-8", newline="")
                if extracted_type == "application/pdf":
                    (output / (args.pdf_name + ".pdf")).write_bytes(raw)
                receipt.update(status="ok", title=(record or {}).get("title"), source_used=source,
                    extracted_content_type=extracted_type, text_path=str(text_path), text_characters=len(text),
                    text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    identity_check="same_doi_and_title_in_front_matter" if record else "primary_pdf_only")
                break
            except urllib.error.HTTPError as error:
                attempt.update(http=error.code, error="HTTP " + str(error.code))
            except Exception as error:
                attempt["error"] = type(error).__name__ + ": " + str(error)
            if not sources and not alternatives_added:
                sources.extend(alternatives(record, doi))
                alternatives_added = True
        if receipt["status"] != "ok":
            receipt["error"] = "No supplied same-paper source produced verified full text"
    except Exception as error:
        receipt["error"] = type(error).__name__ + ": " + str(error)
    receipt_path = output / (args.pdf_name + ".receipt.json")
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    if receipt["status"] != "ok":
        print("FAILED: " + receipt.get("error", "full-text unavailable") + "; receipt=" + str(receipt_path), file=sys.stderr)
        return 1
    print("ok: source=" + receipt["source_used"]["kind"] + " text_chars=" + str(receipt["text_characters"]) + " receipt=" + str(receipt_path))
    print(receipt["text_path"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
