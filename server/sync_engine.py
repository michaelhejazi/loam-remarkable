"""Standalone bidirectional reMarkable Cloud <-> Vault sync engine, generic peer service
(`remarkable.sync` v2), folder mirror, agent operations, and `lastOpened` test harness."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pymupdf

from cloud_client import AuthExpiredError, CloudError, DocRecord, NotPairedError, RemarkableCloudClient
from config import (
    Config,
    DEVICE_SPECS,
    INTERVAL_SECONDS,
    clean_device_list,
    normalize_vault_folder,
    resolve_vault_or_local_file,
    resolve_vault_output_path,
    spec_for_model,
)
from content_schema import read_last_opened, resolve_pages
from epub_xhtml import build_epub_anchor_map
from join_lines import join_highlight_lines
from rm_parser import (
    PageExtent,
    ParsedRmPage,
    RenderedPageSlice,
    page_vertical_extent,
    parse_rm_bytes,
    render_page_png,
    render_page_slices,
    render_stroke_group_png,
)
from typesetter import (
    TypesetOOMError,
    TypstMissingError,
    build_pdf_page_map,
    detect_typst,
    first_paragraph_on_page,
    last_paragraph_on_page,
    match_highlight_to_anchor,
    match_y_to_paragraph,
    typeset_book_to_pdf,
)
from vision import VisionTranscriber

STATE_VERSION = 2
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _normalize_overlap_line(line: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()


def _dedupe_overlap_text(prev_text: str, next_text: str) -> str:
    """Drop 1–4 leading lines of `next_text` that duplicate the trailing lines of `prev_text`."""
    prev_lines = [ln for ln in prev_text.splitlines() if ln.strip()]
    next_lines = next_text.splitlines()
    if not prev_lines or not next_lines:
        return next_text
    # Map non-empty indices in next_lines so blank lines don't interfere
    non_empty_idx = [i for i, ln in enumerate(next_lines) if ln.strip()]
    if not non_empty_idx:
        return next_text
    max_k = min(4, len(prev_lines), len(non_empty_idx))
    for k in range(max_k, 0, -1):
        prev_tail = [_normalize_overlap_line(ln) for ln in prev_lines[-k:]]
        next_head = [_normalize_overlap_line(next_lines[non_empty_idx[j]]) for j in range(k)]
        if any(prev_tail) and prev_tail == next_head:
            cut_at = non_empty_idx[k - 1] + 1
            return "\n".join(next_lines[cut_at:]).strip()
    return next_text


def restore_quote(hl_text: str, source: str) -> str:
    """Recover a highlight's exact words from the document's own text.

    The device's glyph text drops the space at each line break and can mangle
    ligatures (e.g. 'ff' as '9'). Anchor both ends on the source text ignoring
    whitespace and return the source span; fall back to the device text.
    """
    if not hl_text or not source:
        return hl_text
    idx: list[int] = []
    comp: list[str] = []
    for i, ch in enumerate(source):
        if not ch.isspace():
            comp.append(ch.lower())
            idx.append(i)
    src_c = "".join(comp)
    hl_c = "".join(ch.lower() for ch in hl_text if not ch.isspace())
    if len(hl_c) < 8:
        return hl_text
    k = min(14, max(6, len(hl_c) // 4))
    start = src_c.find(hl_c[:k])
    if start < 0:
        return hl_text
    end_key = hl_c[-k:]
    end = src_c.find(end_key, start + max(0, len(hl_c) - k - 12))
    if end < 0:
        end = src_c.find(end_key, start)
    if end < 0:
        return hl_text
    end += k - 1
    span = end - start + 1
    if span < len(hl_c) * 0.8 or span > len(hl_c) * 1.25:
        return hl_text
    return " ".join(source[idx[start]: idx[end] + 1].split())


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_filename(name: str, max_len: int = 110) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", (name or "Untitled").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return (cleaned or "Untitled")[:max_len]


def _safe_key(raw: str, max_len: int = 90) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "doc").strip()).strip("._")
    if not cleaned:
        cleaned = "doc"
    if len(cleaned) <= max_len:
        return cleaned
    h = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:10]
    return f"{cleaned[: max_len - 11]}_{h}"


def _clean_consumer(raw: str | None) -> str:
    val = re.sub(r"[^a-zA-Z0-9._-]+", "", (raw or "").strip())
    return val[:64] or "default"


def _validate_loopback_callback(url: str | None) -> str | None:
    """Validate an optional peer webhook URL.

    Peer plugins in Loam communicate exclusively over loopback; rejecting any
    non-loopback URL guarantees this plugin never calls undeclared external hosts.
    """
    if not url:
        return None
    raw = str(url).strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme != "http":
        raise ValueError("callback_url must use http:// on loopback.")
    if parsed.username or parsed.password:
        raise ValueError("callback_url must not contain credentials.")
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        raise ValueError("callback_url must point to a loopback address (127.0.0.1, localhost, or ::1).")
    if not parsed.port or parsed.port < 1 or parsed.port > 65535:
        raise ValueError("callback_url must include an explicit port.")
    return raw


def _parse_page_selection(pages_spec: str | None, total: int, *, max_pages: int = 50) -> list[int]:
    """Parse 1-based page selection like `'1-5'`, `'2,4,8'`, or `None` (default first 10)."""
    if total <= 0:
        return []
    if not pages_spec or not str(pages_spec).strip():
        return list(range(1, min(total, 10) + 1))
    s = str(pages_spec).strip().lower()
    if s == "all":
        return list(range(1, min(total, max_pages) + 1))
    chosen: list[int] = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, _, hi_s = part.partition("-")
            try:
                lo = max(1, int(lo_s.strip()))
                hi = min(total, int(hi_s.strip()))
                for p in range(lo, hi + 1):
                    if p not in chosen:
                        chosen.append(p)
            except ValueError:
                continue
        else:
            try:
                p = int(part)
                if 1 <= p <= total and p not in chosen:
                    chosen.append(p)
            except ValueError:
                continue
    return chosen[:max_pages]


def _slim_anchor_map(anchor_map: dict[str, Any]) -> dict[str, Any]:
    """Strip unrelated fields so cached anchor lookups stay small and fast."""
    slim_paras: list[dict[str, Any]] = []
    for p in anchor_map.get("paragraphs") or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        sents = [
            {"id": str(s["id"]), "text": str(s.get("text") or "")}
            for s in (p.get("sentences") or [])
            if isinstance(s, dict) and s.get("id")
        ]
        slim_paras.append({
            "id": str(p["id"]),
            "index": int(p.get("index") or 0),
            "chapter_index": int(p.get("chapter_index") or 0),
            "kind": str(p.get("kind") or "paragraph"),
            "text": str(p.get("text") or ""),
            "sentences": sents,
        })
    return {"paragraphs": slim_paras}


def _candidate_para_ids_for_page(page_map: dict[str, Any] | None, pdf_page: int) -> list[str]:
    if not page_map:
        return []
    pages = page_map.get("pages") or {}
    out: list[str] = []
    for delta in (0, -1, 1):
        for entry in pages.get(str(pdf_page + delta)) or []:
            pid = entry.get("para_id")
            if pid and pid not in out:
                out.append(str(pid))
    return out


def _highlight_box(hl: Any) -> dict[str, float]:
    """Where a highlight piece starts on its page, in page pixels."""
    if not hl.rects:
        return {"x": 0.0, "y": 0.0, "h": 0.0}
    x, y, _w, h = min(hl.rects, key=lambda r: (r[1], r[0]))
    return {"x": x, "y": y, "h": h}


def _join_highlight_annotations(
    annotations: list[dict[str, Any]],
    page_map: dict[str, Any] | None,
    anchor_map: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """One annotation per highlight, not one per printed line.

    A joined highlight keeps its first line's `external_id` and lists the
    others in `joined_ids`, so a consumer that kept the lines can replace them.
    """
    boxes = {id(a): a.pop("_box", None) for a in annotations}
    if not page_map or not anchor_map:
        return annotations
    pages: dict[int, list[dict[str, Any]]] = {}
    candidates: dict[int, list[str]] = {}
    for a in annotations:
        if a.get("kind") == "highlight":
            page = int(a["page"])
            pages.setdefault(page, []).append(
                {"text": a["raw_text"], "color": a["highlight_color"], **boxes[id(a)], "ann": a}
            )
            candidates[page] = a["candidate_para_ids"]
    paragraphs = {str(p["id"]): p for p in (anchor_map.get("paragraphs") or []) if p.get("id")}

    joined: dict[int, dict[str, Any]] = {}
    absorbed: set[int] = set()
    for g in join_highlight_lines(sorted(pages.items()), paragraphs, candidates):
        if g["text"] is None:
            continue
        parts = [p["ann"] for p in g["pieces"]]
        first = parts[0]
        merged = {
            **first,
            "para_id": g["para_id"],
            "text": g["text"],
            "raw_text": g["text"],
            "page_tags": list(dict.fromkeys(t for p in parts for t in p["page_tags"])),
            "joined_ids": [p["external_id"] for p in parts[1:]],
        }
        here = {"pages": {str(first["page"]): [{"para_id": g["para_id"]}]}}
        anc = match_highlight_to_anchor(here, anchor_map, g["text"], int(first["page"]))
        if anc:
            merged["sent_id"] = anc["sent_id"]
            merged["scope"] = int(anc.get("scope") or 1)
        joined[id(first)] = merged
        absorbed.update(id(p) for p in parts[1:])
    return [joined.get(id(a), a) for a in annotations if id(a) not in absorbed]


def _plain_engine_error(exc: Exception, detail: str) -> tuple[str, str]:
    """Turn an engine-level exception into one plain human sentence + technical detail."""
    if isinstance(exc, NotPairedError):
        return "reMarkable isn't connected. Pair it in Settings › Plugins › reMarkable.", detail
    if isinstance(exc, AuthExpiredError):
        return "reMarkable needs to be paired again in Settings › Plugins › reMarkable.", detail
    if isinstance(exc, CloudError):
        return "Can't reach reMarkable Cloud right now.", detail
    return "reMarkable sync hit a problem and paused.", detail


def _classify_doc_error(stage: str, exc: Exception) -> tuple[str, str]:
    """Return `(plain_message, error_code)` for a per-document failure."""
    if isinstance(exc, TypesetOOMError):
        return "This document is too large to typeset on this server.", "too_large"
    if isinstance(exc, TypstMissingError):
        return "Typst isn't available on this server to typeset EPUBs.", "typst_missing"
    if isinstance(exc, NotPairedError):
        return "reMarkable isn't connected yet.", "not_paired"
    if isinstance(exc, AuthExpiredError):
        return "reMarkable needs to be paired again.", "auth_expired"
    if isinstance(exc, CloudError) and exc.kind:
        plain = {
            "prepare": "Couldn't prepare this document.",
            "send": "Couldn't send this document.",
            "sync": "Couldn't sync this document.",
            "remove": "Couldn't remove from reMarkable.",
        }.get(stage, "Couldn't sync this document.")
        return plain, exc.kind
    plain = {
        "prepare": "Couldn't prepare this document.",
        "send": "Couldn't send this document.",
        "sync": "Couldn't sync this document.",
        "remove": "Couldn't remove from reMarkable.",
    }.get(stage, "Couldn't sync this document.")
    return plain, f"{stage}_failed"


def _default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "revision": 1,
        "last_root_hash": "",
        "last_generation": 0,
        "last_check_at": None,
        "last_sync_at": None,
        "paused_since": None,
        "paused_reason": None,
        "paused_detail": None,
        "consumers": {},
        "managed_docs": {},
        "synced_docs": {},
        "standalone_maps": {},
        "doc_errors": {},
        "agent_created_docs": [],
        "place_test": {
            "status": "untested",
            "doc_id": None,
            "doc_name": None,
            "written_page": None,
            "written_timestamp": None,
            "verdict": None,
        },
    }


def _migrate_state_v1_to_v2(raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Migrate a v1 `sync_state.json` losslessly into schema v2.

    Preserves every tracked document mapping, page map path, timestamp, hash,
    `synced_docs`, `agent_created_docs`, and `place_test` without mutating any
    tablet files or vault notes. Returns `(migrated_state, inferred_folders)`.
    """
    base = _default_state()
    for k in (
        "last_root_hash",
        "last_generation",
        "last_check_at",
        "last_sync_at",
        "paused_since",
        "paused_reason",
        "paused_detail",
        "synced_docs",
        "agent_created_docs",
        "place_test",
    ):
        if k in raw and raw[k] is not None:
            base[k] = raw[k]

    base["consumers"] = dict(raw.get("consumers") or {}) if isinstance(raw.get("consumers"), dict) else {}
    base["standalone_maps"] = dict(raw.get("standalone_maps") or {}) if isinstance(raw.get("standalone_maps"), dict) else {}

    managed: dict[str, dict[str, Any]] = {}
    if isinstance(raw.get("managed_docs"), dict):
        for mk, mv in raw["managed_docs"].items():
            if isinstance(mv, dict):
                managed[str(mk)] = dict(mv)

    legacy_books = raw.get("synced_books")
    if isinstance(legacy_books, dict):
        for ext_id, rec in legacy_books.items():
            if not isinstance(rec, dict):
                continue
            eid = str(ext_id)
            if eid in managed or any(m.get("external_id") == eid for m in managed.values()):
                continue
            removed = bool(rec.get("removed_from_remarkable"))
            in_fin = bool(rec.get("in_finished"))
            state_str = "removed" if removed else ("in_finished" if in_fin else "synced")
            uploaded_at = rec.get("uploaded_at")
            managed[eid] = {
                "key": eid,
                "consumer": "",  # Unclaimed until the owning peer plugin registers & claims it
                "external_id": eid,
                "doc_id": rec.get("doc_id"),
                "title": rec.get("title") or eid,
                "filename": rec.get("filename") or "",
                "format": rec.get("format") or "epub",
                "folder": "Loam",
                "finished_folder": "Loam/Finished",
                "device_model": rec.get("device_model") or "paper_pro",
                "uploaded_at": uploaded_at,
                "last_synced_at": rec.get("last_rm_place_ts") or uploaded_at,
                "last_doc_hash": rec.get("last_doc_hash") or "",
                "last_rm_page": rec.get("last_rm_page"),
                "last_rm_place_ts": rec.get("last_rm_place_ts"),
                "place": None,
                "last_pushed_at": rec.get("last_phone_pushed_at"),
                "last_pushed_page": rec.get("last_phone_pushed_page"),
                "on_device": not removed,
                "removed_on_device": removed,
                "in_finished": in_fin,
                "marked_finished": in_fin,
                "fallback_page": rec.get("fallback_page"),
                "state": state_str,
                "state_updated_at": rec.get("last_rm_place_ts") or uploaded_at,
                "error": None,
                "error_stage": None,
                "error_detail": None,
                "error_code": None,
                "page_map_path": rec.get("page_map_path"),
                "anchor_cache_path": None,
                "revision": 1,
                "annotations_revision": 0,
                "annotations_hash": "",
                "annotations": [],
            }
    base["managed_docs"] = managed

    doc_errors: dict[str, Any] = {}
    for err_key in ("book_errors", "doc_errors"):
        src_errs = raw.get(err_key)
        if isinstance(src_errs, dict):
            for ek, ev in src_errs.items():
                if isinstance(ev, dict):
                    doc_errors[str(ek)] = dict(ev)
    base["doc_errors"] = doc_errors
    base["revision"] = max(1, int(raw.get("revision") or 1))
    base["version"] = STATE_VERSION

    # Infer legacy vault folders from any previously synced document notes (zero hard-coded paths)
    inferred: dict[str, str] = {}
    synced_docs = base.get("synced_docs")
    if isinstance(synced_docs, dict):
        for srec in synced_docs.values():
            if not isinstance(srec, dict):
                continue
            vrel = str(srec.get("vault_rel") or "").replace("\\", "/").strip()
            if "/" not in vrel:
                continue
            parent = vrel.rsplit("/", 1)[0].strip()
            kind = str(srec.get("kind") or "")
            if kind in ("article", "document") and "documents_folder" not in inferred and parent:
                inferred["documents_folder"] = parent
            elif kind == "notebook" and "notebooks_folder" not in inferred and parent:
                inferred["notebooks_folder"] = parent

    return base, inferred


def _relative_md_link(target: Path, from_dir: Path) -> str:
    try:
        rel = os.path.relpath(str(target), str(from_dir))
    except ValueError:
        rel = str(target)
    return rel.replace(os.sep, "/")


def _norm_folder_path(folder: str) -> str:
    parts = [p.strip() for p in (folder or "").replace("\\", "/").split("/") if p.strip()]
    return "/".join(parts)


class SyncEngine:
    """Orchestrates standalone reMarkable Cloud <-> Vault sync, folder tree mirror,
    generic `remarkable.sync` v2 tracked documents, and agent operations."""

    def __init__(
        self,
        config: Config,
        *,
        cloud: RemarkableCloudClient | None = None,
        vision: VisionTranscriber | None = None,
    ) -> None:
        self.config = config
        self.config.ensure_dirs()
        self.cloud = cloud or RemarkableCloudClient(config)
        self.vision = vision or VisionTranscriber(config)
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._doc_locks: dict[str, threading.Lock] = {}
        self._active_ops: dict[str, str] = {}
        self._syncing = False
        self._state: dict[str, Any] = self._load_state()

    def _doc_lock(self, key: str) -> threading.Lock:
        with self._lock:
            lk = self._doc_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._doc_locks[key] = lk
            return lk

    def _load_state(self) -> dict[str, Any]:
        if self.config.state_path.is_file():
            try:
                raw = json.loads(self.config.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    needs_migration = int(raw.get("version") or 1) < STATE_VERSION or (
                        "synced_books" in raw and "managed_docs" not in raw
                    )
                    if needs_migration:
                        migrated, inferred = _migrate_state_v1_to_v2(raw)
                        self._state = migrated
                        self._save_state()
                        self._apply_inferred_folders(inferred)
                        return migrated
                    base = _default_state()
                    base.update(raw)
                    base["version"] = STATE_VERSION
                    if self._reconcile_stale_places(base):
                        self._state = base
                        self._save_state()
                    return base
            except (OSError, ValueError):
                pass
        return _default_state()

    @staticmethod
    def _reconcile_stale_places(state: dict[str, Any]) -> bool:
        """Clear any stale `place` superseded by a newer `last_pushed_at` or off-device state."""
        managed = state.get("managed_docs")
        if not isinstance(managed, dict):
            return False
        dirty = False
        for rec in managed.values():
            if not isinstance(rec, dict):
                continue
            place = rec.get("place")
            if not isinstance(place, dict):
                continue
            if not rec.get("on_device") or rec.get("removed_on_device"):
                rec["place"] = None
                dirty = True
                continue
            pushed_at = str(rec.get("last_pushed_at") or "")
            place_at = str(place.get("at") or "")
            if pushed_at and (not place_at or pushed_at >= place_at):
                rec["place"] = None
                dirty = True
        return dirty

    @staticmethod
    def _effective_tablet_page(rec: dict[str, Any]) -> int | None:
        """Return the page the tablet currently sits on (accounting for pushed places vs tablet moves)."""
        if not rec.get("on_device") or rec.get("removed_on_device"):
            return None
        rm_pg = rec.get("last_rm_page")
        rm_pg_int = int(rm_pg) if isinstance(rm_pg, (int, float)) and int(rm_pg) >= 1 else None
        if rec.get("fallback_page") is not None:
            return rm_pg_int
        pushed_pg = rec.get("last_pushed_page")
        pushed_pg_int = int(pushed_pg) if isinstance(pushed_pg, (int, float)) and int(pushed_pg) >= 1 else None
        if pushed_pg_int is not None and rm_pg_int is not None:
            pushed_at = str(rec.get("last_pushed_at") or "")
            rm_at = str(rec.get("last_rm_place_ts") or "")
            if not rm_at or pushed_at >= rm_at:
                return pushed_pg_int
            return rm_pg_int
        if pushed_pg_int is not None:
            return pushed_pg_int
        return rm_pg_int

    def _apply_inferred_folders(self, inferred: dict[str, str]) -> None:
        if not inferred:
            return
        saved = self.config.raw_saved_settings()
        for fk, path_val in inferred.items():
            if fk in saved:
                continue
            try:
                norm, _ = normalize_vault_folder(path_val, self.config.vault_root)
                self.config.set_setting(fk, norm)
            except (ValueError, PermissionError):
                continue

    def _save_state(self) -> None:
        self.config.private_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.config.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, self.config.state_path)

    def _bump_rev_unlocked(self, rec: dict[str, Any] | None = None) -> int:
        rev = int(self._state.get("revision") or 0) + 1
        self._state["revision"] = rev
        if rec is not None:
            rec["revision"] = rev
        return rev

    def _rec_device(self, rec: dict[str, Any]) -> str:
        return str(rec.get("device_model") or self.effective_device_model())

    def _copies_unlocked(self, consumer: str, external_id: str) -> list[tuple[str, dict[str, Any]]]:
        """Every tablet's copy of one document. The first copy keeps the plain
        `consumer:id` key (or a legacy bare id); others are keyed `consumer:id@device`."""
        c = _clean_consumer(consumer)
        out = [
            (mk, mv)
            for mk, mv in self._state.setdefault("managed_docs", {}).items()
            if isinstance(mv, dict)
            and mv.get("consumer") in ("", c)
            and str(mv.get("external_id") or mk) == external_id
        ]
        plain = (f"{c}:{external_id}", external_id)
        out.sort(key=lambda kv: (plain.index(kv[0]) if kv[0] in plain else len(plain), kv[0]))
        return out

    def _find_managed_unlocked(
        self, consumer: str, external_id: str, device: str | None = None
    ) -> tuple[str | None, dict[str, Any] | None]:
        copies = self._copies_unlocked(consumer, external_id)
        if device:
            copies = [kv for kv in copies if self._rec_device(kv[1]) == device]
        for mk, mv in copies:
            if mv.get("on_device") and not mv.get("removed_on_device"):
                return mk, mv
        return copies[0] if copies else (None, None)

    def _key_for_send_unlocked(self, consumer: str, external_id: str, device: str) -> tuple[str, dict[str, Any] | None]:
        """The record a send to `device` writes to: that tablet's own, or a fresh key beside the others."""
        key, rec = self._find_managed_unlocked(consumer, external_id, device)
        if key:
            return key, rec
        base = f"{_clean_consumer(consumer)}:{external_id}"
        return (f"{base}@{device}" if self._copies_unlocked(consumer, external_id) else base), None

    # -------- One folder per tablet --------

    def effective_devices(self) -> list[str]:
        """The owner's tablets. With none chosen, the single model reported or set before."""
        vals = self.config.settings_values()
        chosen = clean_device_list(vals.get("devices", ""))
        if chosen:
            return chosen
        detected = self.cloud.auth_summary().get("detected_model")
        return [spec_for_model(vals.get("device_model", "auto"), detected).id]

    def device_choices(self) -> list[dict[str, Any]]:
        out = []
        for model in self.effective_devices():
            spec = spec_for_model(model)
            out.append({
                "id": model,
                "name": spec.name,
                "short_name": spec.folder_name,
                "text_size": self.config.text_size_for(model),
            })
        return out

    def resolve_device(self, device: str | None) -> str:
        if not device:
            return self.effective_device_model()
        if device not in DEVICE_SPECS:
            raise ValueError(f"Unknown tablet: {device}. Use one of {', '.join(DEVICE_SPECS)}.")
        return device

    def _uses_device_folders(self) -> bool:
        """True with two or more tablets, and from then on, so books never shuffle back."""
        return bool(self._state.get("device_folders")) or len(self.effective_devices()) > 1

    def _device_folder(self, folder: str, device: str) -> str:
        """`Loam/Finished` for the Move is `Loam/Move/Finished`."""
        norm = _norm_folder_path(folder)
        if not norm or not self._uses_device_folders():
            return norm
        first, _, rest = norm.partition("/")
        own = spec_for_model(device).folder_name
        return "/".join(x for x in (first, own, rest) if x)

    def _folder_fields(self, folder: str, finished_folder: str, device: str) -> dict[str, str]:
        if self._uses_device_folders():
            self._state["device_folders"] = True
        return {
            "base_folder": _norm_folder_path(folder),
            "base_finished_folder": _norm_folder_path(finished_folder),
            "folder": self._device_folder(folder, device),
            "finished_folder": self._device_folder(finished_folder, device),
        }

    def _arrange_device_folders(self) -> list[str]:
        """Once there is more than one tablet, put each tracked copy in its tablet's folder.
        A document the owner has filed somewhere else stays where they put it."""
        if not self._uses_device_folders():
            return []
        moved: list[str] = []
        for mk, rec in list((self._state.get("managed_docs") or {}).items()):
            if not isinstance(rec, dict) or mk in self._active_ops:
                continue
            device = self._rec_device(rec)
            base = str(rec.get("base_folder") or rec.get("folder") or "")
            base_fin = str(rec.get("base_finished_folder") or rec.get("finished_folder") or "")
            fields = self._folder_fields(base, base_fin, device)
            if all(rec.get(k) == v for k, v in fields.items()):
                continue
            try:
                doc = self.cloud.cached_tree.docs.get(str(rec.get("doc_id") or ""))
                if doc is not None and not doc.is_deleted and doc.parent:
                    here = _norm_folder_path(self.cloud.doc_path(doc.parent)).lower()
                    target = {
                        fields["base_folder"].lower(): fields["folder"],
                        fields["base_finished_folder"].lower(): fields["finished_folder"],
                    }.get(here)
                    if target and target.lower() != here:
                        if moved:
                            time.sleep(1.5)  # reMarkable's cloud refuses a burst of changes
                        with self._doc_lock(mk):
                            dest = self.cloud.ensure_folder_path(target)
                            self.mark_agent_created(dest.doc_id)
                            was = doc.hash
                            self.cloud.move_or_rename(doc.doc_id, new_parent_id=dest.doc_id)
                            if rec.get("last_doc_hash") == was:
                                rec["last_doc_hash"] = self.cloud.cached_tree.docs[doc.doc_id].hash
                        moved.append(str(rec.get("title") or mk))
            except (NotPairedError, AuthExpiredError):
                raise
            except Exception as exc:
                # Left as it was; the next check tries again
                print(f"[remarkable] could not file {mk}: {self.cloud.redact(str(exc))[:300]}", file=sys.stderr, flush=True)
                if getattr(exc, "status", None) == 429:
                    break
                continue
            with self._lock:
                rec.update(fields)
                rec["device_model"] = device
                self._bump_rev_unlocked(rec)
                self._save_state()
        return moved

    def _share_places(self, before: dict[str, Any]) -> None:
        """Turning a page on one tablet moves the same book on the others.
        If two were read since the last check, each keeps its own page."""
        groups: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
        for mk, rec in (self._state.get("managed_docs") or {}).items():
            if isinstance(rec, dict) and rec.get("on_device") and not rec.get("removed_on_device"):
                groups.setdefault((str(rec.get("consumer") or ""), str(rec.get("external_id") or mk)), []).append((mk, rec))
        for (consumer, eid), copies in groups.items():
            if len(copies) < 2:
                continue
            turned = [r for mk, r in copies if r.get("place") and r.get("place") != before.get(mk)]
            if len(turned) != 1:
                continue
            src = turned[0]
            for mk, rec in copies:
                if rec is src or mk in self._active_ops:
                    continue
                try:
                    self._push_place_to_copy(
                        mk, consumer, eid, para_id=src["place"].get("para_id"), updated_at=src["place"].get("at"), force=True
                    )
                except (NotPairedError, AuthExpiredError):
                    raise
                except Exception as exc:
                    print(f"[remarkable] place for {mk} not shared: {self.cloud.redact(str(exc))[:300]}", file=sys.stderr, flush=True)

    def _public_managed_doc(self, rec: dict[str, Any], *, include_annotations: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "consumer": rec.get("consumer") or "",
            "external_id": rec.get("external_id") or rec.get("key"),
            "doc_id": rec.get("doc_id"),
            "title": rec.get("title") or "",
            "filename": rec.get("filename") or "",
            "format": rec.get("format") or "epub",
            "folder": rec.get("folder") or "Loam",
            "finished_folder": rec.get("finished_folder") or "",
            "device_model": self._rec_device(rec),
            "device_name": spec_for_model(self._rec_device(rec)).folder_name,
            "on_device": bool(rec.get("on_device")),
            "in_finished": bool(rec.get("in_finished")),
            "marked_finished": bool(rec.get("marked_finished")),
            "removed_on_device": bool(rec.get("removed_on_device")),
            "state": rec.get("state") or ("in_finished" if rec.get("in_finished") else ("synced" if rec.get("on_device") else "none")),
            "state_updated_at": rec.get("state_updated_at"),
            "last_synced_at": rec.get("last_synced_at"),
            "uploaded_at": rec.get("uploaded_at"),
            "last_rm_page": rec.get("last_rm_page"),
            "last_pushed_at": rec.get("last_pushed_at"),
            "tablet_page": self._effective_tablet_page(rec),
            "place": rec.get("place"),
            "fallback_page": rec.get("fallback_page"),
            "error": rec.get("error"),
            "error_stage": rec.get("error_stage"),
            "error_detail": rec.get("error_detail"),
            "error_code": rec.get("error_code"),
            "revision": int(rec.get("revision") or 0),
            "annotations_revision": int(rec.get("annotations_revision") or 0),
            "annotations_count": len(rec.get("annotations") or []),
        }
        if include_annotations:
            out["annotations"] = list(rec.get("annotations") or [])
        return out

    # -------- Consumer registration & loopback-only notifications --------

    def register_consumer(
        self,
        consumer: str,
        *,
        callback_url: str | None = None,
        claim_external_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        c = _clean_consumer(consumer)
        valid_cb = _validate_loopback_callback(callback_url)
        claimed: list[str] = []
        with self._lock:
            consumers = self._state.setdefault("consumers", {})
            entry = dict(consumers.get(c) or {})
            if valid_cb is not None:
                entry["callback_url"] = valid_cb
            elif callback_url == "":
                entry.pop("callback_url", None)
            entry["registered_at"] = _utc_now()
            consumers[c] = entry

            managed = self._state.setdefault("managed_docs", {})
            if claim_external_ids:
                want = {str(x).strip() for x in claim_external_ids if str(x).strip()}
                for mk, rec in managed.items():
                    if not isinstance(rec, dict):
                        continue
                    eid = str(rec.get("external_id") or mk)
                    if eid in want and rec.get("consumer") == "":
                        rec["consumer"] = c
                        self._bump_rev_unlocked(rec)
                        claimed.append(eid)
            self._save_state()
            rev = int(self._state.get("revision") or 1)
        return {
            "ok": True,
            "consumer": c,
            "callback_url": entry.get("callback_url"),
            "claimed": sorted(claimed),
            "revision": rev,
        }

    def notify_consumers(
        self,
        event: str,
        *,
        consumer: str | None = None,
        external_id: str | None = None,
        state: str | None = None,
    ) -> None:
        """Fire-and-forget loopback webhook ping to registered peer consumers."""
        with self._lock:
            consumers = dict(self._state.get("consumers") or {})
            rev = int(self._state.get("revision") or 1)
        targets: list[str] = []
        for cid, info in consumers.items():
            if consumer and cid != consumer:
                continue
            cb = info.get("callback_url") if isinstance(info, dict) else None
            if not cb:
                continue
            try:
                valid = _validate_loopback_callback(cb)
            except ValueError:
                continue
            if valid:
                targets.append(valid)
        if not targets:
            return
        payload = json.dumps({
            "event": event,
            "revision": rev,
            "external_id": external_id,
            "state": state,
            "at": _utc_now(),
        }).encode("utf-8")

        def _send_all() -> None:
            for url in targets:
                try:
                    req = urllib.request.Request(
                        url,
                        data=payload,
                        headers={"Content-Type": "application/json", "Accept": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3):
                        pass
                except Exception:
                    pass

        threading.Thread(target=_send_all, daemon=True).start()

    def list_managed_docs(
        self,
        *,
        consumer: str | None = None,
        since_rev: int = 0,
        include_annotations: bool = True,
    ) -> dict[str, Any]:
        c = _clean_consumer(consumer) if consumer else None
        with self._lock:
            rev = int(self._state.get("revision") or 1)
            docs: list[dict[str, Any]] = []
            for rec in (self._state.get("managed_docs") or {}).values():
                if not isinstance(rec, dict):
                    continue
                if c is not None and rec.get("consumer") != c:
                    continue
                if since_rev > 0 and int(rec.get("revision") or 0) <= since_rev:
                    continue
                docs.append(self._public_managed_doc(rec, include_annotations=include_annotations))
        docs.sort(key=lambda d: (str(d.get("title") or "").lower(), str(d.get("external_id") or "")))
        return {
            "version": 2,
            "revision": rev,
            "status": self.service_status(),
            "documents": docs,
        }

    def get_managed_doc(
        self,
        consumer: str,
        external_id: str,
        *,
        include_annotations: bool = True,
        device: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            _mk, rec = self._find_managed_unlocked(consumer, external_id, device)
            if not rec:
                return None
            return self._public_managed_doc(rec, include_annotations=include_annotations)

    # -------- Status & settings helpers --------

    def effective_device_model(self) -> str:
        return self.effective_devices()[0]

    def effective_place_fallback(self) -> bool:
        vals = self.config.settings_values()
        if vals.get("write_place", "on") != "on":
            return True
        pm = vals.get("place_mode", "auto")
        if pm == "fallback":
            return True
        if pm == "write":
            return False
        pt = self._state.get("place_test") or {}
        return pt.get("status") == "failed"

    def mark_agent_created(self, doc_id: str) -> None:
        with self._lock:
            lst = self._state.setdefault("agent_created_docs", [])
            if doc_id not in lst:
                lst.append(doc_id)
                self._save_state()

    def is_agent_created(self, doc_id: str) -> bool:
        with self._lock:
            return doc_id in (self._state.get("agent_created_docs") or [])

    def service_status(self) -> dict[str, Any]:
        auth = self.cloud.auth_summary()
        eff_model = self.effective_device_model()
        spec = spec_for_model(eff_model)
        with self._lock:
            st = self._state
            return {
                "version": 2,
                "paired": auth["paired"],
                "paused_since": st.get("paused_since"),
                "paused_reason": st.get("paused_reason"),
                "paused_detail": st.get("paused_detail"),
                "last_check_at": st.get("last_check_at"),
                "last_sync_at": st.get("last_sync_at"),
                "syncing": self._syncing,
                "fallback_place_mode": self.effective_place_fallback(),
                "device_model": eff_model,
                "devices": self.device_choices(),
                "detected_model": auth.get("detected_model"),
                "device_spec": spec.to_dict(),
                "revision": int(st.get("revision") or 1),
                "typst": detect_typst(self.config.typst_bin),
                "vision": self.vision.provider_status(),
            }

    def status(self) -> dict[str, Any]:
        auth = self.cloud.auth_summary()
        vals = self.config.settings_values()
        eff_model = self.effective_device_model()
        spec = spec_for_model(eff_model)
        with self._lock:
            st = json.loads(json.dumps(self._state))
        active_managed = [
            m for m in (st.get("managed_docs") or {}).values()
            if isinstance(m, dict) and m.get("on_device") and not m.get("removed_on_device")
        ]
        active_vault_docs = [
            d for d in (st.get("synced_docs") or {}).values()
            if isinstance(d, dict) and not d.get("removed_from_remarkable")
        ]
        return {
            "ok": True,
            "paired": auth["paired"],
            "auth": auth,
            "device_model_setting": vals["device_model"],
            "detected_model": auth.get("detected_model"),
            "effective_model": eff_model,
            "devices": self.device_choices(),
            "device_spec": spec.to_dict(),
            "settings": vals,
            "folders": self.config.folder_info(),
            "syncing": self._syncing,
            "last_check_at": st.get("last_check_at"),
            "last_sync_at": st.get("last_sync_at"),
            "paused_since": st.get("paused_since"),
            "paused_reason": st.get("paused_reason"),
            "paused_detail": st.get("paused_detail"),
            "fallback_place_mode": self.effective_place_fallback(),
            "place_test": st.get("place_test"),
            "managed_docs_count": len(active_managed),
            "synced_docs_count": len(active_vault_docs),
            "synced_docs_total": len(st.get("synced_docs") or {}),
            "doc_errors_count": len(st.get("doc_errors") or {}),
            "consumers_count": len(st.get("consumers") or {}),
            "revision": int(st.get("revision") or 1),
            "typst": detect_typst(self.config.typst_bin),
            "vision": self.vision.provider_status(),
            "tree_docs_count": len(
                [d for d in self.cloud.cached_tree.docs.values() if not d.is_deleted and not d.is_folder]
            ),
            "tree_folders_count": len(
                [d for d in self.cloud.cached_tree.docs.values() if not d.is_deleted and d.is_folder]
            ),
        }

    def should_poll_now(self) -> bool:
        vals = self.config.settings_values()
        if vals.get("sync_enabled", "on") != "on" or not self.cloud.is_paired():
            return False
        interval_s = INTERVAL_SECONDS.get(vals.get("sync_interval", "3m"), 180)
        last = self._state.get("last_check_at")
        if not last:
            return True
        try:
            prev = dt.datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            elapsed = (dt.datetime.now(dt.timezone.utc) - prev).total_seconds()
            return elapsed >= max(30, interval_s - 15)
        except ValueError:
            return True

    # -------- Opt-in rules & folder tree mirror --------

    def _managed_keys_by_doc_id(self) -> dict[str, str]:
        with self._lock:
            return {
                str(rec["doc_id"]): mk
                for mk, rec in (self._state.get("managed_docs") or {}).items()
                if isinstance(rec, dict) and rec.get("doc_id")
            }

    def opt_in_reason(self, doc: DocRecord) -> str:
        """Return why `doc` syncs: `'managed'`, `'tag'`, `'folder'`, `'item'`, or `'off'`."""
        vals = self.config.settings_values()
        by_doc = self._managed_keys_by_doc_id()
        if doc.doc_id in by_doc:
            return "managed" if vals.get("sync_sent_docs", "on") == "on" else "off"

        if not doc.is_folder:
            if vals.get("sync_loam_tag", "on") == "on" and any(t.lower() == "loam" for t in doc.tags):
                return "tag"
            sync_items = set(self.config.parse_csv_setting("sync_items"))
            if doc.doc_id in sync_items:
                return "item"

        sync_folders = set(self.config.parse_csv_setting("sync_folders"))
        if doc.is_folder:
            path = self.cloud.doc_path(doc.doc_id)
            if doc.doc_id in sync_folders or path in sync_folders:
                return "folder"
        for anc_id in self.cloud.ancestor_ids(doc.doc_id):
            anc_path = self.cloud.doc_path(anc_id)
            if anc_id in sync_folders or anc_path in sync_folders:
                return "folder"
        return "off"

    def folder_tree(self, *, refresh: bool = False) -> dict[str, Any]:
        """Build hierarchical folder mirror of the reMarkable device with per-folder/item sync switches."""
        if not self.cloud.is_paired():
            return {"paired": False, "nodes": [], "synced_folders": [], "synced_items": []}
        if refresh:
            self.cloud.mirror()

        sync_folders = set(self.config.parse_csv_setting("sync_folders"))
        sync_items = set(self.config.parse_csv_setting("sync_items"))
        by_doc = self._managed_keys_by_doc_id()

        children_map: dict[str, list[DocRecord]] = {}
        for d in self.cloud.cached_tree.docs.values():
            if d.is_deleted:
                continue
            children_map.setdefault(d.parent, []).append(d)

        def build(parent_id: str) -> list[dict[str, Any]]:
            raw_children = children_map.get(parent_id) or []
            raw_children.sort(key=lambda x: (0 if x.is_folder else 1, x.visible_name.lower()))
            nodes: list[dict[str, Any]] = []
            for d in raw_children:
                path = self.cloud.doc_path(d.doc_id)
                reason = self.opt_in_reason(d)
                folder_sw = d.is_folder and (d.doc_id in sync_folders or path in sync_folders)
                item_sw = (not d.is_folder) and (d.doc_id in sync_items)
                node: dict[str, Any] = {
                    "id": d.doc_id,
                    "name": d.visible_name,
                    "path": path,
                    "type": "folder" if d.is_folder else "document",
                    "file_type": "" if d.is_folder else (d.file_type or "notebook"),
                    "tags": d.tags,
                    "sync_on": reason != "off",
                    "sync_reason": reason,
                    "switch_on": folder_sw if d.is_folder else (item_sw or reason in ("managed", "tag", "folder")),
                    "explicit_switch": folder_sw if d.is_folder else item_sw,
                    "managed_key": by_doc.get(d.doc_id),
                    "last_modified_ms": str(d.metadata.get("lastModified") or ""),
                }
                if d.is_folder:
                    node["children"] = build(d.doc_id)
                nodes.append(node)
            return nodes

        return {
            "paired": True,
            "nodes": build(""),
            "synced_folders": sorted(sync_folders),
            "synced_items": sorted(sync_items),
        }

    def toggle_sync_target(self, target_id: str, kind: str, enabled: bool) -> dict[str, Any]:
        key = "sync_folders" if kind == "folder" else "sync_items"
        cur = self.config.parse_csv_setting(key)
        path = self.cloud.doc_path(target_id) if target_id in self.cloud.cached_tree.docs else None
        if enabled:
            if target_id not in cur:
                cur.append(target_id)
        else:
            cur = [x for x in cur if x != target_id and (not path or x != path)]
        self.config.set_csv_setting(key, cur)
        return self.folder_tree(refresh=False)

    # -------- Preparation / Typesetting (standalone EPUB or optional caller anchor_map) --------

    def _write_anchor_cache(self, cache_stem: str, anchor_map: dict[str, Any]) -> Path:
        dst = self.config.typeset_dir / f"{cache_stem}.anchors.json"
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_slim_anchor_map(anchor_map), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, dst)
        return dst

    def _load_json_file(self, path_str: str | None) -> dict[str, Any] | None:
        if not path_str:
            return None
        p = Path(path_str)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _prepare_upload_artifact(
        self,
        src_path: Path,
        *,
        cache_stem: str,
        title: str = "",
        author: str = "",
        subtitle: str = "",
        fmt: str | None = None,
        device_model: str,
        typeset: bool | None = True,
        anchor_map: dict[str, Any] | None = None,
    ) -> tuple[Path, str, dict[str, Any] | None, Path | None, Path | None, str | None]:
        """Prepare a `.pdf` or `.epub` for upload.

        Returns `(artifact_path, upload_file_type, page_map, page_map_path, anchor_cache_path, warning)`.
        """
        if not src_path.is_file():
            raise FileNotFoundError(f"File not found: {src_path}")
        eff_fmt = (fmt or src_path.suffix.lstrip(".")).strip().lower()
        if eff_fmt not in ("pdf", "epub"):
            raise CloudError("Only .pdf and .epub files are supported.", status=400)

        if eff_fmt == "pdf":
            map_path = self.config.typeset_dir / f"{cache_stem}_pdf.map.json"
            anchor_path: Path | None = None
            pm: dict[str, Any] | None = None
            if anchor_map is not None:
                pm = build_pdf_page_map(anchor_map, src_path, device_model=device_model)
                anchor_path = self._write_anchor_cache(cache_stem, anchor_map)
            else:
                pm = build_pdf_page_map(None, src_path, device_model=device_model)
            map_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_m = map_path.with_suffix(".json.tmp")
            tmp_m.write_text(json.dumps(pm, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_m, map_path)
            return src_path, "pdf", pm, map_path, anchor_path, None

        # EPUB path
        if typeset is False:
            return src_path, "epub", None, None, None, None

        if typeset is None and not detect_typst(self.config.typst_bin).get("available"):
            return (
                src_path,
                "epub",
                None,
                None,
                None,
                "Uploaded as raw EPUB because Typst is not available on this server.",
            )

        eff_map = anchor_map if anchor_map is not None else build_epub_anchor_map(src_path)
        eff_title = (title or "").strip() or str(eff_map.get("title") or "").strip() or src_path.stem
        eff_author = (author or "").strip() or str(eff_map.get("author") or "").strip()
        eff_subtitle = (subtitle or "").strip() or str(eff_map.get("subtitle") or "").strip()

        out_pdf = self.config.typeset_dir / f"{cache_stem}_{device_model}.pdf"
        out_map = self.config.typeset_dir / f"{cache_stem}_{device_model}.map.json"
        pm = typeset_book_to_pdf(
            eff_map,
            title=eff_title,
            author=eff_author,
            subtitle=eff_subtitle,
            device_model=device_model,
            out_pdf_path=out_pdf,
            out_map_path=out_map,
            epub_path=src_path,
            typst_bin=self.config.typst_bin,
            text_size=self.config.text_size_for(device_model),
        )
        anchor_path = self._write_anchor_cache(cache_stem, eff_map)
        return out_pdf, "pdf", pm, out_map, anchor_path, None

    def prepare_file_dry_run(
        self,
        file_path: str,
        *,
        title: str = "",
        author: str = "",
        subtitle: str = "",
        fmt: str | None = None,
        device_model: str | None = None,
        anchor_map: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Typeset an EPUB (or map a PDF) in a scratch directory without touching the cloud or state."""
        src = resolve_vault_or_local_file(file_path, self.config.vault_root)
        if not src.is_file():
            raise CloudError(f"File not found: {file_path}", status=404)
        eff_fmt = (fmt or src.suffix.lstrip(".")).strip().lower()
        if eff_fmt not in ("pdf", "epub"):
            raise CloudError("Only .pdf and .epub files can be prepared.", status=400)
        model = spec_for_model(device_model or self.effective_device_model()).id
        t0 = time.monotonic()

        if eff_fmt == "pdf":
            pm = build_pdf_page_map(anchor_map, src, device_model=model)
            eff_title = title.strip() or src.stem
            pdf_bytes = src.stat().st_size
        else:
            eff_map = anchor_map if anchor_map is not None else build_epub_anchor_map(src)
            eff_title = title.strip() or str(eff_map.get("title") or "").strip() or src.stem
            eff_author = author.strip() or str(eff_map.get("author") or "").strip()
            eff_subtitle = subtitle.strip() or str(eff_map.get("subtitle") or "").strip()
            with tempfile.TemporaryDirectory(prefix="loam-rm-dryrun-") as tmp_dir:
                out_pdf = Path(tmp_dir) / f"preview_{model}.pdf"
                out_map = Path(tmp_dir) / f"preview_{model}.map.json"
                pm = typeset_book_to_pdf(
                    eff_map,
                    title=eff_title,
                    author=eff_author,
                    subtitle=eff_subtitle,
                    device_model=model,
                    out_pdf_path=out_pdf,
                    out_map_path=out_map,
                    epub_path=src,
                    typst_bin=self.config.typst_bin,
                    text_size=self.config.text_size_for(model),
                )
                pdf_bytes = out_pdf.stat().st_size if out_pdf.is_file() else 0

        return {
            "ok": True,
            "dry_run": True,
            "uploaded": False,
            "file": src.name,
            "title": eff_title,
            "format": eff_fmt,
            "device_model": model,
            "page_count": int(pm.get("page_count") or 0),
            "mapped_paragraphs": int(pm.get("mapped_paragraphs") or 0),
            "total_paragraphs": int(pm.get("total_paragraphs") or 0),
            "outline_count": int(pm.get("outline_count") or 0),
            "typst_backend": pm.get("typst_backend"),
            "pdf_bytes": pdf_bytes,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "memory_limit": detect_typst(self.config.typst_bin).get("memory_limit"),
        }

    # -------- Generic managed-document operations (`remarkable.sync` v2) --------

    def _record_doc_failure(
        self,
        key: str,
        consumer: str,
        external_id: str,
        *,
        stage: str,
        exc: Exception,
    ) -> dict[str, Any]:
        detail = self.cloud.redact(str(exc))[:1200]
        plain, code = _classify_doc_error(stage, exc)
        now = _utc_now()
        print(f"[remarkable] doc={key} stage={stage} code={code} failed: {detail}", file=sys.stderr, flush=True)
        with self._lock:
            errs = self._state.setdefault("doc_errors", {})
            errs[key] = {
                "consumer": consumer,
                "external_id": external_id,
                "stage": stage,
                "code": code,
                "error": plain,
                "detail": detail,
                "at": now,
            }
            managed = self._state.setdefault("managed_docs", {})
            rec = managed.get(key)
            if isinstance(rec, dict):
                rec["state"] = "failed"
                rec["error"] = plain
                rec["error_stage"] = stage
                rec["error_detail"] = detail
                rec["error_code"] = code
                rec["state_updated_at"] = now
                self._bump_rev_unlocked(rec)
            self._save_state()
        self.notify_consumers("document_updated", consumer=consumer or None, external_id=external_id, state="failed")
        return {"external_id": external_id, "consumer": consumer, "stage": stage, "code": code, "error": plain, "detail": detail}

    def _clear_doc_failure_unlocked(self, key: str) -> None:
        errs = self._state.get("doc_errors")
        if isinstance(errs, dict) and key in errs:
            del errs[key]

    def send_managed_doc(
        self,
        *,
        consumer: str,
        external_id: str,
        file_path: str,
        title: str = "",
        author: str = "",
        subtitle: str = "",
        folder: str = "Loam",
        finished_folder: str = "Loam/Finished",
        fmt: str | None = None,
        typeset: bool | None = True,
        tags: list[str] | None = None,
        anchor_map: dict[str, Any] | None = None,
        callback_url: str | None = None,
        device: str | None = None,
        place: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Prepare (typeset EPUB or map PDF) and upload a tracked document for a peer plugin."""
        if not self.cloud.is_paired():
            raise NotPairedError()
        c = _clean_consumer(consumer)
        eid = str(external_id or "").strip()
        if not eid:
            raise ValueError("Missing 'external_id'.")
        if callback_url:
            self.register_consumer(c, callback_url=callback_url)

        model = self.resolve_device(device)

        with self._lock:
            key, existing_rec = self._key_for_send_unlocked(c, eid, model)
            folders = self._folder_fields(folder, finished_folder, model)
            norm_folder = folders["folder"]
            managed = self._state.setdefault("managed_docs", {})
            now = _utc_now()
            rec = dict(existing_rec or {})
            rec.update({
                "key": key,
                "consumer": c,
                "external_id": eid,
                "title": (title or rec.get("title") or eid).strip(),
                **folders,
                "device_model": model,
                "state": "preparing",
                "state_updated_at": now,
                "error": None,
                "error_stage": None,
                "error_detail": None,
                "error_code": None,
            })
            rec.setdefault("on_device", False)
            rec.setdefault("in_finished", False)
            rec.setdefault("marked_finished", False)
            rec.setdefault("removed_on_device", False)
            rec.setdefault("annotations", [])
            rec.setdefault("annotations_revision", 0)
            rec.setdefault("annotations_hash", "")
            managed[key] = rec
            self._bump_rev_unlocked(rec)
            self._save_state()

        self.notify_consumers("document_updated", consumer=c, external_id=eid, state="preparing")

        stage = "prepare"
        with self._doc_lock(key):
            with self._lock:
                self._active_ops[key] = "preparing"
            try:
                src = resolve_vault_or_local_file(file_path, self.config.vault_root)
                cache_stem = _safe_key(eid if key == eid else f"{c}_{eid}")
                artifact_path, upload_fmt, page_map, map_path, anchor_path, warning = self._prepare_upload_artifact(
                    src,
                    cache_stem=cache_stem,
                    title=title,
                    author=author,
                    subtitle=subtitle,
                    fmt=fmt,
                    device_model=model,
                    typeset=typeset,
                    anchor_map=anchor_map,
                )

                stage = "send"
                with self._lock:
                    self._active_ops[key] = "sending"
                    cur = self._state["managed_docs"][key]
                    cur["state"] = "sending"
                    cur["state_updated_at"] = _utc_now()
                    self._bump_rev_unlocked(cur)
                    self._save_state()
                self.notify_consumers("document_updated", consumer=c, external_id=eid, state="sending")

                parent_id = ""
                if norm_folder:
                    fdoc = self.cloud.ensure_folder_path(norm_folder)
                    self.mark_agent_created(fdoc.doc_id)
                    parent_id = fdoc.doc_id

                display_name = (title or src.stem or eid).strip()
                payload_bytes = artifact_path.read_bytes()
                page_count = int((page_map or {}).get("page_count") or 0)
                if upload_fmt == "pdf" and page_count <= 0:
                    pdoc = pymupdf.open(stream=payload_bytes, filetype="pdf")
                    try:
                        page_count = len(pdoc)
                    finally:
                        pdoc.close()

                doc = self.cloud.upload_document(
                    payload_bytes,
                    name=display_name,
                    file_type=upload_fmt,
                    parent_id=parent_id,
                    page_count=page_count,
                    tags=tags,
                )
                self.mark_agent_created(doc.doc_id)

                now = _utc_now()
                with self._lock:
                    cur = self._state["managed_docs"][key]
                    cur.update({
                        "key": key,
                        "consumer": c,
                        "external_id": eid,
                        "doc_id": doc.doc_id,
                        "title": display_name,
                        "filename": src.name,
                        "format": (fmt or src.suffix.lstrip(".")).lower(),
                        "upload_format": upload_fmt,
                        **folders,
                        "device_model": model,
                        "uploaded_at": now,
                        "last_synced_at": now,
                        "last_doc_hash": doc.hash,
                        "last_rm_page": 1,
                        "last_rm_place_ts": now,
                        "place": None,
                        "last_pushed_at": None,
                        "last_pushed_page": None,
                        "on_device": True,
                        "removed_on_device": False,
                        "in_finished": False,
                        "marked_finished": False,
                        "fallback_page": None,
                        "state": "synced",
                        "state_updated_at": now,
                        "error": None,
                        "error_stage": None,
                        "error_detail": None,
                        "error_code": None,
                        "page_map_path": str(map_path) if map_path else None,
                        "anchor_cache_path": str(anchor_path) if anchor_path else None,
                    })
                    self._clear_doc_failure_unlocked(key)
                    self._bump_rev_unlocked(cur)
                    self._save_state()

                start_para = self._newest_known_place(c, eid, key, place)
                with self._lock:
                    pub = self._public_managed_doc(self._state["managed_docs"][key], include_annotations=False)

                self.notify_consumers("document_updated", consumer=c, external_id=eid, state="synced")
                out = {
                    "ok": True,
                    "external_id": eid,
                    "doc_id": doc.doc_id,
                    "name": display_name,
                    "page_count": page_count,
                    "document": pub,
                }
                if warning:
                    out["warning"] = warning
                sent = out
            except (NotPairedError, AuthExpiredError):
                raise
            except Exception as exc:
                self._record_doc_failure(key, c, eid, stage=stage, exc=exc)
                raise
            finally:
                with self._lock:
                    self._active_ops.pop(key, None)

        # The book is on its way; opening at the right page is a nicety that never fails the send
        if start_para:
            try:
                self._push_place_to_copy(key, c, eid, para_id=start_para, updated_at=_utc_now(), force=True)
                with self._lock:
                    sent["document"] = self._public_managed_doc(self._state["managed_docs"][key], include_annotations=False)
                self.notify_consumers("document_updated", consumer=c, external_id=eid, state="synced")
            except Exception as exc:
                print(f"[remarkable] {key} sent, but not opened at its page: {self.cloud.redact(str(exc))[:300]}", file=sys.stderr, flush=True)
        return sent

    def _newest_known_place(
        self, consumer: str, external_id: str, key: str, given: dict[str, Any] | None
    ) -> str | None:
        """Paragraph to open a fresh copy at: the caller's place or another tablet's, whichever is newer."""
        found: list[tuple[str, str]] = []
        if isinstance(given, dict) and given.get("para_id"):
            found.append((str(given.get("updated_at") or ""), str(given["para_id"])))
        with self._lock:
            siblings = [
                dict(r) for mk, r in self._copies_unlocked(consumer, external_id)
                if mk != key and r.get("on_device") and not r.get("removed_on_device")
            ]
        for rec in siblings:
            if rec.get("place"):
                found.append((str(rec["place"].get("at") or ""), str(rec["place"].get("para_id") or "")))
                continue
            page = self._effective_tablet_page(rec)
            page_map = self._load_json_file(rec.get("page_map_path"))
            if page and page > 1 and page_map:
                first = first_paragraph_on_page(page_map, page)
                at = max(str(rec.get("last_pushed_at") or ""), str(rec.get("last_rm_place_ts") or ""))
                if first:
                    found.append((at, str(first["para_id"])))
        found = [f for f in found if f[1]]
        return max(found)[1] if found else None

    def start_send_managed_doc(
        self,
        *,
        consumer: str,
        external_id: str,
        file_path: str,
        title: str = "",
        author: str = "",
        subtitle: str = "",
        folder: str = "Loam",
        finished_folder: str = "Loam/Finished",
        fmt: str | None = None,
        typeset: bool | None = True,
        tags: list[str] | None = None,
        anchor_map: dict[str, Any] | None = None,
        callback_url: str | None = None,
        device: str | None = None,
        place: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Queue asynchronous prepare + send (or retry sync if the document is already on device)."""
        if not self.cloud.is_paired():
            raise NotPairedError()
        c = _clean_consumer(consumer)
        eid = str(external_id or "").strip()
        if not eid:
            raise ValueError("Missing 'external_id'.")
        if not file_path or not str(file_path).strip():
            raise ValueError("Missing 'file_path'.")
        src = resolve_vault_or_local_file(file_path, self.config.vault_root)
        if not src.is_file():
            raise CloudError(f"File not found: {file_path}", status=404)
        if callback_url:
            self.register_consumer(c, callback_url=callback_url)

        model = self.resolve_device(device)
        with self._lock:
            key, existing_rec = self._key_for_send_unlocked(c, eid, model)
            active = self._active_ops.get(key)
            if active:
                return {"ok": True, "external_id": eid, "state": active, "already_in_progress": True}
            already_on = bool(existing_rec and existing_rec.get("on_device") and not existing_rec.get("removed_on_device"))
            has_err = key in (self._state.get("doc_errors") or {})
            self._active_ops[key] = "preparing"
            managed = self._state.setdefault("managed_docs", {})
            rec = dict(existing_rec or {})
            rec.update({
                "key": key,
                "consumer": c,
                "external_id": eid,
                "title": (title or rec.get("title") or src.stem or eid).strip(),
                "device_model": model,
                "state": "preparing",
                "state_updated_at": _utc_now(),
                "error": None,
                "error_stage": None,
                "error_detail": None,
                "error_code": None,
            })
            rec.setdefault("on_device", False)
            rec.setdefault("annotations", [])
            rec.setdefault("annotations_revision", 0)
            rec.setdefault("annotations_hash", "")
            managed[key] = rec
            self._bump_rev_unlocked(rec)
            self._save_state()

        if anchor_map is not None:
            cache_stem = _safe_key(eid if key == eid else f"{c}_{eid}")
            ap = self._write_anchor_cache(cache_stem, anchor_map)
            with self._lock:
                self._state["managed_docs"][key]["anchor_cache_path"] = str(ap)
                self._save_state()

        self.notify_consumers("document_updated", consumer=c, external_id=eid, state="preparing")

        def _worker() -> None:
            try:
                if already_on:
                    self.cloud.mirror(force=False)
                    with self._lock:
                        cur_rec = self._state["managed_docs"].get(key)
                        doc_id = cur_rec.get("doc_id") if cur_rec else None
                    doc = self.cloud.cached_tree.docs.get(doc_id) if doc_id else None
                    if doc and not doc.is_deleted:
                        with self._lock:
                            self._active_ops.pop(key, None)
                        self.run_sync(force=True, only_managed_key=key)
                        if not has_err:
                            in_fin = self._is_in_finished(cur_rec or {}, self.cloud.doc_path(doc.doc_id))
                            now = _utc_now()
                            with self._lock:
                                cur = self._state["managed_docs"].get(key)
                                if cur:
                                    cur.update({
                                        "on_device": True,
                                        "in_finished": in_fin,
                                        "state": "in_finished" if in_fin else "synced",
                                        "last_synced_at": now,
                                        "state_updated_at": now,
                                        "error": None,
                                        "error_stage": None,
                                        "error_detail": None,
                                        "error_code": None,
                                    })
                                    self._bump_rev_unlocked(cur)
                                    self._save_state()
                            self.notify_consumers(
                                "document_updated",
                                consumer=c,
                                external_id=eid,
                                state="in_finished" if in_fin else "synced",
                            )
                        return

                self.send_managed_doc(
                    consumer=c,
                    external_id=eid,
                    file_path=str(src),
                    title=title,
                    author=author,
                    subtitle=subtitle,
                    folder=folder,
                    finished_folder=finished_folder,
                    fmt=fmt,
                    typeset=typeset,
                    tags=tags,
                    anchor_map=anchor_map,
                    device=model,
                    place=place,
                )
            except (NotPairedError, AuthExpiredError) as exc:
                self._record_doc_failure(key, c, eid, stage="send", exc=exc)
                detail = self.cloud.redact(str(exc))
                plain, det = _plain_engine_error(exc, detail)
                with self._lock:
                    if not self._state.get("paused_since"):
                        self._state["paused_since"] = _utc_now()
                    self._state["paused_reason"] = plain
                    self._state["paused_detail"] = det
                    self._bump_rev_unlocked()
                    self._save_state()
                self.notify_consumers("status_updated")
            except Exception:
                # Per-document failure already recorded by send_managed_doc
                pass
            finally:
                with self._lock:
                    self._active_ops.pop(key, None)

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True, "external_id": eid, "state": "preparing"}

    def update_managed_doc_anchors(self, consumer: str, external_id: str, anchor_map: dict[str, Any]) -> dict[str, Any]:
        c = _clean_consumer(consumer)
        with self._lock:
            copies = self._copies_unlocked(c, external_id)
            if not copies:
                raise CloudError(f"Tracked document not found: {external_id}", status=404)
        for key, rec in copies:
            cache_stem = _safe_key(external_id if key == external_id else f"{c}_{external_id}")
            ap = self._write_anchor_cache(cache_stem, anchor_map)
            with self._lock:
                rec["consumer"] = c
                rec["anchor_cache_path"] = str(ap)
        with self._lock:
            self._save_state()
        return {"ok": True, "external_id": external_id, "paragraphs": len(anchor_map.get("paragraphs") or [])}

    def push_managed_doc_place(
        self,
        consumer: str,
        external_id: str,
        *,
        para_id: str | None = None,
        page: int | None = None,
        updated_at: str | None = None,
        force: bool = False,
        device: str | None = None,
    ) -> dict[str, Any]:
        """Push a caller's reading place to the tablet's `cPages.lastOpened` (or record `fallback_page`).

        Without `device`, a paragraph goes to every tablet holding the document; a bare
        page number only means something on one copy, so it goes to the first."""
        if not self.cloud.is_paired():
            raise NotPairedError()
        c = _clean_consumer(consumer)
        with self._lock:
            key, rec = self._find_managed_unlocked(c, external_id, device)
            if not key or not rec:
                raise CloudError(f"Tracked document not found: {external_id}", status=404)
            keys = [key]
            if not device and page is None:
                keys += [
                    mk for mk, r in self._copies_unlocked(c, external_id)
                    if mk != key and r.get("on_device") and not r.get("removed_on_device")
                ]
        results: list[dict[str, Any]] = []
        failure: Exception | None = None
        for mk in keys:
            with self._lock:
                rec = self._state["managed_docs"].get(mk)
                dev = self._rec_device(rec) if rec else ""
            if rec is None:
                continue
            try:
                res = self._push_place_to_copy(
                    mk, c, external_id, para_id=para_id, page=page, updated_at=updated_at, force=force
                )
            except (NotPairedError, AuthExpiredError):
                raise
            except Exception as exc:
                failure = failure or exc
                res = {"ok": False, "error": self.cloud.redact(str(exc))}
            results.append({"device": dev, **res})
        good = [r for r in results if r.get("ok")]
        if failure is not None and not good:
            raise failure
        lead = next((r for r in good if not r.get("skipped")), good[0] if good else {"ok": True, "skipped": True, "reason": "not_on_device"})
        return {**lead, "copies": results}

    def _push_place_to_copy(
        self,
        key: str,
        consumer: str,
        external_id: str,
        *,
        para_id: str | None = None,
        page: int | None = None,
        updated_at: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        c = consumer
        with self._lock:
            rec = self._state["managed_docs"][key]
            if rec.get("consumer") == "":
                rec["consumer"] = c
            if rec.get("removed_on_device") or not rec.get("doc_id"):
                return {"ok": True, "skipped": True, "reason": "not_on_device"}
            doc_id = str(rec["doc_id"])
            last_pushed_at = str(rec.get("last_pushed_at") or "")
            last_pushed_pg = int(rec.get("last_pushed_page") or 0)
            last_rm_at = str(rec.get("last_rm_place_ts") or "")
            pm_path = rec.get("page_map_path")

        caller_at = str(updated_at or _utc_now())
        if not force and updated_at:
            if caller_at <= last_pushed_at:
                return {"ok": True, "skipped": True, "reason": "already_pushed"}
            if last_rm_at and caller_at < last_rm_at:
                return {"ok": True, "skipped": True, "reason": "tablet_newer"}

        target_pg: int | None = int(page) if page is not None else None
        if target_pg is None and para_id:
            pm = self._load_json_file(pm_path)
            raw_pg = (pm.get("para_to_page") or {}).get(str(para_id)) if pm else None
            if raw_pg:
                target_pg = int(raw_pg)
        if not target_pg or target_pg < 1:
            return {"ok": True, "skipped": True, "reason": "unmapped_anchor"}
        if not force and target_pg == last_pushed_pg:
            return {"ok": True, "skipped": True, "reason": "same_page", "page": target_pg}

        with self._doc_lock(key):
            if self.effective_place_fallback():
                with self._lock:
                    cur = self._state["managed_docs"][key]
                    cur["fallback_page"] = target_pg
                    cur["last_pushed_at"] = caller_at
                    cur["last_pushed_page"] = target_pg
                    cur["place"] = None
                    self._bump_rev_unlocked(cur)
                    self._save_state()
                self.notify_consumers("document_updated", consumer=c, external_id=external_id, state=cur.get("state"))
                return {
                    "ok": True,
                    "mode": "fallback",
                    "page": target_pg,
                    "fallback_page": target_pg,
                    "tablet_page": self._effective_tablet_page(cur),
                }

            self.cloud.mirror(force=False)
            doc = self.cloud.cached_tree.docs.get(doc_id)
            if not doc or doc.is_deleted:
                return {"ok": True, "skipped": True, "reason": "not_on_device"}
            was = doc.hash
            res = self.cloud.set_reading_place(doc.doc_id, pdf_page=target_pg)
            with self._lock:
                cur = self._state["managed_docs"][key]
                # A tablet change not read yet must still look new to the next check
                if cur.get("last_doc_hash") == was:
                    cur["last_doc_hash"] = res["doc_hash"]
                cur["last_pushed_at"] = caller_at
                cur["last_pushed_page"] = target_pg
                cur["fallback_page"] = None
                cur["place"] = None
                self._bump_rev_unlocked(cur)
                self._save_state()
            return {
                "ok": True,
                "mode": "write",
                "page": target_pg,
                "tablet_page": target_pg,
                "fallback_page": None,
                "timestamp": res.get("new_timestamp"),
            }

    def move_managed_doc(
        self,
        consumer: str,
        external_id: str,
        *,
        folder: str,
        mark_finished: bool = False,
        only_if_auto_move_finished: bool = False,
        device: str | None = None,
    ) -> dict[str, Any]:
        """Move a tracked document to a destination folder on the tablet (every tablet without `device`)."""
        if not self.cloud.is_paired():
            raise NotPairedError()
        if only_if_auto_move_finished and self.config.settings_values().get("auto_move_finished", "on") != "on":
            return {"ok": True, "skipped": True, "reason": "auto_move_finished_off"}
        c = _clean_consumer(consumer)
        with self._lock:
            keys = [
                mk for mk, r in self._copies_unlocked(c, external_id)
                if not device or self._rec_device(r) == device
            ]
        if not keys:
            raise CloudError(f"Tracked document not found: {external_id}", status=404)
        results: list[dict[str, Any]] = []
        failure: Exception | None = None
        for mk in keys:
            try:
                results.append(self._move_copy(mk, c, external_id, folder=folder, mark_finished=mark_finished))
            except (NotPairedError, AuthExpiredError):
                raise
            except Exception as exc:
                failure = failure or exc
        if failure is not None:
            raise failure
        lead = next((r for r in results if not r.get("skipped")), results[0])
        return {**lead, "copies": results}

    def _move_copy(
        self, key: str, consumer: str, external_id: str, *, folder: str, mark_finished: bool
    ) -> dict[str, Any]:
        c = consumer
        with self._lock:
            rec = self._state["managed_docs"].get(key) or {}
            if rec.get("consumer") == "":
                rec["consumer"] = c
            if rec.get("removed_on_device") or not rec.get("doc_id"):
                return {"ok": True, "skipped": True, "reason": "not_on_device", "device": self._rec_device(rec)}
            doc_id = str(rec["doc_id"])
            norm_folder = _norm_folder_path(folder)
            if norm_folder and norm_folder == rec.get("base_folder"):
                norm_folder = str(rec.get("folder") or norm_folder)
            elif norm_folder and norm_folder == rec.get("base_finished_folder"):
                norm_folder = str(rec.get("finished_folder") or norm_folder)
        with self._doc_lock(key):
            self.cloud.mirror(force=False)
            doc = self.cloud.cached_tree.docs.get(doc_id)
            if not doc or doc.is_deleted:
                return {"ok": True, "skipped": True, "reason": "not_on_device"}
            parent_id = ""
            if norm_folder:
                dest = self.cloud.ensure_folder_path(norm_folder)
                self.mark_agent_created(dest.doc_id)
                parent_id = dest.doc_id
            moved = False
            was = doc.hash
            if doc.parent != parent_id:
                self.cloud.move_or_rename(doc.doc_id, new_parent_id=parent_id)
                moved = True
            now = _utc_now()
            with self._lock:
                cur = self._state["managed_docs"][key]
                if cur.get("last_doc_hash") == was:
                    cur["last_doc_hash"] = self.cloud.cached_tree.docs[doc.doc_id].hash
                cur["on_device"] = True
                if mark_finished:
                    cur["in_finished"] = True
                    cur["marked_finished"] = True
                    cur["state"] = "in_finished"
                else:
                    in_fin = self._is_in_finished(cur, self.cloud.doc_path(doc.doc_id))
                    cur["in_finished"] = in_fin
                    cur["state"] = "in_finished" if in_fin else "synced"
                cur["last_synced_at"] = now
                cur["state_updated_at"] = now
                cur["error"] = None
                cur["error_stage"] = None
                cur["error_detail"] = None
                cur["error_code"] = None
                self._clear_doc_failure_unlocked(key)
                self._bump_rev_unlocked(cur)
                self._save_state()
                pub = self._public_managed_doc(cur, include_annotations=False)
            if moved:
                self.notify_consumers("document_updated", consumer=c, external_id=external_id, state=pub["state"])
            return {"ok": True, "moved": moved, "device": self._rec_device(cur), "doc_id": doc.doc_id, "folder": norm_folder, "document": pub}

    def remove_managed_doc(self, consumer: str, external_id: str, *, device: str | None = None) -> dict[str, Any]:
        """Move plugin-uploaded copies of a tracked document (one tablet's, or all) to Trash.

        Refuses to delete anything not created by Loam or an agent. Keeps all synced notes.
        """
        if not self.cloud.is_paired():
            raise NotPairedError()
        c = _clean_consumer(consumer)
        with self._lock:
            keys = [
                mk for mk, r in self._copies_unlocked(c, external_id)
                if not device or self._rec_device(r) == device
            ]
        if not keys:
            return {"ok": True, "external_id": external_id, "doc_id": None, "trashed": False}
        results = [self._remove_copy(mk, c, external_id) for mk in keys]
        return {**next((r for r in results if r["trashed"]), results[0]), "copies": results}

    def _remove_copy(self, key: str, consumer: str, external_id: str) -> dict[str, Any]:
        c = consumer
        with self._lock:
            rec = dict(self._state["managed_docs"].get(key) or {})

        with self._doc_lock(key):
            with self._lock:
                self._active_ops[key] = "removing"
            try:
                doc_id = rec.get("doc_id")
                trashed = False
                if doc_id:
                    self.cloud.mirror(force=False)
                    doc = self.cloud.cached_tree.docs.get(doc_id)
                    if doc and not doc.is_deleted:
                        if not self.is_agent_created(doc_id):
                            raise CloudError(
                                "Refused: that file on reMarkable was not created by Loam.",
                                status=403,
                                kind="needs_owner_yes",
                            )
                        self.cloud.delete_item(doc_id, permanent=False)
                        trashed = True

                with self._lock:
                    self._state.setdefault("managed_docs", {}).pop(key, None)
                    self._clear_doc_failure_unlocked(key)
                    self._bump_rev_unlocked()
                    self._save_state()

                self.notify_consumers("document_removed", consumer=c, external_id=external_id, state="none")
                return {"ok": True, "external_id": external_id, "device": self._rec_device(rec), "doc_id": doc_id, "trashed": trashed}
            except (NotPairedError, AuthExpiredError):
                raise
            except Exception as exc:
                self._record_doc_failure(key, c, external_id, stage="remove", exc=exc)
                raise
            finally:
                with self._lock:
                    self._active_ops.pop(key, None)

    @staticmethod
    def _is_in_finished(rec: dict[str, Any], doc_path: str) -> bool:
        """In this tablet's Finished folder, or the shared one from before tablets had their own."""
        for k in ("finished_folder", "base_finished_folder"):
            ff = _norm_folder_path(str(rec.get(k) or ""))
            if ff and doc_path.lower().startswith(f"/{ff.lower()}/"):
                return True
        return False

    # -------- Core Sync Cycle --------

    def run_sync(self, *, force: bool = False, only_managed_key: str | set[str] | None = None) -> dict[str, Any]:
        """Execute one sync cycle: mirror root hash, extract changes for tracked documents,
        and write Markdown notes for opted-in standalone documents & notebooks."""
        if not self._sync_lock.acquire(blocking=False):
            return {"ok": True, "skipped": True, "reason": "sync_already_running"}
        self._syncing = True
        summary: dict[str, Any] = {
            "ok": True,
            "checked_at": _utc_now(),
            "root_changed": False,
            "managed_pulled": [],
            "managed_marked_finished": [],
            "managed_removed_on_device": [],
            "doc_errors": [],
            "documents_synced": [],
            "notebooks_synced": [],
        }
        changed_consumers: set[str] = set()
        only_keys = {only_managed_key} if isinstance(only_managed_key, str) else only_managed_key
        try:
            if not self.cloud.is_paired():
                self.notify_consumers("status_updated")
                return {**summary, "skipped": True, "reason": "not_paired"}

            vals = self.config.settings_values()
            self._state["last_check_at"] = summary["checked_at"]
            self._save_state()

            # 1. Cheap root-hash mirror (engine-wide failure if cloud/auth fails here)
            tree, root_changed, changed_doc_ids = self.cloud.mirror(force=force)
            summary["root_changed"] = root_changed
            summary["root_hash"] = tree.hash
            summary["generation"] = tree.generation

            # 2. Pull tracked peer-plugin documents
            if only_keys is None and self._arrange_device_folders():
                changed_consumers.update(
                    str(r.get("consumer")) for r in self._state["managed_docs"].values()
                    if isinstance(r, dict) and r.get("consumer")
                )
            places_before = {
                mk: r.get("place") for mk, r in (self._state.get("managed_docs") or {}).items() if isinstance(r, dict)
            }
            if vals.get("sync_sent_docs", "on") == "on":
                for mk, rec in list((self._state.get("managed_docs") or {}).items()):
                    if not isinstance(rec, dict):
                        continue
                    if only_keys and mk not in only_keys:
                        continue
                    if mk in self._active_ops:
                        continue
                    doc_id = rec.get("doc_id")
                    if not doc_id:
                        continue
                    consumer = str(rec.get("consumer") or "")
                    eid = str(rec.get("external_id") or mk)
                    try:
                        doc = self.cloud.cached_tree.docs.get(doc_id)
                        if doc is None or doc.is_deleted:
                            if not rec.get("removed_on_device"):
                                now = _utc_now()
                                rec["on_device"] = False
                                rec["removed_on_device"] = True
                                rec["in_finished"] = False
                                rec["place"] = None
                                rec["state"] = "none"
                                rec["state_updated_at"] = now
                                rec["error"] = None
                                rec["error_stage"] = None
                                rec["error_detail"] = None
                                rec["error_code"] = None
                                self._clear_doc_failure_unlocked(mk)
                                self._bump_rev_unlocked(rec)
                                summary["managed_removed_on_device"].append(eid)
                                if consumer:
                                    changed_consumers.add(consumer)
                            continue

                        in_fin = self._is_in_finished(rec, self.cloud.doc_path(doc.doc_id))
                        prev_in_fin = bool(rec.get("in_finished"))
                        if rec.get("removed_on_device") or prev_in_fin != in_fin:
                            now = _utc_now()
                            rec["on_device"] = True
                            rec["removed_on_device"] = False
                            rec["in_finished"] = in_fin
                            rec["state"] = "in_finished" if in_fin else "synced"
                            rec["state_updated_at"] = now
                            rec["error"] = None
                            rec["error_stage"] = None
                            rec["error_detail"] = None
                            rec["error_code"] = None
                            self._bump_rev_unlocked(rec)
                            if consumer:
                                changed_consumers.add(consumer)

                        hash_changed = doc.hash != rec.get("last_doc_hash")
                        if not force and not hash_changed:
                            continue

                        pulled = self._pull_managed_doc(mk, rec, doc, hash_changed=hash_changed)
                        self._clear_doc_failure_unlocked(mk)
                        summary["managed_pulled"].append(pulled)
                        if pulled.get("marked_finished"):
                            summary["managed_marked_finished"].append(eid)
                        if pulled.get("changed") and consumer:
                            changed_consumers.add(consumer)
                    except (NotPairedError, AuthExpiredError):
                        raise
                    except Exception as doc_exc:
                        err_info = self._record_doc_failure(mk, consumer, eid, stage="sync", exc=doc_exc)
                        summary["doc_errors"].append(err_info)
                        continue

                self._share_places(places_before)

            # 3. Standalone opted-in documents & notebooks -> vault Markdown notes
            if only_keys is None and (root_changed or force):
                self._sync_opt_in_documents(summary, force=force)

            had_pause = bool(self._state.get("paused_since"))
            self._state["last_root_hash"] = self.cloud.cached_tree.hash
            self._state["last_generation"] = self.cloud.cached_tree.generation
            self._state["last_sync_at"] = _utc_now()
            self._state["paused_since"] = None
            self._state["paused_reason"] = None
            self._state["paused_detail"] = None
            if had_pause:
                self._bump_rev_unlocked()
            self._save_state()

            if changed_consumers:
                for cid in sorted(changed_consumers):
                    self.notify_consumers("sync_updated", consumer=cid)
            elif had_pause or root_changed:
                self.notify_consumers("status_updated")
            return summary

        except Exception as exc:
            detail = self.cloud.redact(str(exc))
            plain, det = _plain_engine_error(exc, detail)
            print(f"[remarkable] sync paused: {det}", file=sys.stderr, flush=True)
            now = _utc_now()
            if not self._state.get("paused_since"):
                self._state["paused_since"] = now
            self._state["paused_reason"] = plain
            self._state["paused_detail"] = det[:1200]
            self._bump_rev_unlocked()
            self._save_state()
            self.notify_consumers("status_updated")
            return {
                **summary,
                "ok": False,
                "error": plain,
                "detail": det[:1200],
                "paused_since": self._state["paused_since"],
            }
        finally:
            self._syncing = False
            self._sync_lock.release()

    def _pull_managed_doc(
        self,
        key: str,
        rec: dict[str, Any],
        doc: DocRecord,
        *,
        hash_changed: bool,
    ) -> dict[str, Any]:
        vals = self.config.settings_values()
        transcribe_on = vals.get("transcribe_handwriting", "on") == "on"
        model = str(rec.get("device_model") or self.effective_device_model())
        eid = str(rec.get("external_id") or key)
        changed = False

        # 1. `finished` tag or move into `finished_folder`
        doc_path = self.cloud.doc_path(doc.doc_id)
        has_fin_tag = any(t.lower() == "finished" for t in doc.tags)
        in_fin_folder = self._is_in_finished(rec, doc_path)
        marked_finished = bool(has_fin_tag or in_fin_folder)
        if marked_finished and not rec.get("marked_finished"):
            rec["marked_finished"] = True
            changed = True
        if bool(rec.get("in_finished")) != in_fin_folder:
            rec["in_finished"] = in_fin_folder
            changed = True

        page_map = self._load_json_file(rec.get("page_map_path"))
        anchor_map = self._load_json_file(rec.get("anchor_cache_path"))
        para_list = list((anchor_map or {}).get("paragraphs") or [])
        para_by_id = {str(p["id"]): p for p in para_list if p.get("id")}
        para_order = [str(p["id"]) for p in para_list if p.get("id")]
        para_idx_map = {pid: i for i, pid in enumerate(para_order)}

        # 2. Reading place (`cPages.lastOpened`) — only advance when tablet actually moved
        lo = read_last_opened(doc.content, doc.metadata)
        rm_pdf_page = lo.get("pdf_page") or lo.get("after_pdf_page") or lo.get("display_page")
        prev_rm_pg = rec.get("last_rm_page")
        last_pushed_pg = rec.get("last_pushed_page")
        if rm_pdf_page and page_map:
            pg_int = int(rm_pdf_page)
            page_moved = (prev_rm_pg is None or int(prev_rm_pg) != pg_int)
            moved_from_push = (hash_changed and last_pushed_pg is not None and int(last_pushed_pg) != pg_int)
            echo_of_push = (last_pushed_pg is not None and int(last_pushed_pg) == pg_int)
            if (page_moved or moved_from_push) and not echo_of_push:
                first_p = first_paragraph_on_page(page_map, pg_int)
                if first_p:
                    cur_place = rec.get("place") or {}
                    if cur_place.get("page") != pg_int or cur_place.get("para_id") != first_p["para_id"]:
                        now_p = _utc_now()
                        rec["place"] = {
                            "page": pg_int,
                            "para_id": first_p["para_id"],
                            "first_line": first_p.get("first_line") or "",
                            "at": now_p,
                        }
                        rec["last_rm_page"] = pg_int
                        rec["last_rm_place_ts"] = now_p
                        rec["last_pushed_page"] = None
                        changed = True

        # 3. Extract annotations from `.rm` pages: highlights, margin notes, inserted pages, page tags
        slots = resolve_pages(doc.content)
        page_tags_map = doc.page_tags
        rm_files_by_page_id = {Path(f.name).stem: f for f in doc.files if f.name.endswith(".rm")}

        spec_for_pdf = spec_for_model(model)
        default_pdf_pt = (
            spec_for_pdf.page_width_mm * 72.0 / 25.4,
            spec_for_pdf.page_height_mm * 72.0 / 25.4,
        )
        att_dir = self.config.attachments_dir
        att_rel_root = self.config.attachments_folder_rel.rstrip("/")
        safe_owner_dir = _safe_key(eid, max_len=96)

        annotations: list[dict[str, Any]] = []
        for slot in slots:
            ptags = list(page_tags_map.get(slot.page_id) or [])
            rm_entry = rm_files_by_page_id.get(slot.page_id)
            if rm_entry is None and not ptags and not slot.is_inserted:
                continue

            parsed: ParsedRmPage | None = None
            if rm_entry is not None:
                rm_bytes = self.cloud.download_blob(rm_entry.hash, rm_entry.name)
                parsed = parse_rm_bytes(
                    rm_bytes,
                    device_model=model,
                    pdf_page_size_pt=(
                        default_pdf_pt if (doc.file_type in ("pdf", "epub") and not slot.is_inserted) else None
                    ),
                )
                if parsed.detected_model:
                    self.cloud.record_detected_model(parsed.detected_model)

            # Case A: Inserted blank page after p. N
            if slot.is_inserted:
                after_pg = slot.after_pdf_page or 1
                anchor = last_paragraph_on_page(page_map, after_pg) if page_map else None
                if parsed is None and not ptags:
                    continue
                has_ink = bool(parsed and (parsed.writing_strokes or parsed.highlighter_strokes or parsed.typed_text))
                if not has_ink and not ptags:
                    continue

                img_rel: str | None = None
                transcription: str | None = None
                needs_review = False
                transcription_error = None
                if parsed is not None:
                    png = render_page_png(
                        parsed,
                        device_model=model,
                        target_width=1000,
                        vertical_scroll=slot.vertical_scroll,
                    )
                    img_hash = hashlib.sha256(png).hexdigest()[:10]
                    rel_path = f"{safe_owner_dir}/inserted_after_p{after_pg}_{img_hash}.png"
                    dst = att_dir / rel_path
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not dst.is_file():
                        dst.write_bytes(png)
                    img_rel = f"{att_rel_root}/{rel_path}"

                    parts = []
                    transcription_error = None
                    if parsed.typed_text:
                        parts.append(parsed.typed_text)
                    if transcribe_on and parsed.writing_strokes:
                        ctx = (para_by_id.get(anchor["para_id"]) or {}).get("text") or "" if anchor else ""
                        _ext, ins_slices = render_page_slices(
                            parsed,
                            device_model=model,
                            target_width=1000,
                            vertical_scroll=slot.vertical_scroll,
                        )
                        tr = self._transcribe_rendered_slices(ins_slices, kind="inserted_page", context_text=ctx)
                        if tr.get("transcription"):
                            parts.append(tr["transcription"])
                        if tr.get("error"):
                            transcription_error = tr["error"]
                        needs_review = bool(tr.get("needs_review"))
                    transcription = "\n\n".join(parts).strip() or None

                ins_ann: dict[str, Any] = {
                    "external_id": f"rm:{doc.doc_id}:ins:{slot.page_id}",
                    "kind": "inserted_page",
                    "page": after_pg,
                    "page_id": slot.page_id,
                    "y_frac": 1.0,
                    "para_id": anchor["para_id"] if anchor else None,
                    "sent_id": None,
                    "scope": 1,
                    "candidate_para_ids": _candidate_para_ids_for_page(page_map, after_pg),
                    "text": f"Inserted page after p. {after_pg}",
                    "raw_text": parsed.typed_text if parsed else "",
                    "transcription": transcription,
                    "ink_image": img_rel,
                    "needs_review": needs_review,
                    "page_tags": ptags,
                    "highlight_color": None,
                }
                if transcription_error:
                    ins_ann["transcription_error"] = transcription_error
                annotations.append(ins_ann)
                continue

            # Case B: Regular page
            pdf_page = slot.pdf_page or slot.display_page
            cand_ids = _candidate_para_ids_for_page(page_map, pdf_page)
            page_had_mark = False

            if parsed is not None:
                # B1. Exact text highlights (`GlyphRange`)
                for hl in parsed.highlights:
                    para_id: str | None = None
                    sent_id: str | None = None
                    scope = 1
                    quote = hl.text
                    if page_map and anchor_map:
                        anc = match_highlight_to_anchor(page_map, anchor_map, hl.text, pdf_page, y_frac=hl.y_frac)
                        if anc:
                            para_id = anc["para_id"]
                            sent_id = anc["sent_id"]
                            scope = int(anc.get("scope") or 1)
                            pi = para_idx_map.get(para_id, -1)
                            if pi >= 0:
                                src_span = " ".join(
                                    (para_by_id.get(pid) or {}).get("text") or ""
                                    for pid in para_order[max(0, pi - 1): pi + 3]
                                )
                                quote = restore_quote(hl.text, src_span)
                    elif page_map:
                        entry = (
                            match_y_to_paragraph(page_map, pdf_page, hl.y_frac)
                            if hl.y_frac is not None
                            else first_paragraph_on_page(page_map, pdf_page)
                        )
                        if entry:
                            para_id = entry["para_id"]

                    annotations.append({
                        "external_id": f"rm:{doc.doc_id}:hl:{slot.page_id}:{hl.content_hash}",
                        "kind": "highlight",
                        "page": pdf_page,
                        "page_id": slot.page_id,
                        "y_frac": hl.y_frac,
                        "para_id": para_id,
                        "sent_id": sent_id,
                        "scope": scope,
                        "candidate_para_ids": cand_ids,
                        "text": quote,
                        "raw_text": hl.text,
                        "transcription": None,
                        "ink_image": None,
                        "needs_review": False,
                        "page_tags": ptags,
                        "highlight_color": hl.color,
                        "_box": _highlight_box(hl),
                    })
                    page_had_mark = True

                # B2. Margin handwriting stroke groups
                for grp in parsed.stroke_groups:
                    entry = match_y_to_paragraph(page_map, pdf_page, grp.y_frac) if page_map else None
                    para_id = entry["para_id"] if entry else None
                    png = render_stroke_group_png(grp)
                    rel_path = f"{safe_owner_dir}/p{pdf_page}_g{grp.group_index}_{grp.content_hash[:8]}.png"
                    dst = att_dir / rel_path
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not dst.is_file():
                        dst.write_bytes(png)
                    img_rel = f"{att_rel_root}/{rel_path}"

                    transcription = None
                    transcription_error = None
                    needs_review = False
                    ctx = (para_by_id.get(para_id) or {}).get("text") or "" if para_id else ""
                    if transcribe_on:
                        tr = self.vision.transcribe(png, context_text=ctx, kind="margin_note")
                        transcription = tr.get("transcription") or None
                        transcription_error = tr.get("error") or None
                        needs_review = bool(tr.get("needs_review"))

                    snippet = ctx[:220] if ctx else (entry.get("first_line") or "" if entry else f"Margin note on p. {pdf_page}")
                    mn_ann: dict[str, Any] = {
                        "external_id": f"rm:{doc.doc_id}:ink:{slot.page_id}:{grp.content_hash}",
                        "kind": "margin_note",
                        "page": pdf_page,
                        "page_id": slot.page_id,
                        "y_frac": grp.y_frac,
                        "para_id": para_id,
                        "sent_id": None,
                        "scope": 1,
                        "candidate_para_ids": cand_ids,
                        "text": snippet,
                        "raw_text": "",
                        "transcription": transcription,
                        "ink_image": img_rel,
                        "needs_review": needs_review,
                        "page_tags": ptags,
                        "highlight_color": None,
                    }
                    if transcription_error:
                        mn_ann["transcription_error"] = transcription_error
                    annotations.append(mn_ann)
                    page_had_mark = True

            # B3. Page-only tags
            if ptags and not page_had_mark:
                first_p = first_paragraph_on_page(page_map, pdf_page) if page_map else None
                annotations.append({
                    "external_id": f"rm:{doc.doc_id}:ptag:{slot.page_id}",
                    "kind": "page_tag",
                    "page": pdf_page,
                    "page_id": slot.page_id,
                    "y_frac": 0.0,
                    "para_id": first_p["para_id"] if first_p else None,
                    "sent_id": None,
                    "scope": 1,
                    "candidate_para_ids": cand_ids,
                    "text": (first_p.get("first_line") if first_p else "") or f"Tagged page {pdf_page}",
                    "raw_text": "",
                    "transcription": None,
                    "ink_image": None,
                    "needs_review": False,
                    "page_tags": ptags,
                    "highlight_color": None,
                })

        annotations = _join_highlight_annotations(annotations, page_map, anchor_map)

        ann_hash = hashlib.sha256(
            json.dumps(annotations, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        prev_hash = str(rec.get("annotations_hash") or "")
        ann_changed = (ann_hash != prev_hash) and (bool(annotations) or bool(rec.get("annotations")))
        if ann_changed:
            rec["annotations"] = annotations
            rec["annotations_hash"] = ann_hash
            rec["annotations_revision"] = int(rec.get("annotations_revision") or 0) + 1
            changed = True
        elif not prev_hash and not annotations:
            rec["annotations_hash"] = ann_hash

        now = _utc_now()
        rec["last_doc_hash"] = doc.hash
        rec["on_device"] = True
        rec["removed_on_device"] = False
        rec["state"] = "in_finished" if in_fin_folder else "synced"
        rec["last_synced_at"] = now
        rec["error"] = None
        rec["error_stage"] = None
        rec["error_detail"] = None
        rec["error_code"] = None
        if changed:
            rec["state_updated_at"] = now
            self._bump_rev_unlocked(rec)

        return {
            "external_id": eid,
            "doc_id": doc.doc_id,
            "marked_finished": marked_finished,
            "annotations_count": len(annotations),
            "annotations_changed": ann_changed,
            "changed": changed,
            "page": rm_pdf_page,
        }

    # -------- Standalone Opt-in Documents & Notebooks -> Vault Markdown notes --------

    def _sync_opt_in_documents(self, summary: dict[str, Any], *, force: bool = False) -> None:
        by_doc_managed = self._managed_keys_by_doc_id()
        synced_docs: dict[str, Any] = self._state.setdefault("synced_docs", {})

        for doc in self.cloud.cached_tree.docs.values():
            if doc.is_folder or doc.is_deleted or doc.doc_id in by_doc_managed:
                continue
            reason = self.opt_in_reason(doc)
            if reason == "off":
                continue
            prev = synced_docs.get(doc.doc_id)
            if prev and prev.get("last_doc_hash") == doc.hash and not prev.get("removed_from_remarkable") and not force:
                continue

            try:
                if doc.file_type in ("pdf", "epub"):
                    rel = self._write_document_note(doc)
                    synced_docs[doc.doc_id] = {
                        "kind": "document",
                        "name": doc.visible_name,
                        "vault_rel": rel,
                        "last_doc_hash": doc.hash,
                        "removed_from_remarkable": False,
                        "synced_at": _utc_now(),
                    }
                    summary["documents_synced"].append({"doc_id": doc.doc_id, "name": doc.visible_name, "path": rel})
                else:
                    rel = self._write_notebook_note(doc)
                    synced_docs[doc.doc_id] = {
                        "kind": "notebook",
                        "name": doc.visible_name,
                        "vault_rel": rel,
                        "last_doc_hash": doc.hash,
                        "removed_from_remarkable": False,
                        "synced_at": _utc_now(),
                    }
                    summary["notebooks_synced"].append({"doc_id": doc.doc_id, "name": doc.visible_name, "path": rel})
            except (NotPairedError, AuthExpiredError):
                raise
            except Exception as doc_exc:
                detail = self.cloud.redact(str(doc_exc))[:600]
                print(f"[remarkable] opt-in doc={doc.doc_id} ({doc.visible_name}) failed: {detail}", file=sys.stderr, flush=True)
                continue

        # Never delete vault notes when removed from reMarkable — append a quiet notice
        for doc_id, rec in list(synced_docs.items()):
            doc = self.cloud.cached_tree.docs.get(doc_id)
            if (doc is None or doc.is_deleted) and not rec.get("removed_from_remarkable"):
                rec["removed_from_remarkable"] = True
                note_path = self.config.vault_root / rec["vault_rel"]
                if note_path.is_file():
                    raw = note_path.read_text(encoding="utf-8")
                    marker = "*Removed from reMarkable*"
                    if marker not in raw:
                        raw = raw.rstrip() + f"\n\n---\n\n{marker} ({_utc_now()[:10]})\n"
                        note_path.write_text(raw, encoding="utf-8")

    def _transcribe_rendered_slices(
        self,
        slices: list[RenderedPageSlice],
        *,
        kind: str,
        context_text: str = "",
    ) -> dict[str, Any]:
        """Transcribe one or more rendered page slices and stitch them cleanly in reading order."""
        if not slices:
            return {"transcription": None, "needs_review": False, "uncertain_words": [], "slice_count": 0}
        if len(slices) == 1:
            if not slices[0].has_writing:
                return {"transcription": None, "needs_review": False, "uncertain_words": [], "slice_count": 1}
            tr = self.vision.transcribe(slices[0].png_bytes, context_text=context_text, kind=kind)
            return {
                **tr,
                "slice_count": 1,
            }

        chunks: list[tuple[str, float, bool]] = []
        errors: list[str] = []
        needs_review = False
        uncertain_words: list[str] = []
        seen_uncertain: set[str] = set()
        prev_text = ""
        prev_tail = ""
        provider = None
        model_name = None

        for sl in slices:
            if not sl.has_writing:
                continue
            ov_note = prev_tail if (sl.overlap_top and prev_tail) else ""
            tr = self.vision.transcribe(
                sl.png_bytes,
                context_text=context_text,
                kind=kind,
                overlap_note=ov_note,
            )
            if provider is None and tr.get("provider"):
                provider = tr.get("provider")
            if model_name is None and tr.get("model"):
                model_name = tr.get("model")
            if tr.get("needs_review"):
                needs_review = True
            if tr.get("error"):
                errors.append(str(tr["error"]))
            for w in tr.get("uncertain_words") or []:
                ws = str(w).strip()
                if ws and ws not in seen_uncertain:
                    seen_uncertain.add(ws)
                    uncertain_words.append(ws)
            txt = (tr.get("transcription") or "").strip()
            if sl.overlap_top and prev_text and txt:
                txt = _dedupe_overlap_text(prev_text, txt)
            if txt:
                chunks.append((txt, sl.gap_above, sl.overlap_top))
                prev_text = txt
                tail_lines = [ln for ln in txt.splitlines() if ln.strip()][-3:]
                prev_tail = "\n".join(tail_lines)[-350:]

        err_msg = "; ".join(dict.fromkeys(errors)) if errors else None
        if not chunks:
            out_empty: dict[str, Any] = {
                "transcription": None,
                "confident": not needs_review,
                "needs_review": needs_review,
                "uncertain_words": uncertain_words,
                "provider": provider,
                "model": model_name,
                "slice_count": len(slices),
            }
            if err_msg:
                out_empty["error"] = err_msg
            return out_empty

        pieces: list[str] = [chunks[0][0]]
        for txt, gap_above, ov in chunks[1:]:
            sep = "\n\n" if (gap_above >= 35.0 or ov) else "\n"
            pieces.append(sep + txt)
        combined = "".join(pieces).strip()
        out_combined: dict[str, Any] = {
            "transcription": combined or None,
            "confident": not needs_review,
            "needs_review": needs_review,
            "uncertain_words": uncertain_words,
            "provider": provider,
            "model": model_name,
            "slice_count": len(slices),
        }
        if err_msg:
            out_combined["error"] = err_msg
        return out_combined

    def _render_document_markdown(
        self,
        doc: DocRecord,
        *,
        note_dir: Path,
        transcribe: bool,
        save_ink: bool = True,
    ) -> str:
        model = self.effective_device_model()
        att_dir = self.config.attachments_dir
        slots = resolve_pages(doc.content)
        page_tags_map = doc.page_tags
        rm_files = {Path(f.name).stem: f for f in doc.files if f.name.endswith(".rm")}

        # Use standalone map if this EPUB was typeset by reMarkable, so highlight quotes restore cleanly
        smap_info = (self._state.get("standalone_maps") or {}).get(doc.doc_id) or {}
        page_map = self._load_json_file(smap_info.get("page_map_path"))
        anchor_map = self._load_json_file(smap_info.get("anchor_cache_path"))
        para_by_id = {str(p["id"]): p for p in ((anchor_map or {}).get("paragraphs") or []) if p.get("id")}
        para_order = list(para_by_id.keys())
        para_idx_map = {pid: i for i, pid in enumerate(para_order)}

        is_notebook = doc.file_type not in ("pdf", "epub")
        kind_label = "notebook" if is_notebook else "document"
        meta_bits = [f"reMarkable {kind_label}", self.cloud.doc_path(doc.doc_id)]
        if is_notebook:
            meta_bits.append(f"{len(slots)} pages")
        meta_bits.append(f"synced {_utc_now()[:10]}")

        lines = [
            "---",
            'created_by: "[[reMarkable]]"',
            'last_modified_by: "[[reMarkable]]"',
            "---",
            "",
            f"# {doc.visible_name}",
            "",
            "*" + " · ".join(meta_bits) + "*",
            "",
        ]
        if doc.tags:
            lines.append("Tags: " + " ".join(f"#{t}" for t in doc.tags))
            lines.append("")

        for slot in slots:
            rm_entry = rm_files.get(slot.page_id)
            ptags = page_tags_map.get(slot.page_id) or []
            if not is_notebook and rm_entry is None and not ptags:
                continue
            pg_num = slot.pdf_page or slot.display_page
            pg_label = (
                f"Page {slot.display_page}"
                if is_notebook
                else (f"Inserted page after p. {slot.after_pdf_page or 1}" if slot.is_inserted else f"p. {pg_num}")
            )
            parsed = (
                parse_rm_bytes(self.cloud.download_blob(rm_entry.hash, rm_entry.name), device_model=model)
                if rm_entry
                else None
            )
            if parsed and parsed.detected_model:
                self.cloud.record_detected_model(parsed.detected_model)

            lines.append(f"## {pg_label}" + (f" ({', '.join('#' + t for t in ptags)})" if ptags else ""))
            lines.append("")

            if is_notebook:
                if parsed and (parsed.writing_strokes or parsed.highlighter_strokes or parsed.highlights):
                    ext, slices = render_page_slices(
                        parsed,
                        device_model=model,
                        target_width=1000,
                        vertical_scroll=slot.vertical_scroll,
                    )
                    if ext.scrolled:
                        lines.append(f"*Scrolled page · {ext.screens} screens*")
                        lines.append("")
                    if save_ink:
                        for sl in slices:
                            h8 = hashlib.sha256(sl.png_bytes).hexdigest()[:8]
                            if len(slices) == 1:
                                rel_img = f"notebooks/{doc.doc_id[:12]}/p{slot.display_page}_{h8}.png"
                                alt = f"Page {slot.display_page}"
                            else:
                                rel_img = f"notebooks/{doc.doc_id[:12]}/p{slot.display_page}_s{sl.index:02d}_{h8}.png"
                                alt = f"Page {slot.display_page} ({sl.index}/{sl.total})"
                            dst = att_dir / rel_img
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            if not dst.is_file():
                                dst.write_bytes(sl.png_bytes)
                            lines.append(f"![{alt}]({_relative_md_link(dst, note_dir)})")
                            lines.append("")
                    if transcribe and parsed.writing_strokes:
                        tr = self._transcribe_rendered_slices(slices, kind="notebook_page")
                        if tr.get("transcription"):
                            flag = " *(needs review)*" if tr.get("needs_review") else ""
                            lines.append(f"{tr['transcription']}{flag}")
                            lines.append("")
                        if tr.get("error"):
                            lines.append(f"*[Transcription failed: {tr['error']}]*")
                            lines.append("")
                if parsed and parsed.typed_text:
                    lines.append(parsed.typed_text)
                    lines.append("")
                continue

            if parsed:
                for hl in parsed.highlights:
                    quote = hl.text
                    if page_map and anchor_map:
                        anc = match_highlight_to_anchor(page_map, anchor_map, hl.text, pg_num, y_frac=hl.y_frac)
                        if anc:
                            pi = para_idx_map.get(anc["para_id"], -1)
                            if pi >= 0:
                                src_span = " ".join(
                                    (para_by_id.get(pid) or {}).get("text") or ""
                                    for pid in para_order[max(0, pi - 1): pi + 3]
                                )
                                quote = restore_quote(hl.text, src_span)
                    lines.append(f"> {quote}")
                    lines.append("")
                    lines.append(f"*reMarkable · {pg_label} · {hl.color}*")
                    lines.append("")
                if slot.is_inserted and (parsed.writing_strokes or parsed.typed_text):
                    ext, slices = render_page_slices(
                        parsed,
                        device_model=model,
                        target_width=1000,
                        vertical_scroll=slot.vertical_scroll,
                    )
                    if ext.scrolled:
                        lines.append(f"*Scrolled page · {ext.screens} screens*")
                        lines.append("")
                    if save_ink:
                        for sl in slices:
                            h8 = hashlib.sha256(sl.png_bytes).hexdigest()[:8]
                            if len(slices) == 1:
                                rel_img = f"documents/{doc.doc_id[:12]}/ins_{slot.display_page}_{h8}.png"
                                alt = "Inserted page"
                            else:
                                rel_img = f"documents/{doc.doc_id[:12]}/ins_{slot.display_page}_s{sl.index:02d}_{h8}.png"
                                alt = f"Inserted page ({sl.index}/{sl.total})"
                            dst = att_dir / rel_img
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            if not dst.is_file():
                                dst.write_bytes(sl.png_bytes)
                            lines.append(f"![{alt}]({_relative_md_link(dst, note_dir)})")
                            lines.append("")
                    if parsed.typed_text:
                        lines.append(parsed.typed_text)
                        lines.append("")
                    if transcribe and parsed.writing_strokes:
                        tr = self._transcribe_rendered_slices(slices, kind="inserted_page")
                        if tr.get("transcription"):
                            flag = " *(needs review)*" if tr.get("needs_review") else ""
                            lines.append(f"{tr['transcription']}{flag}")
                            lines.append("")
                        if tr.get("error"):
                            lines.append(f"*[Transcription failed: {tr['error']}]*")
                            lines.append("")
                else:
                    if parsed.typed_text:
                        lines.append(parsed.typed_text)
                        lines.append("")
                    for grp in parsed.stroke_groups:
                        png = render_stroke_group_png(grp)
                        if save_ink:
                            rel_img = f"documents/{doc.doc_id[:12]}/p{slot.display_page}_g{grp.group_index}_{grp.content_hash[:8]}.png"
                            dst = att_dir / rel_img
                            dst.parent.mkdir(parents=True, exist_ok=True)
                            if not dst.is_file():
                                dst.write_bytes(png)
                            lines.append(f"![Handwritten margin note]({_relative_md_link(dst, note_dir)})")
                            lines.append("")
                        if transcribe:
                            ctx = ""
                            if page_map and para_by_id:
                                ent = match_y_to_paragraph(page_map, pg_num, grp.y_frac)
                                if ent:
                                    ctx = (para_by_id.get(ent["para_id"]) or {}).get("text") or ""
                            tr = self.vision.transcribe(png, context_text=ctx, kind="margin_note")
                            if tr.get("transcription"):
                                flag = " *(needs review)*" if tr.get("needs_review") else ""
                                lines.append(f"{tr['transcription']}{flag}")
                                lines.append("")
                            if tr.get("error"):
                                lines.append(f"*[Transcription failed: {tr['error']}]*")
                                lines.append("")

        return "\n".join(lines).rstrip() + "\n"

    def _write_document_note(self, doc: DocRecord) -> str:
        transcribe_on = self.config.settings_values().get("transcribe_handwriting", "on") == "on"
        out_dir = self.config.documents_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{_safe_filename(doc.visible_name)}.md"
        note_path = out_dir / fname
        rel_vault = f"{self.config.documents_folder_rel.rstrip('/')}/{fname}"
        md = self._render_document_markdown(doc, note_dir=out_dir, transcribe=transcribe_on, save_ink=True)
        tmp = note_path.with_suffix(".md.tmp")
        tmp.write_text(md, encoding="utf-8")
        os.replace(tmp, note_path)
        return rel_vault

    def _write_notebook_note(self, doc: DocRecord) -> str:
        transcribe_on = self.config.settings_values().get("transcribe_handwriting", "on") == "on"
        out_dir = self.config.notebooks_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{_safe_filename(doc.visible_name)}.md"
        note_path = out_dir / fname
        rel_vault = f"{self.config.notebooks_folder_rel.rstrip('/')}/{fname}"
        md = self._render_document_markdown(doc, note_dir=out_dir, transcribe=transcribe_on, save_ink=True)
        tmp = note_path.with_suffix(".md.tmp")
        tmp.write_text(md, encoding="utf-8")
        os.replace(tmp, note_path)
        return rel_vault

    def sync_single_doc_to_vault(self, doc_ref: str) -> dict[str, Any]:
        """Write/update a single document's or notebook's vault note on demand."""
        self.cloud.mirror(force=False)
        doc = self.cloud.resolve_doc(doc_ref)
        if not doc or doc.is_folder:
            raise CloudError(f"Document not found on reMarkable: {doc_ref!r}", status=404)
        is_doc = doc.file_type in ("pdf", "epub")
        rel = self._write_document_note(doc) if is_doc else self._write_notebook_note(doc)
        with self._lock:
            self._state.setdefault("synced_docs", {})[doc.doc_id] = {
                "kind": "document" if is_doc else "notebook",
                "name": doc.visible_name,
                "vault_rel": rel,
                "last_doc_hash": doc.hash,
                "removed_from_remarkable": False,
                "synced_at": _utc_now(),
            }
            self._save_state()
        return {"ok": True, "doc_id": doc.doc_id, "name": doc.visible_name, "kind": "document" if is_doc else "notebook", "path": rel}

    # -------- Agent operations (unrestricted read; delete guarded) --------

    def agent_read_document(
        self,
        doc_ref: str,
        *,
        pages: str | None = None,
        include_images: bool = True,
        transcribe: bool = True,
        include_text: bool = False,
        only_annotated: bool = False,
    ) -> dict[str, Any]:
        """Read ANY document or notebook on the reMarkable (never gated by opt-in sync rules)."""
        self.cloud.mirror()
        doc = self.cloud.resolve_doc(doc_ref)
        if not doc:
            raise CloudError(f"Document not found on reMarkable: {doc_ref!r}", status=404)
        if doc.is_folder:
            return {
                "document": self.cloud.summarize_doc(doc),
                "children": self.cloud.list_items(folder=doc.doc_id, refresh=False),
            }

        model = self.effective_device_model()
        slots = resolve_pages(doc.content)
        page_tags_map = doc.page_tags
        rm_files = {Path(f.name).stem: f for f in doc.files if f.name.endswith(".rm")}

        pdf_bytes: bytes | None = None
        pdf_entry = doc.find_file(".pdf")
        if pdf_entry is not None:
            pdf_bytes = self.cloud.download_blob(pdf_entry.hash, pdf_entry.name)

        total = len(slots)
        pdf_page_sizes: dict[int, tuple[float, float]] = {}
        pdf_texts: dict[int, str] = {}
        if pdf_bytes:
            pdoc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
            try:
                if total == 0:
                    total = len(pdoc)
                for idx_p in range(len(pdoc)):
                    r = pdoc[idx_p].rect
                    pdf_page_sizes[idx_p] = (float(r.width), float(r.height))
                if include_text:
                    for idx_p in range(len(pdoc)):
                        pdf_texts[idx_p] = pdoc[idx_p].get_text("text").strip()
            finally:
                pdoc.close()

        if only_annotated:
            annotated_nums = []
            for pnum in range(1, total + 1):
                slot = slots[pnum - 1] if pnum - 1 < len(slots) else None
                pid = slot.page_id if slot else str(pnum - 1)
                if pid in rm_files or (page_tags_map.get(pid) or []) or (slot and slot.is_inserted):
                    annotated_nums.append(pnum)
            if pages:
                wanted = set(_parse_page_selection(pages, total, max_pages=total))
                selected = [p for p in annotated_nums if p in wanted][:50]
            else:
                selected = annotated_nums[:50]
        else:
            selected = _parse_page_selection(pages, total)

        page_results: list[dict[str, Any]] = []
        render_dir = self.config.renders_dir / doc.doc_id
        if include_images:
            render_dir.mkdir(parents=True, exist_ok=True)

        for pnum in selected:
            slot = slots[pnum - 1] if pnum - 1 < len(slots) else None
            pid = slot.page_id if slot else str(pnum - 1)
            rm_entry = rm_files.get(pid)
            pdf_idx = slot.orig_pdf_page if slot else (pnum - 1)
            pg_pt = pdf_page_sizes.get(pdf_idx) if (pdf_idx is not None and not (slot and slot.is_inserted)) else None
            parsed = (
                parse_rm_bytes(
                    self.cloud.download_blob(rm_entry.hash, rm_entry.name),
                    device_model=model,
                    pdf_page_size_pt=pg_pt,
                )
                if rm_entry
                else None
            )
            if parsed and parsed.detected_model:
                self.cloud.record_detected_model(parsed.detected_model)

            img_path_str: str | None = None
            img_paths: list[str] = []
            slice_meta: list[dict[str, Any]] = []
            is_free_canvas = (pdf_bytes is None) or bool(slot and slot.is_inserted) or (pdf_idx is None)
            vs = slot.vertical_scroll if slot else None
            page_ext: PageExtent | None = None
            rendered_slices: list[RenderedPageSlice] = []

            if is_free_canvas:
                page_ext = page_vertical_extent(parsed, device_model=model, vertical_scroll=vs)
                if include_images or (transcribe and parsed and parsed.writing_strokes):
                    page_ext, rendered_slices = render_page_slices(
                        parsed,
                        device_model=model,
                        target_width=1000,
                        vertical_scroll=vs,
                    )
                if include_images and rendered_slices:
                    for sl in rendered_slices:
                        h8 = hashlib.sha256(sl.png_bytes).hexdigest()[:8]
                        if len(rendered_slices) == 1:
                            img_file = render_dir / f"p{pnum}_{h8}.png"
                        else:
                            img_file = render_dir / f"p{pnum}_s{sl.index:02d}_{h8}.png"
                        if not img_file.is_file():
                            img_file.write_bytes(sl.png_bytes)
                        path_s = str(img_file)
                        img_paths.append(path_s)
                        if page_ext.scrolled:
                            slice_meta.append({
                                "slice": sl.index,
                                "y_start": round(sl.y_start, 1),
                                "y_end": round(sl.y_end, 1),
                                "width": sl.width,
                                "height": sl.height,
                                "image_path": path_s,
                            })
                    img_path_str = img_paths[0] if img_paths else None
                elif page_ext.scrolled and rendered_slices:
                    slice_meta = [
                        {
                            "slice": sl.index,
                            "y_start": round(sl.y_start, 1),
                            "y_end": round(sl.y_end, 1),
                        }
                        for sl in rendered_slices
                    ]
            else:
                png_bytes: bytes | None = None
                if include_images or (transcribe and parsed and parsed.writing_strokes):
                    png_bytes = render_page_png(
                        parsed,
                        pdf_bytes=pdf_bytes,
                        pdf_page_index=pdf_idx,
                        device_model=model,
                        target_width=1000,
                    )
                if include_images and png_bytes is not None:
                    h8 = hashlib.sha256(png_bytes).hexdigest()[:8]
                    img_file = render_dir / f"p{pnum}_{h8}.png"
                    if not img_file.is_file():
                        img_file.write_bytes(png_bytes)
                    img_path_str = str(img_file)
                    img_paths = [img_path_str]

            handwriting_notes: list[dict[str, Any]] = []
            if parsed and parsed.writing_strokes:
                if doc.file_type in ("pdf", "epub") and not (slot and slot.is_inserted):
                    for grp in parsed.stroke_groups:
                        crop = render_stroke_group_png(grp)
                        tr = self.vision.transcribe(crop, kind="margin_note") if transcribe else {}
                        hw_item: dict[str, Any] = {
                            **grp.to_dict(),
                            "transcription": tr.get("transcription"),
                            "needs_review": bool(tr.get("needs_review")),
                        }
                        if tr.get("error"):
                            hw_item["transcription_error"] = tr["error"]
                        handwriting_notes.append(hw_item)
                elif rendered_slices:
                    hw_kind = "inserted_page" if (slot and slot.is_inserted) else "notebook_page"
                    tr = self._transcribe_rendered_slices(rendered_slices, kind=hw_kind) if transcribe else {}
                    hw_note: dict[str, Any] = {
                        "group_index": 0,
                        "region": "full_page",
                        "transcription": tr.get("transcription"),
                        "needs_review": bool(tr.get("needs_review")),
                    }
                    if tr.get("error"):
                        hw_note["transcription_error"] = tr["error"]
                    if page_ext and page_ext.scrolled:
                        hw_note["screens"] = page_ext.screens
                        hw_note["slices"] = len(rendered_slices)
                    handwriting_notes.append(hw_note)

            screens = page_ext.screens if page_ext else 1
            entry_out: dict[str, Any] = {
                "page": pnum,
                "page_id": pid,
                "pdf_page": slot.pdf_page if slot else pnum,
                "is_inserted": slot.is_inserted if slot else False,
                "after_pdf_page": slot.after_pdf_page if slot else None,
                "screens": screens,
                "page_tags": page_tags_map.get(pid) or [],
                "highlights": [h.to_dict() for h in (parsed.highlights if parsed else [])],
                "typed_text": parsed.typed_text if parsed else "",
                "handwriting": handwriting_notes,
                "image_path": img_path_str,
            }
            if include_images:
                entry_out["image_paths"] = img_paths
            if page_ext and page_ext.scrolled:
                entry_out["scrolled"] = True
                entry_out["canvas_height"] = page_ext.canvas_height
                entry_out["content_height"] = page_ext.content_height
                if page_ext.vertical_scroll is not None:
                    entry_out["vertical_scroll"] = round(page_ext.vertical_scroll, 1)
                if slice_meta:
                    entry_out["slices"] = slice_meta
            if include_text and pdf_idx is not None and not (slot and slot.is_inserted):
                entry_out["pdf_text"] = pdf_texts.get(pdf_idx, "")
            page_results.append(entry_out)

        return {
            "document": self.cloud.summarize_doc(doc),
            "place": read_last_opened(doc.content, doc.metadata),
            "total_pages": total,
            "returned_pages": selected,
            "pages": page_results,
        }

    def agent_annotations(
        self,
        doc_ref: str,
        *,
        transcribe: bool = True,
        include_images: bool = False,
    ) -> dict[str, Any]:
        """Extract ALL annotations (highlights, handwriting, typed text, inserted pages, page tags)
        across an entire document of any length by scanning only annotated pages."""
        self.cloud.mirror()
        doc = self.cloud.resolve_doc(doc_ref)
        if not doc or doc.is_folder:
            raise CloudError(f"Document not found on reMarkable: {doc_ref!r}", status=404)

        model = self.effective_device_model()
        slots = resolve_pages(doc.content)
        page_tags_map = doc.page_tags
        rm_files = {Path(f.name).stem: f for f in doc.files if f.name.endswith(".rm")}

        smap_info = (self._state.get("standalone_maps") or {}).get(doc.doc_id) or {}
        if not smap_info:
            for mrec in (self._state.get("managed_docs") or {}).values():
                if isinstance(mrec, dict) and mrec.get("doc_id") == doc.doc_id:
                    smap_info = mrec
                    break
        page_map = self._load_json_file(smap_info.get("page_map_path"))
        anchor_map = self._load_json_file(smap_info.get("anchor_cache_path"))
        para_by_id = {str(p["id"]): p for p in ((anchor_map or {}).get("paragraphs") or []) if p.get("id")}
        para_order = list(para_by_id.keys())
        para_idx_map = {pid: i for i, pid in enumerate(para_order)}

        spec = spec_for_model(model)
        default_pdf_pt = (spec.page_width_mm * 72.0 / 25.4, spec.page_height_mm * 72.0 / 25.4)
        crop_dir = self.config.renders_dir / doc.doc_id / "crops"
        if include_images:
            crop_dir.mkdir(parents=True, exist_ok=True)

        items: list[dict[str, Any]] = []
        annotated_pages: list[int] = []

        for slot in slots:
            ptags = list(page_tags_map.get(slot.page_id) or [])
            rm_entry = rm_files.get(slot.page_id)
            if rm_entry is None and not ptags and not slot.is_inserted:
                continue
            parsed = (
                parse_rm_bytes(
                    self.cloud.download_blob(rm_entry.hash, rm_entry.name),
                    device_model=model,
                    pdf_page_size_pt=(
                        default_pdf_pt if (doc.file_type in ("pdf", "epub") and not slot.is_inserted) else None
                    ),
                )
                if rm_entry
                else None
            )
            if parsed and parsed.detected_model:
                self.cloud.record_detected_model(parsed.detected_model)

            pg_num = slot.after_pdf_page if slot.is_inserted else (slot.pdf_page or slot.display_page)
            page_items_before = len(items)

            if slot.is_inserted and ((parsed and (parsed.writing_strokes or parsed.highlighter_strokes or parsed.typed_text)) or ptags):
                img_path: str | None = None
                img_paths_ann: list[str] = []
                tr_text: str | None = None
                needs_rev = False
                ins_ext: PageExtent | None = None
                tr_err = None
                if parsed:
                    ins_ext, ins_slices = render_page_slices(
                        parsed,
                        device_model=model,
                        target_width=1000,
                        vertical_scroll=slot.vertical_scroll,
                    )
                    if include_images:
                        for sl in ins_slices:
                            h8 = hashlib.sha256(sl.png_bytes).hexdigest()[:8]
                            if len(ins_slices) == 1:
                                fp = crop_dir / f"ins_after_p{pg_num}_{h8}.png"
                            else:
                                fp = crop_dir / f"ins_after_p{pg_num}_s{sl.index:02d}_{h8}.png"
                            if not fp.is_file():
                                fp.write_bytes(sl.png_bytes)
                            img_paths_ann.append(str(fp))
                        img_path = img_paths_ann[0] if img_paths_ann else None
                    parts = [parsed.typed_text] if parsed.typed_text else []
                    if transcribe and parsed.writing_strokes:
                        tr = self._transcribe_rendered_slices(ins_slices, kind="inserted_page")
                        if tr.get("transcription"):
                            parts.append(tr["transcription"])
                        if tr.get("error"):
                            tr_err = tr["error"]
                        needs_rev = bool(tr.get("needs_review"))
                    tr_text = "\n\n".join(parts).strip() or None
                ins_item: dict[str, Any] = {
                    "kind": "inserted_page",
                    "display_page": slot.display_page,
                    "after_pdf_page": pg_num,
                    "page_id": slot.page_id,
                    "screens": ins_ext.screens if ins_ext else 1,
                    "transcription": tr_text,
                    "needs_review": needs_rev,
                    "page_tags": ptags,
                    "image_path": img_path,
                }
                if tr_err:
                    ins_item["transcription_error"] = tr_err
                if ins_ext and ins_ext.scrolled:
                    ins_item["scrolled"] = True
                if include_images and img_paths_ann:
                    ins_item["image_paths"] = img_paths_ann
                items.append(ins_item)
            elif parsed is not None:
                for hl in parsed.highlights:
                    quote = hl.text
                    if page_map and anchor_map and pg_num:
                        anc = match_highlight_to_anchor(page_map, anchor_map, hl.text, int(pg_num), y_frac=hl.y_frac)
                        if anc:
                            pi = para_idx_map.get(anc["para_id"], -1)
                            if pi >= 0:
                                src_span = " ".join(
                                    (para_by_id.get(pid) or {}).get("text") or ""
                                    for pid in para_order[max(0, pi - 1): pi + 3]
                                )
                                quote = restore_quote(hl.text, src_span)
                    items.append({
                        "kind": "highlight",
                        "page": pg_num,
                        "display_page": slot.display_page,
                        "page_id": slot.page_id,
                        "color": hl.color,
                        "text": quote,
                        "y_frac": hl.y_frac,
                        "page_tags": ptags,
                    })
                if parsed.typed_text:
                    items.append({
                        "kind": "typed_text",
                        "page": pg_num,
                        "display_page": slot.display_page,
                        "page_id": slot.page_id,
                        "text": parsed.typed_text,
                        "page_tags": ptags,
                    })
                if parsed.writing_strokes:
                    if doc.file_type in ("pdf", "epub"):
                        for grp in parsed.stroke_groups:
                            png = render_stroke_group_png(grp)
                            img_path = None
                            if include_images:
                                fp = crop_dir / f"p{slot.display_page}_g{grp.group_index}_{grp.content_hash[:8]}.png"
                                if not fp.is_file():
                                    fp.write_bytes(png)
                                img_path = str(fp)
                            tr = self.vision.transcribe(png, kind="margin_note") if transcribe else {}
                            mn_item: dict[str, Any] = {
                                "kind": "margin_note",
                                "page": pg_num,
                                "display_page": slot.display_page,
                                "page_id": slot.page_id,
                                "y_frac": grp.y_frac,
                                "transcription": tr.get("transcription"),
                                "needs_review": bool(tr.get("needs_review")),
                                "page_tags": ptags,
                                "image_path": img_path,
                            }
                            if tr.get("error"):
                                mn_item["transcription_error"] = tr["error"]
                            items.append(mn_item)
                    else:
                        nb_ext, nb_slices = render_page_slices(
                            parsed,
                            device_model=model,
                            target_width=1000,
                            vertical_scroll=slot.vertical_scroll,
                        )
                        img_path = None
                        img_paths_nb: list[str] = []
                        if include_images:
                            for sl in nb_slices:
                                h8 = hashlib.sha256(sl.png_bytes).hexdigest()[:8]
                                if len(nb_slices) == 1:
                                    fp = crop_dir / f"p{slot.display_page}_{h8}.png"
                                else:
                                    fp = crop_dir / f"p{slot.display_page}_s{sl.index:02d}_{h8}.png"
                                if not fp.is_file():
                                    fp.write_bytes(sl.png_bytes)
                                img_paths_nb.append(str(fp))
                            img_path = img_paths_nb[0] if img_paths_nb else None
                        tr = self._transcribe_rendered_slices(nb_slices, kind="notebook_page") if transcribe else {}
                        nb_item: dict[str, Any] = {
                            "kind": "handwriting_page",
                            "page": pg_num,
                            "display_page": slot.display_page,
                            "page_id": slot.page_id,
                            "screens": nb_ext.screens,
                            "transcription": tr.get("transcription"),
                            "needs_review": bool(tr.get("needs_review")),
                            "page_tags": ptags,
                            "image_path": img_path,
                        }
                        if tr.get("error"):
                            nb_item["transcription_error"] = tr["error"]
                        if nb_ext.scrolled:
                            nb_item["scrolled"] = True
                        if include_images and img_paths_nb:
                            nb_item["image_paths"] = img_paths_nb
                        items.append(nb_item)

            if ptags and len(items) == page_items_before:
                items.append({
                    "kind": "page_tag",
                    "page": pg_num,
                    "display_page": slot.display_page,
                    "page_id": slot.page_id,
                    "page_tags": ptags,
                })
            if len(items) > page_items_before:
                annotated_pages.append(slot.display_page)

        return {
            "document": self.cloud.summarize_doc(doc),
            "place": read_last_opened(doc.content, doc.metadata),
            "total_pages": len(slots),
            "annotated_pages": annotated_pages,
            "total_annotations": len(items),
            "annotations": items,
        }

    def agent_export(
        self,
        doc_ref: str,
        *,
        fmt: str = "pdf",
        pages: str | None = None,
        output_path: str | None = None,
        transcribe: bool = True,
    ) -> dict[str, Any]:
        """Export a document as `pdf` (annotated composite), `png` (rendered pages),
        `markdown` (annotation note), or `original` (untouched PDF/EPUB blob)."""
        self.cloud.mirror()
        doc = self.cloud.resolve_doc(doc_ref)
        if not doc or doc.is_folder:
            raise CloudError(f"Document not found on reMarkable: {doc_ref!r}", status=404)

        eff_fmt = (fmt or "pdf").strip().lower()
        if eff_fmt not in ("pdf", "png", "markdown", "original"):
            raise ValueError("format must be one of: pdf, png, markdown, original.")

        export_root = self.config.renders_dir / "exports" / doc.doc_id
        safe_title = _safe_filename(doc.visible_name)
        model = self.effective_device_model()

        def _dest_file(default_name: str) -> Path:
            if output_path and output_path.strip():
                p = resolve_vault_output_path(output_path, self.config.vault_root)
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
            export_root.mkdir(parents=True, exist_ok=True)
            return export_root / default_name

        if eff_fmt == "original":
            blob_entry = doc.find_file(".pdf") or doc.find_file(".epub")
            if blob_entry is None:
                raise CloudError("This document is a notebook with no original PDF or EPUB blob; export as 'pdf', 'png', or 'markdown'.", status=400)
            ext = Path(blob_entry.name).suffix.lower() or ".pdf"
            data = self.cloud.download_blob(blob_entry.hash, blob_entry.name)
            dst = _dest_file(f"{safe_title}{ext}")
            dst.write_bytes(data)
            return {"ok": True, "format": "original", "path": str(dst), "bytes": len(data), "document": self.cloud.summarize_doc(doc)}

        if eff_fmt == "markdown":
            dst = _dest_file(f"{safe_title}.md")
            md = self._render_document_markdown(doc, note_dir=dst.parent, transcribe=transcribe, save_ink=True)
            dst.write_text(md, encoding="utf-8")
            return {"ok": True, "format": "markdown", "path": str(dst), "bytes": len(md.encode("utf-8")), "markdown": md, "document": self.cloud.summarize_doc(doc)}

        slots = resolve_pages(doc.content)
        rm_files = {Path(f.name).stem: f for f in doc.files if f.name.endswith(".rm")}
        pdf_entry = doc.find_file(".pdf")
        pdf_bytes = self.cloud.download_blob(pdf_entry.hash, pdf_entry.name) if pdf_entry else None
        src_pdf = pymupdf.open(stream=pdf_bytes, filetype="pdf") if pdf_bytes else None
        try:
            total = len(slots) or (len(src_pdf) if src_pdf else 0)
            if total <= 0:
                raise CloudError("Document has no renderable pages.", status=400)
            max_sel = 200 if eff_fmt == "pdf" else 50
            selected = _parse_page_selection(pages or ("all" if eff_fmt == "pdf" else None), total, max_pages=max_sel)

            if eff_fmt == "png":
                if output_path and output_path.strip():
                    out_dir = resolve_vault_output_path(output_path, self.config.vault_root)
                else:
                    out_dir = export_root / "pages"
                out_dir.mkdir(parents=True, exist_ok=True)
                files: list[str] = []
                page_screens: dict[str, int] = {}
                for pnum in selected:
                    slot = slots[pnum - 1] if pnum - 1 < len(slots) else None
                    pid = slot.page_id if slot else str(pnum - 1)
                    is_ins = bool(slot and slot.is_inserted)
                    pdf_idx = slot.orig_pdf_page if slot else (pnum - 1)
                    pg_pt = None
                    has_pdf_bg = bool(src_pdf is not None and not is_ins and pdf_idx is not None and 0 <= pdf_idx < len(src_pdf))
                    if has_pdf_bg and src_pdf is not None and pdf_idx is not None:
                        r = src_pdf[pdf_idx].rect
                        pg_pt = (float(r.width), float(r.height))
                    rm_entry = rm_files.get(pid)
                    parsed = parse_rm_bytes(self.cloud.download_blob(rm_entry.hash, rm_entry.name), device_model=model, pdf_page_size_pt=pg_pt) if rm_entry else None
                    if has_pdf_bg:
                        png = render_page_png(parsed, pdf_bytes=pdf_bytes, pdf_page_index=pdf_idx, device_model=model, target_width=1400)
                        fp = out_dir / f"{safe_title}_p{pnum:03d}.png"
                        fp.write_bytes(png)
                        files.append(str(fp))
                        page_screens[str(pnum)] = 1
                    else:
                        ext, png_slices = render_page_slices(
                            parsed,
                            device_model=model,
                            target_width=1400,
                            vertical_scroll=slot.vertical_scroll if slot else None,
                        )
                        page_screens[str(pnum)] = ext.screens
                        if len(png_slices) == 1:
                            fp = out_dir / f"{safe_title}_p{pnum:03d}.png"
                            fp.write_bytes(png_slices[0].png_bytes)
                            files.append(str(fp))
                        else:
                            for sl in png_slices:
                                fp = out_dir / f"{safe_title}_p{pnum:03d}_s{sl.index:02d}.png"
                                fp.write_bytes(sl.png_bytes)
                                files.append(str(fp))
                return {
                    "ok": True,
                    "format": "png",
                    "pages": selected,
                    "page_screens": page_screens,
                    "files": files,
                    "document": self.cloud.summarize_doc(doc),
                }

            # Annotated composite PDF
            out_pdf = pymupdf.open()
            spec = spec_for_model(model)
            def_w = spec.page_width_mm * 72.0 / 25.4
            def_h = spec.page_height_mm * 72.0 / 25.4
            page_screens_pdf: dict[str, int] = {}
            try:
                for pnum in selected:
                    slot = slots[pnum - 1] if pnum - 1 < len(slots) else None
                    pid = slot.page_id if slot else str(pnum - 1)
                    is_ins = bool(slot and slot.is_inserted)
                    pdf_idx = slot.orig_pdf_page if slot else (pnum - 1)
                    rm_entry = rm_files.get(pid)
                    has_pdf_bg = bool(src_pdf is not None and not is_ins and pdf_idx is not None and 0 <= pdf_idx < len(src_pdf))
                    if has_pdf_bg and rm_entry is None and src_pdf is not None and pdf_idx is not None:
                        out_pdf.insert_pdf(src_pdf, from_page=pdf_idx, to_page=pdf_idx)
                        page_screens_pdf[str(pnum)] = 1
                        continue
                    pg_w, pg_h = def_w, def_h
                    pg_pt = None
                    if has_pdf_bg and src_pdf is not None and pdf_idx is not None:
                        r = src_pdf[pdf_idx].rect
                        pg_w, pg_h = float(r.width), float(r.height)
                        pg_pt = (pg_w, pg_h)
                    parsed = parse_rm_bytes(self.cloud.download_blob(rm_entry.hash, rm_entry.name), device_model=model, pdf_page_size_pt=pg_pt) if rm_entry else None
                    if has_pdf_bg:
                        png = render_page_png(
                            parsed,
                            pdf_bytes=pdf_bytes,
                            pdf_page_index=pdf_idx,
                            device_model=model,
                            target_width=1400,
                        )
                        new_pg = out_pdf.new_page(width=pg_w, height=pg_h)
                        new_pg.insert_image(new_pg.rect, stream=png)
                        page_screens_pdf[str(pnum)] = 1
                    else:
                        vs = slot.vertical_scroll if slot else None
                        ext = page_vertical_extent(parsed, device_model=model, vertical_scroll=vs)
                        page_screens_pdf[str(pnum)] = ext.screens
                        tall_h = def_w * (ext.content_height / max(1, ext.canvas_width))
                        if not ext.scrolled:
                            png = render_page_png(parsed, device_model=model, target_width=1400)
                            new_pg = out_pdf.new_page(width=def_w, height=def_h)
                            new_pg.insert_image(new_pg.rect, stream=png)
                        elif tall_h <= 14000.0:
                            png = render_page_png(
                                parsed,
                                device_model=model,
                                target_width=1400,
                                vertical_scroll=vs,
                            )
                            new_pg = out_pdf.new_page(width=def_w, height=tall_h)
                            new_pg.insert_image(new_pg.rect, stream=png)
                        else:
                            _ext, pdf_slices = render_page_slices(
                                parsed,
                                device_model=model,
                                target_width=1400,
                                vertical_scroll=vs,
                            )
                            for sl in pdf_slices:
                                sl_h = def_w * (sl.height / max(1, sl.width))
                                new_pg = out_pdf.new_page(width=def_w, height=sl_h)
                                new_pg.insert_image(new_pg.rect, stream=sl.png_bytes)
                dst = _dest_file(f"{safe_title} (annotated).pdf")
                out_pdf.save(str(dst), deflate=True)
                return {
                    "ok": True,
                    "format": "pdf",
                    "path": str(dst),
                    "pages": selected,
                    "page_count": len(out_pdf),
                    "page_screens": page_screens_pdf,
                    "bytes": dst.stat().st_size,
                    "document": self.cloud.summarize_doc(doc),
                }
            finally:
                out_pdf.close()
        finally:
            if src_pdf is not None:
                src_pdf.close()

    def agent_upload(
        self,
        local_path: str,
        *,
        folder: str = "",
        name: str | None = None,
        title: str = "",
        author: str = "",
        subtitle: str = "",
        typeset: bool | None = None,
        tags: list[str] | None = None,
        sync_to_vault: bool = False,
        device: str | None = None,
    ) -> dict[str, Any]:
        """Upload any vault-relative or absolute `.pdf` or `.epub` to the reMarkable.

        For `.epub` files, `typeset=None` (default) typesets the EPUB to the active
        device screen using Typst with its own standalone paragraph anchor map (falling
        back to raw EPUB with a warning only if Typst isn't installed). Pass `typeset=True`
        to require typesetting, or `typeset=False` to upload the raw EPUB untouched.
        """
        src = resolve_vault_or_local_file(local_path, self.config.vault_root)
        if not src.is_file():
            raise CloudError(f"File not found: {local_path}", status=404)
        ext = src.suffix.lower().lstrip(".")
        if ext not in ("pdf", "epub"):
            raise CloudError("Only .pdf and .epub files can be uploaded to reMarkable.", status=400)

        model = self.resolve_device(device)
        cache_stem = _safe_key(f"upload_{src.stem}_{hashlib.sha256(str(src).encode('utf-8')).hexdigest()[:8]}")
        try:
            artifact_path, upload_fmt, page_map, map_path, anchor_path, warning = self._prepare_upload_artifact(
                src,
                cache_stem=cache_stem,
                title=title or (name or ""),
                author=author,
                subtitle=subtitle,
                fmt=ext,
                device_model=model,
                typeset=typeset if ext == "epub" else False,
            )
        except TypesetOOMError as exc:
            raise CloudError(str(exc), status=413, kind="too_large") from None
        except TypstMissingError as exc:
            raise CloudError(str(exc), status=503, kind="typst_missing") from None

        parent_id = ""
        norm_folder = _norm_folder_path(folder)
        if norm_folder:
            fdoc = self.cloud.ensure_folder_path(norm_folder)
            self.mark_agent_created(fdoc.doc_id)
            parent_id = fdoc.doc_id

        doc_name = (name or title or src.stem).strip()
        data = artifact_path.read_bytes()
        page_count = int((page_map or {}).get("page_count") or 0)
        if upload_fmt == "pdf" and page_count <= 0:
            pdoc = pymupdf.open(stream=data, filetype="pdf")
            try:
                page_count = len(pdoc)
            finally:
                pdoc.close()

        rec = self.cloud.upload_document(
            data,
            name=doc_name,
            file_type=upload_fmt,
            parent_id=parent_id,
            page_count=page_count,
            tags=tags,
        )
        self.mark_agent_created(rec.doc_id)
        if map_path or anchor_path:
            with self._lock:
                self._state.setdefault("standalone_maps", {})[rec.doc_id] = {
                    "page_map_path": str(map_path) if map_path else None,
                    "anchor_cache_path": str(anchor_path) if anchor_path else None,
                    "device_model": model,
                    "source_file": src.name,
                }
                self._save_state()
        if sync_to_vault:
            cur = self.config.parse_csv_setting("sync_items")
            if rec.doc_id not in cur:
                cur.append(rec.doc_id)
                self.config.set_csv_setting("sync_items", cur)

        out: dict[str, Any] = {
            "ok": True,
            "typeset": bool(ext == "epub" and upload_fmt == "pdf"),
            "device_model": model if (ext == "epub" and upload_fmt == "pdf") else None,
            "page_count": page_count,
            "sync_to_vault": bool(sync_to_vault),
            "document": self.cloud.summarize_doc(rec),
        }
        if warning:
            out["warning"] = warning
        return out

    def agent_delete(self, doc_ref: str, *, permanent: bool = False, owner_approved: bool = False) -> dict[str, Any]:
        self.cloud.mirror()
        doc = self.cloud.resolve_doc(doc_ref, include_trash=permanent)
        if not doc:
            raise CloudError(f"Document not found on reMarkable: {doc_ref!r}", status=404)
        if not self.is_agent_created(doc.doc_id) and not owner_approved:
            raise CloudError(
                f"Refused: '{doc.visible_name}' ({self.cloud.doc_path(doc.doc_id)}) was not put on the reMarkable by Loam or an agent. "
                "Deleting it waits for the owner's direct yes — ask first, then pass owner_approved=true.",
                status=403,
                kind="needs_owner_yes",
            )
        return self.cloud.delete_item(doc.doc_id, permanent=permanent)

    # -------- First-class `cPages.lastOpened` live-device proof harness --------

    def test_place_write(
        self,
        action: str,
        *,
        doc_ref: str | None = None,
        page: int | None = None,
        fallback: bool | None = None,
    ) -> dict[str, Any]:
        """Interactive live-device proof harness for `cPages.lastOpened` write uptake.

        Actions:
        - `write`: snapshots the target document's current `cPages.lastOpened`, writes `page`
          with a strictly newer CRDT timestamp, and returns verification steps for the owner.
        - `verify`: re-mirrors from cloud and compares remote `cPages.lastOpened` against what
          Loam wrote, reporting whether the write held or was overwritten by the tablet.
        - `restore`: puts the document back to its snapshotted pre-test page.
        - `set_fallback`: switches place mode to `'fallback'` (`Pick up at p. N`) or `'auto'`.
        """
        act = (action or "").strip().lower()
        if act == "set_fallback":
            mode = "fallback" if (fallback is None or fallback) else "auto"
            self.config.set_setting("place_mode", mode)
            with self._lock:
                pt = self._state.setdefault("place_test", {})
                pt["status"] = "failed" if mode == "fallback" else "untested"
                pt["verdict"] = "Fallback active: connected apps show 'Pick up at p. N'." if mode == "fallback" else "Reset to auto."
                self._bump_rev_unlocked()
                self._save_state()
            self.notify_consumers("status_updated")
            return {"ok": True, "place_mode": mode, "fallback_place_mode": self.effective_place_fallback(), "place_test": self._state["place_test"]}

        if not self.cloud.is_paired():
            raise NotPairedError()

        if act == "write":
            self.cloud.mirror(force=True)
            if not doc_ref:
                raise CloudError("Provide `doc` (document name, path, or UUID) to run the lastOpened write test.", status=400)
            doc = self.cloud.resolve_doc(doc_ref)
            if not doc or doc.is_folder:
                raise CloudError(f"Document not found on reMarkable: {doc_ref!r}", status=404)
            before = read_last_opened(doc.content, doc.metadata)
            slots = resolve_pages(doc.content)
            total = len(slots) or int(doc.content.get("pageCount") or 1)
            cur_pg = int(before.get("pdf_page") or before.get("display_page") or 1)
            target_pg = int(page) if page is not None else (min(total, cur_pg + 5) if cur_pg + 5 <= total else max(1, cur_pg - 3))
            if target_pg == cur_pg and total > 1:
                target_pg = 2 if cur_pg == 1 else 1

            written = self.cloud.set_reading_place(doc.doc_id, pdf_page=target_pg)
            snap = {
                "status": "pending",
                "doc_id": doc.doc_id,
                "doc_name": doc.visible_name,
                "doc_path": self.cloud.doc_path(doc.doc_id),
                "before": before,
                "written_page": target_pg,
                "written_page_id": written.get("page_id"),
                "previous_timestamp": written.get("previous_timestamp"),
                "written_timestamp": written.get("new_timestamp"),
                "used_cpages": written.get("used_cpages"),
                "written_at": _utc_now(),
                "verdict": None,
            }
            with self._lock:
                self._state["place_test"] = snap
                self._save_state()
            return {
                "ok": True,
                "place_test": snap,
                "next_steps": [
                    f"1. (Test A — document closed): Keep '{doc.visible_name}' closed on your reMarkable, wake the tablet, wait ~10 s for cloud sync to finish, then open '{doc.visible_name}'. Confirm whether it opens on p. {target_pg}.",
                    f"2. (Test B — document open): Leave '{doc.visible_name}' open on a different page on the tablet, run this write again with another page number, and watch whether it jumps immediately, jumps after close/reopen, or gets overwritten when you turn a page.",
                    "3. Run `remarkable_test_place(action='verify')` to read back the cloud's `.content` `cPages.lastOpened` timestamp and value, or `action='set_fallback'` if the write does not hold.",
                ],
            }

        if act == "verify":
            pt = dict(self._state.get("place_test") or {})
            doc_id = doc_ref or pt.get("doc_id")
            if not doc_id:
                raise CloudError("No pending place test found. Run action='write' first.", status=400)
            self.cloud.mirror(force=True)
            doc = self.cloud.resolve_doc(str(doc_id))
            if not doc:
                raise CloudError(f"Document {doc_id!r} not found in cloud.", status=404)
            after = read_last_opened(doc.content, doc.metadata)
            held = (
                (pt.get("written_page_id") and after.get("page_id") == pt.get("written_page_id"))
                or (pt.get("written_page") and (after.get("pdf_page") == pt.get("written_page") or after.get("display_page") == pt.get("written_page")))
            )
            pt["after"] = after
            pt["verified_at"] = _utc_now()
            pt["held"] = bool(held)
            pt["status"] = "verified" if held else "failed"
            pt["verdict"] = (
                f"Held: cloud still points to p. {after.get('pdf_page') or after.get('display_page')} (timestamp {after.get('timestamp')})."
                if held
                else f"Overwritten: wrote p. {pt.get('written_page')} (ts {pt.get('written_timestamp')}), cloud now has p. {after.get('pdf_page') or after.get('display_page')} (ts {after.get('timestamp')})."
            )
            with self._lock:
                self._state["place_test"] = pt
                self._bump_rev_unlocked()
                self._save_state()
            self.notify_consumers("status_updated")
            return {"ok": True, "place_test": pt}

        if act == "restore":
            pt = dict(self._state.get("place_test") or {})
            doc_id = pt.get("doc_id")
            before = pt.get("before") or {}
            if not doc_id:
                raise CloudError("No saved place test snapshot to restore.", status=400)
            orig_pid = before.get("page_id")
            orig_pg = before.get("pdf_page") or before.get("display_page") or 1
            res = self.cloud.set_reading_place(
                doc_id,
                page_id=orig_pid if orig_pid else None,
                pdf_page=None if orig_pid else int(orig_pg),
            )
            return {"ok": True, "restored": res}

        raise CloudError("action must be one of: write, verify, restore, set_fallback.", status=400)
