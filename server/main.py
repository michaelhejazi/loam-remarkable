#!/usr/bin/env python3
"""reMarkable plugin HTTP server:
- Browser/Settings routes at `/x/remarkable/` (behind Loam's login + gateway CSRF check)
- Loopback peer plugin service `remarkable.sync` v2 at `/service/`
- Loopback agent API at `/agent/` for lightweight pure-stdlib MCP server and CLI
"""
from __future__ import annotations

import json
import re
import signal
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cloud_client import CloudError, NotPairedError
from config import CONNECT_URL, Config, DEVICE_SPECS, list_vault_folders
from content_schema import resolve_pages
from sync_engine import SyncEngine
from typesetter import TypesetOOMError, TypstMissingError

_MAX_ANCHOR_BODY = 64 * 1024 * 1024  # 64 MiB for multi-book anchor_map JSON over loopback


def _device_arg(raw: Any) -> str | None:
    """One tablet's id, or None for all of them."""
    val = str(raw or "").strip()
    if val and val not in DEVICE_SPECS:
        raise ValueError(f"Unknown tablet: {val}. Use one of {', '.join(DEVICE_SPECS)}.")
    return val or None


def create_app(
    config: Config | None = None,
    *,
    engine: SyncEngine | None = None,
) -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    cfg = config or Config()
    cfg.ensure_dirs()
    eng = engine or SyncEngine(cfg)

    bg_threads: set[threading.Thread] = set()
    bg_lock = threading.Lock()

    def _spawn_sync(*, force: bool = False, only_managed_key: str | None = None) -> bool:
        if eng._syncing:
            return False

        def _go() -> None:
            try:
                eng.run_sync(force=force, only_managed_key=only_managed_key)
            except Exception:
                traceback.print_exc()
            finally:
                with bg_lock:
                    bg_threads.discard(threading.current_thread())

        th = threading.Thread(target=_go, daemon=True)
        with bg_lock:
            bg_threads.add(th)
        th.start()
        return True

    def _ui_status() -> dict[str, Any]:
        st = eng.status()
        st["connect_url"] = CONNECT_URL
        st["models"] = {k: v.to_dict() for k, v in DEVICE_SPECS.items()}
        return st

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "loam-remarkable"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def end_headers(self) -> None:
            if self.close_connection and not any(
                b.lower().startswith(b"connection:") for b in getattr(self, "_headers_buffer", ())
            ):
                self.send_header("Connection", "close")
            super().end_headers()

        def _is_loopback_only(self) -> bool:
            return not self.headers.get("X-Forwarded-Prefix") and not self.headers.get("Origin")

        def _send_json(self, code: int, body: Any) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _read_json(self, max_bytes: int = 256 * 1024) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            length = int(raw_len)
            if length < 0 or length > max_bytes:
                raise ValueError("Request body is too large.")
            data = self.rfile.read(length) if length > 0 else b""
            if not data:
                return {}
            val = json.loads(data.decode("utf-8"))
            if not isinstance(val, dict):
                raise ValueError("Expected a JSON object.")
            return val

        def do_HEAD(self) -> None:
            self._handle("HEAD")

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def _handle(self, method: str) -> None:
            parsed = urlsplit(self.path)
            path = (parsed.path or "/").rstrip("/") or "/"
            query = parse_qs(parsed.query)
            q1 = lambda key, default="": (query.get(key) or [default])[0]

            try:
                if path in ("/up", "/health") and method in ("GET", "HEAD"):
                    return self._send_json(200, {"ok": True})

                # -------- Loopback peer service (`remarkable.sync` v2) --------
                if path == "/service" or path.startswith("/service/"):
                    if not self._is_loopback_only():
                        return self._send_json(403, {"ok": False, "error": "This service interface is loopback-only."})
                    rest = path[len("/service"):] or "/"
                    return self._handle_service(method, rest, q1)

                # -------- Loopback agent API (for MCP & CLI) --------
                if path.startswith("/agent/"):
                    if not self._is_loopback_only():
                        return self._send_json(403, {"ok": False, "error": "Agent routes are loopback-only."})
                    return self._handle_agent(method, path[len("/agent"):], q1)

                # -------- Settings Page & Folder Mirror UI routes (`/x/remarkable/...`) --------
                if path in ("/", "/status") and method == "GET":
                    return self._send_json(200, _ui_status())

                if path == "/folders" and method == "GET":
                    return self._send_json(200, {
                        "ok": True,
                        "current": cfg.folder_info(),
                        "folders": list_vault_folders(cfg.vault_root),
                    })

                if path == "/tree" and method == "GET":
                    refresh = q1("refresh") in ("1", "true", "yes")
                    return self._send_json(200, {"ok": True, **eng.folder_tree(refresh=refresh)})

                if path == "/pair" and method == "POST":
                    body = self._read_json()
                    code = str(body.get("code") or "").strip()
                    auth = eng.cloud.register_device(code)
                    _spawn_sync(force=True)
                    eng.notify_consumers("status_updated")
                    return self._send_json(200, {"ok": True, "auth": auth, "status": _ui_status()})

                if path == "/unpair" and method == "POST":
                    eng.cloud.unpair()
                    eng.notify_consumers("status_updated")
                    return self._send_json(200, {"ok": True, "status": _ui_status()})

                if path == "/settings" and method == "POST":
                    body = self._read_json()
                    values = body.get("values") if isinstance(body.get("values"), dict) else body
                    updated = cfg.settings_values()
                    for k, v in values.items():
                        if k == "values":
                            continue
                        updated = cfg.set_setting(str(k), str(v))
                    eng.notify_consumers("status_updated")
                    return self._send_json(200, {"ok": True, "values": updated, "status": _ui_status()})

                if path == "/sync" and method == "POST":
                    body = self._read_json()
                    force = bool(body.get("force", True))
                    if body.get("wait"):
                        res = eng.run_sync(force=force)
                        return self._send_json(200, {"ok": res.get("ok", True), "sync": res, "status": _ui_status()})
                    started = _spawn_sync(force=force)
                    return self._send_json(200, {"ok": True, "started": started, "status": _ui_status()})

                if path == "/tree/toggle" and method == "POST":
                    body = self._read_json()
                    tid = str(body.get("id") or "").strip()
                    kind = str(body.get("kind") or "item").strip()
                    sync_on = bool(body.get("sync"))
                    if not tid:
                        raise ValueError("Missing id.")
                    if kind not in ("folder", "item"):
                        raise ValueError("kind must be 'folder' or 'item'.")
                    tree = eng.toggle_sync_target(tid, kind, sync_on)
                    if sync_on and eng.cloud.is_paired():
                        _spawn_sync(force=True)
                    return self._send_json(200, {"ok": True, "tree": tree, "status": _ui_status()})

                if path == "/test-place" and method == "POST":
                    body = self._read_json()
                    res = eng.test_place_write(
                        str(body.get("action") or ""),
                        doc_ref=body.get("doc") or body.get("doc_id"),
                        page=body.get("page"),
                        fallback=body.get("fallback"),
                    )
                    res["status"] = _ui_status()
                    return self._send_json(200, res)

                return self._send_json(404, {"ok": False, "error": f"Unknown route: {method} {path}"})
            except NotPairedError as exc:
                self._send_json(401, {"ok": False, "error": eng.cloud.redact(str(exc)), "kind": "not_paired"})
            except TypesetOOMError as exc:
                self._send_json(413, {"ok": False, "error": eng.cloud.redact(str(exc)), "kind": "too_large"})
            except TypstMissingError as exc:
                self._send_json(503, {"ok": False, "error": eng.cloud.redact(str(exc)), "kind": "typst_missing"})
            except CloudError as exc:
                self._send_json(exc.status or 400, {"ok": False, "error": eng.cloud.redact(str(exc)), "kind": exc.kind})
            except PermissionError as exc:
                self._send_json(409, {"ok": False, "error": eng.cloud.redact(str(exc))})
            except FileNotFoundError as exc:
                self._send_json(404, {"ok": False, "error": eng.cloud.redact(str(exc))})
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": eng.cloud.redact(str(exc))})
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": eng.cloud.redact(f"reMarkable server error: {exc}")})

        def _handle_service(self, method: str, rest: str, q1: Any) -> None:
            """Generic versioned loopback interface `remarkable.sync` v2."""
            if rest in ("/", "/status") and method == "GET":
                return self._send_json(200, eng.service_status())

            if rest == "/consumers/register" and method == "POST":
                body = self._read_json()
                consumer = str(body.get("consumer") or "").strip()
                if not consumer:
                    raise ValueError("Missing 'consumer'.")
                claim = body.get("claim_external_ids")
                if claim is not None and not isinstance(claim, list):
                    raise ValueError("'claim_external_ids' must be a list of IDs.")
                out = eng.register_consumer(
                    consumer,
                    callback_url=body.get("callback_url"),
                    claim_external_ids=claim,
                )
                return self._send_json(200, out)

            if rest == "/documents" and method == "GET":
                consumer = q1("consumer") or None
                try:
                    since_rev = max(0, int(q1("since_rev", "0") or "0"))
                except ValueError:
                    raise ValueError("since_rev must be a non-negative integer.")
                inc_ann = q1("include_annotations", "1").lower() not in ("0", "false", "no")
                return self._send_json(
                    200,
                    eng.list_managed_docs(consumer=consumer, since_rev=since_rev, include_annotations=inc_ann),
                )

            if rest == "/documents/send" and method == "POST":
                body = self._read_json(max_bytes=_MAX_ANCHOR_BODY)
                consumer = str(body.get("consumer") or "default").strip()
                external_id = str(body.get("external_id") or "").strip()
                file_path = str(body.get("file_path") or "").strip()
                if not external_id:
                    raise ValueError("Missing 'external_id'.")
                if not file_path:
                    raise ValueError("Missing 'file_path'.")
                anchor_map = body.get("anchor_map")
                if anchor_map is not None and not isinstance(anchor_map, dict):
                    raise ValueError("'anchor_map' must be a JSON object.")
                typeset_val = body["typeset"] if "typeset" in body else True
                if typeset_val is not None:
                    typeset_val = bool(typeset_val)
                kwargs = {
                    "consumer": consumer,
                    "external_id": external_id,
                    "file_path": file_path,
                    "title": str(body.get("title") or ""),
                    "author": str(body.get("author") or ""),
                    "subtitle": str(body.get("subtitle") or ""),
                    "folder": str(body.get("folder") if body.get("folder") is not None else "Loam"),
                    "finished_folder": str(
                        body.get("finished_folder") if body.get("finished_folder") is not None else "Loam/Finished"
                    ),
                    "fmt": str(body["format"]) if body.get("format") else None,
                    "typeset": typeset_val,
                    "tags": body.get("tags") if isinstance(body.get("tags"), list) else None,
                    "anchor_map": anchor_map,
                    "callback_url": body.get("callback_url"),
                    "device": _device_arg(body.get("device")),
                    "place": body.get("place") if isinstance(body.get("place"), dict) else None,
                }
                if body.get("sync"):
                    out = eng.send_managed_doc(**kwargs)
                    return self._send_json(200, out)
                out = eng.start_send_managed_doc(**kwargs)
                return self._send_json(202, out)

            if rest == "/documents/prepare" and method == "POST":
                body = self._read_json(max_bytes=_MAX_ANCHOR_BODY)
                file_path = str(body.get("file_path") or body.get("path") or "").strip()
                if not file_path:
                    raise ValueError("Missing 'file_path'.")
                anchor_map = body.get("anchor_map")
                if anchor_map is not None and not isinstance(anchor_map, dict):
                    raise ValueError("'anchor_map' must be a JSON object.")
                out = eng.prepare_file_dry_run(
                    file_path,
                    title=str(body.get("title") or ""),
                    author=str(body.get("author") or ""),
                    subtitle=str(body.get("subtitle") or ""),
                    fmt=str(body["format"]) if body.get("format") else None,
                    device_model=str(body["device_model"]) if body.get("device_model") else None,
                    anchor_map=anchor_map,
                )
                return self._send_json(200, out)

            m_doc = re.fullmatch(r"/documents/([^/]+)", rest)
            if m_doc and method == "GET":
                eid = unquote(m_doc.group(1))
                consumer = q1("consumer") or "default"
                inc_ann = q1("include_annotations", "1").lower() not in ("0", "false", "no")
                doc = eng.get_managed_doc(consumer, eid, include_annotations=inc_ann, device=q1("device") or None)
                if not doc:
                    return self._send_json(404, {"ok": False, "error": f"Tracked document not found: {eid}"})
                return self._send_json(200, {"ok": True, "version": 2, "document": doc})

            m_place = re.fullmatch(r"/documents/([^/]+)/place", rest)
            if m_place and method == "POST":
                eid = unquote(m_place.group(1))
                body = self._read_json()
                out = eng.push_managed_doc_place(
                    str(body.get("consumer") or "default"),
                    eid,
                    para_id=body.get("para_id"),
                    page=int(body["page"]) if body.get("page") is not None else None,
                    updated_at=body.get("updated_at"),
                    force=bool(body.get("force", False)),
                    device=_device_arg(body.get("device")),
                )
                return self._send_json(200, out)

            m_move = re.fullmatch(r"/documents/([^/]+)/move", rest)
            if m_move and method == "POST":
                eid = unquote(m_move.group(1))
                body = self._read_json()
                if "folder" not in body or body["folder"] is None:
                    raise ValueError("Missing 'folder'.")
                out = eng.move_managed_doc(
                    str(body.get("consumer") or "default"),
                    eid,
                    folder=str(body["folder"]),
                    mark_finished=bool(body.get("mark_finished", False)),
                    only_if_auto_move_finished=bool(body.get("only_if_auto_move_finished", False)),
                    device=_device_arg(body.get("device")),
                )
                return self._send_json(200, out)

            m_anc = re.fullmatch(r"/documents/([^/]+)/anchors", rest)
            if m_anc and method == "POST":
                eid = unquote(m_anc.group(1))
                body = self._read_json(max_bytes=_MAX_ANCHOR_BODY)
                anchor_map = body.get("anchor_map")
                if not isinstance(anchor_map, dict):
                    raise ValueError("Missing 'anchor_map' object.")
                out = eng.update_managed_doc_anchors(str(body.get("consumer") or "default"), eid, anchor_map)
                return self._send_json(200, out)

            m_remove = re.fullmatch(r"/documents/([^/]+)/remove", rest)
            if m_remove and method == "POST":
                eid = unquote(m_remove.group(1))
                body = self._read_json()
                out = eng.remove_managed_doc(
                    str(body.get("consumer") or "default"), eid, device=_device_arg(body.get("device"))
                )
                return self._send_json(200, out)

            m_sync_one = re.fullmatch(r"/documents/([^/]+)/sync", rest)
            if m_sync_one and method == "POST":
                eid = unquote(m_sync_one.group(1))
                body = self._read_json()
                consumer = str(body.get("consumer") or "default")
                device = _device_arg(body.get("device"))
                with eng._lock:
                    keys = {
                        mk for mk, r in eng._copies_unlocked(consumer, eid)
                        if not device or eng._rec_device(r) == device
                    }
                if not keys:
                    return self._send_json(404, {"ok": False, "error": f"Tracked document not found: {eid}"})
                force = bool(body.get("force", True))
                res = eng.run_sync(force=force, only_managed_key=keys)
                doc = eng.get_managed_doc(consumer, eid, include_annotations=True, device=device)
                return self._send_json(200, {"ok": res.get("ok", True), "sync": res, "document": doc})

            if rest == "/poll" and method == "POST":
                body = self._read_json()
                force = bool(body.get("force", False))
                if not force and not eng.should_poll_now():
                    return self._send_json(200, {"ok": True, "skipped": True, "reason": "not_due_or_unpaired"})
                res = eng.run_sync(force=force)
                return self._send_json(200, res)

            if rest == "/sync" and method == "POST":
                body = self._read_json()
                force = bool(body.get("force", False))
                if body.get("wait"):
                    return self._send_json(200, eng.run_sync(force=force))
                started = _spawn_sync(force=force)
                return self._send_json(200, {"ok": True, "accepted": True, "started": started})

            return self._send_json(404, {"ok": False, "error": f"Unknown remarkable.sync v2 route: {method} {rest}"})

        def _handle_agent(self, method: str, rest: str, q1: Any) -> None:
            if rest == "/status" and method == "GET":
                return self._send_json(200, eng.status())

            if rest == "/list" and method == "GET":
                folder = q1("folder") or None
                recursive = q1("recursive") in ("1", "true", "yes")
                include_trash = q1("include_trash") in ("1", "true", "yes")
                items = eng.cloud.list_items(folder=folder, recursive=recursive, include_trash=include_trash, refresh=True)
                return self._send_json(200, {"ok": True, "items": items, "total": len(items)})

            if rest == "/search" and method == "GET":
                q = q1("q")
                include_trash = q1("include_trash") in ("1", "true", "yes")
                hits = eng.cloud.search(q, include_trash=include_trash, refresh=True)
                return self._send_json(200, {"ok": True, "query": q, "results": hits, "total": len(hits)})

            if rest == "/read" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                if not doc_ref:
                    raise ValueError("Missing 'doc'.")
                out = eng.agent_read_document(
                    doc_ref,
                    pages=body.get("pages"),
                    include_images=bool(body.get("include_images", True)),
                    transcribe=bool(body.get("transcribe", True)),
                    include_text=bool(body.get("include_text", False)),
                    only_annotated=bool(body.get("only_annotated", False)),
                )
                return self._send_json(200, {"ok": True, **out})

            if rest == "/annotations" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                if not doc_ref:
                    raise ValueError("Missing 'doc'.")
                out = eng.agent_annotations(
                    doc_ref,
                    transcribe=bool(body.get("transcribe", True)),
                    include_images=bool(body.get("include_images", False)),
                )
                return self._send_json(200, {"ok": True, **out})

            if rest == "/export" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                if not doc_ref:
                    raise ValueError("Missing 'doc'.")
                out = eng.agent_export(
                    doc_ref,
                    fmt=str(body.get("format") or "pdf"),
                    pages=body.get("pages"),
                    output_path=body.get("output_path"),
                    transcribe=bool(body.get("transcribe", True)),
                )
                return self._send_json(200, out)

            if rest == "/prepare" and method == "POST":
                body = self._read_json()
                path_arg = str(body.get("path") or body.get("file_path") or "").strip()
                if not path_arg:
                    raise ValueError("Provide 'path' (vault-relative or absolute path to a .pdf or .epub file).")
                out = eng.prepare_file_dry_run(
                    path_arg,
                    title=str(body.get("title") or ""),
                    author=str(body.get("author") or ""),
                    subtitle=str(body.get("subtitle") or ""),
                    device_model=str(body["device_model"]) if body.get("device_model") else None,
                )
                return self._send_json(200, out)

            if rest == "/upload" and method == "POST":
                body = self._read_json()
                path_arg = str(body.get("path") or "").strip()
                if not path_arg:
                    raise ValueError("Provide 'path' (vault-relative or absolute path to a .pdf or .epub file).")
                typeset_arg = body.get("typeset")
                if typeset_arg is None and "typeset_for_device" in body and body["typeset_for_device"] is not None:
                    typeset_arg = bool(body["typeset_for_device"])
                elif typeset_arg is not None:
                    typeset_arg = bool(typeset_arg)
                out = eng.agent_upload(
                    path_arg,
                    folder=str(body.get("folder") or ""),
                    name=body.get("name"),
                    title=str(body.get("title") or ""),
                    author=str(body.get("author") or ""),
                    subtitle=str(body.get("subtitle") or ""),
                    typeset=typeset_arg,
                    tags=body.get("tags"),
                    sync_to_vault=bool(body.get("sync_to_vault", False)),
                    device=_device_arg(body.get("device")),
                )
                return self._send_json(201, out)

            if rest == "/mkdir" and method == "POST":
                body = self._read_json()
                fpath = str(body.get("path") or "").strip()
                if not fpath:
                    raise ValueError("Missing 'path'.")
                rec = eng.cloud.ensure_folder_path(fpath)
                eng.mark_agent_created(rec.doc_id)
                return self._send_json(201, {"ok": True, "folder": eng.cloud.summarize_doc(rec)})

            if rest == "/rename" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                new_name = str(body.get("name") or "").strip()
                if not doc_ref or not new_name:
                    raise ValueError("Both 'doc' and 'name' are required.")
                eng.cloud.mirror()
                doc = eng.cloud.resolve_doc(doc_ref)
                if not doc:
                    raise CloudError(f"Not found: {doc_ref!r}", status=404)
                rec = eng.cloud.move_or_rename(doc.doc_id, new_name=new_name)
                return self._send_json(200, {"ok": True, "document": eng.cloud.summarize_doc(rec)})

            if rest == "/move" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                folder_ref = str(body.get("folder") if body.get("folder") is not None else "").strip()
                if not doc_ref:
                    raise ValueError("Missing 'doc'.")
                eng.cloud.mirror()
                # Also allow moving items out of Trash to restore them
                doc = eng.cloud.resolve_doc(doc_ref, include_trash=True)
                if not doc:
                    raise CloudError(f"Not found: {doc_ref!r}", status=404)
                if folder_ref in ("", "/"):
                    parent_id = ""
                else:
                    fdoc = eng.cloud.resolve_doc(folder_ref)
                    if not fdoc or not fdoc.is_folder:
                        fdoc = eng.cloud.ensure_folder_path(folder_ref)
                        eng.mark_agent_created(fdoc.doc_id)
                    parent_id = fdoc.doc_id
                rec = eng.cloud.move_or_rename(doc.doc_id, new_parent_id=parent_id)
                return self._send_json(200, {"ok": True, "document": eng.cloud.summarize_doc(rec)})

            if rest == "/tag" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                if not doc_ref:
                    raise ValueError("Missing 'doc'.")
                eng.cloud.mirror()
                doc = eng.cloud.resolve_doc(doc_ref)
                if not doc:
                    raise CloudError(f"Not found: {doc_ref!r}", status=404)
                page_id = body.get("page_id")
                if not page_id and body.get("page") is not None:
                    slots = resolve_pages(doc.content)
                    pnum = int(body["page"])
                    slot = next((s for s in slots if s.pdf_page == pnum or s.display_page == pnum), None)
                    if not slot:
                        raise ValueError(f"Page {pnum} not found in document.")
                    page_id = slot.page_id
                pinned_val = body.get("starred") if "starred" in body else body.get("pinned")
                if pinned_val is not None:
                    pinned_val = bool(pinned_val)
                rec = eng.cloud.update_doc_tags(
                    doc.doc_id,
                    add_tags=body.get("add"),
                    remove_tags=body.get("remove"),
                    page_id=page_id,
                    add_page_tags=body.get("add_page_tags"),
                    remove_page_tags=body.get("remove_page_tags"),
                    pinned=pinned_val,
                )
                return self._send_json(200, {"ok": True, "document": eng.cloud.summarize_doc(rec)})

            if rest == "/set-page" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                if not doc_ref or body.get("page") is None:
                    raise ValueError("Both 'doc' and 'page' (1-based) are required.")
                eng.cloud.mirror()
                doc = eng.cloud.resolve_doc(doc_ref)
                if not doc or doc.is_folder:
                    raise CloudError(f"Document not found: {doc_ref!r}", status=404)
                res = eng.cloud.set_reading_place(doc.doc_id, pdf_page=int(body["page"]))
                return self._send_json(200, {"ok": True, **res})

            if rest == "/delete" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                if not doc_ref:
                    raise ValueError("Missing 'doc'.")
                out = eng.agent_delete(
                    doc_ref,
                    permanent=bool(body.get("permanent", False)),
                    owner_approved=bool(body.get("owner_approved", False)),
                )
                return self._send_json(200, out)

            if rest == "/sync" and method == "POST":
                body = self._read_json()
                doc_ref = str(body.get("doc") or "").strip()
                if doc_ref:
                    return self._send_json(200, eng.sync_single_doc_to_vault(doc_ref))
                out = eng.run_sync(force=bool(body.get("force", True)))
                return self._send_json(200, out)

            if rest == "/test-place" and method == "POST":
                body = self._read_json()
                out = eng.test_place_write(
                    str(body.get("action") or ""),
                    doc_ref=body.get("doc") or body.get("doc_id"),
                    page=body.get("page"),
                    fallback=body.get("fallback"),
                )
                return self._send_json(200, out)

            return self._send_json(404, {"ok": False, "error": f"Unknown agent route: {method} {rest}"})

    srv = ThreadingHTTPServer(("127.0.0.1", cfg.port), Handler)
    srv.daemon_threads = True
    return srv, {"config": cfg, "engine": eng, "bg_threads": bg_threads, "bg_lock": bg_lock}


def main() -> int:
    srv, ctx = create_app()
    port = srv.server_address[1]
    print(json.dumps({"event": "listening", "port": port, "paired": ctx["engine"].cloud.is_paired()}), flush=True)

    def _stop(_sig: int, _frame: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
