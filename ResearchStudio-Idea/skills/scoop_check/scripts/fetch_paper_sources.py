#!/usr/bin/env python3
"""Read a selected paper using explicit DOI-bound full-text alternatives.

The caller supplies a paper record, or an index URL already obtained through a
source handoff. The original PDF is tried first. An optional exact-DOI OpenAlex
lookup can supply public PDF locations after the supplied sources fail.
Alternative sources must match the selected DOI and title and retain their
version, licence and byte provenance.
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
MAX_OPENALEX_PDF_ATTEMPTS = 3


def normalize_doi(value):
    value = unicodedata.normalize("NFKC", str(value or "")).strip()
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value, flags=re.I)
    return re.sub(r"\s+", "", value).lower().rstrip(".,;")


def front_matter_dois(text):
    """Extract complete DOI tokens, retaining their original displayed spelling.

    PDF fonts can use full-width digits and spaces around a slash. Fold only
    for matching; the original text and display offsets remain untouched.
    """
    folded, offsets = [], []
    for position, character in enumerate(text):
        normalized = unicodedata.normalize("NFKC", character).casefold()
        folded.append(normalized)
        offsets.extend([position] * len(normalized))
    normalized_text = "".join(folded)
    matches = []
    # Do not stop at an unlisted suffix character and accept a different DOI's
    # prefix (for example +supplement). Whitespace ends the displayed token;
    # angle brackets inside a printed suffix must not truncate it either.
    pattern = r"(?<![a-z0-9])10\.\d{4,9}\s*/\s*\S+"
    for match in re.finditer(pattern, normalized_text):
        token = match.group()
        prefix = normalized_text[:match.start()].rstrip()
        end_index = len(token)
        pairs = {")": "(", "]": "[", "}": "{", ">": "<"}
        while end_index:
            last = token[end_index - 1]
            if last in ".,;":
                end_index -= 1
            elif (last in pairs and prefix.endswith(pairs[last])
                  and token[:end_index].count(last) > token[:end_index].count(pairs[last])):
                end_index -= 1
                prefix = prefix[:-1].rstrip()
            elif last in {"\"", "'", "`"} and prefix.endswith(last):
                end_index -= 1
                prefix = prefix[:-1].rstrip()
            else:
                break
        candidate = normalize_doi(token[:end_index])
        if not candidate.split("/", 1)[-1]:
            continue
        start = offsets[match.start()]
        end = offsets[match.start() + end_index - 1] + 1
        matches.append({"display": text[start:end], "doi": candidate,
                        "text_start": start, "text_end": end})
    return matches


def pdf_page_spans(text):
    """Physical PDF pages from extractor form feeds, including blank pages."""
    pages = text.split("\f")
    if pages[-1] == "":
        pages.pop()  # The final separator follows the final physical page.
    spans, start = [], 0
    for number, page in enumerate(pages, 1):
        spans.append({"physical_page": number, "text_start": start, "text_end": start + len(page),
                      "text_sha256": hashlib.sha256(page.encode("utf-8")).hexdigest(),
                      "unicode_replacement_characters": page.count("\ufffd")})
        start += len(page) + 1
    return spans


def title_front_matter(text):
    """Identity evidence must precede an explicitly headed reference list."""
    end = 0
    for line in text.splitlines(keepends=True):
        heading = unicodedata.normalize("NFKC", line).strip().casefold()
        if re.fullmatch(r"(?:\d+[.)]?\s*)?(?:references|bibliography|参考文献)\s*:?", heading):
            return text[:end]
        end += len(line)
    return text


def title_key(value):
    normalized = unicodedata.normalize("NFKD", str(value)).casefold()
    return "".join(char for char in normalized if char.isalnum())


def record_doi(record):
    return normalize_doi(record.get("doi") or record.get("doi_url"))


def get_bytes(url, *, timeout=40):
    if urllib.parse.urlsplit(url).scheme not in {"http", "https"}:
        raise ValueError("Source URL must use HTTP or HTTPS")
    request = urllib.request.Request(url, headers={"User-Agent": "ResearchStudio-fulltext/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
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
            # Plain reading order avoids interleaving columns through a title.
            # Explicit UTF-8 is needed on installations with a legacy default.
            for options in ([], ["-layout"]):
                result = subprocess.run(["pdftotext", "-enc", "UTF-8", *options, str(pdf), str(text)], capture_output=True, timeout=60)
                if result.returncode == 0 and text.is_file() and text.stat().st_size:
                    return text.read_text(encoding="utf-8", errors="replace")
        try:
            import pdfplumber
            with pdfplumber.open(pdf) as document:
                extracted = "".join((page.extract_text(use_text_flow=True) or "") + "\f" for page in document.pages)
                if not extracted.strip():
                    raise ValueError("No text extracted")
                return extracted
        except Exception as error:
            pdfplumber_error = error
        try:
            import fitz
            with fitz.open(stream=body, filetype="pdf") as document:
                return "".join(page.get_text() + "\f" for page in document)
        except Exception as error:
            raise ValueError("PDF extraction failed: pdfplumber " + type(pdfplumber_error).__name__
                             + ": " + str(pdfplumber_error) + "; PyMuPDF "
                             + type(error).__name__ + ": " + str(error)) from error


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


def pmcid_key(value):
    value = str(value or "").strip()
    if re.fullmatch(r"(?:PMC)?\d+", value, flags=re.I):
        return re.sub(r"^PMC", "", value, flags=re.I)
    parsed = urllib.parse.urlparse(value)
    if (parsed.hostname or "").lower() in {"pmc.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov"}:
        match = re.search(r"/(?:pmc/)?articles/(?:PMC)?(\d+)(?:/|$)", parsed.path, flags=re.I)
        return match[1] if match else ""
    return ""


def metadata_pdf_sources(record, doi):
    """Use OA PDF locations from a DOI-bound OpenAlex record.

    Provider rights/version claims remain labelled as metadata, not an actual
    body inspection.
    """
    result = []
    known_pmcid = pmcid_key(record.get("pmcid") or (record.get("identifiers") or {}).get("pmcid"))
    for metadata in record.get("source_metadata") or []:
        if not isinstance(metadata, dict) or metadata.get("source") != "open_alex":
            continue
        source_doi = normalize_doi(metadata.get("doi"))
        if not source_doi:
            continue
        if source_doi != doi:
            raise ValueError("OpenAlex source metadata DOI does not match selected paper")
        source_pmcid = pmcid_key(metadata.get("pmcid"))
        if known_pmcid and source_pmcid and known_pmcid != source_pmcid:
            raise ValueError("OpenAlex source metadata PMCID does not match selected paper")
        for location in metadata.get("locations") or []:
            if not isinstance(location, dict) or location.get("is_oa") is not True:
                continue
            url = location.get("pdf_url")
            if not isinstance(url, str) or any(c.isspace() for c in url):
                continue
            try:
                parsed = urllib.parse.urlparse(url)
                _ = parsed.port
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
                    continue
            except ValueError:
                continue
            location_pmcid = pmcid_key(url)
            if location_pmcid and (source_pmcid or known_pmcid) and location_pmcid != (source_pmcid or known_pmcid):
                raise ValueError("OpenAlex PMC PDF location does not match supplied PMCID")
            source = {"url": url, "kind": "fulltext_pdf", "doi": doi,
                      "source_url": location.get("landing_page_url") or metadata.get("id"),
                      "provider": "open_alex", "provider_record_url": metadata.get("id"),
                      "provider_field": "source_metadata.locations.pdf_url",
                      "provider_is_oa": True, "provider_license": location.get("license"),
                      "provider_version": location.get("version"),
                      "provider_pmcid": metadata.get("pmcid")}
            if source not in result:
                result.append(source)
    return result


def resolve_openalex_pdf_sources(record, doi, receipt):
    """Resolve one selected DOI and keep only previously untried OA PDFs."""
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        return []
    work_url = "https://api.openalex.org/works/https://doi.org/" + urllib.parse.quote(doi, safe="/")
    work_url += "?select=id,doi,ids,best_oa_location,locations"
    lookup = {"url": work_url, "status": "failed"}
    receipt["openalex_lookup"] = lookup
    try:
        raw, _, final_url, status = get_bytes(work_url, timeout=12)
        lookup.update(http=status, final_url=final_url, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        work = json.loads(raw)
        if not isinstance(work, dict) or record_doi(work) != doi:
            raise ValueError("OpenAlex returned a different or missing DOI")
        lookup["work_id"] = work.get("id")
        ids = work.get("ids") or {}
        locations = work.get("locations") or []
        if not isinstance(ids, dict) or not isinstance(locations, list):
            raise ValueError("OpenAlex returned malformed work locations or identifiers")
        metadata = {
            "source": "open_alex", "id": work.get("id"), "doi": work.get("doi"),
            "pmcid": ids.get("pmcid"), "locations": [work.get("best_oa_location"), *locations],
        }
        sources = metadata_pdf_sources({**record, "source_metadata": [metadata]}, doi)
        pmcid = pmcid_key(metadata["pmcid"])
        if pmcid:
            lookup["pmcid"] = "PMC" + pmcid
    except urllib.error.HTTPError as error:
        lookup.update(http=error.code, error="HTTP " + str(error.code))
        return []
    except (OSError, ValueError) as error:
        lookup["error"] = type(error).__name__ + ": " + str(error)
        return []

    attempted_urls = {
        urllib.parse.urldefrag(url)[0]
        for attempt in receipt["attempts"]
        for url in (attempt["url"], attempt.get("final_url"))
        if url
    }
    available = []
    for source in sources:
        url = urllib.parse.urldefrag(source["url"])[0]
        if url in attempted_urls or urllib.parse.urlsplit(url).scheme != "https":
            continue
        attempted_urls.add(url)
        available.append({**source, "provider_field": "locations.pdf_url"})
    lookup.update(status="ok", new_pdf_locations=len(available))
    return available[:MAX_OPENALEX_PDF_ATTEMPTS]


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
        result.append({**source, "kind": kind})
    # Explicit typed handoffs retain priority and their hashes cannot be
    # weakened by another unpinned route to the same URL.
    explicit_urls = {source["url"] for source in result}
    result.extend(source for source in metadata_pdf_sources(record, doi)
                  if source["url"] not in explicit_urls)
    return result


def primary_source(url, record, doi):
    source = {"url": url, "kind": "primary_pdf"}
    metadata = record.get("fulltext_pdf")
    if isinstance(metadata, dict) and metadata.get("url") == url:
        if metadata.get("doi") and normalize_doi(metadata["doi"]) != doi:
            raise ValueError("fulltext_pdf DOI does not match selected paper")
        source.update(metadata)
        source["kind"] = "primary_pdf"
    else:
        for supplied in metadata_pdf_sources(record, doi):
            if supplied["url"] == url:
                source.update(supplied)
                source["kind"] = "primary_pdf"
                break
    return source


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf_url")
    parser.add_argument("pdf_name")
    parser.add_argument("--doi")
    parser.add_argument("--paper-json", type=Path)
    parser.add_argument("--source-index")
    parser.add_argument("--resolve-openalex", action="store_true",
                        help="Resolve the selected DOI in OpenAlex after supplied sources fail")
    args = parser.parse_args(argv)
    if not args.paper_json and not args.source_index:
        parser.error("supply --paper-json or --source-index for source handoff")
    if args.source_index and not args.doi:
        parser.error("--source-index requires the selected paper's --doi")
    if args.resolve_openalex and not args.paper_json:
        parser.error("--resolve-openalex requires --paper-json")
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
    responses = {}
    alternatives_added = False
    lookup_openalex = args.resolve_openalex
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
        sources = [primary_source(args.pdf_url, record, doi)]
        while sources or not alternatives_added or lookup_openalex:
            if not sources:
                if not alternatives_added:
                    sources = alternatives(record, doi)
                    alternatives_added = True
                else:
                    sources = resolve_openalex_pdf_sources(record, doi, receipt)
                    lookup_openalex = False
                continue
            source = sources.pop(0)
            url = source["url"]
            source_key = (url, source["kind"])
            if source_key in seen:
                continue
            seen.add(source_key)
            attempt = {"url": url, "kind": source["kind"]}
            receipt["attempts"].append(attempt)
            try:
                if url not in responses:
                    responses[url] = get_bytes(url)
                else:
                    attempt["response_reused"] = True
                raw, ctype, final_url, status = responses[url]
                digest = hashlib.sha256(raw).hexdigest()
                attempt.update(http=status, final_url=final_url, content_type=ctype, bytes=len(raw), sha256=digest)
                if source.get("sha256") and source["sha256"].lower() != digest:
                    raise ValueError("Source SHA-256 does not match handoff metadata")
                text, extracted_type = decode_source(raw, ctype, source["kind"])
                if not text.strip() or len(text) < 200:
                    raise ValueError("No substantial full text was extracted")
                # In explicit handoff mode retain the selected identity in the
                # front matter; a DOI found only in references is insufficient.
                page_spans = pdf_page_spans(text) if extracted_type == "application/pdf" else []
                header = text[:page_spans[0]["text_end"]] if page_spans else text[:16000]
                title_header = title_front_matter(header)
                doi_matches = [match for match in front_matter_dois(title_header) if match["doi"] == doi]
                if not doi or not doi_matches:
                    raise ValueError("Selected DOI was not found in source front matter")
                if title_key(record["title"]) not in title_key(title_header):
                    raise ValueError("Selected title was not found in source front matter before references")
                text_path = output / (args.pdf_name + ".txt")
                text_path.write_text(text, encoding="utf-8", newline="")
                if extracted_type == "application/pdf":
                    (output / (args.pdf_name + ".pdf")).write_bytes(raw)
                    page_index_path = output / (args.pdf_name + ".pages.json")
                    page_index = {"source_url": url, "source_pdf_sha256": digest,
                                  "offset_unit": "unicode_code_points", "page_count": len(page_spans),
                                  "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                                  "pages": [{**page, "source_locator": "PDF physical page " + str(page["physical_page"]),
                                             "source_url": urllib.parse.urldefrag(url)[0] + "#page=" + str(page["physical_page"])}
                                            for page in page_spans]}
                    page_index_path.write_text(json.dumps(page_index, ensure_ascii=False, indent=2), encoding="utf-8")
                    receipt.update(pdf_page_index=str(page_index_path), pdf_page_count=len(page_spans))
                else:
                    (output / (args.pdf_name + ".pages.json")).unlink(missing_ok=True)
                receipt.update(status="ok", title=(record or {}).get("title"), source_used=source,
                    extracted_content_type=extracted_type, text_path=str(text_path), text_characters=len(text),
                    text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    identity_check="same_doi_and_title_in_front_matter" if record else "primary_pdf_only",
                    identity_front_matter_scope="PDF physical page 1" if page_spans else "first 16000 text characters",
                    identity_title_text_end=len(title_header),
                    identity_doi_text_end=len(title_header),
                    doi_evidence=doi_matches, unicode_replacement_characters=text.count("\ufffd"))
                break
            except urllib.error.HTTPError as error:
                attempt.update(http=error.code, error="HTTP " + str(error.code))
            except Exception as error:
                attempt["error"] = type(error).__name__ + ": " + str(error)
        if receipt["status"] != "ok":
            receipt["error"] = (
                "No same-paper source produced verified full text" if args.resolve_openalex
                else "No supplied same-paper source produced verified full text"
            )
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
