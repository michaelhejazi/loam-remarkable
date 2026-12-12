"""Lossless reMarkable .content and .metadata parser/writer (firmware 3.x cPages + legacy).

Preserves every unknown key in `.content` and `.metadata` on round-trip, handles:
- `cPages.pages` fractional-index ordering, `deleted`, `redir` (PDF page mapping),
  and inserted blank pages (pages with no `redir` or `redir.value < 0`).
- `cPages.lastOpened` CRDT LWW timestamp reading and strictly-newer writing.
- Document `tags` and per-page `pageTags` reading and lossless updates.
- Generating initial `.content` and `.metadata` blobs for uploaded PDFs/EPUBs/folders.
"""
from __future__ import annotations

import copy
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any


def unix_ms_str(now_ms: int | None = None) -> str:
    return str(int(now_ms if now_ms is not None else time.time() * 1000))


def parse_crdt_ts(ts: Any) -> tuple[int, int]:
    """Parse Xochitl CRDT timestamp `"<actor>:<counter>"` into `(actor, counter)`."""
    if not isinstance(ts, str) or ":" not in ts:
        return (0, 0)
    left, _, right = ts.partition(":")
    try:
        return (int(left), int(right))
    except ValueError:
        return (0, 0)


def format_crdt_ts(actor: int, counter: int) -> str:
    return f"{int(actor)}:{int(counter)}"


def next_crdt_ts(content: dict[str, Any], current_ts: str | None = None) -> str:
    """Produce a CRDT timestamp strictly greater than `current_ts` and any timestamp
    present in `cPages` under BOTH `(actor, counter)` and `(counter, actor)` orderings.

    Keeps the existing actor ID (>= 1) so the replica entry in `cPages.uuids` remains
    valid, and increments the counter past every observed counter in `cPages`.
    """
    cur_actor, cur_counter = parse_crdt_ts(current_ts)
    max_actor = max(cur_actor, 1)
    max_counter = cur_counter

    cpages = content.get("cPages")
    if isinstance(cpages, dict):
        lo = cpages.get("lastOpened")
        if isinstance(lo, dict):
            a, c = parse_crdt_ts(lo.get("timestamp"))
            max_actor = max(max_actor, a)
            max_counter = max(max_counter, c)
        for p in cpages.get("pages") or []:
            if not isinstance(p, dict):
                continue
            for field in ("idx", "redir", "deleted", "template", "verticalScroll", "scrollTime"):
                obj = p.get(field)
                if isinstance(obj, dict):
                    a, c = parse_crdt_ts(obj.get("timestamp"))
                    max_counter = max(max_counter, c)
                    if a > max_actor:
                        max_actor = a
        # Ensure actor ID matches an entry in uuids if present
        uuids = cpages.get("uuids")
        if isinstance(uuids, list) and uuids:
            valid_actors = [int(u["second"]) for u in uuids if isinstance(u, dict) and isinstance(u.get("second"), int)]
            if valid_actors:
                if cur_actor in valid_actors:
                    max_actor = max(valid_actors)
                else:
                    max_actor = max(valid_actors)

    return format_crdt_ts(max_actor, max_counter + 1)


def _fractional_keys(count: int) -> list[str]:
    """Generate `count` strictly ascending ASCII fractional-index keys like Xochitl (`ba`, `bb`, ...)."""
    if count <= 0:
        return []
    alphabet = "abcdefghijklmnopqrstuvwxyz"
    keys: list[str] = []
    # Fixed-width base-26 keys with leading 'b' guarantee strict lexicographic order
    width = 2
    while (26 ** width) < count:
        width += 1
    for i in range(count):
        n = i
        chars: list[str] = []
        for _ in range(width):
            chars.append(alphabet[n % 26])
            n //= 26
        keys.append("b" + "".join(reversed(chars)))
    return keys


@dataclass(frozen=True)
class PageSlot:
    page_id: str
    display_index: int        # 0-based active page index
    orig_pdf_page: int | None # 0-based original PDF page index, or None if inserted/notebook
    is_inserted: bool         # True if blank page inserted into a PDF/EPUB document
    after_orig_pdf_page: int | None  # 0-based PDF page immediately preceding this inserted page
    idx_value: str            # cPages fractional index string (or "")
    vertical_scroll: float | None = None  # cPages verticalScroll value (if present)

    @property
    def display_page(self) -> int:
        return self.display_index + 1

    @property
    def pdf_page(self) -> int | None:
        return self.orig_pdf_page + 1 if self.orig_pdf_page is not None else None

    @property
    def after_pdf_page(self) -> int | None:
        return self.after_orig_pdf_page + 1 if self.after_orig_pdf_page is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "display_index": self.display_index,
            "display_page": self.display_page,
            "orig_pdf_page": self.orig_pdf_page,
            "pdf_page": self.pdf_page,
            "is_inserted": self.is_inserted,
            "after_pdf_page": self.after_pdf_page,
            "idx_value": self.idx_value,
            "vertical_scroll": self.vertical_scroll,
        }


def resolve_pages(content: dict[str, Any]) -> list[PageSlot]:
    """Resolve active ordered pages from `.content` (`cPages` v3+ or legacy `pages`)."""
    file_type = str(content.get("fileType") or "").lower()
    has_orig_doc = file_type in ("pdf", "epub")

    cpages = content.get("cPages")
    if isinstance(cpages, dict) and isinstance(cpages.get("pages"), list) and cpages["pages"]:
        raw_pages = [p for p in cpages["pages"] if isinstance(p, dict) and p.get("id")]
        raw_pages.sort(key=lambda p: str((p.get("idx") or {}).get("value") or ""))
        slots: list[PageSlot] = []
        last_orig: int | None = None
        for entry in raw_pages:
            deleted = entry.get("deleted")
            if isinstance(deleted, dict):
                if deleted.get("value", 1):
                    continue
            elif deleted:
                continue

            pid = str(entry["id"])
            redir = entry.get("redir")
            orig: int | None = None
            if isinstance(redir, dict) and redir.get("value") is not None:
                try:
                    rv = int(redir["value"])
                    if rv >= 0:
                        orig = rv
                except (TypeError, ValueError):
                    orig = None
            elif isinstance(redir, int) and redir >= 0:
                orig = redir

            is_ins = bool(has_orig_doc and orig is None)
            after_orig = last_orig if is_ins else None
            if orig is not None:
                last_orig = orig

            vs_raw = entry.get("verticalScroll")
            vs_val: float | None = None
            if isinstance(vs_raw, dict) and vs_raw.get("value") is not None:
                try:
                    vs_val = float(vs_raw["value"])
                except (TypeError, ValueError):
                    vs_val = None
            elif isinstance(vs_raw, (int, float)):
                vs_val = float(vs_raw)

            slots.append(
                PageSlot(
                    page_id=pid,
                    display_index=len(slots),
                    orig_pdf_page=orig,
                    is_inserted=is_ins,
                    after_orig_pdf_page=after_orig,
                    idx_value=str((entry.get("idx") or {}).get("value") or ""),
                    vertical_scroll=vs_val,
                )
            )
        return slots

    # Legacy firmware (<3.0) `pages` + `redirectionPageMap`
    legacy_pages = content.get("pages")
    redir_map = content.get("redirectionPageMap")
    if isinstance(legacy_pages, list) and legacy_pages:
        slots = []
        last_orig = None
        for idx, pid in enumerate(legacy_pages):
            if not isinstance(pid, str) or not pid:
                continue
            orig = None
            if isinstance(redir_map, list) and idx < len(redir_map):
                try:
                    rv = int(redir_map[idx])
                    if rv >= 0:
                        orig = rv
                except (TypeError, ValueError):
                    orig = None
            elif has_orig_doc:
                orig = idx
            is_ins = bool(has_orig_doc and orig is None)
            after_orig = last_orig if is_ins else None
            if orig is not None:
                last_orig = orig
            slots.append(
                PageSlot(
                    page_id=pid,
                    display_index=len(slots),
                    orig_pdf_page=orig,
                    is_inserted=is_ins,
                    after_orig_pdf_page=after_orig,
                    idx_value="",
                )
            )
        return slots

    # Fallback: pageCount only (no page UUIDs yet)
    page_count = int(content.get("pageCount") or 0)
    return [
        PageSlot(
            page_id=str(i),
            display_index=i,
            orig_pdf_page=i if has_orig_doc else None,
            is_inserted=False,
            after_orig_pdf_page=None,
            idx_value="",
        )
        for i in range(max(0, page_count))
    ]


def read_last_opened(content: dict[str, Any], metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read the document's current reading place from `cPages.lastOpened` (or legacy fields)."""
    slots = resolve_pages(content)
    by_id = {s.page_id: s for s in slots}
    cpages = content.get("cPages") if isinstance(content.get("cPages"), dict) else None
    lo = cpages.get("lastOpened") if isinstance(cpages, dict) and isinstance(cpages.get("lastOpened"), dict) else None

    if lo and isinstance(lo.get("value"), str) and lo["value"]:
        pid = lo["value"]
        slot = by_id.get(pid)
        return {
            "source": "cPages.lastOpened",
            "page_id": pid,
            "timestamp": str(lo.get("timestamp") or "0:0"),
            "display_index": slot.display_index if slot else None,
            "display_page": slot.display_page if slot else None,
            "orig_pdf_page": slot.orig_pdf_page if slot else None,
            "pdf_page": slot.pdf_page if slot else None,
            "is_inserted": slot.is_inserted if slot else False,
            "after_pdf_page": slot.after_pdf_page if slot else None,
            "metadata_last_opened_ms": str((metadata or {}).get("lastOpened") or ""),
        }

    # Legacy fallback
    raw_idx = None
    if isinstance(metadata, dict) and metadata.get("lastOpenedPage") is not None:
        raw_idx = int(metadata["lastOpenedPage"])
    elif content.get("lastOpenedPage") is not None:
        raw_idx = int(content["lastOpenedPage"])

    if raw_idx is not None and 0 <= raw_idx < len(slots):
        slot = slots[raw_idx]
        return {
            "source": "lastOpenedPage",
            "page_id": slot.page_id,
            "timestamp": None,
            "display_index": slot.display_index,
            "display_page": slot.display_page,
            "orig_pdf_page": slot.orig_pdf_page,
            "pdf_page": slot.pdf_page,
            "is_inserted": slot.is_inserted,
            "after_pdf_page": slot.after_pdf_page,
            "metadata_last_opened_ms": str((metadata or {}).get("lastOpened") or ""),
        }

    return {
        "source": "none",
        "page_id": None,
        "timestamp": None,
        "display_index": raw_idx,
        "display_page": (raw_idx + 1) if raw_idx is not None else None,
        "orig_pdf_page": raw_idx,
        "pdf_page": (raw_idx + 1) if raw_idx is not None else None,
        "is_inserted": False,
        "after_pdf_page": None,
        "metadata_last_opened_ms": str((metadata or {}).get("lastOpened") or ""),
    }


def set_last_opened(
    content: dict[str, Any],
    metadata: dict[str, Any],
    *,
    pdf_page: int | None = None,
    display_page: int | None = None,
    page_id: str | None = None,
    now_ms: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return updated `(new_content, new_metadata, info)` setting `cPages.lastOpened`
    with a strictly newer CRDT timestamp while preserving all other fields losslessly.

    Accepts 1-based `pdf_page` (original PDF page), 1-based `display_page`, or explicit `page_id`.
    """
    new_content = copy.deepcopy(content)
    new_meta = copy.deepcopy(metadata)
    slots = resolve_pages(new_content)

    target: PageSlot | None = None
    if page_id:
        target = next((s for s in slots if s.page_id == page_id), None)
    elif pdf_page is not None:
        want_orig = int(pdf_page) - 1
        target = next((s for s in slots if s.orig_pdf_page == want_orig), None)
        if target is None and 0 <= want_orig < len(slots):
            target = slots[want_orig]
    elif display_page is not None:
        want_idx = int(display_page) - 1
        if 0 <= want_idx < len(slots):
            target = slots[want_idx]

    if target is None:
        if not slots and (pdf_page is not None or display_page is not None):
            # Document has no cPages/pages list yet: set legacy lastOpenedPage cleanly
            idx0 = max(0, int((pdf_page or display_page or 1)) - 1)
            ms = unix_ms_str(now_ms)
            new_content["lastOpenedPage"] = idx0
            new_meta["lastOpenedPage"] = idx0
            new_meta["lastOpened"] = ms
            new_meta["lastModified"] = ms
            new_meta["version"] = int(new_meta.get("version") or 0) + 1
            new_meta["metadatamodified"] = True
            return new_content, new_meta, {
                "page_id": None,
                "display_page": idx0 + 1,
                "pdf_page": idx0 + 1,
                "previous_timestamp": None,
                "new_timestamp": None,
                "used_cpages": False,
            }
        raise ValueError(
            f"Target page not found in document (pdf_page={pdf_page}, display_page={display_page}, "
            f"page_id={page_id}, total_pages={len(slots)})."
        )

    ms = unix_ms_str(now_ms)
    prev_ts: str | None = None
    new_ts: str | None = None
    used_cpages = False

    cpages = new_content.get("cPages")
    if isinstance(cpages, dict):
        used_cpages = True
        old_lo = cpages.get("lastOpened")
        prev_ts = str(old_lo.get("timestamp")) if isinstance(old_lo, dict) and old_lo.get("timestamp") else "0:0"
        new_ts = next_crdt_ts(new_content, prev_ts)
        cpages["lastOpened"] = {
            "timestamp": new_ts,
            "value": target.page_id,
        }

    # Also update legacy fields so older viewers and metadata listings agree
    new_content["lastOpenedPage"] = target.display_index
    new_meta["lastOpenedPage"] = target.display_index
    new_meta["lastOpened"] = ms
    new_meta["lastModified"] = ms
    new_meta["version"] = int(new_meta.get("version") or 0) + 1
    new_meta["metadatamodified"] = True

    return new_content, new_meta, {
        "page_id": target.page_id,
        "display_index": target.display_index,
        "display_page": target.display_page,
        "pdf_page": target.pdf_page,
        "previous_timestamp": prev_ts,
        "new_timestamp": new_ts,
        "used_cpages": used_cpages,
        "last_opened_ms": ms,
    }


def read_document_tags(content: dict[str, Any]) -> list[str]:
    tags = content.get("tags")
    if not isinstance(tags, list):
        return []
    out: list[str] = []
    for t in tags:
        if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"].strip():
            out.append(t["name"].strip())
        elif isinstance(t, str) and t.strip():
            out.append(t.strip())
    return list(dict.fromkeys(out))


def read_page_tags(content: dict[str, Any]) -> dict[str, list[str]]:
    """Return `{page_id: [tag_name, ...]}` from `.content.pageTags`."""
    raw = content.get("pageTags")
    if not isinstance(raw, list):
        return {}
    out: dict[str, list[str]] = {}
    for pt in raw:
        if not isinstance(pt, dict):
            continue
        pid = str(pt.get("pageId") or "").strip()
        name = str(pt.get("name") or "").strip()
        if pid and name:
            lst = out.setdefault(pid, [])
            if name not in lst:
                lst.append(name)
    return out


def update_tags(
    content: dict[str, Any],
    *,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    page_id: str | None = None,
    add_page_tags: list[str] | None = None,
    remove_page_tags: list[str] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Losslessly add/remove document tags (`tags`) and/or page tags (`pageTags`)."""
    new_content = copy.deepcopy(content)
    ts = int(now_ms if now_ms is not None else time.time() * 1000)

    if add_tags or remove_tags:
        cur = list(new_content.get("tags") or [])
        rem_lower = {t.strip().lower() for t in (remove_tags or []) if t and t.strip()}
        kept = [
            t for t in cur
            if not (isinstance(t, dict) and str(t.get("name") or "").strip().lower() in rem_lower)
        ]
        existing_lower = {
            str(t.get("name") or "").strip().lower()
            for t in kept
            if isinstance(t, dict)
        }
        for name in add_tags or []:
            clean = str(name).strip()
            if clean and clean.lower() not in existing_lower:
                kept.append({"name": clean, "timestamp": ts})
                existing_lower.add(clean.lower())
        new_content["tags"] = kept

    if page_id and (add_page_tags or remove_page_tags):
        cur_pt = list(new_content.get("pageTags") or [])
        rem_lower = {t.strip().lower() for t in (remove_page_tags or []) if t and t.strip()}
        kept_pt = [
            pt for pt in cur_pt
            if not (
                isinstance(pt, dict)
                and str(pt.get("pageId") or "") == page_id
                and str(pt.get("name") or "").strip().lower() in rem_lower
            )
        ]
        existing_pt = {
            str(pt.get("name") or "").strip().lower()
            for pt in kept_pt
            if isinstance(pt, dict) and str(pt.get("pageId") or "") == page_id
        }
        for name in add_page_tags or []:
            clean = str(name).strip()
            if clean and clean.lower() not in existing_pt:
                kept_pt.append({"name": clean, "pageId": page_id, "timestamp": ts})
                existing_pt.add(clean.lower())
        new_content["pageTags"] = kept_pt

    return new_content


def make_document_metadata(
    name: str,
    *,
    parent: str = "",
    doc_type: str = "DocumentType",
    last_opened_page: int = 0,
    now_ms: int | None = None,
) -> dict[str, Any]:
    ms = unix_ms_str(now_ms)
    return {
        "deleted": False,
        "lastModified": ms,
        "lastOpened": "" if doc_type == "CollectionType" else ms,
        "lastOpenedPage": last_opened_page,
        "metadatamodified": False,
        "modified": False,
        "parent": parent,
        "pinned": False,
        "synced": True,
        "type": doc_type,
        "version": 1,
        "visibleName": name,
    }


def make_document_content(
    file_type: str,
    *,
    page_count: int = 0,
    device_uuid: str | None = None,
    tags: list[str] | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Build a valid firmware 3.x `.content` JSON with initialized `cPages` entries
    so `cPages.lastOpened` can be read and updated immediately even before first open."""
    if not file_type:
        return {}
    ts = int(now_ms if now_ms is not None else time.time() * 1000)
    actor_uuid = device_uuid or str(uuid.uuid4())
    doc_tags = [{"name": t.strip(), "timestamp": ts} for t in (tags or []) if t and t.strip()]

    content: dict[str, Any] = {
        "coverPageNumber": 0,
        "documentMetadata": {},
        "dummyDocument": False,
        "extraMetadata": {
            "LastFinelinerv2Size": "1",
            "LastPen": "Finelinerv2",
            "LastTool": "Finelinerv2",
        },
        "fileType": file_type,
        "fontName": "",
        "formatVersion": 2,
        "lastOpenedPage": 0,
        "lineHeight": -1,
        "margins": 125,
        "orientation": "portrait",
        "pageCount": page_count,
        "pageTags": [],
        "tags": doc_tags,
        "textAlignment": "justify",
        "textScale": 1,
    }

    if file_type == "pdf" and page_count > 0:
        keys = _fractional_keys(page_count)
        pages = []
        for idx, k in enumerate(keys):
            pages.append({
                "id": str(uuid.uuid4()),
                "idx": {"timestamp": "1:2", "value": k},
                "redir": {"timestamp": "1:2", "value": idx},
            })
        content["cPages"] = {
            "lastOpened": {"timestamp": "1:2", "value": pages[0]["id"]},
            "original": {"timestamp": "1:1", "value": page_count},
            "pages": pages,
            "uuids": [{"first": actor_uuid, "second": 1}],
        }
    return content


def encode_json_bytes(obj: dict[str, Any]) -> bytes:
    return (json.dumps(obj, indent=4, ensure_ascii=False) + "\n").encode("utf-8")
