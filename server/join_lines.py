"""Join a highlight's lines back into one highlight.

The tablet saves one text highlight as a separate piece per printed line, and
starts again on the next page. Pieces are joined only when the book's own text
says they run on from each other, inside one paragraph and in one colour.
"""

from __future__ import annotations

from typing import Any

_CLOSERS = set(".,;:!?)]\u2019\u201d'\"\u2026")
_OPENERS = set("([\u2018\u201c'\"")


def _compact(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, lowercased, each with its index in `text`."""
    chars: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(text or ""):
        if ch.isalnum():
            for low in ch.lower():
                chars.append(low)
                idx.append(i)
    return "".join(chars), idx


def _occurrences(hay: str, needle: str) -> list[int]:
    out: list[int] = []
    at = hay.find(needle)
    while at >= 0:
        out.append(at)
        at = hay.find(needle, at + 1)
    return out


def _in_reading_order(pieces: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Top to bottom, then left to right on one printed line."""
    rows: list[list[dict[str, Any]]] = []
    for piece in sorted(pieces, key=lambda p: (p["y"], p["x"])):
        if rows and abs(piece["y"] - rows[-1][0]["y"]) <= 0.4 * max(piece["h"], rows[-1][0]["h"]):
            rows[-1].append(piece)
        else:
            rows.append([piece])
    return [p for row in rows for p in sorted(row, key=lambda p: p["x"])]


def join_highlight_lines(
    pages: list[tuple[int, list[dict[str, Any]]]],
    paragraphs: dict[str, dict[str, Any]],
    candidates: dict[int, list[str]],
) -> list[dict[str, Any]]:
    """Group pieces that are one highlight.

    `pages` holds `(page, pieces)` in page order; a piece has `text`, `color`,
    `x`, `y`, `h` and whatever the caller wants back. `candidates` lists the
    paragraphs that may be on each page. Returns groups in reading order:
    `{"pieces": [...], "para_id": str | None, "text": str | None}`, where
    `text` is the book's own words for a joined highlight and None for a
    single piece.
    """
    compact = {
        pid: _compact(str(p.get("text") or ""))
        for pid, p in paragraphs.items()
        if p.get("kind") not in ("figure", "table")
    }
    groups: list[dict[str, Any]] = []
    for page, pieces in pages:
        for piece in _in_reading_order(pieces):
            needle = _compact(piece["text"])[0]
            last = groups[-1] if groups else None
            if (
                needle and last is not None
                and last["color"] == piece["color"] and page - last["page"] in (0, 1)
            ):
                grown = []
                for pid, start, end in last["spans"]:
                    # The latest match: a phrase the paragraph repeats belongs where the words run on
                    at = compact[pid][0].rfind(needle, start, end + len(needle))
                    if at >= 0:
                        grown.append((pid, start, max(end, at + len(needle))))
                if grown:
                    last["spans"] = grown
                    last["pieces"].append(piece)
                    last["page"] = page
                    continue
            spans = [
                (pid, at, at + len(needle))
                for pid in candidates.get(page) or [] if needle and pid in compact
                for at in _occurrences(compact[pid][0], needle)
            ]
            groups.append({"pieces": [piece], "color": piece["color"], "page": page, "spans": spans})

    out: list[dict[str, Any]] = []
    for g in groups:
        if len(g["pieces"]) == 1:
            out.append({"pieces": g["pieces"], "para_id": None, "text": None})
            continue
        pid, start, end = g["spans"][0]
        source = str(paragraphs[pid].get("text") or "")
        idx = compact[pid][1]
        a, b = idx[start], idx[end - 1] + 1
        if not g["pieces"][-1]["text"].rstrip()[-1:].isalnum():
            while b < len(source) and source[b] in _CLOSERS:
                b += 1
        if not g["pieces"][0]["text"].lstrip()[:1].isalnum():
            while a > 0 and source[a - 1] in _OPENERS:
                a -= 1
        out.append({"pieces": g["pieces"], "para_id": pid, "text": " ".join(source[a:b].split())})
    return out
