#!/usr/bin/env python3
"""Comprehensive standalone unit and integration tests for the reMarkable Loam plugin."""
from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any

import pymupdf

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = PLUGIN_ROOT / "server"
# The `.rm` stroke fixtures are rmscene's own test data (https://github.com/ricklupton/rmscene,
# tests/data). They are binary, so they are not shipped here: point RMSCENE_FIXTURES at a
# checkout's tests/data to run the parsing test; without it that one test is skipped.
FIXTURES_DIR = Path(os.environ.get("RMSCENE_FIXTURES") or (PLUGIN_ROOT / "tests" / "fixtures"))

sys.path.insert(0, str(SERVER_DIR))

from cloud_client import (  # noqa: E402
    CloudError,
    DocRecord,
    FileEntry,
    HashTree,
    RemarkableCloudClient,
    crc32c_b64,
    crc32c_u32,
    parse_index_text,
    sha256_hex,
)
from config import Config  # noqa: E402
from content_schema import (  # noqa: E402
    encode_json_bytes,
    make_document_content,
    make_document_metadata,
    read_document_tags,
    read_last_opened,
    read_page_tags,
    resolve_pages,
    set_last_opened,
    update_tags,
)
from epub_xhtml import build_epub_anchor_map  # noqa: E402
from rm_parser import parse_rm_bytes, render_page_png, render_stroke_group_png  # noqa: E402
from sync_engine import SyncEngine  # noqa: E402
from typesetter import (  # noqa: E402
    first_paragraph_on_page,
    last_paragraph_on_page,
    match_highlight_to_anchor,
    match_y_to_paragraph,
    typeset_book_to_pdf,
)
from vision import VisionTranscriber  # noqa: E402


# -------- Mock reMarkable Cloud v3/v4 HTTP server --------

class MockRemarkableCloud:
    """In-memory mock of reMarkable auth + sync v3/v4 cloud endpoints with CRC32C & CAS generation checks."""

    def __init__(self) -> None:
        self.device_token = self._make_jwt({"sub": "device-1", "device-desc": "desktop-linux", "exp": int(time.time()) + 86400})
        self.user_token = self._make_jwt({"sub": "user-1", "exp": int(time.time()) + 3600})
        self.valid_code = "pair1234"
        self.blobs: dict[str, bytes] = {}
        self.root_hash: str = ""
        self.generation: int = 0
        self.fail_next_put_root_412: bool = False
        self.force_503: bool = False
        self.requests: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    @staticmethod
    def _make_jwt(claims: dict[str, Any]) -> str:
        hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
        pay = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"{hdr}.{pay}.mocksignature"

    def start(self) -> str:
        cloud = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                with cloud._lock:
                    cloud.requests.append(("POST", self.path))
                if cloud.force_503:
                    return self._send(503, b'{"error":"cloud unavailable"}')
                if self.path == "/token/json/2/device/new":
                    body = json.loads(raw.decode())
                    if body.get("code") != cloud.valid_code:
                        return self._send(400, b"invalid one-time code", "text/plain")
                    return self._send(200, cloud.device_token.encode(), "text/plain")
                if self.path == "/token/json/2/user/new":
                    if self.headers.get("Authorization") != f"Bearer {cloud.device_token}":
                        return self._send(401, b"unauthorized", "text/plain")
                    return self._send(200, cloud.user_token.encode(), "text/plain")
                return self._send(404, b'{"error":"not found"}')

            def do_GET(self):
                with cloud._lock:
                    cloud.requests.append(("GET", self.path))
                if cloud.force_503:
                    return self._send(503, b'{"error":"cloud unavailable"}')
                if self.headers.get("Authorization") != f"Bearer {cloud.user_token}":
                    return self._send(401, b'{"error":"unauthorized"}')
                if self.path == "/sync/v4/root":
                    return self._send(
                        200,
                        json.dumps({"hash": cloud.root_hash, "generation": cloud.generation, "schemaVersion": 4}).encode(),
                    )
                if self.path.startswith("/sync/v3/files/"):
                    h = self.path.split("/sync/v3/files/", 1)[1]
                    with cloud._lock:
                        data = cloud.blobs.get(h)
                    if data is None:
                        return self._send(404, b'{"error":"blob not found"}')
                    return self._send(200, data, "application/octet-stream")
                return self._send(404, b'{"error":"not found"}')

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                with cloud._lock:
                    cloud.requests.append(("PUT", self.path))
                if cloud.force_503:
                    return self._send(503, b'{"error":"cloud unavailable"}')
                if self.headers.get("Authorization") != f"Bearer {cloud.user_token}":
                    return self._send(401, b'{"error":"unauthorized"}')
                # Verify Castagnoli CRC32C header on every PUT
                goog_hash = self.headers.get("x-goog-hash") or ""
                if goog_hash != f"crc32c={crc32c_b64(raw)}":
                    return self._send(400, f"crc32c mismatch: got {goog_hash}".encode(), "text/plain")
                if self.path.startswith("/sync/v3/files/"):
                    h = self.path.split("/sync/v3/files/", 1)[1]
                    with cloud._lock:
                        cloud.blobs[h] = raw
                    return self._send(200, b"{}")
                if self.path == "/sync/v3/root":
                    body = json.loads(raw.decode())
                    with cloud._lock:
                        if cloud.fail_next_put_root_412:
                            cloud.fail_next_put_root_412 = False
                            return self._send(412, b'{"error":"wrong generation"}')
                        if int(body.get("generation", -1)) != cloud.generation:
                            return self._send(412, b'{"error":"wrong generation"}')
                        # Validate root index is schema v4 and sorted by document ID (ddvk/rmapi#75)
                        root_blob = cloud.blobs.get(body["hash"])
                        if root_blob is None:
                            return self._send(400, b'{"message":"missing root blob"}')
                        entries, schema = parse_index_text(root_blob.decode("utf-8"))
                        if schema != "4":
                            return self._send(400, b'{"message":"v4 root schema required"}')
                        ids = [e.name for e in entries]
                        if ids != sorted(ids):
                            return self._send(400, b'{"message":"invalid root schema: unsorted"}')
                        cloud.root_hash = body["hash"]
                        cloud.generation += 1
                        return self._send(
                            200,
                            json.dumps({"hash": cloud.root_hash, "generation": cloud.generation}).encode(),
                        )
                return self._send(404, b'{"error":"not found"}')

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()

    def seed_doc(self, rec: DocRecord) -> None:
        """Directly seed or update a DocRecord into the mock cloud as if the tablet synced it."""
        with self._lock:
            tree = HashTree(hash=self.root_hash, generation=self.generation)
            if self.root_hash and self.root_hash in self.blobs:
                entries, _ = parse_index_text(self.blobs[self.root_hash].decode("utf-8"))
                for e in entries:
                    sub_entries, _ = parse_index_text(self.blobs[e.hash].decode("utf-8"))
                    tree.docs[e.name] = DocRecord(doc_id=e.name, hash=e.hash, size=e.size, files=sub_entries)
            rec.rehash()
            idx_bytes = rec.serialize_doc_index()
            self.blobs[rec.hash] = idx_bytes
            tree.docs[rec.doc_id] = rec
            root_bytes = tree.serialize_root_index()
            rh = sha256_hex(root_bytes)
            self.blobs[rh] = root_bytes
            self.root_hash = rh
            self.generation += 1


def _sample_book_map() -> dict[str, Any]:
    """Synthetic multi-chapter anchor map matching the standard paragraph/sentence schema."""
    chapters = [
        {"index": 0, "title": "Chapter 1: The Architecture of Habits"},
        {"index": 1, "title": "Chapter 2: Designing for Calm Attention"},
    ]
    raw_paras = [
        (0, "heading", "Chapter 1: The Architecture of Habits"),
        (
            0,
            "body",
            "Every durable reading workflow begins with a clear boundary between capture and reflection. "
            "The reMarkable uses electronic paper so long sessions feel effortless on the eyes. "
            "When the margin is generous, annotations sit calmly beside the argument.",
        ),
        (
            0,
            "body",
            "ReMarkable uses its own operating system, named Codex. "
            "Codex is based on Linux and optimized for electronic paper displays with low latency ink. "
            "Good typography turns a digital file back into a book you want to hold.",
        ),
        (
            0,
            "quote",
            "Simplicity is about subtracting the obvious and adding the meaningful.",
        ),
        (
            0,
            "body",
            "This is a test sentence. " * 14 + "The final sentence of chapter one closes the loop cleanly.",
        ),
        (1, "heading", "Chapter 2: Designing for Calm Attention"),
        (
            1,
            "body",
            "When you walk with headphones, listening carries the narrative forward paragraph by paragraph. "
            "When you sit at your desk with a stylus, the wide outer margin invites slow marginalia. "
            "Both surfaces feed one living note in the vault.",
        ),
        (
            1,
            "list_item",
            "Highlights return as exact text with their highlighter color preserved.",
        ),
        (
            1,
            "list_item",
            "Margin handwriting clusters by vertical position beside its paragraph.",
        ),
        (
            1,
            "body",
            "Inserted blank pages land immediately after the last paragraph of the page before them, "
            "keeping extended sketches and outlines right in book order.",
        ),
    ]
    paragraphs = []
    sent_counter = 0
    for idx, (ch, kind, text) in enumerate(raw_paras):
        pid = f"p{idx:05d}_{hashlib.sha256(f'{idx}:{text}'.encode()).hexdigest()[:6]}"
        parts = [s.strip() for s in text.split(". ") if s.strip()]
        sents = []
        for si, part in enumerate(parts):
            stxt = part if part.endswith((".", "!", "?")) else part + "."
            sid = f"s{sent_counter:06d}_{hashlib.sha256(f'{sent_counter}:{stxt}'.encode()).hexdigest()[:6]}"
            sents.append({"id": sid, "index": sent_counter, "para_id": pid, "text": stxt})
            sent_counter += 1
        paragraphs.append({
            "id": pid,
            "index": idx,
            "chapter_index": ch,
            "kind": kind,
            "text": text,
            "sentences": sents,
        })
    return {
        "chapters": chapters,
        "paragraphs": paragraphs,
        "units": [],
        "total_words": sum(len(p["text"].split()) for p in paragraphs),
        "est_total_s": 120,
    }


def _make_sample_epub(dest: Path, title: str = "Calm Paper Systems") -> None:
    """Create a clean minimal valid EPUB 3 file for standalone typesetting and sync tests."""
    import zipfile

    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        zf.writestr(
            "OEBPS/content.opf",
            f'<?xml version="1.0" encoding="utf-8"?>'
            f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:identifier id="uid">urn:uuid:{uuid.uuid4()}</dc:identifier>'
            f'<dc:title>{title}</dc:title><dc:creator>Ada Tester</dc:creator><dc:language>en</dc:language>'
            f'</metadata><manifest>'
            f'<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            f'<item id="ch2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
            f'</manifest><spine><itemref idref="ch1"/><itemref idref="ch2"/></spine></package>',
        )
        zf.writestr(
            "OEBPS/ch1.xhtml",
            "<?xml version='1.0' encoding='utf-8'?><html xmlns='http://www.w3.org/1999/xhtml'>"
            "<head><title>Chapter 1</title></head><body>"
            "<h1>Chapter 1: Electronic Paper</h1>"
            "<p>The reMarkable uses electronic paper so long reading sessions remain calm and clear. "
            "Every highlight snaps directly to the underlying text layer.</p>"
            "<p>ReMarkable uses its own operating system, named Codex. "
            "Codex is based on Linux and optimized for electronic paper tablets.</p>"
            "<p>This is a test sentence. Wide outer margins make handwritten marginalia effortless.</p>"
            "</body></html>",
        )
        zf.writestr(
            "OEBPS/ch2.xhtml",
            "<?xml version='1.0' encoding='utf-8'?><html xmlns='http://www.w3.org/1999/xhtml'>"
            "<head><title>Chapter 2</title></head><body>"
            "<h1>Chapter 2: Two Surfaces, One Note</h1>"
            "<p>Listening on walks and writing at your desk both feed one Markdown book note.</p>"
            "<p>When you close the tablet, your reading place syncs back within minutes.</p>"
            "</body></html>",
        )


class RemarkablePluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loam-rm-test-"))
        self._env_backup = dict(os.environ)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env_backup)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_config(self, mock_cloud_url: str = "") -> Config:
        os.environ["LOAM_VAULT"] = str(self.tmp / "vault")
        os.environ["LOAM_PLUGIN_PRIVATE"] = str(self.tmp / "private")
        os.environ["LOAM_PLUGIN_SETTINGS_DIR"] = str(self.tmp / "settings")
        os.environ["LOAM_PLUGIN_DATA"] = str(self.tmp / "data")
        os.environ["LOAM_PLUGIN_KEYS"] = str(self.tmp / "private" / "keys.env")
        os.environ["REMARKABLE_LOCAL_SETTINGS"] = "1"
        if mock_cloud_url:
            os.environ["RM_AUTH_URL"] = mock_cloud_url
            os.environ["RM_SYNC_URL"] = mock_cloud_url
        cfg = Config()
        cfg.ensure_dirs()
        return cfg

    # -------- 1. CRC32C & Canonical HashTree --------

    def test_crc32c_known_vector_and_index_format(self) -> None:
        # Standard RFC 3720 Castagnoli CRC32C check value for "123456789" is 0xE3069283
        self.assertEqual(crc32c_u32(b"123456789"), 0xE3069283)
        self.assertEqual(crc32c_b64(b"123456789"), base64.b64encode(bytes.fromhex("e3069283")).decode())

        # Canonical v4 root index is sorted by doc_id and SHA-256 matches serialized body
        tree = HashTree()
        for did in ("ccc", "aaa", "bbb"):
            rec = DocRecord(doc_id=did)
            raw = f"meta-{did}".encode()
            rec.files.append(FileEntry(sha256_hex(raw), "0", f"{did}.metadata", 0, len(raw)))
            rec.rehash()
            tree.docs[did] = rec
        body = tree.serialize_root_index()
        entries, schema = parse_index_text(body.decode("utf-8"))
        self.assertEqual(schema, "4")
        self.assertEqual([e.name for e in entries], ["aaa", "bbb", "ccc"])
        self.assertEqual(tree.rehash(), sha256_hex(body))

    # -------- 2. `.content` Lossless Round-Trip & `cPages.lastOpened` --------

    def test_content_roundtrip_cpages_last_opened_inserted_and_tags(self) -> None:
        original_content = {
            "coverPageNumber": 0,
            "customUnknownField": {"nested": [1, 2, 3], "keep": True},
            "documentMetadata": {"author": "Test Author"},
            "dummyDocument": False,
            "extraMetadata": {"LastTool": "Finelinerv2", "LastPenColor": "Blue"},
            "fileType": "pdf",
            "formatVersion": 2,
            "lastOpenedPage": 1,
            "margins": 125,
            "orientation": "portrait",
            "pageCount": 4,
            "pageTags": [
                {"name": "quote", "pageId": "pg-2", "timestamp": 1700000000000},
            ],
            "tags": [
                {"name": "loam", "timestamp": 1700000000000},
            ],
            "cPages": {
                "lastOpened": {"timestamp": "1:7", "value": "pg-2"},
                "original": {"timestamp": "0:0", "value": -1},
                "pages": [
                    {"id": "pg-deleted", "idx": {"timestamp": "1:1", "value": "ba"}, "deleted": {"timestamp": "1:5", "value": 1}, "redir": {"timestamp": "1:1", "value": 99}},
                    {"id": "pg-3", "idx": {"timestamp": "1:3", "value": "bd"}, "redir": {"timestamp": "1:3", "value": 2}, "verticalScroll": {"timestamp": "1:3", "value": 42}},
                    {"id": "pg-1", "idx": {"timestamp": "1:1", "value": "bb"}, "redir": {"timestamp": "1:1", "value": 0}},
                    {"id": "pg-inserted", "idx": {"timestamp": "1:4", "value": "bcc"}, "template": {"timestamp": "1:4", "value": "Grid medium"}},
                    {"id": "pg-2", "idx": {"timestamp": "1:2", "value": "bc"}, "redir": {"timestamp": "1:2", "value": 1}},
                ],
                "uuids": [{"first": "device-uuid-1", "second": 1}],
            },
        }
        original_meta = make_document_metadata("Sample Book", parent="folder-1", last_opened_page=1, now_ms=1700000000000)
        original_meta["extraVendorKey"] = "must-survive"

        # Verify page ordering, deleted filtering, and inserted page detection
        slots = resolve_pages(original_content)
        self.assertEqual([s.page_id for s in slots], ["pg-1", "pg-2", "pg-inserted", "pg-3"])
        self.assertFalse(slots[0].is_inserted)
        self.assertEqual(slots[0].pdf_page, 1)
        self.assertTrue(slots[2].is_inserted)
        self.assertIsNone(slots[2].pdf_page)
        self.assertEqual(slots[2].after_pdf_page, 2)  # inserted right after PDF p. 2!

        # Verify read_last_opened
        before = read_last_opened(original_content, original_meta)
        self.assertEqual(before["page_id"], "pg-2")
        self.assertEqual(before["pdf_page"], 2)
        self.assertEqual(before["timestamp"], "1:7")

        # Write lastOpened to PDF page 3 (pg-3) with strictly newer timestamp
        new_content, new_meta, info = set_last_opened(original_content, original_meta, pdf_page=3, now_ms=1700000099000)
        self.assertTrue(info["used_cpages"])
        self.assertEqual(info["page_id"], "pg-3")
        self.assertEqual(info["previous_timestamp"], "1:7")
        self.assertEqual(info["new_timestamp"], "1:8")

        # Round-trip through JSON bytes and verify every unknown key survived!
        rt_content = json.loads(encode_json_bytes(new_content).decode("utf-8"))
        rt_meta = json.loads(encode_json_bytes(new_meta).decode("utf-8"))
        self.assertEqual(rt_content["customUnknownField"], {"nested": [1, 2, 3], "keep": True})
        self.assertEqual(rt_content["extraMetadata"], original_content["extraMetadata"])
        self.assertEqual(rt_content["cPages"]["uuids"], original_content["cPages"]["uuids"])
        pg3_entry = next(p for p in rt_content["cPages"]["pages"] if p["id"] == "pg-3")
        self.assertEqual(pg3_entry["verticalScroll"], {"timestamp": "1:3", "value": 42})
        self.assertEqual(rt_meta["extraVendorKey"], "must-survive")
        self.assertEqual(rt_meta["lastOpened"], "1700000099000")
        self.assertEqual(rt_meta["lastOpenedPage"], 3)  # 0-based display index of pg-3 (after inserted page!)

        after = read_last_opened(rt_content, rt_meta)
        self.assertEqual(after["page_id"], "pg-3")
        self.assertEqual(after["pdf_page"], 3)
        self.assertEqual(after["timestamp"], "1:8")

        # Lossless tag & pageTag update
        tagged = update_tags(
            rt_content,
            add_tags=["finished"],
            remove_tags=["loam"],
            page_id="pg-3",
            add_page_tags=["revisit"],
        )
        self.assertEqual(read_document_tags(tagged), ["finished"])
        self.assertEqual(read_page_tags(tagged), {"pg-2": ["quote"], "pg-3": ["revisit"]})
        self.assertEqual(tagged["customUnknownField"], {"nested": [1, 2, 3], "keep": True})

    # -------- 3. `rmscene` Parsing on Real `.rm` Fixture Files --------

    @unittest.skipUnless((FIXTURES_DIR / "Wikipedia_highlighted_p1.rm").is_file(), "set RMSCENE_FIXTURES to rmscene's tests/data")
    def test_rmscene_real_fixtures_highlights_colors_strokes_and_text(self) -> None:
        # A. Wikipedia highlights (v6 legacy PenColor enums)
        p1 = parse_rm_bytes((FIXTURES_DIR / "Wikipedia_highlighted_p1.rm").read_bytes(), device_model="rm2")
        self.assertEqual(len(p1.highlights), 4)
        self.assertIn("The reMarkable uses electronic paper", [h.text for h in p1.highlights])
        self.assertTrue(all(h.color == "yellow" for h in p1.highlights))

        p2 = parse_rm_bytes((FIXTURES_DIR / "Wikipedia_highlighted_p2.rm").read_bytes(), device_model="rm2")
        self.assertEqual(len(p2.highlights), 2)
        self.assertEqual({h.color for h in p2.highlights}, {"green", "pink"})

        # B. Paper Pro v3.14.4 RGBA highlight colors + SceneInfo paper_size + ballpoint & shader strokes
        pp = parse_rm_bytes((FIXTURES_DIR / "Color_and_tool_v3.14.4.rm").read_bytes(), device_model="rm2")
        self.assertEqual(pp.detected_model, "paper_pro")
        self.assertEqual((pp.canvas_width, pp.canvas_height), (1620, 2160))
        self.assertEqual(len(pp.highlights), 6)
        self.assertEqual({h.color for h in pp.highlights}, {"yellow", "blue", "pink", "orange", "green", "gray"})
        self.assertGreater(len(pp.writing_strokes), 0)
        self.assertGreater(len(pp.highlighter_strokes), 0)  # shader strokes separated from writing ink!
        self.assertGreater(len(pp.stroke_groups), 0)

        # Render both a stroke-group crop PNG and a full-page composite PNG
        crop_png = render_stroke_group_png(pp.stroke_groups[0])
        self.assertTrue(crop_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(crop_png), 400)
        page_png = render_page_png(pp, device_model="paper_pro")
        self.assertTrue(page_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(page_png), 1000)

        # C. Typed text & multi-layer strokes fixtures
        txt_page = parse_rm_bytes((FIXTURES_DIR / "Bold_Heading_Bullet_Normal.rm").read_bytes())
        self.assertIn("B is a letter of the alphabet", txt_page.typed_text)
        layers_page = parse_rm_bytes((FIXTURES_DIR / "Normal_A_stroke_2_layers_v3.3.2.rm").read_bytes())
        self.assertGreater(len(layers_page.writing_strokes), 0)
        si_page = parse_rm_bytes((FIXTURES_DIR / "With_SceneInfo_Block.rm").read_bytes())
        self.assertIn("TEST TEXT", si_page.typed_text)
        more_page = parse_rm_bytes((FIXTURES_DIR / "More_color_highlight_shader_v3.15.4.2.rm").read_bytes())
        self.assertEqual(more_page.detected_model, "paper_pro")

    # -------- 4. Typesetter EPUB -> PDF + Exact Page->Paragraph Map --------

    def test_typesetter_exact_page_to_paragraph_map_both_models(self) -> None:
        bmap = _sample_book_map()
        for model, (exp_w_mm, exp_h_mm) in [("paper_pro", (179.5, 239.3)), ("rm2", (157.8, 210.4))]:
            out_pdf = self.tmp / f"book_{model}.pdf"
            out_map = self.tmp / f"book_{model}.map.json"
            pm = typeset_book_to_pdf(
                bmap,
                title="Calm Paper Systems",
                author="Ada Tester",
                subtitle="Two Surfaces, One Living Note",
                device_model=model,
                out_pdf_path=out_pdf,
                out_map_path=out_map,
            )
            self.assertTrue(out_pdf.is_file())
            self.assertTrue(out_map.is_file())
            self.assertEqual(pm["mapped_paragraphs"], len(bmap["paragraphs"]))
            self.assertGreaterEqual(pm["page_count"], 3)

            # Verify actual PDF geometry matches device dimensions (mm -> pt = mm * 72 / 25.4)
            doc = pymupdf.open(str(out_pdf))
            try:
                rect = doc[0].rect
                self.assertAlmostEqual(rect.width * 25.4 / 72.0, exp_w_mm, delta=0.5)
                self.assertAlmostEqual(rect.height * 25.4 / 72.0, exp_h_mm, delta=0.5)

                # Verify EVERY body paragraph's mapped page ACTUALLY contains its text in the PDF!
                for p in bmap["paragraphs"]:
                    if p["kind"] == "heading":
                        continue
                    mapped_pg = pm["para_to_page"][p["id"]]
                    page_text = " ".join(doc[mapped_pg - 1].get_text().split())
                    snippet = " ".join(p["text"].split()[:6])
                    self.assertIn(snippet, page_text, f"{model}: para {p['id']} not found on mapped page {mapped_pg}")
            finally:
                doc.close()

            # Verify highlight text matching -> exact para_id & sent_id
            p_codex = next(p for p in bmap["paragraphs"] if "Codex is based on Linux" in p["text"])
            codex_pg = pm["para_to_page"][p_codex["id"]]
            anchor = match_highlight_to_anchor(pm, bmap, "Codex is based on Linux and optimized for electronic paper", codex_pg)
            self.assertIsNotNone(anchor)
            self.assertEqual(anchor["para_id"], p_codex["id"])
            self.assertEqual(anchor["sent_id"], p_codex["sentences"][1]["id"])

            # Verify y_frac margin matching & inserted-page last paragraph anchor
            span = pm["para_spans"][p_codex["id"]]
            mid_y_frac = ((span["start_y_mm"] + span["end_y_mm"]) / 2.0) / exp_h_mm
            y_match = match_y_to_paragraph(pm, codex_pg, mid_y_frac)
            self.assertIsNotNone(y_match)
            self.assertEqual(y_match["para_id"], p_codex["id"])

            last_p = last_paragraph_on_page(pm, codex_pg)
            first_p = first_paragraph_on_page(pm, codex_pg)
            self.assertIsNotNone(first_p)
            self.assertIsNotNone(last_p)

    # -------- 5. End-to-End Standalone Integration: Mock Cloud + remarkable.sync v2 + Vault + MCP --------

    @unittest.skipUnless((FIXTURES_DIR / "Wikipedia_highlighted_p1.rm").is_file(), "set RMSCENE_FIXTURES to rmscene's tests/data")
    def test_end_to_end_standalone_sync_service_v2_and_mcp(self) -> None:
        import urllib.error as _ue
        import urllib.request as _ur
        import main as rm_main_mod  # noqa: E402

        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        rm_srv = None
        hook_srv = None
        hook_events: list[dict[str, Any]] = []

        class _WebhookHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b"{}"
                hook_events.append(json.loads(raw.decode("utf-8")))
                resp = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        try:
            hook_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _WebhookHandler)
            hook_port = hook_srv.server_address[1]
            threading.Thread(target=hook_srv.serve_forever, daemon=True).start()
            callback_url = f"http://127.0.0.1:{hook_port}/events"

            vault_root = self.tmp / "vault"
            books_dir = vault_root / "Library"
            books_dir.mkdir(parents=True, exist_ok=True)
            sample_epub = books_dir / "Calm Paper Systems.epub"
            _make_sample_epub(sample_epub)

            cfg = self._make_config(mock_cloud_url=cloud_url)
            # Fresh vault must NOT auto-create note folders on startup
            self.assertFalse((vault_root / "reMarkable").exists())
            self.assertFalse((vault_root / "Attachments").exists())

            vision_calls: list[int] = []

            def fake_vision(png: bytes, ctx: str) -> dict[str, Any]:
                vision_calls.append(len(png))
                if len(vision_calls) == 1:
                    return {
                        "transcription": "Key insight on calm e-ink notes",
                        "confident": False,
                        "needs_review": True,
                        "uncertain_words": ["e-ink"],
                    }
                return {
                    "transcription": "Inserted sketch: outline of chapter notes",
                    "confident": True,
                    "needs_review": False,
                    "uncertain_words": [],
                }

            cloud = RemarkableCloudClient(cfg)
            vision = VisionTranscriber(cfg, transcribe_fn=fake_vision)
            eng = SyncEngine(cfg, cloud=cloud, vision=vision)

            rm_srv, _ = rm_main_mod.create_app(cfg, engine=eng)
            rm_port = rm_srv.server_address[1]
            threading.Thread(target=rm_srv.serve_forever, daemon=True).start()
            rm_base = f"http://127.0.0.1:{rm_port}"

            def s_api(method: str, path: str, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                hdrs = {"Accept": "application/json", **(headers or {})}
                if data is not None:
                    hdrs["Content-Type"] = "application/json"
                req = _ur.Request(f"{rm_base}{path}", data=data, headers=hdrs, method=method)
                try:
                    with _ur.urlopen(req, timeout=60) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except _ue.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            # Browser headers blocked on /service/* and /agent/*
            c_forb, _ = s_api("GET", "/service/status", headers={"Origin": "https://example.test"})
            self.assertEqual(c_forb, 403)
            c_forb2, _ = s_api("GET", "/agent/status", headers={"X-Forwarded-Prefix": "/x/remarkable"})
            self.assertEqual(c_forb2, 403)

            # 1. Pair device -> private auth.json (0600), token never leaked
            auth = cloud.register_device("pair1234")
            self.assertTrue(auth["paired"])
            self.assertEqual(os.stat(cfg.auth_path).st_mode & 0o777, 0o600)
            st_code, st_svc = s_api("GET", "/service/status")
            self.assertEqual(st_code, 200)
            self.assertEqual(st_svc["version"], 2)
            self.assertTrue(st_svc["paired"])
            self.assertTrue(st_svc["typst"]["available"])
            st_json = json.dumps(eng.status())
            self.assertNotIn(mock_cloud.device_token, st_json)
            self.assertNotIn(mock_cloud.user_token, st_json)

            # 2. Register peer consumer; non-loopback callback URL is rejected!
            bad_c, _ = s_api("POST", "/service/consumers/register", {"consumer": "bookshelf", "callback_url": "https://evil.example/hook"})
            self.assertEqual(bad_c, 400)
            reg_c, reg_out = s_api("POST", "/service/consumers/register", {"consumer": "bookshelf", "callback_url": callback_url})
            self.assertEqual(reg_c, 200)
            self.assertTrue(reg_out["ok"])

            # 3. Seed pre-existing user documents on the reMarkable (article + notebook + folder)
            art_id = str(uuid.uuid4())
            art_meta = make_document_metadata("Design Essay", parent="", doc_type="DocumentType")
            art_content = make_document_content("pdf", page_count=1, tags=[])
            art_pg_id = art_content["cPages"]["pages"][0]["id"]
            art_rm = (FIXTURES_DIR / "Wikipedia_highlighted_p1.rm").read_bytes()
            art_rec = DocRecord(doc_id=art_id, metadata=art_meta, content=art_content)
            for fn, b in [
                (f"{art_id}.metadata", encode_json_bytes(art_meta)),
                (f"{art_id}.content", encode_json_bytes(art_content)),
                (f"{art_id}/{art_pg_id}.rm", art_rm),
            ]:
                h = sha256_hex(b)
                mock_cloud.blobs[h] = b
                art_rec.files.append(FileEntry(h, "0", fn, 0, len(b)))
            mock_cloud.seed_doc(art_rec)

            nb_folder_id = str(uuid.uuid4())
            nbf_meta = make_document_metadata("Work Notes", parent="", doc_type="CollectionType")
            nbf_rec = DocRecord(doc_id=nb_folder_id, metadata=nbf_meta, content={})
            for fn, b in [(f"{nb_folder_id}.metadata", encode_json_bytes(nbf_meta)), (f"{nb_folder_id}.content", b"{}\n")]:
                h = sha256_hex(b)
                mock_cloud.blobs[h] = b
                nbf_rec.files.append(FileEntry(h, "0", fn, 0, len(b)))
            mock_cloud.seed_doc(nbf_rec)

            nb_id = str(uuid.uuid4())
            nb_meta = make_document_metadata("Scratchpad", parent=nb_folder_id, doc_type="DocumentType")
            nb_content = make_document_content("notebook", page_count=1)
            nb_pg_id = str(uuid.uuid4())
            nb_content["cPages"] = {
                "lastOpened": {"timestamp": "1:1", "value": nb_pg_id},
                "pages": [{"id": nb_pg_id, "idx": {"timestamp": "1:1", "value": "ba"}}],
                "uuids": [{"first": "tablet-1", "second": 1}],
            }
            nb_rm = (FIXTURES_DIR / "With_SceneInfo_Block.rm").read_bytes()
            nb_rec = DocRecord(doc_id=nb_id, metadata=nb_meta, content=nb_content)
            for fn, b in [
                (f"{nb_id}.metadata", encode_json_bytes(nb_meta)),
                (f"{nb_id}.content", encode_json_bytes(nb_content)),
                (f"{nb_id}/{nb_pg_id}.rm", nb_rm),
            ]:
                h = sha256_hex(b)
                mock_cloud.blobs[h] = b
                nb_rec.files.append(FileEntry(h, "0", fn, 0, len(b)))
            mock_cloud.seed_doc(nb_rec)

            # 4. Send document via remarkable.sync v2 with custom caller anchor_map (and test 412 CAS retry!)
            anchor_map = build_epub_anchor_map(sample_epub)
            bid = "calm-paper-001"
            mock_cloud.fail_next_put_root_412 = True
            sc, send_res = s_api("POST", "/service/documents/send", {
                "consumer": "bookshelf",
                "external_id": bid,
                "file_path": "Library/Calm Paper Systems.epub",
                "title": "Calm Paper Systems",
                "author": "Ada Tester",
                "folder": "Loam",
                "finished_folder": "Loam/Finished",
                "format": "epub",
                "typeset": True,
                "anchor_map": anchor_map,
                "sync": True,
            })
            self.assertEqual(sc, 200, send_res)
            self.assertTrue(send_res.get("doc_id"), send_res)
            sent_doc_id = send_res["doc_id"]
            self.assertEqual(send_res["document"]["state"], "synced")
            self.assertTrue(send_res["document"]["on_device"])

            s1 = eng.run_sync(force=True)
            self.assertTrue(s1["ok"], s1)
            # Untagged article & unswitched folder must NOT have synced (opt-in!)
            self.assertEqual(s1["documents_synced"], [])
            self.assertEqual(s1["notebooks_synced"], [])
            self.assertFalse((vault_root / "reMarkable" / "Documents" / "Design Essay.md").exists())

            # Cheap root-hash check: second mirror with unchanged root makes ONLY 1 GET (/sync/v4/root)
            before_reqs = len(mock_cloud.requests)
            _, changed, _ = cloud.mirror()
            self.assertFalse(changed)
            self.assertEqual(mock_cloud.requests[before_reqs:], [("GET", "/sync/v4/root")])

            # 5. Simulate tablet adding strokes + inserted page + page tag + newer lastOpened
            cloud.mirror()
            sent_doc = cloud.cached_tree.docs[sent_doc_id]
            slots = resolve_pages(sent_doc.content)
            ch1_slot = slots[1]
            ch2_slot = slots[2]
            ins_page_id = str(uuid.uuid4())
            new_c = json.loads(json.dumps(sent_doc.content))
            new_c["cPages"]["pages"].append({
                "id": ins_page_id,
                "idx": {"timestamp": "1:5", "value": ch1_slot.idx_value + "m"},
            })
            new_c["cPages"]["lastOpened"] = {"timestamp": "1:9", "value": ch2_slot.page_id}
            new_c["pageTags"] = [{"name": "quote", "pageId": ch1_slot.page_id, "timestamp": 1700000100000}]
            rm_color_strokes = (FIXTURES_DIR / "Color_and_tool_v3.14.4.rm").read_bytes()
            rm_inserted = (FIXTURES_DIR / "Normal_A_stroke_2_layers_v3.3.2.rm").read_bytes()

            c_bytes = encode_json_bytes(new_c)
            c_hash = sha256_hex(c_bytes)
            mock_cloud.blobs[c_hash] = c_bytes
            sent_doc.content = new_c
            sent_doc.upsert_file(f"{sent_doc_id}.content", c_hash, len(c_bytes))
            for fn, raw_rm in [(f"{sent_doc_id}/{ch1_slot.page_id}.rm", rm_color_strokes), (f"{sent_doc_id}/{ins_page_id}.rm", rm_inserted)]:
                h = sha256_hex(raw_rm)
                mock_cloud.blobs[h] = raw_rm
                sent_doc.upsert_file(fn, h, len(raw_rm))
            mock_cloud.seed_doc(sent_doc)

            hook_events.clear()
            s2 = eng.run_sync(force=False)
            self.assertTrue(s2["ok"], s2)
            self.assertEqual(len(s2["managed_pulled"]), 1)
            self.assertGreater(s2["managed_pulled"][0]["annotations_count"], 0)
            self.assertTrue(s2["managed_pulled"][0]["annotations_changed"])
            self.assertEqual(cloud.auth_summary()["detected_model"], "paper_pro")

            # Wait briefly for async loopback webhook ping
            for _ in range(20):
                if hook_events:
                    break
                time.sleep(0.05)
            self.assertTrue(hook_events, "Expected loopback webhook ping after sync change")

            # Pull via GET /service/documents?consumer=bookshelf
            dc, docs_out = s_api("GET", "/service/documents?consumer=bookshelf&include_annotations=1")
            self.assertEqual(dc, 200)
            self.assertEqual(docs_out["version"], 2)
            self.assertEqual(len(docs_out["documents"]), 1)
            mdoc = docs_out["documents"][0]
            self.assertEqual(mdoc["place"]["page"], 3)
            self.assertTrue(mdoc["place"]["para_id"])
            anns = mdoc["annotations"]
            self.assertTrue(any(a["kind"] == "margin_note" and a["needs_review"] and "calm e-ink" in (a.get("transcription") or "") for a in anns))
            self.assertTrue(any(a["kind"] == "inserted_page" and "Inserted sketch" in (a.get("transcription") or "") for a in anns))
            self.assertTrue(any("quote" in (a.get("page_tags") or []) for a in anns))
            ink_ann = next(a for a in anns if a.get("ink_image"))
            self.assertTrue(ink_ann["ink_image"].startswith("Attachments/remarkable/"))
            self.assertTrue((vault_root / ink_ann["ink_image"]).is_file())
            ann_rev_before = mdoc["annotations_revision"]

            # Incremental since_rev returns empty list when unchanged
            rev_cur = docs_out["revision"]
            _, inc_out = s_api("GET", f"/service/documents?consumer=bookshelf&since_rev={rev_cur}")
            self.assertEqual(inc_out["documents"], [])

            # Forced re-sync does NOT bump annotations_revision or duplicate annotations
            eng.run_sync(force=True)
            _, doc_again = s_api("GET", f"/service/documents/{bid}?consumer=bookshelf")
            self.assertEqual(doc_again["document"]["annotations_revision"], ann_rev_before)
            self.assertEqual(len(doc_again["document"]["annotations"]), len(anns))

            # 6. Test `lastOpened` proof harness (write -> verify held -> set_fallback) + /place endpoint
            tp_w = eng.test_place_write("write", doc_ref=sent_doc_id, page=2)
            self.assertTrue(tp_w["ok"])
            self.assertEqual(tp_w["place_test"]["written_page"], 2)
            self.assertEqual(tp_w["place_test"]["written_timestamp"], "1:10")
            tp_v = eng.test_place_write("verify")
            self.assertTrue(tp_v["place_test"]["held"])
            self.assertEqual(tp_v["place_test"]["status"], "verified")

            eng.test_place_write("set_fallback", fallback=True)
            self.assertTrue(eng.effective_place_fallback())
            ch2_p = next(p for p in anchor_map["paragraphs"] if p["chapter_index"] == 1 and p["kind"] != "heading")
            pc, pout = s_api("POST", f"/service/documents/{bid}/place", {
                "consumer": "bookshelf",
                "para_id": ch2_p["id"],
                "updated_at": "2099-01-01T00:00:00Z",
            })
            self.assertEqual(pc, 200)
            self.assertEqual(pout["mode"], "fallback")
            self.assertEqual(pout["fallback_page"], 4)

            # 7. Opt-in standalone vault sync: tag article `loam` + flip folder switch on Work Notes
            cloud.update_doc_tags(art_id, add_tags=["loam"])
            eng.toggle_sync_target(nb_folder_id, "folder", True)
            s_opt = eng.run_sync(force=True)
            self.assertEqual(len(s_opt["documents_synced"]), 1)
            self.assertEqual(len(s_opt["notebooks_synced"]), 1)
            art_md = vault_root / "reMarkable" / "Documents" / "Design Essay.md"
            nb_md = vault_root / "reMarkable" / "Notebooks" / "Scratchpad.md"
            self.assertTrue(art_md.is_file())
            self.assertTrue(nb_md.is_file())
            nb_text = nb_md.read_text(encoding="utf-8")
            self.assertIn("TEST TEXT", nb_text)
            self.assertIn("../../Attachments/remarkable/", nb_text)

            # 8. `finished` tag on device sets marked_finished; delete on device never deletes vault file!
            cloud.update_doc_tags(sent_doc_id, add_tags=["finished"])
            s_fin = eng.run_sync(force=True)
            self.assertIn(bid, s_fin["managed_marked_finished"])
            _, d_fin = s_api("GET", f"/service/documents/{bid}?consumer=bookshelf")
            self.assertTrue(d_fin["document"]["marked_finished"])

            cloud.delete_item(sent_doc_id, permanent=False)
            s_del = eng.run_sync(force=True)
            self.assertIn(bid, s_del["managed_removed_on_device"])
            self.assertTrue(sample_epub.is_file())
            _, d_del = s_api("GET", f"/service/documents/{bid}?consumer=bookshelf")
            self.assertTrue(d_del["document"]["removed_on_device"])
            self.assertFalse(d_del["document"]["on_device"])

            # 9. Sync break -> status reports paused plainly
            mock_cloud.force_503 = True
            s_err = eng.run_sync(force=True)
            self.assertFalse(s_err["ok"])
            _, st_paused = s_api("GET", "/service/status")
            self.assertTrue(st_paused.get("paused_since"))
            mock_cloud.force_503 = False

            # 10. MCP stdio tool roundtrip: all 15 tools + new annotations/export/upload/star/restore + neutral delete guard
            env = dict(os.environ)
            env["LOAM_PLUGIN_URL"] = rm_base
            env["LOAM_AGENT"] = "helper"
            proc = subprocess.Popen(
                [sys.executable, str(PLUGIN_ROOT / "tools" / "remarkable_mcp.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )

            def rpc(msg: dict[str, Any]) -> dict[str, Any]:
                assert proc.stdin and proc.stdout
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            try:
                init_r = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(init_r["result"]["serverInfo"]["name"], "remarkable")
                manifest_ver = next(
                    ln.split(":", 1)[1].strip()
                    for ln in (PLUGIN_ROOT / "PLUGIN.md").read_text(encoding="utf-8").splitlines()
                    if ln.startswith("version:")
                )
                self.assertEqual(init_r["result"]["serverInfo"]["version"], manifest_ver)
                list_r = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                tool_names = [t["name"] for t in list_r["result"]["tools"]]
                for expected in (
                    "remarkable_status", "remarkable_list", "remarkable_search", "remarkable_read",
                    "remarkable_annotations", "remarkable_export",
                    "remarkable_upload", "remarkable_mkdir", "remarkable_rename", "remarkable_move",
                    "remarkable_tag", "remarkable_set_page", "remarkable_delete", "remarkable_sync",
                    "remarkable_test_place",
                ):
                    self.assertIn(expected, tool_names)
                del_tool = next(t for t in list_r["result"]["tools"] if t["name"] == "remarkable_delete")
                self.assertIn("owner's direct yes", del_tool["description"])

                # Read ANY notebook (unrestricted)
                rd_r = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "remarkable_read", "arguments": {"doc": "Scratchpad"}}})
                self.assertFalse(rd_r["result"].get("isError"))
                rd_payload = json.loads(rd_r["result"]["content"][0]["text"])
                self.assertIn("TEST TEXT", rd_payload["pages"][0]["typed_text"])
                self.assertTrue(Path(rd_payload["pages"][0]["image_path"]).is_file())

                # Full-document annotations scan
                an_r = rpc({"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": "remarkable_annotations", "arguments": {"doc": "Design Essay", "transcribe": False}}})
                self.assertFalse(an_r["result"].get("isError"))
                an_payload = json.loads(an_r["result"]["content"][0]["text"])
                self.assertGreater(an_payload["total_annotations"], 0)

                # Export annotated PDF & Markdown into vault
                ex_pdf = rpc({"jsonrpc": "2.0", "id": 32, "method": "tools/call", "params": {"name": "remarkable_export", "arguments": {"doc": "Scratchpad", "format": "pdf", "output_path": "Exports/scratchpad.pdf"}}})
                self.assertFalse(ex_pdf["result"].get("isError"), ex_pdf)
                self.assertTrue((vault_root / "Exports" / "scratchpad.pdf").is_file())

                ex_md = rpc({"jsonrpc": "2.0", "id": 33, "method": "tools/call", "params": {"name": "remarkable_export", "arguments": {"doc": "Design Essay", "format": "markdown", "transcribe": False, "output_path": "Exports/essay.md"}}})
                self.assertFalse(ex_md["result"].get("isError"), ex_md)
                self.assertTrue((vault_root / "Exports" / "essay.md").is_file())

                # Upload vault-relative EPUB standalone (auto-typeset!) with sync_to_vault
                up_r = rpc({"jsonrpc": "2.0", "id": 34, "method": "tools/call", "params": {"name": "remarkable_upload", "arguments": {"path": "Library/Calm Paper Systems.epub", "folder": "Papers", "name": "Calm Standalone", "sync_to_vault": True}}})
                self.assertFalse(up_r["result"].get("isError"), up_r)
                up_payload = json.loads(up_r["result"]["content"][0]["text"])
                self.assertTrue(up_payload["typeset"])
                self.assertEqual(up_payload["document"]["file_type"], "pdf")
                self.assertGreaterEqual(up_payload["page_count"], 3)

                # Star/pin + single-doc sync
                st_r = rpc({"jsonrpc": "2.0", "id": 35, "method": "tools/call", "params": {"name": "remarkable_tag", "arguments": {"doc": "Scratchpad", "starred": True}}})
                self.assertFalse(st_r["result"].get("isError"))
                self.assertTrue(json.loads(st_r["result"]["content"][0]["text"])["document"]["pinned"])

                # Delete guardrail: user-owned notebook refused without owner_approved=true
                del_refused = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "remarkable_delete", "arguments": {"doc": "Scratchpad"}}})
                self.assertTrue(del_refused["result"].get("isError"))
                self.assertIn("owner's direct yes", del_refused["result"]["content"][0]["text"])

                # Allowed once owner_approved=true, then restore from Trash via move!
                del_ok = rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "remarkable_delete", "arguments": {"doc": "Scratchpad", "owner_approved": True}}})
                self.assertFalse(del_ok["result"].get("isError"))
                mv_restore = rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "remarkable_move", "arguments": {"doc": nb_id, "folder": "/"}}})
                self.assertFalse(mv_restore["result"].get("isError"), mv_restore)
                self.assertFalse(json.loads(mv_restore["result"]["content"][0]["text"])["document"]["deleted"])

                # CLI `loam-remarkable status` & `prepare`
                cli_out = subprocess.run(
                    [str(PLUGIN_ROOT / "loam-remarkable"), "status"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                cli_st = json.loads(cli_out.stdout)
                self.assertTrue(cli_st["paired"])
                self.assertNotIn(mock_cloud.device_token, cli_out.stdout)
                prep_out = subprocess.run(
                    [str(PLUGIN_ROOT / "loam-remarkable"), "prepare", "Library/Calm Paper Systems.epub"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=45,
                )
                prep_json = json.loads(prep_out.stdout)
                self.assertTrue(prep_json["dry_run"])
                self.assertFalse(prep_json["uploaded"])
                self.assertGreaterEqual(prep_json["page_count"], 3)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                for fh in (proc.stdin, proc.stdout, proc.stderr):
                    if fh:
                        fh.close()
        finally:
            mock_cloud.stop()
            if rm_srv:
                rm_srv.shutdown()
                rm_srv.server_close()
            if hook_srv:
                hook_srv.shutdown()
                hook_srv.server_close()

    # -------- 6. Original PDF Sent As-Is + Text-Matched Highlights --------

    def test_highlight_lines_join_into_one_highlight(self) -> None:
        from sync_engine import _join_highlight_annotations

        text = (
            "The main similarities: genes and ideas are both replicators; knowledge is hard to vary. "
            "The main difference: human knowledge can be explanatory. A last sentence stands alone."
        )
        cut1, cut2 = text.index("The main difference"), text.index("A last")
        amap = {"paragraphs": [
            {"id": "p0", "text": "Before it.", "sentences": [{"id": "s0", "text": "Before it."}]},
            {"id": "p1", "text": text, "sentences": [
                {"id": "s1", "text": text[:cut1].strip()},
                {"id": "s2", "text": text[cut1:cut2].strip()},
                {"id": "s3", "text": text[cut2:].strip()},
            ]},
            {"id": "p2", "text": "After it.", "sentences": [{"id": "s4", "text": "After it."}]},
        ]}
        pmap = {"pages": {"5": [{"para_id": "p0"}, {"para_id": "p1"}], "6": [{"para_id": "p1"}, {"para_id": "p2"}]}}

        def ann(key: str, page: int, words: str, x: float, y: float, color: str = "gray") -> dict[str, Any]:
            return {
                "external_id": key, "kind": "highlight", "page": page, "para_id": "p1", "sent_id": "s1", "scope": 1,
                "candidate_para_ids": ["p0", "p1", "p2"], "text": words, "raw_text": words, "page_tags": [],
                "highlight_color": color, "_box": {"x": x, "y": y, "h": 40.0},
            }

        # As the Move saved it: a piece per line, one line in the wrong order, on over the page
        lines = [
            ann("a", 5, "The main", 700, 100),
            ann("c", 5, "genes and ideas are both replicators;", 300, 140),
            ann("b", 5, "similarities:", 100, 141),
            ann("d", 5, "knowledge is hard to vary.", 100, 180),
            ann("e", 6, "The main", 100, 60),
            ann("f", 6, "main difference: human knowledge can be", 180, 60),
            ann("g", 6, "explanatory.", 100, 100),
            {"external_id": "n", "kind": "inserted_page", "page": 6},
        ]
        out = _join_highlight_annotations([dict(a) for a in lines], pmap, amap)
        self.assertEqual([a["external_id"] for a in out], ["a", "n"])
        self.assertEqual(out[0]["text"], text[:cut2].strip())
        self.assertEqual(out[0]["joined_ids"], ["b", "c", "d", "e", "f", "g"])
        self.assertEqual((out[0]["page"], out[0]["para_id"]), (5, "p1"))
        self.assertFalse(any("_box" in a for a in out))

        # Another colour, a gap in the words, or another paragraph stays apart
        apart = _join_highlight_annotations([
            ann("a", 5, "The main similarities:", 100, 100),
            ann("b", 5, "genes and ideas are both replicators;", 100, 140, "yellow"),
            ann("c", 6, "A last sentence", 100, 60),
            ann("d", 6, "After it.", 100, 100),
        ], pmap, amap)
        self.assertEqual([a["external_id"] for a in apart], ["a", "b", "c", "d"])
        self.assertFalse(any("joined_ids" in a for a in apart))

        # Without the book's own text there is nothing to join by
        self.assertEqual(len(_join_highlight_annotations([dict(a) for a in lines], pmap, None)), len(lines))

    def test_original_pdf_page_map_and_text_matched_highlights(self) -> None:
        from typesetter import build_pdf_page_map

        pdf_path = self.tmp / "original_paper.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((72, 100), "Information theory quantifies the fundamental limits of communication.")
        p1.insert_text((72, 240), "Entropy measures the average surprise of a random variable across outcomes.")
        p2 = doc.new_page(width=612, height=792)
        p2.insert_text((72, 120), "Channel capacity bounds the rate of reliable transmission over noisy links.")
        doc.save(str(pdf_path))
        doc.close()

        bmap = {
            "chapters": [{"index": 0, "title": "Pages 1-2"}],
            "paragraphs": [
                {
                    "id": "p00001_a",
                    "index": 0,
                    "chapter_index": 0,
                    "kind": "p",
                    "page": 1,
                    "text": "Information theory quantifies the fundamental limits of communication.",
                    "sentences": [{"id": "s00001_a", "index": 0, "para_id": "p00001_a", "text": "Information theory quantifies the fundamental limits of communication."}],
                },
                {
                    "id": "p00002_b",
                    "index": 1,
                    "chapter_index": 0,
                    "kind": "p",
                    "page": 1,
                    "text": "Entropy measures the average surprise of a random variable across outcomes.",
                    "sentences": [{"id": "s00002_b", "index": 1, "para_id": "p00002_b", "text": "Entropy measures the average surprise of a random variable across outcomes."}],
                },
                {
                    "id": "p00003_c",
                    "index": 2,
                    "chapter_index": 0,
                    "kind": "p",
                    "page": 2,
                    "text": "Channel capacity bounds the rate of reliable transmission over noisy links.",
                    "sentences": [{"id": "s00003_c", "index": 2, "para_id": "p00003_c", "text": "Channel capacity bounds the rate of reliable transmission over noisy links."}],
                },
            ],
        }
        pm = build_pdf_page_map(bmap, pdf_path, device_model="rm2")
        self.assertEqual(pm["source_format"], "pdf")
        self.assertEqual(pm["page_count"], 2)
        self.assertEqual(pm["para_to_page"]["p00003_c"], 2)

        # Highlight matched by text on PDF page 1 and page 2
        m1 = match_highlight_to_anchor(pm, bmap, "average surprise of a random variable", 1)
        self.assertIsNotNone(m1)
        self.assertEqual(m1["para_id"], "p00002_b")
        m2 = match_highlight_to_anchor(pm, bmap, "reliable transmission over noisy links", 2)
        self.assertIsNotNone(m2)
        self.assertEqual(m2["para_id"], "p00003_c")

        # Margin handwriting y_frac matched via extracted PyMuPDF block vertical bounds
        ym = match_y_to_paragraph(pm, 1, 0.30)
        self.assertEqual(ym["para_id"], "p00002_b")

    # -------- 7. Rich EPUB Typesetter: Cover, Outline, Contents, Links, Typography, 100% Map --------

    def test_rich_epub_cover_outline_links_formatting_and_para_alignment(self) -> None:
        import io
        import zipfile
        from PIL import Image
        from typesetter import typeset_book_to_pdf

        epub_path = self.tmp / "rich_book.epub"
        cover_buf = io.BytesIO()
        Image.new("RGB", (600, 900), color=(34, 88, 145)).save(cover_buf, format="JPEG")
        cover_bytes = cover_buf.getvalue()

        container_xml = (
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            '</container>'
        )
        content_opf = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Rich Typography Test</dc:title>'
            '<dc:creator>Ada Example</dc:creator>'
            '<meta name="cover" content="cover-img"/>'
            '</metadata>'
            '<manifest>'
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="css" href="style.css" media-type="text/css"/>'
            '<item id="cover-img" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>'
            '<item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="part1" href="part1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="ch2" href="ch2.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="notes" href="notes.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest>'
            '<spine toc="ncx">'
            '<itemref idref="cover"/><itemref idref="part1"/><itemref idref="ch1"/>'
            '<itemref idref="ch2"/><itemref idref="notes"/>'
            '</spine></package>'
        )
        nav_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            '<body><nav epub:type="toc"><ol>'
            '<li><a href="part1.xhtml">Part I: Foundations</a><ol>'
            '<li><a href="ch1.xhtml">Chapter 1: Craft</a></li>'
            '<li><a href="ch2.xhtml">Chapter 2: Structure</a></li>'
            '</ol></li>'
            '<li><a href="notes.xhtml">Notes</a></li>'
            '</ol></nav></body></html>'
        )
        toc_ncx = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            '<navMap>'
            '<navPoint id="p1" playOrder="1"><navLabel><text>Part I: Foundations</text></navLabel><content src="part1.xhtml"/>'
            '<navPoint id="c1" playOrder="2"><navLabel><text>Chapter 1: Craft</text></navLabel><content src="ch1.xhtml"/></navPoint>'
            '<navPoint id="c2" playOrder="3"><navLabel><text>Chapter 2: Structure</text></navLabel><content src="ch2.xhtml"/></navPoint>'
            '</navPoint>'
            '<navPoint id="n1" playOrder="4"><navLabel><text>Notes</text></navLabel><content src="notes.xhtml"/></navPoint>'
            '</navMap></ncx>'
        )
        style_css = (
            ".sc { font-variant: small-caps; }\n"
            ".epigraph { font-style: italic; }\n"
            ".epigraph-source { text-align: right; }\n"
            ".scene-break { text-align: center; }\n"
        )
        cover_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><body><img src="images/cover.jpg" alt="Cover"/></body></html>'
        )
        part1_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/></head>'
            '<body><h1 class="partTitle">Part I: Foundations</h1></body></html>'
        )
        ch1_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/></head>'
            '<body>'
            '<h1>Chapter 1: Craft</h1>'
            '<p class="epigraph">Good typography is <em>invisible</em> until it fails.</p>'
            '<p class="epigraph-source">—Robert Bringhurst</p>'
            '<p><span class="sc">In the beginning</span>, readers expected <em>italicized emphasis</em> and '
            '<strong>bold structure</strong>. See also <a href="ch2.xhtml#target-sec">the next section</a>'
            '<sup><a id="ref1" href="notes.xhtml#fn1">1</a></sup>.</p>'
            '<blockquote><p>Books deserve margins that breathe and links that actually jump.</p></blockquote>'
            '<p class="scene-break">* * *</p>'
            '<h2>Details That Matter</h2>'
            '<ul><li>First bullet with <em>italic</em> text.</li><li>Second bullet item.</li></ul>'
            '<table><thead><tr><th>Metric</th><th>Target</th></tr></thead>'
            '<tbody><tr><td>Coverage</td><td>100%</td></tr><tr><td>Links</td><td>Active</td></tr></tbody></table>'
            '</body></html>'
        )
        ch2_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/></head>'
            '<body>'
            '<h1>Chapter 2: Structure</h1>'
            '<h2 id="target-sec">Target Section</h2>'
            '<p>Cross-references land cleanly on this section and preserve exact paragraph markers.</p>'
            '</body></html>'
        )
        notes_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/></head>'
            '<body>'
            '<h1>Notes</h1>'
            '<p id="fn1" class="note"><a href="ch1.xhtml#ref1">1</a> Endnote verifying bidirectional footnote links.</p>'
            '</body></html>'
        )

        with zipfile.ZipFile(epub_path, "w") as zf:
            zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr("META-INF/container.xml", container_xml)
            zf.writestr("OEBPS/content.opf", content_opf)
            zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
            zf.writestr("OEBPS/toc.ncx", toc_ncx)
            zf.writestr("OEBPS/style.css", style_css)
            zf.writestr("OEBPS/images/cover.jpg", cover_bytes)
            zf.writestr("OEBPS/cover.xhtml", cover_xhtml)
            zf.writestr("OEBPS/part1.xhtml", part1_xhtml)
            zf.writestr("OEBPS/ch1.xhtml", ch1_xhtml)
            zf.writestr("OEBPS/ch2.xhtml", ch2_xhtml)
            zf.writestr("OEBPS/notes.xhtml", notes_xhtml)

        # Build matching anchor-map paragraphs
        def mk_para(idx: int, ch_idx: int, kind: str, text: str) -> dict[str, Any]:
            pid = f"p{idx:05d}_t"
            return {
                "id": pid,
                "index": idx,
                "chapter_index": ch_idx,
                "kind": kind,
                "text": text,
                "sentences": [{"id": f"s{idx:05d}_0", "index": 0, "para_id": pid, "text": text}],
            }

        bmap = {
            "chapters": [
                {"index": 0, "title": "Cover", "doc_path": "OEBPS/cover.xhtml"},
                {"index": 1, "title": "Part I: Foundations", "doc_path": "OEBPS/part1.xhtml"},
                {"index": 2, "title": "Chapter 1: Craft", "doc_path": "OEBPS/ch1.xhtml"},
                {"index": 3, "title": "Chapter 2: Structure", "doc_path": "OEBPS/ch2.xhtml"},
                {"index": 4, "title": "Notes", "doc_path": "OEBPS/notes.xhtml"},
            ],
            "paragraphs": [
                mk_para(0, 1, "heading", "Part I: Foundations"),
                mk_para(1, 2, "heading", "Chapter 1: Craft"),
                mk_para(2, 2, "p", "Good typography is invisible until it fails."),
                mk_para(3, 2, "p", "—Robert Bringhurst"),
                mk_para(4, 2, "p", "In the beginning, readers expected italicized emphasis and bold structure. See also the next section1."),
                mk_para(5, 2, "blockquote", "Books deserve margins that breathe and links that actually jump."),
                mk_para(6, 2, "heading", "Details That Matter"),
                mk_para(7, 2, "list_item", "First bullet with italic text."),
                mk_para(8, 2, "list_item", "Second bullet item."),
                mk_para(9, 2, "table", "Metric | Target\nCoverage | 100%\nLinks | Active"),
                mk_para(10, 3, "heading", "Chapter 2: Structure"),
                mk_para(11, 3, "heading", "Target Section"),
                mk_para(12, 3, "p", "Cross-references land cleanly on this section and preserve exact paragraph markers."),
                mk_para(13, 4, "heading", "Notes"),
                mk_para(14, 4, "p", "1 Endnote verifying bidirectional footnote links."),
            ],
        }

        out_pdf = self.tmp / "rich_book_paper_pro.pdf"
        pm = typeset_book_to_pdf(
            bmap,
            out_pdf_path=out_pdf,
            device_model="paper_pro",
            title="Rich Typography Test",
            author="Ada Example",
            epub_path=epub_path,
        )

        # 100% paragraph map coverage with full formatting enabled
        self.assertEqual(pm["mapped_paragraphs"], pm["total_paragraphs"])
        self.assertEqual(pm["mapped_paragraphs"], len(bmap["paragraphs"]))

        doc = pymupdf.open(str(out_pdf))
        try:
            # 1. Cover image on Page 1
            self.assertEqual(len(doc[0].get_images()), 1)
            self.assertEqual(doc[0].get_text().strip(), "")

            # 2. Nested PDF outline matching EPUB nav/NCX
            toc = doc.get_toc()
            self.assertGreaterEqual(len(toc), 4)
            toc_pairs = [(lvl, ttl) for lvl, ttl, _ in toc]
            self.assertIn((1, "Part I: Foundations"), toc_pairs)
            self.assertIn((2, "Chapter 1: Craft"), toc_pairs)
            self.assertIn((2, "Chapter 2: Structure"), toc_pairs)
            self.assertIn((1, "Notes"), toc_pairs)

            # 3. Linked in-book Contents page (page 2)
            contents_pg = doc[1]
            self.assertIn("Contents", contents_pg.get_text())
            contents_gotos = [lk for lk in contents_pg.get_links() if lk.get("kind") == pymupdf.LINK_GOTO]
            self.assertGreaterEqual(len(contents_gotos), 4)

            # 4. Internal links: Ch1 -> Ch2 cross-ref, Ch1 -> Notes footnote call, Notes -> Ch1 back-link
            ch1_page = pm["para_to_page"]["p00004_t"]
            ch2_page = pm["para_to_page"]["p00012_t"]
            notes_page = pm["para_to_page"]["p00014_t"]
            ch1_targets = {lk["page"] + 1 for lk in doc[ch1_page - 1].get_links() if lk.get("kind") == pymupdf.LINK_GOTO}
            self.assertIn(ch2_page, ch1_targets)
            self.assertIn(notes_page, ch1_targets)
            notes_targets = {lk["page"] + 1 for lk in doc[notes_page - 1].get_links() if lk.get("kind") == pymupdf.LINK_GOTO}
            self.assertIn(ch1_page, notes_targets)

            # 5. Real italic and bold font styles present on Chapter 1
            fonts_used = set()
            for b in doc[ch1_page - 1].get_text("dict").get("blocks", []):
                for ln in b.get("lines", []):
                    for sp in ln.get("spans", []):
                        fonts_used.add((sp.get("font") or "").lower())
            self.assertTrue(any("italic" in f for f in fonts_used), f"Expected italic font in {fonts_used}")
            self.assertTrue(any("bold" in f or "semibold" in f for f in fonts_used), f"Expected bold font in {fonts_used}")
        finally:
            doc.close()

        # 6. Exact para_id & sent_id highlight resolution with formatting on!
        m_body = match_highlight_to_anchor(pm, bmap, "italicized emphasis and bold structure", ch1_page)
        self.assertIsNotNone(m_body)
        self.assertEqual(m_body["para_id"], "p00004_t")
        self.assertEqual(m_body["sent_id"], "s00004_0")

        m_quote = match_highlight_to_anchor(pm, bmap, "margins that breathe and links that actually jump", ch1_page)
        self.assertIsNotNone(m_quote)
        self.assertEqual(m_quote["para_id"], "p00005_t")

        m_list = match_highlight_to_anchor(pm, bmap, "First bullet with italic text", ch1_page)
        self.assertIsNotNone(m_list)
        self.assertEqual(m_list["para_id"], "p00007_t")

        m_note = match_highlight_to_anchor(pm, bmap, "verifying bidirectional footnote links", notes_page)
        self.assertIsNotNone(m_note)
        self.assertEqual(m_note["para_id"], "p00014_t")

    # -------- 8. Fixes (a–d): Highlight Overlay, cPages.original, 3m Interval, Pair Button Font --------

    def test_fix_a_pdf_highlight_overlay_alignment_paper_pro(self) -> None:
        from PIL import Image
        from rm_parser import ExtractedHighlight, ParsedRmPage, RM_UNITS_PER_PT, render_page_png

        # Paper Pro PDF exact size (508.82 x 678.33 pt)
        pdf_w, pdf_h = 508.82, 678.33
        pdf_path = self.tmp / "paper_pro_page.pdf"
        doc = pymupdf.open()
        pg = doc.new_page(width=pdf_w, height=pdf_h)
        pg.insert_text((60, 260), "Target line on Paper Pro PDF for overlay check.")
        doc.save(str(pdf_path))
        doc.close()

        # Highlight placed over y_pt in [245, 265], x_pt in [60, 320] using Xochitl's exact 227/72 units/pt transform,
        # while SceneInfo.paper_size carries Xochitl v3's legacy (1404, 1872) PDF canvas header!
        x0_pt, y0_pt, x1_pt, y1_pt = 60.0, 245.0, 320.0, 265.0
        rm_x = (x0_pt - pdf_w / 2.0) * RM_UNITS_PER_PT
        rm_y = y0_pt * RM_UNITS_PER_PT
        rm_w = (x1_pt - x0_pt) * RM_UNITS_PER_PT
        rm_h = (y1_pt - y0_pt) * RM_UNITS_PER_PT

        hl = ExtractedHighlight(
            text="Target line on Paper Pro PDF",
            color="yellow",
            color_rgba=(254, 240, 128, 255),
            rects=[(200.0, 900.0, 600.0, 40.0)],  # stale legacy-normalized rect (must be ignored on PDF!)
            y_frac=0.45,
            content_hash="test_hl_hash",
            raw_rects=[(rm_x, rm_y, rm_w, rm_h)],
        )
        parsed = ParsedRmPage(
            canvas_width=1404,
            canvas_height=1872,
            detected_model=None,
            highlights=[hl],
            writing_strokes=[],
            highlighter_strokes=[],
            stroke_groups=[],
            typed_text="",
        )
        import io

        target_width = 1100
        png_bytes = render_page_png(
            parsed,
            pdf_bytes=pdf_path.read_bytes(),
            pdf_page_index=0,
            device_model="paper_pro",
            target_width=target_width,
        )

        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        zoom = target_width / pdf_w
        # Inside target band: must be yellow-tinted (B significantly lower than R)
        in_x = int(200.0 * zoom)
        in_y = int(255.0 * zoom)
        r_in, g_in, b_in = img.getpixel((in_x, in_y))
        self.assertGreater(r_in - b_in, 40, f"Expected yellow highlight at true PDF box, got RGB=({r_in},{g_in},{b_in})")

        # Where the old broken (1404, 1872) scaling would have drawn it (~y_pt = 255 * 678.33/593.7 = ~291 pt -> +36pt down):
        # must remain white background!
        wrong_y = int(295.0 * zoom)
        r_out, g_out, b_out = img.getpixel((in_x, wrong_y))
        self.assertGreater(b_out, 240, f"Highlight leaked to legacy off-target y={wrong_y}, got RGB=({r_out},{g_out},{b_out})")

    def test_fix_b_document_content_original_page_count(self) -> None:
        from content_schema import make_document_content

        content = make_document_content("pdf", page_count=218)
        cp = content["cPages"]
        self.assertEqual(cp["original"], {"timestamp": "1:1", "value": 218})
        self.assertEqual(len(cp["pages"]), 218)
        self.assertEqual(cp["pages"][0]["idx"]["timestamp"], "1:2")
        self.assertEqual(cp["pages"][0]["redir"], {"timestamp": "1:2", "value": 0})
        self.assertEqual(cp["pages"][-1]["redir"], {"timestamp": "1:2", "value": 217})
        self.assertEqual(cp["lastOpened"]["timestamp"], "1:2")
        self.assertNotIn("originalPageCount", content)
        self.assertNotIn("pages", content)

    def test_fix_c_sync_interval_matches_3m_timer(self) -> None:
        from config import DEFAULTS

        self.assertEqual(DEFAULTS["sync_interval"], "3m")
        plugin_md = (PLUGIN_ROOT / "PLUGIN.md").read_text(encoding="utf-8")
        self.assertIn("*:00/3:15", plugin_md)
        self.assertIn('default: "3m"', plugin_md)
        main_js = (PLUGIN_ROOT / "page" / "main.js").read_text(encoding="utf-8")
        self.assertIn("|| '3m'", main_js)

    def test_fix_d_pair_device_button_uses_ui_font(self) -> None:
        css = (PLUGIN_ROOT / "page" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".rm .pillbtn.primary", css)
        self.assertIn("var(--font-body", css)

    def test_typesetter_escaping_adjacent_markup_and_special_chars(self) -> None:
        """Any prose adjacent to emitted inline markup — (, [, ., ;, nested markup, links,
        or Typst syntax characters — must compile cleanly and preserve literal text."""
        import zipfile

        epub_path = self.tmp / "Tricky Citations.epub"
        with zipfile.ZipFile(epub_path, "w") as zf:
            zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            zf.writestr(
                "META-INF/container.xml",
                '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
                "</container>",
            )
            zf.writestr(
                "OEBPS/content.opf",
                '<?xml version="1.0" encoding="utf-8"?>'
                '<package xmlns="http://www.idpf.org/opf" version="3.0" unique-identifier="uid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="uid">urn:uuid:tricky-1</dc:identifier>'
                '<dc:title>Tricky [Citations] #1</dc:title><dc:creator>Don &amp; Ada</dc:creator></metadata>'
                '<manifest><item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="ch1"/></spine></package>',
            )
            zf.writestr(
                "OEBPS/ch1.xhtml",
                "<?xml version='1.0' encoding='utf-8'?><html xmlns='http://www.w3.org/1999/xhtml'><body>"
                "<h1>Chapter 1: References &amp; Symbols</h1>"
                "<p>See <i>Human Factors, 1</i>(4), 1–7 and <i>Mindset</i>[12] plus <i>f</i>(<i>X</i>).</p>"
                "<p>Quotes after italics: <i>outside</i>.â€”and <i>foo</i>; <b>bar</b>; next.</p>"
                "<p>Links adjacent to punctuation: <a href='https://example.com/a_b?x=1&amp;y=2'>Source</a>(fig. 1) and "
                "<a href='#note1'>Note</a>[2].</p>"
                "<p>Raw Typst syntax chars: #hash *star* _under_ $dollar$ @at &lt;label&gt; `tick` ~tilde [br] {cu} (pa) /slash/ =eq +pl ;semi \\back\\ a-?b https://example.org/x.</p>"
                "<p>- Leading dash paragraph that is not a list.</p>"
                "<p>1. Leading numbered paragraph that is not an enum.</p>"
                "</body></html>",
            )

        bmap = {
            "chapters": [{"index": 0, "title": "Chapter 1: References & Symbols", "href": "OEBPS/ch1.xhtml"}],
            "paragraphs": [
                {"id": "p0", "index": 0, "chapter_index": 0, "kind": "heading", "text": "Chapter 1: References & Symbols", "sentences": []},
                {"id": "p1", "index": 1, "chapter_index": 0, "kind": "body", "text": "See Human Factors, 1(4), 1–7 and Mindset[12] plus f(X).", "sentences": []},
                {"id": "p2", "index": 2, "chapter_index": 0, "kind": "body", "text": "Quotes after italics: outside.â€”and foo; bar; next.", "sentences": []},
                {"id": "p3", "index": 3, "chapter_index": 0, "kind": "body", "text": "Links adjacent to punctuation: Source(fig. 1) and Note[2].", "sentences": []},
                {"id": "p4", "index": 4, "chapter_index": 0, "kind": "body", "text": "Raw Typst syntax chars: #hash *star* _under_ $dollar$ @at <label> `tick` ~tilde [br] {cu} (pa) /slash/ =eq +pl ;semi \\back\\ a-?b https://example.org/x.", "sentences": []},
                {"id": "p5", "index": 5, "chapter_index": 0, "kind": "body", "text": "- Leading dash paragraph that is not a list.", "sentences": []},
                {"id": "p6", "index": 6, "chapter_index": 0, "kind": "body", "text": "1. Leading numbered paragraph that is not an enum.", "sentences": []},
            ],
        }
        out_pdf = self.tmp / "tricky.pdf"
        out_map = self.tmp / "tricky.map.json"
        pm = typeset_book_to_pdf(
            bmap,
            title="Tricky [Citations] #1",
            author="Don & Ada",
            device_model="paper_pro",
            out_pdf_path=out_pdf,
            out_map_path=out_map,
            epub_path=epub_path,
        )
        self.assertTrue(out_pdf.is_file())
        self.assertEqual(pm["mapped_paragraphs"], len(bmap["paragraphs"]))
        doc = pymupdf.open(str(out_pdf))
        try:
            full_text = " ".join(" ".join(pg.get_text().split()) for pg in doc)
        finally:
            doc.close()
        self.assertIn("Human Factors, 1(4)", full_text)
        self.assertIn("Mindset[12]", full_text)
        self.assertIn("f(X)", full_text)
        self.assertIn("foo; bar; next.", full_text)
        self.assertIn("Source(fig. 1)", full_text)
        self.assertIn("#hash", full_text)

    def test_per_doc_send_remove_move_and_failure_isolation(self) -> None:
        """Per-document send/move/remove works per consumer; one failing document never pauses
        the engine or blocks others; remove trashes only Loam-created items."""
        import urllib.request as _ur
        import main as rm_main_mod  # noqa: E402

        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        rm_srv = None

        try:
            vault_root = self.tmp / "vault"
            docs_dir = vault_root / "Docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            good_epub = docs_dir / "Good Book.epub"
            _make_sample_epub(good_epub, title="Good Book")
            other_epub = docs_dir / "Second Book.epub"
            _make_sample_epub(other_epub, title="Second Book")
            broken_epub = docs_dir / "Broken Book.epub"
            broken_epub.write_bytes(b"PK\x03\x04truncated-not-a-valid-epub")

            cfg = self._make_config(mock_cloud_url=cloud_url)
            cloud = RemarkableCloudClient(cfg)
            eng = SyncEngine(cfg, cloud=cloud, vision=VisionTranscriber(cfg))
            cloud.register_device("pair1234")

            # Seed a non-Loam personal notebook that must NEVER be deleted
            personal_id = str(uuid.uuid4())
            p_meta = make_document_metadata("Personal Sketchbook", parent="", doc_type="DocumentType")
            p_content = make_document_content("notebook", page_count=1)
            p_rec = DocRecord(doc_id=personal_id, metadata=p_meta, content=p_content)
            for fn, b in [(f"{personal_id}.metadata", encode_json_bytes(p_meta)), (f"{personal_id}.content", encode_json_bytes(p_content))]:
                h = sha256_hex(b)
                mock_cloud.blobs[h] = b
                p_rec.files.append(FileEntry(h, "0", fn, 0, len(b)))
            mock_cloud.seed_doc(p_rec)

            # 1. Send Good Book for consumer "alpha" without an external anchor_map (standalone EPUB map!)
            res_good = eng.send_managed_doc(
                consumer="alpha",
                external_id="good-1",
                file_path="Docs/Good Book.epub",
                title="Good Book",
                folder="Loam",
                finished_folder="Loam/Finished",
            )
            good_doc_id = res_good["doc_id"]
            self.assertTrue(eng.is_agent_created(good_doc_id))
            # Consumer namespace isolation: consumer "beta" does not see "alpha"'s document
            self.assertEqual(eng.list_managed_docs(consumer="beta")["documents"], [])
            self.assertEqual(len(eng.list_managed_docs(consumer="alpha")["documents"]), 1)

            # 2. Broken Book fails cleanly on itself without pausing the engine
            with self.assertRaises(Exception):
                eng.send_managed_doc(
                    consumer="alpha",
                    external_id="broken-1",
                    file_path="Docs/Broken Book.epub",
                    title="Broken Book",
                )
            d_broken = eng.get_managed_doc("alpha", "broken-1")
            assert d_broken is not None
            self.assertEqual(d_broken["state"], "failed")
            self.assertIn("Couldn't", d_broken["error"])
            self.assertNotIn("Traceback", d_broken["error"])
            self.assertIsNone(eng.status().get("paused_since"))

            # 3. auto_move_finished setting controls conditional move
            cfg.set_setting("auto_move_finished", "off")
            mv_skip = eng.move_managed_doc("alpha", "good-1", folder="Loam/Finished", mark_finished=True, only_if_auto_move_finished=True)
            self.assertTrue(mv_skip.get("skipped"))
            cfg.set_setting("auto_move_finished", "on")
            mv_ok = eng.move_managed_doc("alpha", "good-1", folder="Loam/Finished", mark_finished=True, only_if_auto_move_finished=True)
            self.assertTrue(mv_ok["moved"])
            self.assertEqual(mv_ok["document"]["state"], "in_finished")
            self.assertTrue(mv_ok["document"]["in_finished"])

            # 4. Remove via remarkable.sync v2 route moves Loam's copy to Trash & leaves source EPUB untouched
            rm_srv, _ = rm_main_mod.create_app(cfg, engine=eng)
            rm_port = rm_srv.server_address[1]
            threading.Thread(target=rm_srv.serve_forever, daemon=True).start()

            rem_req = _ur.Request(
                f"http://127.0.0.1:{rm_port}/service/documents/good-1/remove",
                data=json.dumps({"consumer": "alpha"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _ur.urlopen(rem_req, timeout=20) as rresp:
                rem_out = json.loads(rresp.read().decode("utf-8"))
            self.assertTrue(rem_out["ok"])
            self.assertTrue(rem_out["trashed"])
            cloud.mirror()
            self.assertEqual(cloud.cached_tree.docs[good_doc_id].metadata.get("parent"), "trash")
            self.assertEqual(cloud.cached_tree.docs[personal_id].metadata.get("parent"), "")
            self.assertTrue(good_epub.is_file())

            # 5. Safety guardrail: removing a doc_id NOT created by Loam is refused with 403
            eng._state["managed_docs"]["alpha:other-1"] = {
                "key": "alpha:other-1",
                "consumer": "alpha",
                "external_id": "other-1",
                "doc_id": personal_id,
                "on_device": True,
            }
            with self.assertRaises(CloudError) as ctx_refuse:
                eng.remove_managed_doc("alpha", "other-1")
            self.assertEqual(ctx_refuse.exception.status, 403)
            self.assertEqual(ctx_refuse.exception.kind, "needs_owner_yes")
            cloud.mirror()
            self.assertEqual(cloud.cached_tree.docs[personal_id].metadata.get("parent"), "")
        finally:
            if rm_srv is not None:
                rm_srv.shutdown()
                rm_srv.server_close()
            mock_cloud.stop()

    def test_two_tablets_copies_folders_places_and_text_size(self) -> None:
        """A second tablet gives each its own copy, page size and folder; existing books move into
        the first tablet's folder unless refiled; a page turned on one follows on the other."""
        import pymupdf

        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        try:
            docs_dir = self.tmp / "vault" / "Docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            for name in ("One", "Refiled"):
                _make_sample_epub(docs_dir / f"{name}.epub", title=name)
            cfg = self._make_config(mock_cloud_url=cloud_url)
            cloud = RemarkableCloudClient(cfg)
            eng = SyncEngine(cfg, cloud=cloud, vision=VisionTranscriber(cfg))
            cloud.register_device("pair1234")

            def path_of(doc_id: str) -> str:
                return cloud.doc_path(doc_id)

            def send(eid: str, title: str, **kw: Any) -> dict[str, Any]:
                return eng.send_managed_doc(consumer="reading", external_id=eid, file_path=f"Docs/{title}.epub", title=title, **kw)

            # One tablet: nothing about folders or keys changes
            cfg.set_setting("device_model", "paper_pro")
            pro_id = send("one", "One")["doc_id"]
            refiled_id = send("two", "Refiled")["doc_id"]
            self.assertEqual(path_of(pro_id), "/Loam/One")
            self.assertEqual([d["id"] for d in eng.service_status()["devices"]], ["paper_pro"])
            eng.run_sync(force=True)
            self.assertEqual(path_of(pro_id), "/Loam/One")
            mine = cloud.ensure_folder_path("Loam/Essays")
            cloud.move_or_rename(refiled_id, new_parent_id=mine.doc_id)

            # Choosing two tablets files the existing copy, and leaves the refiled one alone
            with self.assertRaises(ValueError):
                cfg.set_setting("devices", "paper_pro,kindle")
            cfg.set_setting("devices", "move,paper_pro")
            self.assertEqual(eng.effective_devices(), ["paper_pro", "move"])
            eng.run_sync()
            self.assertEqual(path_of(pro_id), "/Loam/Paper Pro/One")
            self.assertEqual(path_of(refiled_id), "/Loam/Essays/Refiled")
            puts = len(mock_cloud.requests)
            eng.run_sync()
            self.assertFalse([r for r in mock_cloud.requests[puts:] if r[0] == "PUT"])

            # The Move's copy is its own document, in its own folder, at its own page size
            anchor = json.loads(Path(eng._state["managed_docs"]["reading:one"]["anchor_cache_path"]).read_text())
            later = anchor["paragraphs"][-1]["id"]
            out = send("one", "One", device="move", place={"para_id": later, "updated_at": "2026-12-26T00:00:00Z"})
            move_id = out["doc_id"]
            self.assertNotEqual(move_id, pro_id)
            self.assertEqual(path_of(move_id), "/Loam/Move/One")
            self.assertEqual(set(eng._state["managed_docs"]), {"reading:one", "reading:one@move", "reading:two"})
            self.assertEqual(eng._state["managed_docs"]["reading:one"]["doc_id"], pro_id)
            move_map = json.loads(Path(eng._state["managed_docs"]["reading:one@move"]["page_map_path"]).read_text())
            self.assertGreater(move_map["para_to_page"][later], 1)
            self.assertEqual(out["document"]["tablet_page"], move_map["para_to_page"][later])
            pdf = pymupdf.open(eng.config.typeset_dir / "reading_one_move.pdf")
            self.assertAlmostEqual(pdf[0].rect.width * 25.4 / 72, 91.8, delta=0.3)
            self.assertAlmostEqual(pdf[0].rect.height * 25.4 / 72, 163.2, delta=0.3)
            standard = [round(s["size"], 1) for b in pdf[len(pdf) - 1].get_text("dict")["blocks"] for l in b.get("lines", []) for s in l["spans"]]
            pdf.close()

            # Sending again to one tablet uses its record; the app can ask for one copy or the lot
            self.assertEqual(eng._key_for_send_unlocked("reading", "one", "move")[0], "reading:one@move")
            docs = [d for d in eng.list_managed_docs(consumer="reading")["documents"] if d["external_id"] == "one"]
            self.assertEqual({d["device_model"] for d in docs}, {"paper_pro", "move"})
            self.assertEqual(eng.get_managed_doc("reading", "one", device="move")["doc_id"], move_id)

            # A page turned on the Pro shows up on the Move, at the Move's own page number
            pro_map = json.loads(Path(eng._state["managed_docs"]["reading:one"]["page_map_path"]).read_text())
            eng.run_sync()
            cloud.set_reading_place(pro_id, pdf_page=2)
            eng.run_sync()
            place = eng.get_managed_doc("reading", "one", device="paper_pro")["place"]
            self.assertEqual(place["page"], 2)
            self.assertEqual(
                eng.get_managed_doc("reading", "one", device="move")["tablet_page"], move_map["para_to_page"][place["para_id"]]
            )
            eng.run_sync(force=True)
            self.assertIsNone(eng.get_managed_doc("reading", "one", device="move")["place"])

            # A place from the app goes to both
            first = next(p for p in anchor["paragraphs"] if p["id"] in pro_map["para_to_page"])["id"]
            res = eng.push_managed_doc_place("reading", "one", para_id=first, updated_at="2099-01-01T00:00:00Z")
            self.assertEqual({r["device"] for r in res["copies"]}, {"paper_pro", "move"})

            # Finished files each copy under its own tablet; removing one leaves the other
            res = eng.move_managed_doc("reading", "one", folder="Loam/Finished", mark_finished=True)
            self.assertEqual(path_of(pro_id), "/Loam/Paper Pro/Finished/One")
            self.assertEqual(path_of(move_id), "/Loam/Move/Finished/One")
            eng.run_sync(force=True)
            self.assertTrue(all(d["in_finished"] for d in eng.list_managed_docs(consumer="reading")["documents"] if d["external_id"] == "one"))
            eng.remove_managed_doc("reading", "one", device="move")
            self.assertEqual(cloud.cached_tree.docs[move_id].parent, "trash")
            self.assertEqual(path_of(pro_id), "/Loam/Paper Pro/Finished/One")
            self.assertNotIn("reading:one@move", eng._state["managed_docs"])

            # Text size belongs to the tablet; back to one tablet, books stay where they are
            cfg.set_setting("text_size_move", "large")
            send("one", "One", device="move")
            pdf = pymupdf.open(eng.config.typeset_dir / "reading_one_move.pdf")
            large = [round(s["size"], 1) for b in pdf[len(pdf) - 1].get_text("dict")["blocks"] for l in b.get("lines", []) for s in l["spans"]]
            pdf.close()
            self.assertGreater(max(set(large), key=large.count), max(set(standard), key=standard.count))
            cfg.set_setting("devices", "paper_pro")
            eng.run_sync(force=True)
            self.assertEqual(path_of(pro_id), "/Loam/Paper Pro/Finished/One")
        finally:
            mock_cloud.stop()

    def test_move_keeps_tablet_changes_not_read_yet(self) -> None:
        """Filing a document whose tablet changes were not pulled yet leaves them to be pulled."""
        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        try:
            docs_dir = self.tmp / "vault" / "Docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            _make_sample_epub(docs_dir / "One.epub", title="One")
            cfg = self._make_config(mock_cloud_url=cloud_url)
            cloud = RemarkableCloudClient(cfg)
            eng = SyncEngine(cfg, cloud=cloud, vision=VisionTranscriber(cfg))
            cloud.register_device("pair1234")
            doc_id = eng.send_managed_doc(consumer="reading", external_id="one", file_path="Docs/One.epub", title="One")["doc_id"]
            cloud.set_reading_place(doc_id, pdf_page=2)  # the tablet turned a page
            cfg.set_setting("devices", "paper_pro,move")
            eng.run_sync()
            self.assertEqual(cloud.doc_path(doc_id), "/Loam/Paper Pro/One")
            self.assertEqual(eng.get_managed_doc("reading", "one")["place"]["page"], 2)
        finally:
            mock_cloud.stop()

    def test_standalone_epub_map_and_python_typst_backend(self) -> None:
        """EPUBs build their own exact paragraph/sentence map and typeset cleanly via the
        bundled Python `typst` worker even when no system `typst` binary is installed."""
        from typesetter import TypstMissingError, detect_typst

        epub_path = self.tmp / "Solo Essay.epub"
        _make_sample_epub(epub_path, title="Solo Essay")
        amap = build_epub_anchor_map(epub_path)
        self.assertEqual(amap["title"], "Solo Essay")
        self.assertEqual(amap["author"], "Ada Tester")
        self.assertEqual(len(amap["chapters"]), 2)
        self.assertGreaterEqual(len(amap["paragraphs"]), 5)
        self.assertTrue(all(p["sentences"] for p in amap["paragraphs"]))

        # Force Python typst worker (empty typst_bin skips /usr/local/bin/typst)
        out_pdf = self.tmp / "solo.pdf"
        out_map = self.tmp / "solo.map.json"
        pm = typeset_book_to_pdf(
            None,
            epub_path=epub_path,
            device_model="rm2",
            out_pdf_path=out_pdf,
            out_map_path=out_map,
            typst_bin="",
        )
        self.assertTrue(out_pdf.is_file())
        self.assertEqual(pm["typst_backend"], "python")
        self.assertEqual(pm["mapped_paragraphs"], pm["total_paragraphs"])
        self.assertGreaterEqual(pm["page_count"], 3)

        # Missing typst binary degrades cleanly with TypstMissingError
        os.environ["REMARKABLE_TYPST_BIN"] = "/nonexistent/typst-bin"
        info = detect_typst("/nonexistent/typst-bin")
        self.assertFalse(info["available"])
        self.assertEqual(info["backend"], "none")
        with self.assertRaises(TypstMissingError):
            typeset_book_to_pdf(
                None,
                epub_path=epub_path,
                out_pdf_path=self.tmp / "fail.pdf",
                typst_bin="/nonexistent/typst-bin",
            )

    def test_v1_to_v2_state_migration_and_consumer_claim(self) -> None:
        """Legacy v1 sync_state.json migrates losslessly to v2, preserves every doc mapping,
        page map path, agent_created_docs, place_test, infers note folders from synced_docs,
        claims cleanly on consumer registration, and causes zero churn on unchanged forced sync."""
        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        try:
            cfg = self._make_config(mock_cloud_url=cloud_url)
            vault_root = cfg.vault_root
            vault_root.mkdir(parents=True, exist_ok=True)
            pm_file = cfg.typeset_dir / "legacy-book-1_paper_pro.map.json"
            pm_file.write_text(json.dumps({
                "page_count": 100,
                "para_to_page": {"p00010_abc": 94},
                "pages": {"94": [{"para_id": "p00010_abc", "first_line": "Line on 94", "start_y_frac": 0.1, "end_y_frac": 0.3}]},
            }), encoding="utf-8")

            doc_id = str(uuid.uuid4())
            meta = make_document_metadata("Legacy Title", parent="", doc_type="DocumentType")
            content = make_document_content("pdf", page_count=100)
            p94_id = content["cPages"]["pages"][93]["id"]
            content["cPages"]["lastOpened"] = {"timestamp": "2:5", "value": p94_id}
            drec = DocRecord(doc_id=doc_id, metadata=meta, content=content)
            for fn, b in [(f"{doc_id}.metadata", encode_json_bytes(meta)), (f"{doc_id}.content", encode_json_bytes(content))]:
                h = sha256_hex(b)
                mock_cloud.blobs[h] = b
                drec.files.append(FileEntry(h, "0", fn, 0, len(b)))
            mock_cloud.seed_doc(drec)

            v1_state = {
                "version": 1,
                "last_root_hash": mock_cloud.root_hash,
                "last_generation": mock_cloud.generation,
                "last_check_at": "2026-12-04T20:00:00Z",
                "last_sync_at": "2026-12-04T20:00:01Z",
                "synced_books": {
                    "legacy-book-1": {
                        "doc_id": doc_id,
                        "title": "Legacy Title",
                        "filename": "Legacy Title.epub",
                        "format": "epub",
                        "device_model": "paper_pro",
                        "uploaded_at": "2026-11-29T05:00:00Z",
                        "last_doc_hash": drec.hash,
                        "last_rm_page": 78,
                        "last_rm_place_ts": "2026-11-29T18:00:00Z",
                        "last_phone_pushed_at": "2026-12-01T23:00:00Z",
                        "last_phone_pushed_page": 94,
                        "removed_from_remarkable": False,
                        "in_finished": False,
                        "fallback_page": None,
                        "page_map_path": str(pm_file),
                    }
                },
                "synced_docs": {
                    "old-art-id": {
                        "kind": "article",
                        "name": "Archived Essay",
                        "vault_rel": "Archive/Articles/Archived Essay.md",
                        "last_doc_hash": "deadbeef",
                        "removed_from_remarkable": True,
                        "synced_at": "2026-11-29T02:00:00Z",
                    }
                },
                "book_errors": {},
                "agent_created_docs": [doc_id, "extra-uuid-1"],
                "place_test": {"status": "verified", "held": True, "verdict": "Held on p. 80"},
            }
            cfg.state_path.write_text(json.dumps(v1_state), encoding="utf-8")
            # Legacy setting alias in values.json
            cfg.settings_dir.mkdir(parents=True, exist_ok=True)
            cfg.values_path.write_text(json.dumps({"device_model": "paper_pro", "sync_loam_books": "on"}), encoding="utf-8")

            cloud = RemarkableCloudClient(cfg)
            cloud.register_device("pair1234")
            eng = SyncEngine(cfg, cloud=cloud, vision=VisionTranscriber(cfg))

            # State migrated to v2 on disk
            saved = json.loads(cfg.state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 2)
            self.assertIn("legacy-book-1", saved["managed_docs"])
            mrec = saved["managed_docs"]["legacy-book-1"]
            self.assertEqual(mrec["doc_id"], doc_id)
            self.assertEqual(mrec["last_pushed_page"], 94)
            self.assertEqual(mrec["last_rm_page"], 78)
            self.assertEqual(mrec["page_map_path"], str(pm_file))
            self.assertIn("extra-uuid-1", saved["agent_created_docs"])
            self.assertEqual(saved["place_test"]["status"], "verified")
            # Legacy folder inferred generically from synced_docs[*].vault_rel!
            self.assertEqual(cfg.documents_folder_rel, "Archive/Articles")

            # Consumer registers and claims its migrated record
            reg = eng.register_consumer("clientapp", claim_external_ids=["legacy-book-1", "unknown-id"])
            self.assertEqual(reg["claimed"], ["legacy-book-1"])
            docs = eng.list_managed_docs(consumer="clientapp")["documents"]
            self.assertEqual(len(docs), 1)
            self.assertEqual(docs[0]["doc_id"], doc_id)

            # Forced sync on unchanged doc does NOT echo pushed page 94 as a spurious new tablet place
            sres = eng.run_sync(force=True)
            self.assertTrue(sres["ok"])
            doc_after = eng.get_managed_doc("clientapp", "legacy-book-1")
            assert doc_after is not None
            self.assertIsNone(doc_after["place"])
            self.assertEqual(doc_after["annotations_revision"], 0)
            self.assertEqual(doc_after["last_rm_page"], 78)

            # Late anchor_map registration works cleanly
            ares = eng.update_managed_doc_anchors("clientapp", "legacy-book-1", {"paragraphs": [{"id": "p00010_abc", "text": "Line on 94", "sentences": [{"id": "s1", "text": "Line on 94"}]}]})
            self.assertTrue(ares["ok"])
            self.assertEqual(ares["paragraphs"], 1)
        finally:
            mock_cloud.stop()

    def test_vault_folder_settings_validation_and_no_auto_create(self) -> None:
        """Vault folders validate strictly, never auto-create, support custom depths for ink links,
        and reject edits with HTTP 409 when locked by environment variables."""
        import urllib.error as _ue
        import urllib.request as _ur
        import main as rm_main_mod  # noqa: E402

        cfg = self._make_config()
        (cfg.vault_root / "Notes" / "Papers").mkdir(parents=True, exist_ok=True)
        (cfg.vault_root / "Conversations").mkdir(parents=True, exist_ok=True)
        (cfg.vault_root / "System" / "Loam").mkdir(parents=True, exist_ok=True)

        # Bad paths rejected
        for bad in ("", "/etc/passwd", "~/Docs", "../escape", "Notes/../secret", ".git/hooks", "Conversations/x", "System/Loam/data"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                cfg.set_setting("documents_folder", bad)

        # Valid 3-level folder accepted without auto-creating it on disk
        cfg.set_setting("documents_folder", "Notes/Tablet/Articles")
        self.assertEqual(cfg.documents_folder_rel, "Notes/Tablet/Articles")
        self.assertFalse((cfg.vault_root / "Notes" / "Tablet" / "Articles").exists())

        eng = SyncEngine(cfg)
        srv, _ = rm_main_mod.create_app(cfg, engine=eng)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with _ur.urlopen(f"http://127.0.0.1:{port}/folders", timeout=10) as r:
                fdata = json.loads(r.read().decode("utf-8"))
            paths = [x["path"] for x in fdata["folders"]]
            self.assertIn("Notes/Papers", paths)
            self.assertNotIn("Conversations", paths)
            self.assertNotIn("System", paths)

            # Env lock returns HTTP 409
            cfg._env_documents_dir = str(cfg.vault_root / "Notes")
            req = _ur.Request(
                f"http://127.0.0.1:{port}/settings",
                data=json.dumps({"values": {"documents_folder": "Other"}}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(_ue.HTTPError) as ctx_409:
                _ur.urlopen(req, timeout=10)
            self.assertEqual(ctx_409.exception.code, 409)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_typst_oom_error_message_and_scope_isolation(self) -> None:
        """A killed Typst run surfaces a plain 'too large' error (not `-9`),
        small hosts scale their transient scope memory cap gently, and a transient
        scope OOM kills only the child without harming the server."""
        from unittest import mock
        from typesetter import TypesetOOMError, _run_typst, _typst_scope_limits

        # 1. Manifest declares server.memory_max: 8G and remarkable.sync v2
        plugin_md = (PLUGIN_ROOT / "PLUGIN.md").read_text(encoding="utf-8")
        self.assertIn("memory_max: 8G", plugin_md)
        self.assertIn("version: 2", plugin_md)

        # 2. Small host (4 GB RAM + 4 GB swap) scales cap gently; 8 GB host keeps 8G
        with mock.patch("typesetter._host_memory_mb", return_value=(3900, 4096)):
            os.environ.pop("REMARKABLE_TYPST_MEMORY_MAX", None)
            os.environ.pop("REMARKABLE_TYPST_SWAP_MAX", None)
            os.environ["LOAM_PLUGIN_MEMORY_MAX"] = "8G"
            mem_s, swap_s = _typst_scope_limits()
            self.assertEqual(mem_s, f"{int(3900 * 0.50)}M")
            self.assertEqual(swap_s, "256M")
        with mock.patch("typesetter._host_memory_mb", return_value=(7900, 4096)):
            mem_l, swap_l = _typst_scope_limits()
            self.assertEqual(mem_l, "8G")
            self.assertEqual(swap_l, "")

        # 3. Direct SIGKILL (-9) and 137 exit codes produce a clean plain message without "-9"
        old_scope = os.environ.get("REMARKABLE_TYPST_SCOPE")
        old_mem = os.environ.get("LOAM_PLUGIN_MEMORY_MAX")
        try:
            os.environ["REMARKABLE_TYPST_SCOPE"] = "0"
            os.environ["LOAM_PLUGIN_MEMORY_MAX"] = "8G"
            with mock.patch("typesetter._host_memory_mb", return_value=(7900, 4096)):
                with self.assertRaises(TypesetOOMError) as ctx_sigkill:
                    _run_typst(
                        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"],
                        stage="compile",
                    )
                msg = str(ctx_sigkill.exception)
                self.assertIn("too large", msg.lower())
                self.assertNotIn("-9", msg)
                self.assertIn("8G", msg)

                with self.assertRaises(TypesetOOMError) as ctx_137:
                    _run_typst([sys.executable, "-c", "import sys; sys.exit(137)"], stage="query")
                msg137 = str(ctx_137.exception)
                self.assertIn("too large", msg137.lower())
                self.assertNotIn("-9", msg137)
                self.assertNotIn("137", msg137)

            # 4. Real transient scope OOM when systemd user bus is available
            xdg = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            if shutil.which("systemd-run") and Path(xdg, "bus").exists():
                os.environ["REMARKABLE_TYPST_SCOPE"] = "auto"
                os.environ["REMARKABLE_TYPST_MEMORY_MAX"] = "24M"
                os.environ["REMARKABLE_TYPST_SWAP_MAX"] = "0"
                try:
                    with self.assertRaises(TypesetOOMError) as ctx_scope:
                        _run_typst(
                            [
                                sys.executable,
                                "-c",
                                "b = bytearray(64*1024*1024)\nfor i in range(0, len(b), 4096): b[i] = 1\n",
                            ],
                            stage="compile",
                        )
                    smsg = str(ctx_scope.exception)
                    self.assertIn("too large", smsg.lower())
                    self.assertNotIn("-9", smsg)
                    self.assertIn("24M", smsg)
                finally:
                    os.environ.pop("REMARKABLE_TYPST_MEMORY_MAX", None)
                    os.environ.pop("REMARKABLE_TYPST_SWAP_MAX", None)
        finally:
            if old_scope is None:
                os.environ.pop("REMARKABLE_TYPST_SCOPE", None)
            else:
                os.environ["REMARKABLE_TYPST_SCOPE"] = old_scope
            if old_mem is None:
                os.environ.pop("LOAM_PLUGIN_MEMORY_MAX", None)
            else:
                os.environ["LOAM_PLUGIN_MEMORY_MAX"] = old_mem

        # 5. Per-doc failure records `too_large` error_code without pausing sync engine
        cfg = self._make_config()
        eng = SyncEngine(cfg, cloud=RemarkableCloudClient(cfg), vision=VisionTranscriber(cfg))
        eng._state["managed_docs"]["alpha:big-123"] = {"key": "alpha:big-123", "consumer": "alpha", "external_id": "big-123"}
        rec = eng._record_doc_failure(
            "alpha:big-123",
            "alpha",
            "big-123",
            stage="prepare",
            exc=TypesetOOMError("This EPUB is too large to typeset on this server (limit 2G)."),
        )
        self.assertEqual(rec["code"], "too_large")
        self.assertIn("too large", rec["error"].lower())
        mdoc = eng.get_managed_doc("alpha", "big-123")
        assert mdoc is not None
        self.assertEqual(mdoc["state"], "failed")
        self.assertEqual(mdoc["error_code"], "too_large")
        self.assertIsNone(eng.status().get("paused_since"))

    @staticmethod
    def _build_synthetic_rm(
        stroke_specs: list[list[tuple[float, float]]],
        *,
        paper_size: tuple[int, int] = (1620, 2160),
    ) -> bytes:
        """Build a valid v6 `.rm` binary file from raw (x, y) polylines (x centered at 0)."""
        from rmscene import scene_items as si, scene_stream as ss
        from rmscene.tagged_block_common import CrdtId, LwwValue

        blocks: list[Any] = [
            ss.SceneInfo(
                current_layer=LwwValue(CrdtId(0, 1), CrdtId(0, 11)),
                background_visible=LwwValue(CrdtId(0, 1), True),
                root_document_visible=LwwValue(CrdtId(0, 1), True),
                paper_size=paper_size,
            ),
            ss.SceneTreeBlock(tree_id=CrdtId(0, 11), node_id=CrdtId(0, 0), is_update=True, parent_id=CrdtId(0, 1)),
            ss.TreeNodeBlock(si.Group(node_id=CrdtId(0, 1))),
            ss.TreeNodeBlock(si.Group(node_id=CrdtId(0, 11))),
            ss.SceneGroupItemBlock(
                parent_id=CrdtId(0, 1),
                item=ss.CrdtSequenceItem(
                    item_id=CrdtId(0, 12),
                    left_id=CrdtId(0, 0),
                    right_id=CrdtId(0, 0),
                    deleted_length=0,
                    value=CrdtId(0, 11),
                ),
            ),
        ]
        prev_id = CrdtId(0, 0)
        for idx, pts in enumerate(stroke_specs, start=1):
            cur_id = CrdtId(1, idx)
            blocks.append(
                ss.SceneLineItemBlock(
                    parent_id=CrdtId(0, 11),
                    item=ss.CrdtSequenceItem(
                        item_id=cur_id,
                        left_id=prev_id,
                        right_id=CrdtId(0, 0),
                        deleted_length=0,
                        value=si.Line(
                            color=si.PenColor.BLACK,
                            tool=si.Pen.BALLPOINT_2,
                            points=[
                                si.Point(x=float(px), y=float(py), speed=10, direction=0, width=10, pressure=128)
                                for px, py in pts
                            ],
                            thickness_scale=1.5,
                            starting_length=0.0,
                        ),
                    ),
                )
            )
            prev_id = cur_id
        buf = io.BytesIO()
        ss.write_blocks(buf, blocks)
        return buf.getvalue()

    @staticmethod
    def _has_dark_ink(png_bytes: bytes, *, y_frac_start: float = 0.0, y_frac_end: float = 1.0) -> bool:
        from PIL import Image

        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        y0 = max(0, int(img.height * y_frac_start))
        y1 = min(img.height, max(y0 + 1, int(img.height * y_frac_end)))
        raw = img.crop((0, y0, img.width, y1)).tobytes()
        for i in range(0, len(raw), 3):
            if raw[i] < 120 and raw[i + 1] < 120 and raw[i + 2] < 120:
                return True
        return False

    def test_scrolled_notebook_read_export_sync_and_single_screen_parity(self) -> None:
        """Scrolled notebook pages render & transcribe every screen across read/annotations/export/sync,
        while ordinary one-screen pages stay identical to before."""
        from PIL import Image
        import pymupdf
        from rm_parser import page_vertical_extent, plan_page_slices, render_page_slices
        from sync_engine import _dedupe_overlap_text

        # 1. Ordinary 1-screen notebook page (ink ends at y=1600 <= 2160)
        one_screen_rm = self._build_synthetic_rm([
            [(-400, 300), (400, 300)],
            [(-400, 1600), (400, 1600)],
        ])
        parsed_one = parse_rm_bytes(one_screen_rm, device_model="paper_pro")
        ext_one, slices_one = render_page_slices(parsed_one, device_model="paper_pro", target_width=1000)
        self.assertFalse(ext_one.scrolled)
        self.assertEqual(ext_one.screens, 1)
        self.assertEqual(ext_one.content_height, 2160)
        self.assertEqual(len(slices_one), 1)
        self.assertEqual((slices_one[0].width, slices_one[0].height), (1000, 1333))
        self.assertEqual(
            slices_one[0].png_bytes,
            render_page_png(parsed_one, device_model="paper_pro", target_width=1000),
        )

        # 2. Four-screen scrolled notebook page (strokes down to y=6420 with natural paragraph gaps)
        long_strokes: list[list[tuple[float, float]]] = []
        for y in (
            200, 400, 600, 900, 1200, 1500, 1780,  # screen 1 (gap 1780..1980)
            1980, 2250, 2550, 2900, 3200, 3500,    # screen 2 (gap 3500..3740)
            3740, 4100, 4500, 4900, 5300, 5600,    # screen 3 (gap 5600..5820)
            5820, 6100, 6420,                      # screen 4
        ):
            long_strokes.append([(-500, y), (500, y + 18)])
        long_rm = self._build_synthetic_rm(long_strokes)
        parsed_long = parse_rm_bytes(long_rm, device_model="paper_pro")

        ext_long, slices_long = render_page_slices(
            parsed_long, device_model="paper_pro", target_width=1000, vertical_scroll=6897.0
        )
        self.assertTrue(ext_long.scrolled)
        self.assertEqual(ext_long.screens, 4)
        self.assertGreaterEqual(ext_long.content_height, 6480)
        self.assertEqual(len(slices_long), 4)
        self.assertTrue(all(not sl.overlap_top for sl in slices_long))
        # Every slice contains dark ink and covers the entire page from y=0 to content_height
        self.assertEqual(slices_long[0].y_start, 0.0)
        self.assertEqual(slices_long[-1].y_end, float(ext_long.content_height))
        for sl in slices_long:
            self.assertEqual(sl.width, 1000)
            self.assertLessEqual(sl.height, 1500)
            self.assertTrue(sl.has_writing)
            self.assertTrue(self._has_dark_ink(sl.png_bytes))

        # Full tall render_page_png also covers the bottom ink without clipping
        tall_png = render_page_png(parsed_long, device_model="paper_pro", target_width=1000, vertical_scroll=6897.0)
        tall_img = Image.open(io.BytesIO(tall_png))
        self.assertEqual(tall_img.width, 1000)
        self.assertGreater(tall_img.height, 3900)
        self.assertTrue(self._has_dark_ink(tall_png, y_frac_start=0.88, y_frac_end=1.0))

        # 3. Overlap fallback when a continuous vertical stroke spans the entire cut window
        tall_diagram_rm = self._build_synthetic_rm([
            [(-400, 200), (400, 220)],
            [(0, 1200), (0, 2800)],  # continuous vertical line through [0.7*2160, 2160]
            [(-400, 3400), (400, 3420)],
        ])
        parsed_diag = parse_rm_bytes(tall_diagram_rm, device_model="paper_pro")
        _dext, diag_slices = plan_page_slices(parsed_diag, device_model="paper_pro")
        self.assertGreaterEqual(len(diag_slices), 2)
        self.assertTrue(diag_slices[1].overlap_top)
        self.assertLess(diag_slices[1].y_start, diag_slices[0].y_end)
        self.assertEqual(
            _dedupe_overlap_text("Line A\nLine B\nLine C", "Line B\nLine C\nLine D"),
            "Line D",
        )

        # 4. End-to-end SyncEngine: read, annotations, export (png/pdf/markdown), and vault sync
        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        try:
            cfg = self._make_config(mock_cloud_url=cloud_url)
            cloud = RemarkableCloudClient(cfg)
            cloud.register_device(mock_cloud.valid_code)

            nb_id = "nb-scrolled-0001"
            p1_id = "pg-scrolled-0001"
            p2_id = "pg-normal-0002"
            meta = {
                "deleted": False,
                "lastModified": "1796605148093",
                "metadatamodified": False,
                "modified": False,
                "parent": "",
                "pinned": False,
                "synced": True,
                "type": "DocumentType",
                "version": 1,
                "visibleName": "Long Essay",
            }
            content = {
                "fileType": "notebook",
                "formatVersion": 2,
                "orientation": "portrait",
                "pageCount": 2,
                "tags": [{"name": "loam", "timestamp": 1796605148000}],
                "pageTags": [],
                "cPages": {
                    "lastOpened": {"timestamp": "1:1", "value": p1_id},
                    "original": {"timestamp": "0:0", "value": -1},
                    "pages": [
                        {
                            "id": p1_id,
                            "idx": {"timestamp": "1:1", "value": "ba"},
                            "verticalScroll": {"timestamp": "1:2", "value": 6897},
                        },
                        {
                            "id": p2_id,
                            "idx": {"timestamp": "1:2", "value": "bb"},
                            "verticalScroll": {"timestamp": "1:2", "value": 2160},
                        },
                    ],
                },
            }
            rec = DocRecord(doc_id=nb_id, hash="", size=0, files=[])
            for name, raw in (
                (f"{nb_id}.metadata", json.dumps(meta).encode("utf-8")),
                (f"{nb_id}.content", json.dumps(content).encode("utf-8")),
                (f"{nb_id}/{p1_id}.rm", long_rm),
                (f"{nb_id}/{p2_id}.rm", one_screen_rm),
            ):
                h = sha256_hex(raw)
                mock_cloud.blobs[h] = raw
                rec.files.append(FileEntry(hash=h, entry_type="0", name=name, subfiles=0, size=len(raw)))
            mock_cloud.seed_doc(rec)

            # Also verify scrolled inserted page inside a PDF & normal PDF verticalScroll non-regression
            pdf_doc = pymupdf.open()
            pg = pdf_doc.new_page(width=612, height=792)  # US Letter (~2497 rm units tall)
            pg.insert_text((72, 72), "Sample PDF page")
            pdf_bytes = pdf_doc.tobytes()
            pdf_doc.close()

            pdf_id = "pdf-with-scrolled-ins"
            pdf_p1 = "pdf-pg-1"
            pdf_ins = "pdf-ins-1"
            pdf_meta = {**meta, "visibleName": "Paper With Notes"}
            pdf_content = {
                "fileType": "pdf",
                "formatVersion": 2,
                "orientation": "portrait",
                "pageCount": 2,
                "tags": [],
                "pageTags": [],
                "cPages": {
                    "lastOpened": {"timestamp": "1:1", "value": pdf_p1},
                    "original": {"timestamp": "0:0", "value": 1},
                    "pages": [
                        {
                            "id": pdf_p1,
                            "idx": {"timestamp": "1:1", "value": "ba"},
                            "redir": {"timestamp": "1:1", "value": 0},
                            "verticalScroll": {"timestamp": "1:2", "value": 2497.5},
                        },
                        {
                            "id": pdf_ins,
                            "idx": {"timestamp": "1:2", "value": "bb"},
                            "verticalScroll": {"timestamp": "1:3", "value": 6897},
                        },
                    ],
                },
            }
            pdf_rec = DocRecord(doc_id=pdf_id, hash="", size=0, files=[])
            for name, raw in (
                (f"{pdf_id}.metadata", json.dumps(pdf_meta).encode("utf-8")),
                (f"{pdf_id}.content", json.dumps(pdf_content).encode("utf-8")),
                (f"{pdf_id}.pdf", pdf_bytes),
                (f"{pdf_id}/{pdf_ins}.rm", long_rm),
            ):
                h = sha256_hex(raw)
                mock_cloud.blobs[h] = raw
                pdf_rec.files.append(FileEntry(hash=h, entry_type="0", name=name, subfiles=0, size=len(raw)))
            mock_cloud.seed_doc(pdf_rec)

            slice_counter = {"n": 0}

            def fake_vision(png: bytes, _ctx: str) -> dict[str, Any]:
                slice_counter["n"] += 1
                idx = slice_counter["n"]
                return {
                    "transcription": f"Section {idx} handwritten paragraph.",
                    "confident": idx != 3,
                    "needs_review": idx == 3,
                    "uncertain_words": ["paragraph"] if idx == 3 else [],
                }

            vision = VisionTranscriber(cfg, transcribe_fn=fake_vision)
            eng = SyncEngine(cfg, cloud=cloud, vision=vision)

            # 4a. remarkable_read on 2-page notebook (page 1 scrolled 4 screens, page 2 ordinary 1 screen)
            rd = eng.agent_read_document(nb_id, pages="1-2", include_images=True, transcribe=True)
            self.assertEqual(len(rd["pages"]), 2)
            p1_out, p2_out = rd["pages"]

            self.assertEqual(p1_out["screens"], 4)
            self.assertTrue(p1_out.get("scrolled"))
            self.assertEqual(p1_out["vertical_scroll"], 6897.0)
            self.assertEqual(len(p1_out["image_paths"]), 4)
            self.assertEqual(p1_out["image_path"], p1_out["image_paths"][0])
            for sp in p1_out["image_paths"]:
                self.assertTrue(Path(sp).is_file())
            self.assertTrue(self._has_dark_ink(Path(p1_out["image_paths"][-1]).read_bytes()))
            p1_tr = p1_out["handwriting"][0]["transcription"]
            for sec in ("Section 1", "Section 2", "Section 3", "Section 4"):
                self.assertIn(sec, p1_tr)
            self.assertTrue(p1_out["handwriting"][0]["needs_review"])
            self.assertEqual(p1_out["handwriting"][0]["screens"], 4)

            # Page 2: ordinary 1-screen page stays identical
            self.assertEqual(p2_out["screens"], 1)
            self.assertNotIn("scrolled", p2_out)
            self.assertEqual(len(p2_out["image_paths"]), 1)
            self.assertIn("p2_", Path(p2_out["image_path"]).name)
            self.assertNotIn("_s01_", Path(p2_out["image_path"]).name)
            self.assertIn("Section 5", p2_out["handwriting"][0]["transcription"])

            # 4b. remarkable_annotations covers all 4 screens
            ann = eng.agent_annotations(nb_id, transcribe=True, include_images=True)
            hw_items = [a for a in ann["annotations"] if a["kind"] == "handwriting_page"]
            self.assertEqual(len(hw_items), 2)
            self.assertEqual(hw_items[0]["screens"], 4)
            self.assertTrue(hw_items[0].get("scrolled"))
            self.assertEqual(len(hw_items[0]["image_paths"]), 4)
            for sec in ("Section 1", "Section 2", "Section 3", "Section 4"):
                self.assertIn(sec, hw_items[0]["transcription"])
            self.assertEqual(hw_items[1]["screens"], 1)

            # 4c. remarkable_export format=png -> 4 slices for p1, 1 plain file for p2
            ex_png = eng.agent_export(nb_id, fmt="png", pages="1-2", output_path="Exports/long_pngs")
            self.assertEqual(ex_png["page_screens"], {"1": 4, "2": 1})
            self.assertEqual(len(ex_png["files"]), 5)
            basenames = [Path(f).name for f in ex_png["files"]]
            self.assertEqual(
                basenames,
                [
                    "Long Essay_p001_s01.png",
                    "Long Essay_p001_s02.png",
                    "Long Essay_p001_s03.png",
                    "Long Essay_p001_s04.png",
                    "Long Essay_p002.png",
                ],
            )
            self.assertTrue(self._has_dark_ink(Path(ex_png["files"][3]).read_bytes()))

            # 4d. remarkable_export format=pdf -> tall continuous page 1 + normal page 2
            ex_pdf = eng.agent_export(nb_id, fmt="pdf", pages="1-2", output_path="Exports/long.pdf")
            self.assertEqual(ex_pdf["page_count"], 2)
            self.assertEqual(ex_pdf["page_screens"], {"1": 4, "2": 1})
            out_pdf = pymupdf.open(ex_pdf["path"])
            try:
                self.assertEqual(len(out_pdf), 2)
                r1, r2 = out_pdf[0].rect, out_pdf[1].rect
                self.assertGreater(r1.height, r2.height * 2.8)
                self.assertAlmostEqual(r1.width, r2.width, delta=1.0)
                pix1 = out_pdf[0].get_pixmap(dpi=150, alpha=False)
                p1_img = Image.frombytes("RGB", (pix1.width, pix1.height), pix1.samples)
                p1_buf = io.BytesIO()
                p1_img.save(p1_buf, format="PNG")
                self.assertTrue(self._has_dark_ink(p1_buf.getvalue(), y_frac_start=0.88, y_frac_end=1.0))
            finally:
                out_pdf.close()

            # 4e. remarkable_export format=markdown AND automatic vault sync
            ex_md = eng.agent_export(nb_id, fmt="markdown", output_path="Exports/long.md", transcribe=True)
            md_text = ex_md["markdown"]
            self.assertIn("*Scrolled page · 4 screens*", md_text)
            for k in range(1, 5):
                self.assertIn(f"![Page 1 ({k}/4)]", md_text)
            self.assertIn("![Page 2]", md_text)
            for sec in ("Section 1", "Section 2", "Section 3", "Section 4", "Section 5"):
                self.assertIn(sec, md_text)

            sync_out = eng.sync_single_doc_to_vault(nb_id)
            vault_note = (cfg.vault_root / sync_out["path"]).read_text(encoding="utf-8")
            self.assertIn("*Scrolled page · 4 screens*", vault_note)
            self.assertIn("Section 4 handwritten paragraph.", vault_note)

            # 4f. PDF with normal verticalScroll (~2497) stays 1 screen; scrolled inserted page gets 4 screens
            rd_pdf = eng.agent_read_document(pdf_id, pages="1-2", include_images=True, transcribe=True)
            self.assertEqual(rd_pdf["pages"][0]["screens"], 1)
            self.assertNotIn("scrolled", rd_pdf["pages"][0])
            self.assertEqual(rd_pdf["pages"][1]["screens"], 4)
            self.assertTrue(rd_pdf["pages"][1].get("scrolled"))
            self.assertEqual(len(rd_pdf["pages"][1]["image_paths"]), 4)
            ins_tr = rd_pdf["pages"][1]["handwriting"][0]["transcription"]
            for sec in ("Section 6", "Section 7", "Section 8", "Section 9"):
                self.assertIn(sec, ins_tr)

            # 4g. Managed doc pull (Commonplace path): inserted page gets tall ink_image + full 4-screen transcription
            eng.cloud.mirror(force=True)
            doc_obj = eng.cloud.cached_tree.docs[pdf_id]
            mrec: dict[str, Any] = {"external_id": "paper-1", "doc_id": pdf_id, "device_model": "paper_pro"}
            eng._pull_managed_doc("alpha:paper-1", mrec, doc_obj, hash_changed=True)
            ins_anns = [a for a in mrec.get("annotations") or [] if a["kind"] == "inserted_page"]
            self.assertEqual(len(ins_anns), 1)
            for sec in ("Section 6", "Section 7", "Section 8", "Section 9"):
                self.assertIn(sec, ins_anns[0]["transcription"])
            ink_file = cfg.vault_root / ins_anns[0]["ink_image"]
            self.assertTrue(ink_file.is_file())
            with Image.open(ink_file) as ink_img:
                self.assertGreater(ink_img.height, 3900)
            self.assertTrue(self._has_dark_ink(ink_file.read_bytes(), y_frac_start=0.88, y_frac_end=1.0))
        finally:
            mock_cloud.stop()

    def test_push_managed_doc_place_clears_stale_place_and_tracks_tablet_page(self) -> None:
        """push_managed_doc_place clears rec['place'], exposes tablet_page, ignores echo_of_push,
        records genuine subsequent tablet moves, and reconciles pre-existing stale places on reload."""
        import pymupdf

        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        try:
            cfg = self._make_config(mock_cloud_url=cloud_url)
            cloud = RemarkableCloudClient(cfg)
            cloud.register_device(mock_cloud.valid_code)
            eng = SyncEngine(cfg, cloud=cloud, vision=VisionTranscriber(cfg))

            # Build a 5-page PDF and upload as a managed doc
            pdf_doc = pymupdf.open()
            for idx in range(1, 6):
                pg = pdf_doc.new_page(width=400, height=600)
                pg.insert_text((40, 60), f"Page {idx} opening paragraph text.")
            pdf_bytes = pdf_doc.tobytes()
            pdf_doc.close()

            doc_id = cloud.upload_document(
                pdf_bytes, name="Pull Lifecycle Test", file_type="pdf", parent_id="", page_count=5
            ).doc_id
            eng.mark_agent_created(doc_id)

            page_map_path = cfg.private_dir / "test_pull_lifecycle.map.json"
            page_map = {
                "para_to_page": {f"p{i}": i for i in range(1, 6)},
                "pages": {
                    str(i): [{"para_id": f"p{i}", "first_line": f"Page {i} opening paragraph text."}]
                    for i in range(1, 6)
                },
            }
            page_map_path.write_text(json.dumps(page_map), encoding="utf-8")

            key = "reading:book-lifecycle"
            eng._state.setdefault("managed_docs", {})[key] = {
                "key": key,
                "consumer": "reading",
                "external_id": "book-lifecycle",
                "doc_id": doc_id,
                "title": "Pull Lifecycle Test",
                "filename": "pull.pdf",
                "format": "pdf",
                "folder": "Loam",
                "finished_folder": "Loam/Finished",
                "device_model": "paper_pro",
                "uploaded_at": "2026-12-01T00:00:00Z",
                "last_synced_at": "2026-12-01T00:00:00Z",
                "last_doc_hash": "",
                "last_rm_page": 1,
                "last_rm_place_ts": "2026-12-01T00:00:00Z",
                "place": None,
                "last_pushed_at": None,
                "last_pushed_page": None,
                "on_device": True,
                "removed_on_device": False,
                "in_finished": False,
                "marked_finished": False,
                "fallback_page": None,
                "state": "synced",
                "state_updated_at": "2026-12-01T00:00:00Z",
                "page_map_path": str(page_map_path),
                "anchor_cache_path": None,
                "revision": 1,
                "annotations_revision": 0,
                "annotations_hash": "",
                "annotations": [],
            }
            eng._save_state()

            # 1. Tablet moves to page 2 -> sync_all records rec["place"] at page 2 and tablet_page == 2
            cloud.set_reading_place(doc_id, pdf_page=2)
            eng.run_sync(force=True)
            rec = eng._state["managed_docs"][key]
            self.assertIsNotNone(rec["place"])
            self.assertEqual(rec["place"]["page"], 2)
            pub = eng._public_managed_doc(rec, include_annotations=False)
            self.assertEqual(pub["tablet_page"], 2)
            self.assertEqual(pub["place"]["page"], 2)

            # 2. Phone pushes page 4 in write mode -> clears rec["place"], sets tablet_page == 4
            push_res = eng.push_managed_doc_place(
                "reading",
                "book-lifecycle",
                para_id="p4",
                updated_at="2099-01-01T00:00:00Z",
            )
            self.assertTrue(push_res["ok"])
            self.assertEqual(push_res["mode"], "write")
            self.assertEqual(push_res["page"], 4)
            self.assertEqual(push_res["tablet_page"], 4)
            rec = eng._state["managed_docs"][key]
            self.assertIsNone(rec["place"])
            self.assertEqual(rec["last_pushed_page"], 4)
            pub = eng._public_managed_doc(rec, include_annotations=False)
            self.assertIsNone(pub["place"])
            self.assertEqual(pub["tablet_page"], 4)

            # 3. Subsequent poll while tablet is on pushed page 4 -> echo_of_push, does NOT re-create rec["place"]
            eng.run_sync(force=True)
            rec = eng._state["managed_docs"][key]
            self.assertIsNone(rec["place"])
            self.assertEqual(rec["last_pushed_page"], 4)
            self.assertEqual(eng._public_managed_doc(rec, include_annotations=False)["tablet_page"], 4)

            # 4. Real move on tablet to page 5 -> creates a fresh rec["place"] at page 5 and clears last_pushed_page
            cloud.set_reading_place(doc_id, pdf_page=5)
            eng.run_sync(force=True)
            rec = eng._state["managed_docs"][key]
            self.assertIsNotNone(rec["place"])
            self.assertEqual(rec["place"]["page"], 5)
            self.assertEqual(rec["place"]["para_id"], "p5")
            self.assertIsNone(rec["last_pushed_page"])
            self.assertEqual(eng._public_managed_doc(rec, include_annotations=False)["tablet_page"], 5)

            # 5. Fallback-mode push also clears rec["place"] while preserving tablet_page as last_rm_page
            cfg.set_setting("place_mode", "fallback")
            fb_res = eng.push_managed_doc_place(
                "reading",
                "book-lifecycle",
                para_id="p3",
                updated_at="2099-01-02T00:00:00Z",
            )
            self.assertTrue(fb_res["ok"])
            self.assertEqual(fb_res["mode"], "fallback")
            self.assertEqual(fb_res["fallback_page"], 3)
            rec = eng._state["managed_docs"][key]
            self.assertIsNone(rec["place"])
            self.assertEqual(eng._public_managed_doc(rec, include_annotations=False)["tablet_page"], 5)

            # 6. Reload reconciles pre-existing stale rec["place"] superseded by last_pushed_at
            cfg.set_setting("place_mode", "write")
            eng._state["managed_docs"][key].update({
                "fallback_page": None,
                "last_rm_page": 2,
                "last_rm_place_ts": "2026-12-06T18:51:36Z",
                "place": {"page": 2, "para_id": "p2", "first_line": "Old", "at": "2026-12-06T18:51:36Z"},
                "last_pushed_at": "2026-12-07T17:05:57Z",
                "last_pushed_page": 4,
            })
            eng._save_state()
            eng2 = SyncEngine(cfg, cloud=cloud, vision=VisionTranscriber(cfg))
            rec2 = eng2._state["managed_docs"][key]
            self.assertIsNone(rec2["place"])
            self.assertEqual(eng2._public_managed_doc(rec2, include_annotations=False)["tablet_page"], 4)
        finally:
            mock_cloud.stop()

    def test_vision_retries_transient_error_and_caches_only_success(self) -> None:
        cfg = self._make_config()
        calls = {"n": 0}

        def flaky(_png: bytes, _ctx: str) -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("The read operation timed out")
            if calls["n"] == 2:
                return {"transcription": "", "confident": True}
            return {"transcription": "Handwritten note recovered", "confident": True}

        vt = VisionTranscriber(cfg, transcribe_fn=flaky, max_retries=2, retry_delay=0.0)
        res = vt.transcribe(b"fake-png-1", kind="inserted_page")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(res["transcription"], "Handwritten note recovered")
        self.assertIsNone(res.get("error"))
        # Second call hits cache
        res2 = vt.transcribe(b"fake-png-1", kind="inserted_page")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(res2["transcription"], "Handwritten note recovered")

    def test_vision_exhausted_retries_returns_error_and_does_not_cache(self) -> None:
        cfg = self._make_config()
        calls = {"n": 0}

        def always_timeout(_png: bytes, _ctx: str) -> dict[str, Any]:
            calls["n"] += 1
            raise TimeoutError("The read operation timed out")

        vt = VisionTranscriber(cfg, transcribe_fn=always_timeout, max_retries=2, retry_delay=0.0)
        res = vt.transcribe(b"fake-png-2", kind="inserted_page")
        self.assertEqual(calls["n"], 3)
        self.assertIsNone(res["transcription"])
        self.assertTrue(res["needs_review"])
        self.assertIn("timed out", res["error"])
        # Not cached: a subsequent call retries again
        res2 = vt.transcribe(b"fake-png-2", kind="inserted_page")
        self.assertEqual(calls["n"], 6)
        self.assertIn("timed out", res2["error"])

    def test_vision_empty_response_exhausted_reports_error_and_ignores_poisoned_cache(self) -> None:
        cfg = self._make_config()
        # Pre-seed a poisoned cache entry with error
        img = b"fake-png-3"
        img_hash = hashlib.sha256(img).hexdigest()[:24]
        ctx_hash = hashlib.sha256(b"").hexdigest()[:12]
        key = f"inserted_page:{img_hash}:{ctx_hash}"
        cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        cfg.transcriptions_path.write_text(
            json.dumps({key: {"transcription": None, "needs_review": True, "error": "old timeout"}}),
            encoding="utf-8",
        )

        calls = {"n": 0}

        def always_empty(_png: bytes, _ctx: str) -> dict[str, Any]:
            calls["n"] += 1
            return {"transcription": "", "confident": True}

        vt = VisionTranscriber(cfg, transcribe_fn=always_empty, max_retries=1, retry_delay=0.0)
        res = vt.transcribe(img, kind="inserted_page")
        self.assertEqual(calls["n"], 2)
        self.assertIsNone(res["transcription"])
        self.assertTrue(res["needs_review"])
        self.assertIn("empty", res["error"].lower())

    def test_read_document_and_vault_markdown_surface_transcription_error(self) -> None:
        mock_cloud = MockRemarkableCloud()
        cloud_url = mock_cloud.start()
        try:
            cfg = self._make_config(mock_cloud_url=cloud_url)
            cloud = RemarkableCloudClient(cfg)
            cloud.register_device("pair1234")

            nb_id = str(uuid.uuid4())
            p1 = str(uuid.uuid4())
            p_meta = make_document_metadata("Error Test Notebook", parent="", doc_type="DocumentType")
            p_content = make_document_content("notebook", page_count=1)
            p_content["pages"] = [p1]
            p_rec = DocRecord(doc_id=nb_id, metadata=p_meta, content=p_content)
            for fn, b in [
                (f"{nb_id}.metadata", encode_json_bytes(p_meta)),
                (f"{nb_id}.content", encode_json_bytes(p_content)),
                (f"{nb_id}/{p1}.rm", b"dummy-rm"),
            ]:
                h = sha256_hex(b)
                mock_cloud.blobs[h] = b
                p_rec.files.append(FileEntry(h, "0", fn, 0, len(b)))
            mock_cloud.seed_doc(p_rec)

            def fail_vision(_png: bytes, _ctx: str) -> dict[str, Any]:
                raise TimeoutError("The read operation timed out")

            vt = VisionTranscriber(cfg, transcribe_fn=fail_vision, max_retries=1, retry_delay=0.0)
            eng = SyncEngine(cfg, cloud=cloud, vision=vt)

            from unittest import mock
            from rm_parser import ParsedRmPage, StrokeItem
            import sync_engine as se_mod

            fake_page = ParsedRmPage(
                canvas_width=1404,
                canvas_height=1872,
                detected_model="rm2",
                highlights=[],
                highlighter_strokes=[],
                stroke_groups=[],
                typed_text="",
                writing_strokes=[
                    StrokeItem(
                        tool=2,
                        color=0,
                        color_rgba=(0, 0, 0, 255),
                        thickness_scale=2.0,
                        points=[(200.0, 200.0, 2.0), (400.0, 200.0, 2.0)],
                        bbox=(200.0, 200.0, 400.0, 200.0),
                        is_highlighter=False,
                        raw_points=[(-100.0, 200.0, 2.0), (100.0, 200.0, 2.0)],
                    )
                ]
            )
            with mock.patch.object(se_mod, "parse_rm_bytes", return_value=fake_page):
                read_res = eng.agent_read_document(nb_id, pages="1", transcribe=True)
                self.assertEqual(len(read_res["pages"]), 1)
                hw = read_res["pages"][0]["handwriting"]
                self.assertEqual(len(hw), 1)
                self.assertIsNone(hw[0]["transcription"])
                self.assertTrue(hw[0]["needs_review"])
                self.assertIn("timed out", hw[0].get("transcription_error", ""))

                doc = cloud.cached_tree.docs[nb_id]
                md = eng._render_document_markdown(doc, note_dir=cfg.notebooks_dir, transcribe=True, save_ink=False)
                self.assertIn("*[Transcription failed:", md)
                self.assertIn("timed out", md)
        finally:
            mock_cloud.stop()

    def test_epub_css_border_reset_and_typesetter_layout_fixes(self) -> None:
        """CSS resets (`border: 0`, `none`, `currentColor none 0`, etc.) must not flag prose as callout boxes;
        `display: block` heading spans must stack cleanly; co-authors on title page must not split with 1fr/extra rule."""
        import zipfile
        from config import spec_for_model
        from epub_xhtml import EpubRichSource, _border_val_is_visible, _css_has_visible_border, build_epub_anchor_map
        from typesetter import _short_header, generate_typst_source

        # Unit-level CSS border visibility checks
        for non_vis in (
            "",
            "0",
            "0px",
            "0em solid #000",
            "none",
            "hidden",
            "medium",
            "currentColor none 0",
            "currentColor none medium",
            "currentColor solid 0",
            "1px solid transparent",
        ):
            self.assertFalse(_border_val_is_visible(non_vis), f"Expected non-visible border for {non_vis!r}")

        for vis in (
            "1px solid #000",
            "thin solid",
            "2px dashed black",
            "3px double #505050",
            "solid 1px",
            "currentColor solid 1px",
            "dotted 0.01em",
        ):
            self.assertTrue(_border_val_is_visible(vis), f"Expected visible border for {vis!r}")

        self.assertFalse(_css_has_visible_border({"border": "0", "border-top": "none"}))
        self.assertFalse(_css_has_visible_border({"border": "1px solid #000", "border-style": "none"}))
        self.assertFalse(_css_has_visible_border({"border": "1px solid #000", "border-width": "0px"}))
        self.assertTrue(_css_has_visible_border({"border-style": "solid", "border-width": "1px"}))
        self.assertTrue(_css_has_visible_border({"border": "0", "border-top": "1px solid #999"}))

        # Word-boundary running header truncation
        hdr = _short_header("Chapter 1: How We Should Decide: Rational Choice Theory", 36)
        self.assertTrue(hdr.endswith("…"))
        self.assertFalse(hdr.endswith(":…"))
        self.assertNotIn("Ratio…", hdr)

        # Build a miniature EPUB exercising reset CSS, real callout box, co-authors, halftitle,
        # display:block chapter heading spans, hanging-indent blockquote, and footnote divider + fnnote.
        with tempfile.TemporaryDirectory() as td_str:
            epub_path = Path(td_str) / "reset_test.epub"
            css_text = """
        html, body, section, p, h1, blockquote, div { margin: 0; padding: 0; border: 0; }
        .reset-shorthand { border: currentColor none 0; border-top: currentColor solid 0; }
        .real-callout { border: 1px solid #999; padding: 0.5em; }
        .h1ch { font-weight: bold; text-align: center; }
        .chnum { display: block; font-weight: normal; font-size: 0.8em; }
        .chtitle { display: block; }
        .chsubtit { display: block; font-weight: normal; font-size: 0.75em; }
        .h1htp { text-align: center; }
        .author { text-align: center; }
        .block-hang { margin-left: 1.5em; text-indent: -1.5em; }
        .line { border-bottom: solid #000 0.1em; width: 30%; }
        .fnnote { font-size: 0.9em; }
        """
            opf = """<?xml version="1.0" encoding="utf-8"?>
        <package xmlns="http://www.idpf.org/2007/opf" version="3.0">
          <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
            <dc:title>Test Book</dc:title>
            <dc:creator>Author One</dc:creator>
            <dc:creator>Author Two</dc:creator>
            <dc:language>en</dc:language>
          </metadata>
          <manifest>
            <item id="css" href="style.css" media-type="text/css"/>
            <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
            <item id="ht" href="halftitle01.xhtml" media-type="application/xhtml+xml"/>
            <item id="tp" href="title.xhtml" media-type="application/xhtml+xml"/>
            <item id="ch1" href="ch01.xhtml" media-type="application/xhtml+xml"/>
          </manifest>
          <spine>
            <itemref idref="ht"/>
            <itemref idref="tp"/>
            <itemref idref="ch1"/>
          </spine>
        </package>"""
            nav = """<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
        <nav epub:type="toc"><ol>
          <li><a href="title.xhtml">Title Page</a></li>
          <li><a href="ch01.xhtml">Chapter 1: How We Should Decide: Rational Choice Theory</a></li>
        </ol></nav></body></html>"""
            ht = """<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/></head>
        <body><h1 class="h1htp">Test Book</h1></body></html>"""
            tp = """<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/></head>
        <body>
          <h1 class="h1tp">Test Book</h1>
          <p class="subtitle">A Subtitle</p>
          <p class="author">Author One</p>
          <p class="author">Author Two</p>
        </body></html>"""
            ch1 = """<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/></head>
        <body><section>
          <h1 class="h1ch" id="ch01"><span class="chnum">Chapter 1</span> <span class="chtitle">How We <i>Should</i> Decide</span> <span class="chsubtit">Rational Choice Theory</span></h1>
          <p class="indent">Ordinary prose paragraph under CSS reset.</p>
          <p class="reset-shorthand">Another prose paragraph with zero shorthand border.</p>
          <div class="real-callout"><p>Genuine callout box paragraph.</p></div>
          <blockquote><p class="block-hang">Gamble A. Win ten dollars.</p></blockquote>
          <p class="line"></p>
          <p class="fnnote">1. Sample footnote text.</p>
        </section></body></html>"""

            with zipfile.ZipFile(epub_path, "w") as zf:
                zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
                zf.writestr("OEBPS/content.opf", opf)
                zf.writestr("OEBPS/style.css", css_text)
                zf.writestr("OEBPS/nav.xhtml", nav)
                zf.writestr("OEBPS/halftitle01.xhtml", ht)
                zf.writestr("OEBPS/title.xhtml", tp)
                zf.writestr("OEBPS/ch01.xhtml", ch1)

            with EpubRichSource(epub_path) as src:
                blks, _, _ = src.extract_chapter_blocks("OEBPS/ch01.xhtml")
                by_txt = {b.match_text: b for b in blks if b.match_text}
                self.assertFalse(by_txt["Ordinary prose paragraph under CSS reset."].in_box)
                self.assertFalse(by_txt["Another prose paragraph with zero shorthand border."].in_box)
                self.assertTrue(by_txt["Genuine callout box paragraph."].in_box)
                self.assertTrue(by_txt["1. Sample footnote text."].is_footnote)
                self.assertTrue(any(b.kind == "break" and b.ornament_text == "rule" for b in blks))

            bmap = build_epub_anchor_map(epub_path)
            typ = generate_typst_source(bmap, spec_for_model("paper_pro"), title="Test Book", epub_path=epub_path)
            # Co-authors: Author One and Author Two share one divider rule and only one #v(1fr) after Author Two
            idx_a1 = typ.index("Author One")
            idx_a2 = typ.index("Author Two")
            between_authors = typ[idx_a1:idx_a2]
            self.assertNotIn("#v(1fr)", between_authors)
            self.assertNotIn("#line(", between_authors)
            # Structured heading: Chapter 1 in smallcaps, How We Should Decide with italic Should, Rational Choice Theory subtitle
            self.assertIn("#smallcaps(all: true)[Chapter 1]", typ)
            self.assertIn('#text(style: "italic")[Should]', typ)
            self.assertIn("Rational Choice Theory", typ)
            # Blockquote hanging indent + footnote divider rule
            self.assertIn("hanging-indent: 1.4em", typ)
            self.assertIn("length: 24%", typ)

    def test_link_tagging_crash_is_retried_keeping_links(self) -> None:
        """Typst's link crash is worked round, links last to go; other errors still surface."""
        from unittest import mock
        import typesetter as ts

        bug = "Typst compile failed (1): error: internal error: expected link ancestor in logical tree"
        src = "#set text(hyphenate: true)\nBODY"

        def run(backend: str, *errors: str) -> tuple[list[tuple[str, bool]], str]:
            seen: list[tuple[str, bool]] = []
            with tempfile.TemporaryDirectory() as d:
                typ = Path(d) / "book.typ"
                typ.write_text(src, encoding="utf-8")

                def fake(cmd, *, stage, timeout=0):
                    seen.append((typ.read_text(encoding="utf-8"), "--no-pdf-tags" in cmd))
                    if len(seen) <= len(errors):
                        raise RuntimeError(errors[len(seen) - 1])

                with mock.patch.object(ts, "_run_typst", side_effect=fake):
                    try:
                        ts._compile_typst(["typst"], backend, typ, Path(d) / "o.pdf")
                        end = typ.read_text(encoding="utf-8")
                        self.assertEqual(end, seen[-1][0])
                    except RuntimeError as exc:
                        end = str(exc)
            return seen, end

        self.assertEqual(run("cli"), ([(src, False)], src))
        self.assertEqual(run("cli", bug), ([(src, False), (src, True)], src))
        plain = src.replace("true", "false")
        self.assertEqual(run("python", bug), ([(src, False), (plain, False)], plain))
        # An older Typst that doesn't know the flag still reaches the next way round
        self.assertEqual(run("cli", bug, "unexpected argument")[1], plain)
        self.assertEqual(run("cli", bug, bug, bug, bug)[1], bug)
        self.assertEqual(run("cli", "error: unknown variable"), ([(src, False)], "error: unknown variable"))


if __name__ == "__main__":
    unittest.main()
