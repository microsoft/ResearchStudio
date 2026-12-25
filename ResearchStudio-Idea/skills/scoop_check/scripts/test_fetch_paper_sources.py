"""Functional source-handoff checks using a local HTTP fixture, no external API."""
import hashlib
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).with_name("fetch_paper_sources.py")
DOI = "10.1234/example.2026"
TITLE = "A selected paper about missing clinical evidence"
TEXT = (TITLE + "\nFormal DOI: " + DOI + "\n" + "Original article evidence and its stated scope. " * 20).encode()


def load_reader():
    spec = importlib.util.spec_from_file_location("fixture_reader", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DiscoveredMetadataTest(unittest.TestCase):
    def setUp(self):
        self.reader = load_reader()
        self.url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/pdf/article.pdf"
        self.record = {"doi": DOI, "title": TITLE, "pmcid": "PMC12345", "source_metadata": [{
            "source": "open_alex", "id": "https://openalex.org/W123", "doi": "https://doi.org/" + DOI,
            "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/12345",
            "locations": [{"is_oa": True, "pdf_url": self.url,
                           "landing_page_url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC12345/",
                           "license": "cc-by-nc-nd", "version": "publishedVersion"}]}]}

    def test_only_explicit_boolean_oa_pdf_routes_are_used(self):
        locations = self.record["source_metadata"][0]["locations"]
        for value in [False, None, "true", 1]:
            locations.append({"is_oa": value, "pdf_url": "https://publisher.example/closed.pdf"})
        for url in ["file:///private/article.pdf", "javascript:article", "https://user:pass@example.org/a.pdf"]:
            locations.append({"is_oa": True, "pdf_url": url})
        sources = self.reader.alternatives(self.record, DOI)
        self.assertEqual([s["url"] for s in sources], [self.url])
        self.assertEqual(sources[0]["provider_version"], "publishedVersion")
        self.assertEqual(sources[0]["provider_license"], "cc-by-nc-nd")
        self.assertNotIn("version", sources[0])  # Actual copy version has not been read.
        self.assertNotIn("sha256", sources[0])  # No expected byte hash is invented.

    def test_source_doi_and_pmcid_conflicts_are_rejected(self):
        self.record["source_metadata"][0]["doi"] = "10.1234/different"
        with self.assertRaisesRegex(ValueError, "DOI"):
            self.reader.alternatives(self.record, DOI)
        self.record["source_metadata"][0]["doi"] = DOI
        self.record["source_metadata"][0]["pmcid"] = "PMC999"
        with self.assertRaisesRegex(ValueError, "PMCID"):
            self.reader.alternatives(self.record, DOI)
        self.record["source_metadata"][0]["pmcid"] = "PMC12345"
        self.record["source_metadata"][0]["locations"][0]["pdf_url"] = "https://pmc.ncbi.nlm.nih.gov/articles/PMC999/pdf/article.pdf"
        with self.assertRaisesRegex(ValueError, "PMCID"):
            self.reader.alternatives(self.record, DOI)

    def test_same_url_primary_retains_provider_provenance(self):
        source = self.reader.primary_source(self.url, self.record, DOI)
        self.assertEqual(source["kind"], "primary_pdf")
        self.assertEqual(source["provider_record_url"], "https://openalex.org/W123")
        self.assertEqual(source["provider_pmcid"], "https://www.ncbi.nlm.nih.gov/pmc/articles/12345")

    def test_candidate_url_can_fail_then_discovered_oa_location_is_read(self):
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "candidate.json"
            path.write_text(json.dumps(self.record), encoding="utf-8")
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": scratch}):
                with patch.object(self.reader, "get_bytes", side_effect=[
                        HTTPError("https://doi.org/" + DOI, 403, "Forbidden", {}, None),
                        (b"%PDF-fixture", "application/pdf", self.url, 200)]) as get:
                    with patch.object(self.reader, "pdf_text", return_value=TEXT.decode() + "\f"):
                        code = self.reader.main(["https://doi.org/" + DOI, "selected", "--paper-json", str(path)])
            receipt = json.loads((Path(scratch) / "papers/selected.receipt.json").read_text())
            self.assertEqual(code, 0)
            self.assertEqual(get.call_count, 2)
            self.assertEqual(receipt["attempts"][0]["http"], 403)
            self.assertEqual(receipt["source_used"]["url"], self.url)
            self.assertEqual(receipt["source_used"]["provider_license"], "cc-by-nc-nd")
            self.assertEqual(receipt["identity_check"], "same_doi_and_title_in_front_matter")

    def test_metadata_cannot_bypass_an_explicit_hash_at_the_same_url(self):
        self.record["fulltext_pdf"] = {"url": self.url, "sha256": "0" * 64}
        self.assertEqual(len(self.reader.alternatives(self.record, DOI)), 1)
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "candidate.json"
            path.write_text(json.dumps(self.record), encoding="utf-8")
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": scratch}):
                with patch.object(self.reader, "get_bytes", return_value=(b"%PDF-fixture", "application/pdf", self.url, 200)) as get:
                    code = self.reader.main([self.url, "selected", "--paper-json", str(path)])
            receipt = json.loads((Path(scratch) / "papers/selected.receipt.json").read_text())
            self.assertNotEqual(code, 0)
            self.assertEqual(get.call_count, 1)
            self.assertTrue(all("SHA-256" in x["error"] for x in receipt["attempts"]))
            self.assertFalse((Path(scratch) / "papers/selected.txt").exists())


class ExactOpenAlexFallbackTest(unittest.TestCase):
    def setUp(self):
        self.reader = load_reader()
        self.primary = "https://doi.org/" + DOI
        self.pdf = "https://repository.example/accepted.pdf"
        self.work = {
            "id": "https://openalex.org/W123", "doi": self.primary,
            "locations": [
                {"is_oa": True, "pdf_url": self.primary + "#duplicate"},
                {"is_oa": False, "pdf_url": "https://publisher.example/closed.pdf"},
                {"is_oa": True, "pdf_url": self.pdf, "version": "acceptedVersion"},
            ],
        }

    def run_reader(self, responses, resolve=True):
        with tempfile.TemporaryDirectory() as scratch:
            record = Path(scratch) / "candidate.json"
            record.write_text(json.dumps({"doi": DOI, "title": TITLE}), encoding="utf-8")
            args = [self.primary, "selected", "--paper-json", str(record)]
            if resolve:
                args.append("--resolve-openalex")
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": scratch}):
                with patch.object(self.reader, "get_bytes", side_effect=responses) as get:
                    with patch.object(self.reader, "pdf_text", return_value=TEXT.decode() + "\f"):
                        code = self.reader.main(args)
            receipt = json.loads((Path(scratch) / "papers/selected.receipt.json").read_text())
            return code, receipt, get.call_args_list

    def primary_html(self):
        return b"<html>Publisher landing page</html>", "text/html", self.primary, 200

    def openalex_response(self):
        url = "https://api.openalex.org/works/https://doi.org/" + DOI
        return json.dumps(self.work).encode(), "application/json", url, 200

    def test_failed_candidate_url_resolves_same_paper_and_retains_provenance(self):
        code, receipt, calls = self.run_reader([
            self.primary_html(), self.openalex_response(), (b"%PDF-fixture", "application/pdf", self.pdf, 200)
        ])
        self.assertEqual(code, 0)
        self.assertEqual([call.args[0] for call in calls], [
            self.primary, "https://api.openalex.org/works/https://doi.org/" + DOI
            + "?select=id,doi,ids,best_oa_location,locations", self.pdf,
        ])
        self.assertEqual(receipt["openalex_lookup"]["work_id"], self.work["id"])
        self.assertEqual(receipt["source_used"]["provider_version"], "acceptedVersion")
        self.assertEqual(receipt["identity_check"], "same_doi_and_title_in_front_matter")

    def test_wrong_doi_is_rejected_before_fetching_a_pdf(self):
        self.work["doi"] = DOI + "0"
        code, receipt, calls = self.run_reader([self.primary_html(), self.openalex_response()])
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 2)
        self.assertIn("different or missing DOI", receipt["openalex_lookup"]["error"])

    def test_lookup_is_skipped_on_primary_success_or_without_the_option(self):
        for responses, resolve, expected in [
                ([(b"%PDF-fixture", "application/pdf", self.primary, 200)], True, 0),
                ([self.primary_html()], False, 1)]:
            with self.subTest(resolve=resolve):
                code, receipt, calls = self.run_reader(responses, resolve)
                self.assertEqual(code, expected)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("openalex_lookup", receipt)

    def test_api_failure_is_recorded_without_retrying(self):
        code, receipt, calls = self.run_reader([self.primary_html(), TimeoutError("No response")])
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 2)
        self.assertIn("TimeoutError", receipt["openalex_lookup"]["error"])

    def test_pmc_identity_is_available_when_all_pdf_routes_fail(self):
        self.work["ids"] = {"pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/12345"}
        code, receipt, calls = self.run_reader([
            self.primary_html(), self.openalex_response(), (b"<html>No PDF</html>", "text/html", self.pdf, 200)
        ])
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 3)
        self.assertEqual(receipt["openalex_lookup"]["pmcid"], "PMC12345")


class PDFIdentityTest(unittest.TestCase):
    def setUp(self):
        self.reader = load_reader()

    def test_full_width_doi_retains_its_original_display_and_exact_token(self):
        display = "１０.１２３４ / ｅｘａｍｐｌｅ.２０２６"
        matches = self.reader.front_matter_dois("正式标识: " + display + "\nAbstract")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["display"], display)
        self.assertEqual(matches[0]["doi"], DOI)

    def test_doi_prefix_is_not_a_match_for_a_different_complete_doi(self):
        for suffix in ["0", "x", "/supplement"]:
            matches = self.reader.front_matter_dois("DOI: " + DOI + suffix)
            self.assertFalse(any(match["doi"] == DOI for match in matches))

    def test_parenthesized_doi_suffix_is_still_a_complete_valid_token(self):
        doi = "10.1234/(example).2026"
        matches = self.reader.front_matter_dois("DOI: " + doi + "\nAbstract")
        self.assertEqual([match["doi"] for match in matches], [doi])

    def test_complete_suffix_punctuation_is_not_truncated_to_a_selected_prefix(self):
        for suffix in ["+supplement", "?part=2", "&part=2", "%2Fsupplement", "=supplement", "<part>+supplement"]:
            tokens = self.reader.front_matter_dois("DOI: " + DOI + suffix)
            self.assertEqual([token["doi"] for token in tokens], [(DOI + suffix).lower()])
            self.assertEqual(tokens[0]["display"], DOI + suffix)
            self.assertFalse(any(token["doi"] == DOI for token in tokens))

    def test_enclosing_punctuation_preserves_internal_doi_parentheses_and_offsets(self):
        for doi in [DOI, "10.1234/(example).2026"]:
            for opening, closing in [("(", ")"), ("[", "]"), ("<", ">"), ('"', '"'), ("'", "'")]:
                text = "DOI: " + opening + doi + closing + ".\nAbstract"
                tokens = self.reader.front_matter_dois(text)
                self.assertEqual([token["doi"] for token in tokens], [doi])
                self.assertEqual(tokens[0]["display"], doi)
                self.assertEqual(text[tokens[0]["text_start"]:tokens[0]["text_end"]], doi)

    def test_pdf_physical_pages_preserve_an_empty_middle_page(self):
        text = "first\f\fthird\f"
        pages = self.reader.pdf_page_spans(text)
        self.assertEqual([p["physical_page"] for p in pages], [1, 2, 3])
        self.assertEqual(text[pages[1]["text_start"]:pages[1]["text_end"]], "")
        self.assertEqual(text[pages[2]["text_start"]:pages[2]["text_end"]], "third")

    def test_pdftotext_uses_explicit_utf8_and_plain_reading_order(self):
        def extract(command, **kwargs):
            self.assertEqual(command[1:3], ["-enc", "UTF-8"])
            self.assertNotIn("-layout", command)
            Path(command[-1]).write_text("双语标题\f", encoding="utf8")
            return subprocess.CompletedProcess(command, 0)
        with patch.object(self.reader.shutil, "which", return_value="pdftotext"):
            with patch.object(self.reader.subprocess, "run", side_effect=extract):
                self.assertEqual(self.reader.pdf_text(b"%PDF-synthetic"), "双语标题\f")

    def test_pdfplumber_fallback_uses_text_flow_and_keeps_blank_physical_pages(self):
        module = MagicMock()
        pages = [MagicMock(), MagicMock(), MagicMock()]
        for page, text in zip(pages, ["First bilingual title", "", "Third page"]):
            page.extract_text.return_value = text
        module.open.return_value.__enter__.return_value.pages = pages
        with patch.object(self.reader.shutil, "which", return_value=None):
            with patch.dict(sys.modules, {"pdfplumber": module}):
                self.assertEqual(self.reader.pdf_text(b"%PDF-synthetic"), "First bilingual title\f\fThird page\f")
        for page in pages:
            page.extract_text.assert_called_once_with(use_text_flow=True)

    def test_pdfplumber_extraction_failure_attempts_pymupdf(self):
        plumber, fitz = MagicMock(), MagicMock()
        plumber.open.side_effect = ValueError("synthetic extraction failure")
        page = MagicMock(); page.get_text.return_value = "Recovered original page"
        fitz.open.return_value.__enter__.return_value.__iter__.return_value = iter([page])
        with patch.object(self.reader.shutil, "which", return_value=None):
            with patch.dict(sys.modules, {"pdfplumber": plumber, "fitz": fitz}):
                self.assertEqual(self.reader.pdf_text(b"%PDF-synthetic"), "Recovered original page\f")
        self.assertEqual(plumber.open.call_count, 1)
        fitz.open.assert_called_once_with(stream=b"%PDF-synthetic", filetype="pdf")

    def test_failed_python_extractors_keep_both_failure_reasons(self):
        plumber, fitz = MagicMock(), MagicMock()
        plumber.open.side_effect = ValueError("first extractor failed")
        fitz.open.side_effect = RuntimeError("second extractor failed")
        with patch.object(self.reader.shutil, "which", return_value=None):
            with patch.dict(sys.modules, {"pdfplumber": plumber, "fitz": fitz}):
                with self.assertRaisesRegex(ValueError, "first extractor failed.*second extractor failed"):
                    self.reader.pdf_text(b"%PDF-synthetic")

    def invoke_pdf_text(self, text, record_extra=None):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            record = root / "record.json"
            record.write_text(json.dumps({"doi": DOI, "title": TITLE, **(record_extra or {})}), encoding="utf8")
            raw = b"%PDF-synthetic-source-for-output-contract"
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(root)}):
                with patch.object(self.reader, "get_bytes", return_value=(raw, "application/pdf", "https://publisher.example/paper.pdf", 200)):
                    with patch.object(self.reader, "decode_source", return_value=(text, "application/pdf")):
                        code = self.reader.main(["https://publisher.example/paper.pdf", "selected", "--paper-json", str(record)])
            receipt = json.loads((root / "papers/selected.receipt.json").read_text(encoding="utf8"))
            page_path = root / "papers/selected.pages.json"
            pages = json.loads(page_path.read_text(encoding="utf8")) if page_path.exists() else None
            saved = (root / "papers/selected.txt").read_text(encoding="utf8") if (root / "papers/selected.txt").exists() else None
            return code, receipt, pages, saved

    def test_pdf_doi_only_in_later_references_does_not_establish_identity(self):
        text = TITLE + "\n" + "First-page background. " * 20 + "\fReferences " + DOI + "\f"
        code, receipt, pages, saved = self.invoke_pdf_text(text)
        self.assertEqual(code, 1)
        self.assertIn("Selected DOI", receipt["attempts"][0]["error"])
        self.assertIsNone(saved)

    def test_selected_title_and_doi_only_in_first_page_references_are_rejected(self):
        for heading in ["References", "6. Bibliography", "参考文献："]:
            text = ("A different paper and its own DOI\n10.9999/other\n" + "Other article evidence. " * 20
                    + "\n" + heading + "\n" + TITLE + "\n" + DOI + "\f")
            code, receipt, pages, saved = self.invoke_pdf_text(text)
            self.assertEqual(code, 1)
            self.assertIn("Selected DOI", receipt["attempts"][0]["error"])
            self.assertIsNone(saved)

    def test_title_mentioned_in_front_matter_with_doi_only_in_references_is_rejected(self):
        text = ("Commentary on " + TITLE + "\n10.9999/commentary\n" + "A different article. " * 20
                + "\nReferences\n" + DOI + "\f")
        code, receipt, pages, saved = self.invoke_pdf_text(text)
        self.assertEqual(code, 1)
        self.assertIn("Selected DOI", receipt["attempts"][0]["error"])
        self.assertIsNone(saved)

    def test_primary_pdf_enforces_matching_declared_hash(self):
        source = {"url": "https://publisher.example/paper.pdf", "doi": DOI, "sha256": "0" * 64}
        code, receipt, pages, saved = self.invoke_pdf_text(TEXT.decode() + "\f", {"fulltext_pdf": source})
        self.assertEqual(code, 1)
        self.assertTrue(all("SHA-256" in attempt["error"] for attempt in receipt["attempts"]))
        self.assertIsNone(saved)

    def test_primary_pdf_retains_matching_hash_version_and_license(self):
        source = {"url": "https://publisher.example/paper.pdf", "doi": DOI,
                  "sha256": hashlib.sha256(b"%PDF-synthetic-source-for-output-contract").hexdigest(),
                  "version": "version_of_record", "license_url": "https://creativecommons.org/licenses/by/4.0/"}
        code, receipt, pages, saved = self.invoke_pdf_text(TEXT.decode() + "\f", {"fulltext_pdf": source})
        self.assertEqual(code, 0)
        self.assertEqual(receipt["source_used"], {**source, "kind": "primary_pdf"})

    def test_pdf_output_keeps_original_text_doi_display_and_page_offsets(self):
        display = "１０.１２３４ / ｅｘａｍｐｌｅ.２０２６"
        wide_title = "".join(chr(ord(char) + 0xFEE0) if "!" <= char <= "~" else char for char in TITLE)
        text = "论文中文题名\n" + wide_title + "\n" + display + "\n" + "Original scope and evidence. " * 20 + "\f\fThird page.\f"
        code, receipt, pages, saved = self.invoke_pdf_text(text)
        self.assertEqual(code, 0)
        self.assertEqual(saved, text)
        self.assertEqual(receipt["doi_evidence"][0]["display"], display)
        self.assertEqual(receipt["identity_front_matter_scope"], "PDF physical page 1")
        self.assertEqual(pages["page_count"], 3)
        self.assertEqual(pages["source_pdf_sha256"], hashlib.sha256(b"%PDF-synthetic-source-for-output-contract").hexdigest())
        for page in pages["pages"]:
            part = text[page["text_start"]:page["text_end"]]
            self.assertEqual(page["text_sha256"], hashlib.sha256(part.encode()).hexdigest())

    def test_non_pdf_success_removes_an_older_same_name_page_index(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            metadata = root / "record.json"
            url = "https://publisher.example/article"
            record = {"doi": DOI, "title": TITLE}
            metadata.write_text(json.dumps(record), encoding="utf8")
            responses = [(b"%PDF-synthetic", "application/pdf", url, 200),
                         (TEXT, "text/plain; charset=utf-8", url, 200)]
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(root)}):
                with patch.object(self.reader, "get_bytes", side_effect=responses) as fetch:
                    with patch.object(self.reader, "pdf_text", return_value=TEXT.decode() + "\f"):
                        self.assertEqual(self.reader.main([url, "selected", "--paper-json", str(metadata)]), 0)
                        page_index = root / "papers/selected.pages.json"
                        self.assertTrue(page_index.is_file())
                        record["fulltext_text"] = {"url": url, "doi": DOI, "content_type": "text/plain",
                                                   "sha256": hashlib.sha256(TEXT).hexdigest()}
                        metadata.write_text(json.dumps(record), encoding="utf8")
                        self.assertEqual(self.reader.main([url, "selected", "--paper-json", str(metadata)]), 0)
            self.assertEqual(fetch.call_count, 2)  # One response per run, reused for its alternative decoder.
            self.assertFalse(page_index.exists())
            self.assertEqual((root / "papers/selected.txt").read_bytes(), TEXT)
            receipt = json.loads((root / "papers/selected.receipt.json").read_text(encoding="utf8"))
            self.assertNotIn("pdf_page_index", receipt)
            self.assertEqual(receipt["source_used"]["kind"], "fulltext_text")


class Handler(BaseHTTPRequestHandler):
    routes = {}
    calls = []

    def do_GET(self):
        self.calls.append(self.path)
        status, content_type, body = self.routes.get(self.path, (404, "text/plain", b"missing"))
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class SourceHandoffTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:" + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.routes = {"/publisher.pdf": (403, "text/html", b"Forbidden"), "/article.txt": (200, "text/plain; charset=utf-8", TEXT)}
        Handler.calls = []
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def record(self):
        return {"doi": DOI, "title": TITLE, "fulltext_text": {
            "url": self.url + "/article.txt", "doi": DOI, "content_type": "text/plain",
            "version": "publisher_html_text_extract", "license_url": "https://creativecommons.org/licenses/by/4.0/",
            "source_url": self.url + "/publisher", "sha256": hashlib.sha256(TEXT).hexdigest(),
            "captured_at": "2026-10-26T08:48:14Z", "scope": "Figure artwork not captured"}}

    def invoke(self, record=None, index=False, container="papers"):
        record = self.record() if record is None else record
        metadata = self.root / "paper.json"
        metadata.write_text(json.dumps(record), encoding="utf-8")
        args = [sys.executable, str(SCRIPT), self.url + "/publisher.pdf", "selected"]
        if index:
            payload = {container: [{"doi": "10.9999/other", "title": "Wrong paper", "fulltext_text": {"url": self.url + "/wrong"}}, record]}
            Handler.routes["/index.json"] = (200, "application/json", json.dumps(payload).encode())
            args += ["--doi", DOI, "--source-index", self.url + "/index.json"]
        else:
            args += ["--paper-json", str(metadata)]
        result = subprocess.run(args, env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.root), "PYTHONIOENCODING": "utf-8"},
                                capture_output=True, text=True, encoding="utf-8")
        receipt_path = self.root / "papers/selected.receipt.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8")) if receipt_path.exists() else None
        return result, receipt

    def test_403_falls_back_to_same_doi_text_and_retains_provenance(self):
        result, receipt = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt["attempts"][0]["http"], 403)
        self.assertEqual(receipt["source_used"], {"kind": "fulltext_text", **self.record()["fulltext_text"]})
        self.assertEqual((self.root / "papers/selected.txt").read_bytes(), TEXT)
        self.assertEqual(Handler.calls, ["/publisher.pdf", "/article.txt"])

    def test_same_url_explicit_text_or_html_reuses_the_response_with_its_decoder(self):
        html = ("<article><h1>" + TITLE + "</h1><p>" + DOI + "</p><p>" + "Original article evidence. " * 20 + "</p></article>").encode()
        for kind, content_type, body in [("fulltext_text", "text/plain", TEXT), ("fulltext_html", "text/html", html)]:
            record = self.record()
            del record["fulltext_text"]
            record[kind] = {"url": self.url + "/publisher.pdf", "doi": DOI, "sha256": hashlib.sha256(body).hexdigest()}
            if kind == "fulltext_text":
                record[kind]["content_type"] = "text/plain"
            Handler.routes["/publisher.pdf"] = (200, content_type, body)
            Handler.calls = []
            result, receipt = self.invoke(record)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(receipt["source_used"]["kind"], kind)
            self.assertTrue(receipt["attempts"][1]["response_reused"])
            self.assertEqual(Handler.calls, ["/publisher.pdf"])

    def test_same_doi_index_join_ignores_other_papers(self):
        for container in ["papers", "works"]:
            with self.subTest(container=container):
                result, receipt = self.invoke(index=True, container=container)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(receipt["identity_check"], "same_doi_and_title_in_front_matter")
                self.assertNotIn("/wrong", Handler.calls)

    @unittest.skipUnless(os.environ.get("RS_QUESTIONS_FIXTURE"), "Set RS_QUESTIONS_FIXTURE to replay the retained public Questions JSON bytes")
    def test_captured_questions_bytes_preserve_exact_doi_and_ambiguity_checks(self):
        raw = Path(os.environ["RS_QUESTIONS_FIXTURE"]).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), "29377ab92770cedbefef0b1ff4ffa430050753d1af5d78bd26a524582f1cb0a5")
        payload = json.loads(raw)
        spec = importlib.util.spec_from_file_location("captured_reader", SCRIPT)
        reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reader)
        doi = "10.1016/j.medd.2026.100004"
        record = reader.select_record(payload, doi)
        self.assertEqual(record["title"], "Multimodal AI for cardiovascular care must learn when not to predict")
        self.assertEqual(record["fulltext_text"]["doi"], doi)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            reader.select_record(payload, "10.9999/not-in-capture")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            reader.select_record({**payload, "works": [*payload["works"], record]}, doi)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            reader.select_record({**payload, "papers": [record]}, doi)

    def test_wrong_source_doi_is_rejected_before_fetch(self):
        record = self.record()
        record["fulltext_text"]["doi"] = "10.9999/wrong"
        result, receipt = self.invoke(record)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DOI does not match", receipt["error"])
        self.assertNotIn("/article.txt", Handler.calls)

    def test_wrong_hash_produces_failure_receipt_and_no_text(self):
        record = self.record()
        record["fulltext_text"]["sha256"] = "0" * 64
        result, receipt = self.invoke(record)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256", receipt["attempts"][-1]["error"])
        self.assertFalse((self.root / "papers/selected.txt").exists())

    def test_reference_doi_without_selected_title_is_rejected(self):
        record = self.record()
        body = ("A different paper\n" + DOI + "\n" + "This is not the selected article. " * 30).encode()
        Handler.routes["/article.txt"] = (200, "text/plain", body)
        record["fulltext_text"]["sha256"] = hashlib.sha256(body).hexdigest()
        result, receipt = self.invoke(record)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Selected title", receipt["attempts"][-1]["error"])

    def test_html_article_route_is_readable_and_script_text_excluded(self):
        record = self.record()
        del record["fulltext_text"]
        html = ("<article><h1>" + TITLE + "</h1><p>" + DOI + "</p><p>" + "Evidence for the selected article. " * 20 + "</p><script>unrelatedScriptSecret</script></article>").encode()
        Handler.routes["/article.html"] = (200, "text/html; charset=utf-8", html)
        record["fulltext_html"] = {"url": self.url + "/article.html", "doi": DOI, "version": "publisher_accepted_manuscript", "sha256": hashlib.sha256(html).hexdigest()}
        result, receipt = self.invoke(record)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt["extracted_content_type"], "text/html")
        self.assertNotIn("unrelatedScriptSecret", Path(receipt["text_path"]).read_text())

    def test_html_challenge_does_not_masquerade_as_plain_text(self):
        record = self.record()
        Handler.routes["/article.txt"] = (200, "text/html", b"<html>Access denied</html>")
        del record["fulltext_text"]["sha256"]
        result, receipt = self.invoke(record)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("text/plain", receipt["attempts"][-1]["error"])

    def test_different_non_latin_title_is_not_an_empty_identity_match(self):
        record = self.record()
        record["title"] = "非拉丁论文标题"
        body = ("完全不同的研究标题\n" + DOI + "\n" + "Original evidence. " * 40).encode()
        Handler.routes["/article.txt"] = (200, "text/plain; charset=utf-8", body)
        record["fulltext_text"]["sha256"] = hashlib.sha256(body).hexdigest()
        result, receipt = self.invoke(record)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Selected title", receipt["attempts"][-1]["error"])

    def test_pdf_style_ligatures_do_not_reject_the_correct_title(self):
        record = self.record()
        record["title"] = "Scientific findings with sufficient evidence"
        body = ("Scientiﬁc ﬁndings with sufﬁcient evidence\n" + DOI + "\n" + "Original evidence. " * 40).encode()
        Handler.routes["/article.txt"] = (200, "text/plain; charset=utf-8", body)
        record["fulltext_text"]["sha256"] = hashlib.sha256(body).hexdigest()
        result, receipt = self.invoke(record)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.environ.get("RS_PDF_SOURCE_FIXTURE_CONFIG"), "Optional private PDF/index fixture config, never downloaded by tests")
    def test_private_pdf_fixture_reads_original_bytes_and_physical_pages(self):
        config = json.loads(Path(os.environ["RS_PDF_SOURCE_FIXTURE_CONFIG"]).read_text(encoding="utf8"))
        raw = Path(config["pdf_file"]).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), config["pdf_sha256"])
        Handler.routes["/publisher.pdf"] = (200, "application/pdf", raw)
        result, receipt = self.invoke(config["record"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(receipt["doi"], config["record"]["doi"].lower())
        self.assertEqual(receipt["attempts"][0]["sha256"], config["pdf_sha256"])
        self.assertEqual(receipt["pdf_page_count"], config["expected_physical_pages"])
        pages = json.loads(Path(receipt["pdf_page_index"]).read_text(encoding="utf8"))
        self.assertEqual([p["physical_page"] for p in pages["pages"]], list(range(1, config["expected_physical_pages"] + 1)))
        text = Path(receipt["text_path"]).read_text(encoding="utf8")
        for page in pages["pages"]:
            self.assertEqual(hashlib.sha256(text[page["text_start"]:page["text_end"]].encode()).hexdigest(), page["text_sha256"])


if __name__ == "__main__":
    unittest.main()
