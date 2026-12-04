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

SCRIPT = Path(__file__).with_name("fetch_paper_sources.py")
DOI = "10.1234/example.2026"
TITLE = "A selected paper about missing clinical evidence"
TEXT = (TITLE + "\nFormal DOI: " + DOI + "\n" + "Original article evidence and its stated scope. " * 20).encode()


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
        result = subprocess.run(args, env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.root)}, capture_output=True, text=True)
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


if __name__ == "__main__":
    unittest.main()
