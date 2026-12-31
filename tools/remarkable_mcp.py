#!/usr/bin/env python3
"""reMarkable tools for Loam agents: lightweight pure-stdlib stdio MCP server
(JSON-RPC 2.0, newline-delimited, threaded tool dispatch, ~7 MB PSS at rest).

Calls the reMarkable plugin server on loopback (`LOAM_PLUGIN_URL`), transparently
waking it on demand. Never imports heavy dependencies and never prints credentials.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request
from urllib.parse import urlencode

PROTOCOL = "2025-06-18"
URL = (os.environ.get("LOAM_PLUGIN_URL") or "").rstrip("/")
AGENT = os.environ.get("LOAM_AGENT") or os.environ.get("LOAM_LANE") or "agent"

_OUT_LOCK = threading.Lock()

DOC_REF = {
    "type": "string",
    "description": "Document or folder UUID, full path (e.g. '/Papers/Essay'), or unique name.",
}

TOOLS = [
    {
        "name": "remarkable_status",
        "description": "Check reMarkable pairing state, detected/selected device model (Paper Pro, Paper Pro Move, rM2), sync health, configured vault folders, Typst/vision availability, settings, and lastOpened verification state.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "remarkable_list",
        "description": "List folders and documents on the owner's reMarkable tablet.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "folder": {"type": "string", "description": "Optional folder path or UUID (omit or '/' for root)."},
                "recursive": {"type": "boolean", "description": "Include nested descendants (default false)."},
                "include_trash": {"type": "boolean", "description": "Include trashed items (default false)."},
            },
        },
    },
    {
        "name": "remarkable_search",
        "description": "Search all folders, documents, and notebooks across the reMarkable by title, path, tag, or format.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search text or tag."},
                "include_trash": {"type": "boolean", "description": "Include trashed items (default false)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "remarkable_read",
        "description": "Read ANY document or notebook on the reMarkable (sync rules do not restrict agent reads). Returns highlights as exact text with colors, typed text, transcribed handwriting, page tags, reading place, optional PDF page text, and rendered page image paths (for scrolled multi-screen notebook/inserted pages, reports `screens`, returns all screen-sized slice paths in `image_paths`, and transcribes all screens).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "pages": {
                    "type": "string",
                    "description": "1-based page range such as '1-5', '3,7', or 'all' (default first 10 pages, max 50).",
                },
                "include_images": {
                    "type": "boolean",
                    "description": "Render and save PNG page images and return their paths (default true).",
                },
                "transcribe": {
                    "type": "boolean",
                    "description": "Transcribe handwriting on the requested pages via vision model (default true).",
                },
                "include_text": {
                    "type": "boolean",
                    "description": "Include extracted underlying PDF text for each requested page (default false).",
                },
                "only_annotated": {
                    "type": "boolean",
                    "description": "Restrict returned pages to those with highlights, ink, typed text, page tags, or inserted pages (default false).",
                },
            },
            "required": ["doc"],
        },
    },
    {
        "name": "remarkable_annotations",
        "description": "Read ALL annotations (highlights with color, typed text, handwritten margin notes, inserted blank pages, and page tags) across an entire document of any length by scanning only annotated pages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "transcribe": {
                    "type": "boolean",
                    "description": "Transcribe handwriting strokes via vision model (default true).",
                },
                "include_images": {
                    "type": "boolean",
                    "description": "Save PNG crops/renders for handwritten notes and inserted pages and return their paths (default false).",
                },
            },
            "required": ["doc"],
        },
    },
    {
        "name": "remarkable_export",
        "description": "Export a document or notebook from the reMarkable as an annotated composite PDF (extending tall scrolled pages to their full height), rendered PNG pages (screen-sized slices for scrolled pages), a Markdown annotation note, or the untouched original PDF/EPUB.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "format": {
                    "type": "string",
                    "enum": ["pdf", "png", "markdown", "original"],
                    "description": "Export format: 'pdf' (composite with ink/highlights flattened), 'png' (rendered page images), 'markdown' (annotation note), or 'original' (raw PDF/EPUB blob). Default 'pdf'.",
                },
                "pages": {
                    "type": "string",
                    "description": "Optional 1-based page range such as '1-5' or '2,4' (for pdf/png).",
                },
                "output_path": {
                    "type": "string",
                    "description": "Optional vault-relative destination file path (or folder path for 'png'). Omit to save under the plugin's local exports folder.",
                },
                "transcribe": {
                    "type": "boolean",
                    "description": "For format='markdown', transcribe handwriting strokes via vision model (default true).",
                },
            },
            "required": ["doc"],
        },
    },
    {
        "name": "remarkable_upload",
        "description": "Upload a vault-relative or absolute .pdf or .epub file to the reMarkable. EPUBs are typeset for one tablet's screen with an exact paragraph map by default (pass typeset=false to send the raw EPUB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Vault-relative path (e.g. 'Books/Essay.epub' or 'Papers/report.pdf') or absolute local path to a .pdf or .epub file.",
                },
                "folder": {
                    "type": "string",
                    "description": "Destination folder path on reMarkable (created if absent; omit for root).",
                },
                "name": {"type": "string", "description": "Display name on the reMarkable (default: title or filename stem)."},
                "title": {"type": "string", "description": "Optional title override when typesetting an EPUB."},
                "author": {"type": "string", "description": "Optional author override when typesetting an EPUB."},
                "typeset": {
                    "type": "boolean",
                    "description": "For .epub files: true typesets via Typst sized for the tablet (default when Typst is installed), false uploads the raw .epub untouched.",
                },
                "device": {
                    "type": "string",
                    "enum": ["paper_pro", "move", "rm2"],
                    "description": "Which tablet to typeset for (default: the owner's first). Devices share one cloud library, so the file is visible on all of them.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional document tags to apply (e.g. ['loam']).",
                },
                "sync_to_vault": {
                    "type": "boolean",
                    "description": "Opt this uploaded document into automatic vault note syncing (default false).",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "remarkable_mkdir",
        "description": "Create a folder (or nested folder path like 'Papers/2026') on the reMarkable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Folder path to create."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "remarkable_rename",
        "description": "Rename a document or folder on the reMarkable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "name": {"type": "string", "description": "New visible name."},
            },
            "required": ["doc", "name"],
        },
    },
    {
        "name": "remarkable_move",
        "description": "Move a document or folder into another folder on the reMarkable (use '/' for root). Also restores items from Trash when moving them back to a folder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "folder": {"type": "string", "description": "Destination folder path or UUID ('/' for root)."},
            },
            "required": ["doc", "folder"],
        },
    },
    {
        "name": "remarkable_tag",
        "description": "Add or remove document tags (e.g. 'loam', 'finished'), toggle favorite/starred status, and/or add or remove per-page tags (e.g. 'quote', 'revisit') on a reMarkable document.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "add": {"type": "array", "items": {"type": "string"}, "description": "Document tags to add."},
                "remove": {"type": "array", "items": {"type": "string"}, "description": "Document tags to remove."},
                "starred": {"type": "boolean", "description": "Pin/star (true) or unstar (false) the document or folder."},
                "page": {"type": "integer", "description": "1-based page number when setting page tags."},
                "add_page_tags": {"type": "array", "items": {"type": "string"}, "description": "Page tags to add on `page`."},
                "remove_page_tags": {"type": "array", "items": {"type": "string"}, "description": "Page tags to remove on `page`."},
            },
            "required": ["doc"],
        },
    },
    {
        "name": "remarkable_set_page",
        "description": "Set a document's reading place (`cPages.lastOpened` with a strictly newer CRDT timestamp) to a 1-based page number.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "page": {"type": "integer", "description": "Target 1-based page number."},
            },
            "required": ["doc", "page"],
        },
    },
    {
        "name": "remarkable_delete",
        "description": "Delete a document or folder on the reMarkable (moves to Trash by default; permanent=true removes from root index). Deleting anything you did not put on the reMarkable waits for the owner's direct yes — pass owner_approved=true ONLY after they explicitly agree.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": DOC_REF,
                "permanent": {"type": "boolean", "description": "Remove permanently instead of moving to Trash (default false)."},
                "owner_approved": {
                    "type": "boolean",
                    "description": "Set true ONLY after the owner has explicitly approved deleting a document or folder that the agent did not put there.",
                },
            },
            "required": ["doc"],
        },
    },
    {
        "name": "remarkable_sync",
        "description": "Run a reMarkable sync now and report what changed, OR pass `doc` to write/update one specific document's Markdown note in the vault right away.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc": {"type": "string", "description": "Optional single document/notebook UUID, path, or name to sync directly into the vault now."},
                "force": {"type": "boolean", "description": "Force full re-check even if root hash appears unchanged (default true)."},
            },
        },
    },
    {
        "name": "remarkable_test_place",
        "description": "Run or verify the live cPages.lastOpened write test with the owner (proving whether the tablet takes a newer lastOpened write on wake), restore the test page, or toggle fallback 'Pick up at p. N' mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["write", "verify", "restore", "set_fallback"],
                    "description": "Test harness action.",
                },
                "doc": DOC_REF,
                "page": {"type": "integer", "description": "Target 1-based page number for action='write'."},
                "fallback": {"type": "boolean", "description": "For action='set_fallback': true enables 'Pick up at p. N' fallback, false resets to auto."},
            },
            "required": ["action"],
        },
    },
]


def _server_url() -> str:
    if URL:
        return URL
    ports_file = os.path.expanduser("~/.local/state/loam/plugins/ports.json")
    try:
        with open(ports_file, encoding="utf-8") as fh:
            data = json.load(fh)
        ports = data.get("ports") if isinstance(data.get("ports"), dict) else data
        port = ports.get("remarkable") if isinstance(ports, dict) else None
        if isinstance(port, int) and port > 0:
            return f"http://127.0.0.1:{port}"
    except Exception:
        pass
    raise RuntimeError("reMarkable plugin server URL is not configured (LOAM_PLUGIN_URL missing).")


def _api(method: str, path: str, body: dict | None = None, *, timeout: int = 300) -> dict:
    base = _server_url()
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json", "X-Loam-Agent": AGENT}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read().decode("utf-8")
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err = json.loads(raw).get("error") or raw
        except ValueError:
            err = raw or f"HTTP {exc.code}"
        raise RuntimeError(str(err)) from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach reMarkable plugin server: {exc.reason}") from None


def _dispatch(name: str, args: dict) -> dict:
    if name == "remarkable_status":
        return _api("GET", "/agent/status")
    if name == "remarkable_list":
        qs = {}
        if args.get("folder"):
            qs["folder"] = str(args["folder"])
        if args.get("recursive"):
            qs["recursive"] = "1"
        if args.get("include_trash"):
            qs["include_trash"] = "1"
        q = ("?" + urlencode(qs)) if qs else ""
        return _api("GET", f"/agent/list{q}")
    if name == "remarkable_search":
        qs = {"q": str(args.get("query") or "")}
        if args.get("include_trash"):
            qs["include_trash"] = "1"
        return _api("GET", f"/agent/search?{urlencode(qs)}")
    if name == "remarkable_read":
        return _api("POST", "/agent/read", {
            "doc": args.get("doc"),
            "pages": args.get("pages"),
            "include_images": args.get("include_images", True),
            "transcribe": args.get("transcribe", True),
            "include_text": args.get("include_text", False),
            "only_annotated": args.get("only_annotated", False),
        })
    if name == "remarkable_annotations":
        return _api("POST", "/agent/annotations", {
            "doc": args.get("doc"),
            "transcribe": args.get("transcribe", True),
            "include_images": args.get("include_images", False),
        })
    if name == "remarkable_export":
        return _api("POST", "/agent/export", {
            "doc": args.get("doc"),
            "format": args.get("format") or "pdf",
            "pages": args.get("pages"),
            "output_path": args.get("output_path"),
            "transcribe": args.get("transcribe", True),
        })
    if name == "remarkable_upload":
        payload = {
            "path": args.get("path"),
            "folder": args.get("folder") or "",
            "name": args.get("name"),
            "title": args.get("title") or "",
            "author": args.get("author") or "",
            "tags": args.get("tags"),
            "device": args.get("device"),
            "sync_to_vault": bool(args.get("sync_to_vault", False)),
        }
        if "typeset" in args and args["typeset"] is not None:
            payload["typeset"] = bool(args["typeset"])
        return _api("POST", "/agent/upload", payload)
    if name == "remarkable_mkdir":
        return _api("POST", "/agent/mkdir", {"path": args.get("path")})
    if name == "remarkable_rename":
        return _api("POST", "/agent/rename", {"doc": args.get("doc"), "name": args.get("name")})
    if name == "remarkable_move":
        return _api("POST", "/agent/move", {"doc": args.get("doc"), "folder": args.get("folder")})
    if name == "remarkable_tag":
        payload = {
            "doc": args.get("doc"),
            "add": args.get("add"),
            "remove": args.get("remove"),
            "page": args.get("page"),
            "add_page_tags": args.get("add_page_tags"),
            "remove_page_tags": args.get("remove_page_tags"),
        }
        if "starred" in args and args["starred"] is not None:
            payload["starred"] = bool(args["starred"])
        return _api("POST", "/agent/tag", payload)
    if name == "remarkable_set_page":
        return _api("POST", "/agent/set-page", {"doc": args.get("doc"), "page": args.get("page")})
    if name == "remarkable_delete":
        return _api("POST", "/agent/delete", {
            "doc": args.get("doc"),
            "permanent": bool(args.get("permanent", False)),
            "owner_approved": bool(args.get("owner_approved", False)),
        })
    if name == "remarkable_sync":
        payload = {"force": bool(args.get("force", True))}
        if args.get("doc"):
            payload["doc"] = str(args["doc"])
        return _api("POST", "/agent/sync", payload)
    if name == "remarkable_test_place":
        return _api("POST", "/agent/test-place", {
            "action": args.get("action"),
            "doc": args.get("doc"),
            "page": args.get("page"),
            "fallback": args.get("fallback"),
        })
    raise RuntimeError(f"Unknown tool: {name}")


def _send(obj: dict) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _OUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _handle_call(req_id, params: dict) -> None:
    name = params.get("name") or ""
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        args = {}
    try:
        result = _dispatch(str(name), args)
        _send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(result, indent=2, ensure_ascii=False)}],
            },
        })
    except Exception as exc:
        _send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": str(exc)}],
            },
        })


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "remarkable", "version": "1.0.5"},
                },
            })
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            threading.Thread(target=_handle_call, args=(req_id, params), daemon=True).start()
        elif req_id is not None:
            _send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
