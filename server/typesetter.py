"""Book-quality EPUB -> reMarkable PDF typesetter using Typst + exact page->paragraph map.

Reads the EPUB's XHTML, CSS, cover image, and nested nav/NCX alongside either its
own standalone paragraph/sentence anchor map (`build_epub_anchor_map`) or an optional
caller-supplied `anchor_map` (`chapters`, `paragraphs`, `sentences`, `para_id`, `sent_id`) so:
- Page 1 carries the document's real cover image (for the reMarkable library thumbnail),
- The PDF carries a real nested outline (bookmarks) + linked in-book Contents page,
- Internal links (contents, cross-references, footnote/endnote calls & back-links) work,
- Typography preserves italics, bold, small caps, headings by level, epigraphs, block
  quotes, lists, centred/ornamental breaks, tables, and dropped first-line indents,
- Every `para_id` in the anchor map maps with 100% coverage to its exact page & y.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pymupdf
from bs4 import NavigableString, Tag
from PIL import Image

from config import DEVICE_SPECS, DeviceSpec, spec_for_model
from epub_xhtml import (
    CssStylesheet,
    EpubRichSource,
    RichBlock,
    TableData,
    TocEntry,
    _CLS_CHAPTER_NUM_RE,
    _CLS_DROPCAP_RE,
    _CLS_SMALLCAPS_RE,
    _CLS_SUBTITLE_RE,
    _css_len_em,
    _is_external_href,
    _norm_ws,
    _resolve_zip_path,
    build_epub_anchor_map,
    split_sentences,
)

TYPESETTER_VERSION = 5
TYPST_TIMEOUT_S = 300
_OOM_TEXT_RE = re.compile(r"out of memory|memory allocation of \d+ bytes failed|cannot allocate memory", re.I)
_SIZE_RE = re.compile(r"^\s*(\d+)\s*([MGK])(?:i?B)?\s*$", re.I)
_WORKER_SCRIPT = Path(__file__).resolve().parent / "typst_worker.py"


class TypesetOOMError(RuntimeError):
    """Raised when Typst runs out of memory while preparing a document."""


class TypstMissingError(RuntimeError):
    """Raised when neither a `typst` binary nor the Python `typst` package is available."""


def _parse_size_mb(raw: str) -> int | None:
    m = _SIZE_RE.match(raw or "")
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2).upper()
    if unit == "G":
        return val * 1024
    if unit == "K":
        return max(1, val // 1024)
    return val


def _host_memory_mb() -> tuple[int | None, int | None]:
    """Read `(MemTotal_MB, SwapTotal_MB)` from `/proc/meminfo` when available."""
    try:
        raw = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError:
        return None, None
    mem_kb = None
    swap_kb = None
    for line in raw.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                mem_kb = int(parts[1])
        elif line.startswith("SwapTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                swap_kb = int(parts[1])
    return (mem_kb // 1024 if mem_kb is not None else None), (swap_kb // 1024 if swap_kb is not None else None)


def _typst_memory_limit() -> str:
    return _typst_scope_limits()[0]


def _typst_scope_limits() -> tuple[str, str]:
    """Return `(MemoryMax, MemorySwapMax)` strings for Typst's transient systemd scope.

    - Explicit `REMARKABLE_TYPST_MEMORY_MAX` (and optional `REMARKABLE_TYPST_SWAP_MAX`) always win.
    - On smaller hosts (`MemTotal <= 5 GiB`, e.g. 2 GB or 4 GB servers), cap the Typst scope
      gently below host capacity so huge table-heavy EPUBs fail fast with a plain per-document
      message instead of hanging the server or crashing other services.
    - On larger hosts (`>= 6 GiB`), follow `LOAM_PLUGIN_MEMORY_MAX` (default 8G) with host swap
      overflow allowed so multi-thousand-page books still succeed.
    """
    explicit_mem = (os.environ.get("REMARKABLE_TYPST_MEMORY_MAX") or "").strip()
    explicit_swap = (os.environ.get("REMARKABLE_TYPST_SWAP_MAX") or "").strip()
    if explicit_mem:
        return explicit_mem, explicit_swap

    plugin_max = (os.environ.get("LOAM_PLUGIN_MEMORY_MAX") or "").strip()
    mem_mb, swap_mb = _host_memory_mb()
    if mem_mb is not None and mem_mb <= 5120:
        cap_mb = max(512, int(mem_mb * 0.50))
        plugin_mb = _parse_size_mb(plugin_max)
        if plugin_mb is not None:
            cap_mb = min(cap_mb, plugin_mb)
        swap_out = explicit_swap
        if not swap_out:
            swap_out = "256M" if (swap_mb and swap_mb > 0) else "0"
        return f"{cap_mb}M", swap_out

    return plugin_max, explicit_swap


def _resolve_typst_prefix(typst_bin: str | None = None) -> tuple[list[str], str] | None:
    """Resolve the Typst command prefix: explicit/system `typst` binary first, else `.venv` Python `typst` worker."""
    explicit = (typst_bin or "").strip()
    if explicit:
        # Honor explicit path (or command name on PATH)
        cand = Path(explicit)
        if cand.is_file() and os.access(cand, os.X_OK):
            return [str(cand)], "cli"
        found = shutil.which(explicit)
        if found:
            return [found], "cli"
        # If caller explicitly passed a non-existent path via REMARKABLE_TYPST_BIN override, don't silently mask tests
        if os.environ.get("REMARKABLE_TYPST_BIN") is not None and explicit == os.environ.get("REMARKABLE_TYPST_BIN", "").strip():
            return None

    # Default search when typst_bin was empty or pointed at missing default /usr/local/bin/typst
    if not os.environ.get("REMARKABLE_DISABLE_PYTHON_TYPST"):
        if _WORKER_SCRIPT.is_file() and importlib.util.find_spec("typst") is not None:
            return [sys.executable, str(_WORKER_SCRIPT)], "python"

    default_cli = Path("/usr/local/bin/typst")
    if default_cli.is_file() and os.access(default_cli, os.X_OK):
        return [str(default_cli)], "cli"
    found = shutil.which("typst")
    if found:
        return [found], "cli"
    return None


def detect_typst(typst_bin: str | None = None) -> dict[str, Any]:
    """Report whether EPUB typesetting via Typst is available on this server."""
    resolved = _resolve_typst_prefix(typst_bin)
    if not resolved:
        return {
            "available": False,
            "backend": "none",
            "version": None,
            "detail": "Typst is not installed on this server. PDFs and raw EPUBs can still be uploaded; install the plugin's uv dependencies or a system typst binary to enable device-sized EPUB typesetting.",
        }
    prefix, backend = resolved
    version: str | None = None
    try:
        proc = subprocess.run(
            [*prefix, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=8,
        )
        if proc.returncode == 0:
            version = (proc.stdout or "").strip().splitlines()[0]
    except Exception:
        version = None
    return {
        "available": True,
        "backend": backend,
        "version": version,
        "command": prefix[0],
        "memory_limit": _typst_scope_limits()[0] or None,
    }


def _should_use_transient_scope(mem_limit: str) -> bool:
    flag = (os.environ.get("REMARKABLE_TYPST_SCOPE") or "auto").strip().lower()
    if flag in ("0", "false", "off", "no"):
        return False
    if not mem_limit:
        return False
    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        return False
    xdg = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(xdg, "bus").exists()


def _systemd_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return env


def _scope_was_oom_killed(scope_unit: str) -> bool:
    env = _systemd_env()
    oom = False
    try:
        shown = subprocess.run(
            ["systemctl", "--user", "show", "--no-pager", "-p", "Result", f"{scope_unit}.scope"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env=env,
        )
        for line in (shown.stdout or "").splitlines():
            if line.strip() == "Result=oom-kill":
                oom = True
                break
    except Exception:
        pass
    try:
        subprocess.run(
            ["systemctl", "--user", "reset-failed", f"{scope_unit}.scope"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env=env,
        )
    except Exception:
        pass
    return oom


def _run_typst(
    cmd: list[str],
    *,
    stage: str,
    timeout: int = TYPST_TIMEOUT_S,
) -> subprocess.CompletedProcess[str]:
    """Run a Typst command, isolating it in its own transient systemd user scope
    when available so an OOM kill never brings down the reMarkable sync server."""
    mem_limit, swap_limit = _typst_scope_limits()
    use_scope = _should_use_transient_scope(mem_limit)
    scope_unit = f"loam-remarkable-typst-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    scope_cmd = [
        "systemd-run",
        "--user",
        "--scope",
        "-q",
        f"--unit={scope_unit}",
        f"--description=Loam reMarkable Typst {stage}",
        "-p",
        f"MemoryMax={mem_limit}",
    ]
    if swap_limit:
        scope_cmd.extend(["-p", f"MemorySwapMax={swap_limit}"])
    scope_cmd.extend(["--", *cmd])
    run_cmd = scope_cmd if use_scope else cmd
    try:
        proc = subprocess.run(
            run_cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=_systemd_env() if use_scope else None,
        )
    except FileNotFoundError as exc:
        raise TypstMissingError(
            "Typst is not available on this server. PDFs and raw EPUBs can still be uploaded."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        if use_scope:
            try:
                subprocess.run(
                    ["systemctl", "--user", "stop", f"{scope_unit}.scope"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                    env=_systemd_env(),
                )
            except Exception:
                pass
        raise RuntimeError(f"Typst {stage} timed out after {timeout}s.") from exc

    if proc.returncode == 0:
        return proc

    scope_oom = _scope_was_oom_killed(scope_unit) if use_scope else False
    output = (proc.stderr or proc.stdout or "").strip()
    if proc.returncode == 127:
        raise TypstMissingError(
            "Typst is not available on this server. PDFs and raw EPUBs can still be uploaded."
        )
    if scope_oom or proc.returncode in (-9, 137) or _OOM_TEXT_RE.search(output):
        limit_note = f" (limit {mem_limit})" if mem_limit else ""
        raise TypesetOOMError(
            f"This EPUB is too large to typeset on this server{limit_note}. "
            "Upload it as a raw EPUB or try a server with more memory."
        )
    raise RuntimeError(f"Typst {stage} failed ({proc.returncode}): {output[:800]}")

# Typst 0.14 can crash while writing a PDF's accessibility tags, depending on where links
# fall around page breaks ("expected link ancestor in logical tree").
_TYPST_LINK_BUG_RE = re.compile(r"internal error: expected link ancestor", re.IGNORECASE)


def _compile_typst(prefix: list[str], backend: str, typ_file: Path, out_pdf: Path) -> None:
    """Compile `typ_file`, getting round Typst's link crash at the least cost: without the
    tags (the command line only), then with other line breaks, and last without links.
    `typ_file` is left as the version that compiled, so page places are read from it."""
    src = typ_file.read_text(encoding="utf-8")
    attempts = [(src, [])]
    if backend == "cli":
        attempts.append((src, ["--no-pdf-tags"]))
    attempts.append((src.replace("hyphenate: true", "hyphenate: false", 1), []))
    attempts.append((f"#show link: it => it.body\n{src}", []))
    first: RuntimeError | None = None
    for text, flags in attempts:
        typ_file.write_text(text, encoding="utf-8")
        try:
            _run_typst(
                [*prefix, "compile", "--format", "pdf", *flags, "--root", str(typ_file.parent), str(typ_file), str(out_pdf)],
                stage="compile",
            )
            return
        except RuntimeError as exc:
            if first is None:
                if not _TYPST_LINK_BUG_RE.search(str(exc)):
                    raise
                first = exc
    raise first


_WORD_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_PLACEHOLDER_CAPTION_RE = re.compile(r"\[(figure|table)[^\]]*\]", re.IGNORECASE)
_COVER_TITLE_RE = re.compile(r"^cover(?:\s+page|\s+image)?$", re.IGNORECASE)
_CONTENTS_TITLE_RE = re.compile(r"^(?:table\s+of\s+)?contents$|^toc$", re.IGNORECASE)
_TITLE_PAGE_RE = re.compile(r"^(?:half[\s-]*)?title(?:\s+page)?$", re.IGNORECASE)
_DEDICATION_RE = re.compile(r"^dedication$", re.IGNORECASE)
_EPIGRAPH_RE = re.compile(r"^epigraph$", re.IGNORECASE)
_COPYRIGHT_TITLE_RE = re.compile(r"^(?:copyright(?:\s+page)?|colophon|imprint|credits|permissions)$", re.IGNORECASE)
_PART_TITLE_RE = re.compile(r"^(?:part|book|act|section)\s+(?:[ivxlcdm]+|\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.IGNORECASE)
_FOOTNOTE_FILE_RE = re.compile(r"(?:^|[_/-])(?:footnote|fn)[_-]?\d+", re.IGNORECASE)
_NOTEREF_LINK_RE = re.compile(r"(?:noteref|fnref|footnote|endnote|ftn|_fn|note[-_]?\d)", re.IGNORECASE)
_SHORT_MARKER_RE = re.compile(r"^\s*(?:[\*\†\‡§#]+|[\[\(]?[\*\†\‡§#]?\d{1,4}[\]\)]?)\s*$")


def _norm_words(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def _norm_compact(text: str) -> str:
    return " ".join(_norm_words(text))


def _typst_escape(text: str) -> str:
    """Escape plain prose safely for Typst content mode.

    Escapes every Typst markup/code trigger so arbitrary book text can never be
    parsed as markup, comments, lists, headings, auto-links, or postfix calls.
    """
    if not text:
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    out = []
    for ch in cleaned:
        if ch in "\\#*_$@<>`~[]{}();/=+":
            out.append("\\" + ch)
        else:
            out.append(ch)
    s = "".join(out)
    # Prevent Typst soft-hyphen shorthand (`-?`) and URL auto-links
    s = (
        s.replace("-?", "\\-?")
        .replace("http:", "http\\:")
        .replace("https:", "https\\:")
    )
    # Prevent accidental bullet lists (`- `) or enumerated lists (`1. `) at line start
    s = re.sub(r"(^|\n)([ \t]*)-([ \t])", r"\1\2\\-\3", s)
    s = re.sub(r"(^|\n)([ \t]*\d+)\.([ \t])", r"\1\2\\.\3", s)
    return s


def _typst_str(text: str) -> str:
    """Encode a Python string as a Typst string literal."""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text or "")
    s = cleaned.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")
    return f'"{s}"'


def _short_header(text: str, max_len: int = 44) -> str:
    s = re.sub(r"\s+", " ", (text or "").strip())
    if len(s) <= max_len:
        return s
    cut = s[: max_len - 1]
    if max_len - 1 < len(s) and not s[max_len - 1].isspace() and " " in cut:
        trimmed = cut.rsplit(" ", 1)[0]
        if len(trimmed) >= max(8, max_len // 2):
            cut = trimmed
    cut = cut.rstrip(" :;,-–—")
    return (cut or s[: max_len - 1].rstrip()) + "…"


_CLS_HEADING_TOKEN_RE = re.compile(r"^h([1-6])$", re.IGNORECASE)
_CLS_CHAPTER_TITLE_RE = re.compile(r"chapter[-_ ]?title", re.IGNORECASE)
_CLS_CAPTION_RE = re.compile(r"(?:^|[\s_-])(?:fig(?:ure)?[-_]?)?caption", re.IGNORECASE)


_CHAPTER_NUMBER_TEXT_RE = re.compile(
    r"^(?:chapter\s+)?(?:\d{1,3}|[ivxlc]{1,7}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty(?:[- ]\w+)?)\.?$",
    re.IGNORECASE,
)


def _promote_styled_headings(aligned: list["_AlignedBlock"], ch_title: str) -> None:
    """Recognize headings a publisher marked only by class name (`<p class="H1">`) or by repeating
    the chapter's own title as its first line, so they are set as headings instead of body text."""
    visible = [ab.block for ab in aligned if not ab.block.is_visual_only]
    if (
        len(visible) > 1
        and visible[0].kind == "paragraph"
        and visible[1].kind == "heading"
        and _CHAPTER_NUMBER_TEXT_RE.match((visible[0].match_text or "").strip())
    ):
        visible[0].kind, visible[0].heading_level, visible[0].heading_role = "heading", 1, "chapter_number"
        visible[0].align = visible[1].align
    first = True
    for ab in aligned:
        blk = ab.block
        if blk.is_visual_only:
            continue
        text = (blk.match_text or "").strip()
        if blk.kind == "paragraph" and text and len(text) <= 160 and not blk.in_box:
            tok = next((m for m in map(_CLS_HEADING_TOKEN_RE.match, blk.css_classes.split()) if m), None)
            is_title = first and (
                _norm_compact(text) == _norm_compact(ch_title) or _CLS_CHAPTER_TITLE_RE.search(blk.css_classes)
            )
            if is_title:
                blk.kind, blk.heading_level = "heading", 1
            elif tok:
                blk.kind, blk.heading_level = "heading", min(6, int(tok.group(1)) + 1)
        first = False


def _is_duplicate_chapter_heading(para: dict[str, Any], chapter_title: str) -> bool:
    if para.get("kind") != "heading" or not chapter_title:
        return False
    return _norm_compact(para.get("text") or "") == _norm_compact(chapter_title)


def _collapse_inline_ws(text: str) -> str:
    """Collapse ASCII whitespace runs to a single space while preserving leading/trailing single space."""
    if not text:
        return ""
    # Convert non-breaking spaces to normal spaces only for collapse check, keep visible nbsp as space
    return re.sub(r"[ \t\r\n\f\v]+", " ", text.replace("\u2002", " ").replace("\u2003", " "))


def _is_all_upper_alpha(text: str) -> bool:
    letters = [ch for ch in (text or "") if ch.isalpha()]
    return bool(letters) and all(ch.isupper() for ch in letters)


# -------- Alignment between EPUB RichBlocks and anchor-map paragraphs --------

@dataclass
class _AlignedBlock:
    block: RichBlock
    paras: list[dict[str, Any]] = field(default_factory=list)


def _align_blocks_to_paras(
    rich_blocks: list[RichBlock],
    cparas: list[dict[str, Any]],
) -> tuple[list[_AlignedBlock], list[dict[str, Any]]]:
    """Monotonically align extracted XHTML `RichBlock`s to anchor-map `cparas`.

    Returns `(aligned_blocks, leftover_cparas)`. Pure visual blocks (`is_visual_only`)
    keep `paras=[]`. Every `cpara` is guaranteed to appear either in an aligned block
    or in `leftover_cparas` so 100% of `para_id`s are preserved.
    """
    non_vis_indices = [i for i, b in enumerate(rich_blocks) if not b.is_visual_only]
    assigned: dict[int, list[dict[str, Any]]] = {i: [] for i in range(len(rich_blocks))}
    matched_p_idx: set[int] = set()

    # Fast exact 1:1 path when counts match and normalized texts agree
    if len(non_vis_indices) == len(cparas):
        all_close = True
        for bi, cp in zip(non_vis_indices, cparas):
            rb = rich_blocks[bi]
            if rb.kind in ("figure", "table") and cp.get("kind") == rb.kind:
                continue
            a = _norm_compact(rb.match_text)
            b = _norm_compact(cp.get("text") or "")
            if a != b and not (a and b and (a[:40] in b or b[:40] in a)):
                all_close = False
                break
        if all_close:
            for bi, cp in zip(non_vis_indices, cparas):
                assigned[bi].append(cp)
            return [_AlignedBlock(rb, assigned[i]) for i, rb in enumerate(rich_blocks)], []

    # General monotonic greedy alignment with lookahead window
    r_pos = 0
    n_nv = len(non_vis_indices)
    for pi, cp in enumerate(cparas):
        p_norm = _norm_compact(cp.get("text") or "")
        p_kind = str(cp.get("kind") or "paragraph")
        best_r: int | None = None
        best_score = 0.0
        window_end = min(n_nv, r_pos + 16)
        for k in range(r_pos, window_end):
            rb = rich_blocks[non_vis_indices[k]]
            r_norm = _norm_compact(rb.match_text)
            if p_kind in ("figure", "table") and rb.kind == p_kind:
                score = 1.0 if p_norm == r_norm else 0.85
            elif p_norm and r_norm == p_norm:
                score = 1.0
            elif p_norm and r_norm and (p_norm in r_norm or r_norm in p_norm):
                shorter = min(len(p_norm), len(r_norm))
                longer = max(len(p_norm), len(r_norm))
                score = 0.65 + 0.30 * (shorter / max(1, longer))
            else:
                pw = set(p_norm.split())
                rw = set(r_norm.split())
                if pw and rw:
                    ov = len(pw & rw) / max(1, min(len(pw), len(rw)))
                    score = 0.6 * ov if ov >= 0.55 else 0.0
                else:
                    score = 0.0
            # Slight distance penalty so nearest match wins ties
            adj = score - 0.015 * (k - r_pos)
            if score >= 0.55 and adj > best_score:
                best_score = adj
                best_r = k
                if score >= 0.99 and k == r_pos:
                    break
        if best_r is not None:
            assigned[non_vis_indices[best_r]].append(cp)
            matched_p_idx.add(pi)
            # Only advance r_pos if we consumed a 1:1 block (if cp was strictly a substring of a
            # larger container block, keep r_pos so sibling cparas can attach to it too)
            rb_hit = rich_blocks[non_vis_indices[best_r]]
            r_norm_hit = _norm_compact(rb_hit.match_text)
            if not (p_norm and r_norm_hit and len(p_norm) < len(r_norm_hit) * 0.7):
                r_pos = best_r + 1

    leftover = [cp for pi, cp in enumerate(cparas) if pi not in matched_p_idx]
    return [_AlignedBlock(rb, assigned[i]) for i, rb in enumerate(rich_blocks)], leftover


# -------- Anchor registry & link resolution --------

class _AnchorRegistry:
    """Assigns unique Typst `<label>` names to every referenced `(doc_path, fragment)` target."""

    def __init__(self) -> None:
        self._referenced: set[tuple[str, str]] = set()
        self._target_to_label: dict[tuple[str, str], str] = {}
        self._emitted: set[str] = set()
        self._counter = 0

    def mark_referenced(self, doc_path: str, frag: str = "") -> None:
        if doc_path:
            self._referenced.add((doc_path, frag))
            if frag:
                # Also allow fallback to document top
                self._referenced.add((doc_path, ""))

    def is_referenced(self, doc_path: str, frag: str = "") -> bool:
        return (doc_path, frag) in self._referenced

    def register(self, doc_path: str, frag: str = "", *, force: bool = False) -> str | None:
        key = (doc_path, frag)
        if not force and key not in self._referenced:
            return None
        if key in self._target_to_label:
            return self._target_to_label[key]
        self._counter += 1
        lbl = f"la{self._counter}"
        self._target_to_label[key] = lbl
        return lbl

    def resolve(self, doc_path: str, frag: str = "") -> str | None:
        if (doc_path, frag) in self._target_to_label:
            return self._target_to_label[(doc_path, frag)]
        if frag and (doc_path, "") in self._target_to_label:
            return self._target_to_label[(doc_path, "")]
        return None

    def resolve_emitted(self, doc_path: str, frag: str = "") -> str | None:
        lbl = self._target_to_label.get((doc_path, frag))
        if lbl and lbl in self._emitted:
            return lbl
        if frag:
            lbl2 = self._target_to_label.get((doc_path, ""))
            if lbl2 and lbl2 in self._emitted:
                return lbl2
        return None

    def mark_emitted(self, lbl: str) -> bool:
        """Mark `lbl` as emitted; returns False if already emitted (prevents duplicate Typst labels)."""
        if lbl in self._emitted:
            return False
        self._emitted.add(lbl)
        return True

    def emit_anchor_markup(self, doc_path: str, frag: str = "", *, force: bool = False) -> str:
        lbl = self.register(doc_path, frag, force=force)
        if not lbl or not self.mark_emitted(lbl):
            return ""
        return f"#anchor({_typst_str(lbl)});"


# -------- Inline XHTML -> Typst markup renderer --------

@dataclass
class _InlineState:
    italic: bool = False
    bold: bool = False
    smallcaps: bool = False
    sup: bool = False
    sub: bool = False
    mono: bool = False
    underline: bool = False
    strike: bool = False
    in_link: bool = False
    in_heading: bool = False
    preserve_breaks: bool = False


_MATH_SPECIAL = set('()[]{},;:/_^&#$"\\\'|!.*`~@')


def _mathml_to_typst(node: Any) -> str:
    """Convert presentation MathML into Typst math. Every token is escaped or quoted, so it always compiles."""
    if not isinstance(node, Tag):
        t = _norm_ws(str(node))
        return _typst_str(t) if t else ""
    name = (node.name or "").lower().split(":")[-1]
    if name in ("annotation", "annotation-xml", "mspace", "mphantom"):
        return ""
    if name in ("mi", "mn", "mo", "mtext", "ms"):
        t = _norm_ws(node.get_text("", strip=False))
        if not t:
            return ""
        if name == "mo" and len(t) == 1:
            return "\\" + t if t in _MATH_SPECIAL else t
        if name == "mi" and len(t) == 1 and t.isalpha():
            return t
        return f"upright({_typst_str(t)})" if name == "mi" else _typst_str(t)
    kids = [c for c in node.children if isinstance(c, Tag)]
    if not kids:
        return _mathml_to_typst(NavigableString(node.get_text(" ", strip=True)))
    if name == "mtable":
        rows = [[_mathml_to_typst(td) or '""' for td in tr.children if isinstance(td, Tag)] for tr in kids]
        return "mat(delim: #none, " + "; ".join(", ".join(r) for r in rows if r) + ")"
    parts = [_mathml_to_typst(c) or '""' for c in kids]
    if name == "mfrac" and len(parts) == 2:
        return f"frac({parts[0]}, {parts[1]})"
    if name == "msqrt":
        return f"sqrt({' '.join(parts)})"
    if name == "mroot" and len(parts) == 2:
        return f"root({parts[1]}, {parts[0]})"
    if name in ("msup", "msub", "msubsup") and len(parts) >= 2:
        args = f"t: {parts[1]}" if name == "msup" else f"b: {parts[1]}" + (f", t: {parts[2]}" if len(parts) > 2 else "")
        return f"attach({parts[0]}, {args})"
    if name in ("mover", "munder", "munderover") and len(parts) >= 2:
        args = f"t: {parts[1]}" if name == "mover" else f"b: {parts[1]}" + (f", t: {parts[2]}" if len(parts) > 2 else "")
        return f"attach(limits({parts[0]}), {args})"
    if name == "mfenced":
        op, cl = str(node.get("open") or "("), str(node.get("close") or ")")
        return f"{_typst_str(op)} {' '.join(parts)} {_typst_str(cl)}"
    return " ".join(parts)


def _render_inline_children(
    node: Tag,
    *,
    doc_path: str,
    sheet: CssStylesheet,
    anchors: _AnchorRegistry,
    state: _InlineState,
    is_footnote_block: bool = False,
) -> str:
    """Recursively render `node`'s children into rich Typst inline markup."""
    doc_dir = posixpath.dirname(doc_path)
    parts: list[str] = []

    def walk_child(ch: Any, st: _InlineState, is_first_child: bool = False) -> str:
        if isinstance(ch, NavigableString):
            txt = _collapse_inline_ws(str(ch))
            if not txt:
                return ""
            return _typst_escape(txt)
        if not isinstance(ch, Tag):
            return ""
        tname = (ch.name or "").lower()
        if tname in ("script", "style", "img", "svg"):
            return ""

        if tname == "math":
            expr = _mathml_to_typst(ch)
            return f"$ {expr} $" if expr and ch.get("display") == "block" else (f"${expr}$" if expr else "")

        css = sheet.compute(ch)
        if css.get("display", "").strip().lower() == "none":
            # Still emit any referenced anchor inside hidden wrappers
            anc_out = ""
            for aid in _direct_and_nested_ids(ch):
                anc_out += anchors.emit_anchor_markup(doc_path, aid)
            return anc_out

        # Emit anchor if this inline element itself has a referenced id / name
        anchor_prefix = ""
        for k in ("id", "xml:id", "name"):
            v = str(ch.get(k) or "").strip()
            if v and (k != "name" or tname == "a"):
                anchor_prefix += anchors.emit_anchor_markup(doc_path, v)

        if tname == "br":
            return anchor_prefix + (" \\\n" if st.preserve_breaks else " ")

        # Empty anchor `<a id="..."/>`
        if tname == "a" and not ch.get("href") and not _norm_ws(ch.get_text("", strip=False)):
            return anchor_prefix

        # Determine inline style changes for this tag
        cls_str = " ".join(ch.get("class") or [])
        fstyle = (css.get("font-style") or "").lower()
        fweight = (css.get("font-weight") or "").lower()
        fvar = (css.get("font-variant") or "").lower()
        valign = (css.get("vertical-align") or "").lower()
        tdec = (css.get("text-decoration") or "").lower()
        ffam = (css.get("font-family") or "").lower()

        want_italic = st.italic
        toggle_upright = False
        if tname in ("em", "i", "cite", "dfn", "var") or "italic" in fstyle or "oblique" in fstyle:
            if st.italic:
                toggle_upright = True
                want_italic = False
            else:
                want_italic = True
        elif "normal" in fstyle and st.italic:
            toggle_upright = True
            want_italic = False

        want_bold = st.bold
        reset_regular = False
        if tname in ("strong", "b") or "bold" in fweight or fweight in ("600", "700", "800", "900"):
            want_bold = True
        elif ("normal" in fweight or fweight == "400") and st.bold:
            reset_regular = True
            want_bold = False

        want_sc = st.smallcaps or ("small-caps" in fvar) or bool(_CLS_SMALLCAPS_RE.search(cls_str))
        want_sup = st.sup or tname == "sup" or valign in ("super", "top")
        want_sub = st.sub or tname == "sub" or valign == "sub"
        # Some publishers wrap ordinary sans-serif text in <samp>: a declared family wins over the tag
        want_mono = st.mono or "monospace" in ffam or "courier" in ffam or (
            tname in ("code", "tt", "kbd", "samp") and not ffam
        )
        want_ul = st.underline or tname == "u" or "underline" in tdec
        want_strike = st.strike or tname in ("s", "del", "strike") or "line-through" in tdec
        is_dropcap = bool(_CLS_DROPCAP_RE.search(cls_str)) and len(_norm_ws(ch.get_text("", strip=False))) <= 2

        # Link handling (`<a href="...">`)
        href = str(ch.get("href") or "").strip() if tname == "a" else ""
        link_lbl: str | None = None
        ext_url: str | None = None
        is_noteref = False
        is_backlink = False

        if href and not st.in_link:
            if _is_external_href(href):
                ext_url = href
            else:
                if href.startswith("#"):
                    tgt_doc, tgt_frag = doc_path, href[1:].strip()
                else:
                    tgt_doc, tgt_frag = _resolve_zip_path(doc_dir, href)
                    if not tgt_doc:
                        tgt_doc = doc_path
                link_lbl = anchors.resolve(tgt_doc, tgt_frag)
                epub_t = str(ch.get("epub:type") or ch.get("type") or "").lower()
                role = str(ch.get("role") or "").lower()
                link_txt = _norm_ws(ch.get_text("", strip=False))
                anc_cls = " ".join((ch.parent.get("class") or []) if isinstance(ch.parent, Tag) else [])
                hint = f"{cls_str} {anc_cls} {epub_t} {role} {href}"
                if (
                    "noteref" in epub_t
                    or role == "doc-noteref"
                    or bool(ch.find("sup"))
                    or st.sup
                    or (_NOTEREF_LINK_RE.search(hint) and _SHORT_MARKER_RE.match(link_txt) and not is_footnote_block)
                ):
                    is_noteref = True
                elif is_footnote_block and _SHORT_MARKER_RE.match(link_txt) and len(link_txt) <= 8:
                    is_backlink = True

        child_state = _InlineState(
            italic=want_italic,
            bold=want_bold,
            smallcaps=want_sc,
            sup=want_sup or is_noteref,
            sub=want_sub,
            mono=want_mono,
            underline=want_ul,
            strike=want_strike,
            in_link=st.in_link or bool(link_lbl or ext_url),
            in_heading=st.in_heading,
            preserve_breaks=st.preserve_breaks,
        )

        inner_parts = [walk_child(sub, child_state, idx == 0) for idx, sub in enumerate(ch.children)]
        inner = "".join(inner_parts)
        if not inner:
            return anchor_prefix

        # Preserve leading/trailing spaces OUTSIDE style wrappers so Typst doesn't produce awkward edge styling
        lead_sp = " " if inner.startswith(" ") else ""
        trail_sp = " " if inner.endswith(" ") and len(inner) > len(lead_sp) else ""
        core = inner.strip(" ")
        if not core:
            return anchor_prefix + inner

        # Apply style wrappers (innermost to outermost).
        # Every `#...` markup call ends with `;` so Typst immediately exits code
        # mode and can never parse adjacent prose (`(4)`, `.foo`, `[x]`, `;`) as
        # a postfix call, field access, or swallowed terminator.
        out = core
        if want_mono and not st.mono:
            out = f'#text(font: "DejaVu Sans Mono", size: 0.86em)[{out}];'
        if want_sc and not st.smallcaps:
            plain = _norm_ws(ch.get_text("", strip=False))
            if _is_all_upper_alpha(plain):
                out = f"#text(tracking: 0.04em)[#smallcaps(all: true)[{out}];];"
            else:
                out = f"#text(tracking: 0.03em)[#smallcaps[{out}];];"
        if is_dropcap:
            out = f'#text(size: 1.48em, weight: "semibold")[{out}];'
        else:
            if want_bold and not st.bold:
                out = f"#strong[{out}];"
            elif reset_regular:
                out = f'#text(weight: "regular")[{out}];'
        if want_italic and not st.italic:
            out = f'#text(style: "italic")[{out}];'
        elif toggle_upright:
            out = f'#text(style: "normal")[{out}];'
        if want_ul and not st.underline and not link_lbl and not ext_url:
            out = f"#underline[{out}];"
        if want_strike and not st.strike:
            out = f"#strike[{out}];"
        if (want_sup or is_noteref) and not st.sup:
            out = f"#super[{out}];"
        elif want_sub and not st.sub:
            out = f"#sub[{out}];"

        # Wrap link
        if link_lbl:
            if st.in_heading:
                out = f"#link(<{link_lbl}>)[{out}];"
            elif is_noteref:
                out = f'#link(<{link_lbl}>)[#text(fill: luma(42))[{out}];];'
            elif is_backlink:
                out = f'#link(<{link_lbl}>)[#text(weight: "semibold", fill: luma(52))[{out}];];'
            else:
                out = f'#link(<{link_lbl}>)[#underline(stroke: 0.4pt + luma(148), offset: 2pt)[{out}];];'
        elif ext_url:
            if st.in_heading:
                out = f"#link({_typst_str(ext_url)})[{out}];"
            else:
                out = f'#link({_typst_str(ext_url)})[#underline(stroke: 0.4pt + luma(155), offset: 2pt)[{out}];];'

        # CSS inline right spacing (e.g. `.classlist { padding-right: 1em }` in notes/contents)
        pr = _css_len_em(css.get("padding-right", "")) or 0.0
        mr = _css_len_em(css.get("margin-right", "")) or 0.0
        extra_gap = ""
        if max(pr, mr) >= 0.35 or is_backlink:
            extra_gap = "#h(0.42em);"

        return anchor_prefix + lead_sp + out + extra_gap + trail_sp

    for idx, ch in enumerate(node.children):
        parts.append(walk_child(ch, state, idx == 0))

    raw = "".join(parts)
    # Collapse accidental double spaces outside macros while preserving explicit `\n` breaks
    raw = re.sub(r" {2,}", " ", raw)
    return raw.strip(" ")


def _emit_tag_own_anchors(tag: Tag, doc_path: str, anchors: _AnchorRegistry) -> str:
    tname = (tag.name or "").lower()
    out = ""
    for k in ("id", "xml:id", "name"):
        v = str(tag.get(k) or "").strip()
        if v and (k != "name" or tname == "a"):
            out += anchors.emit_anchor_markup(doc_path, v)
    return out


def _render_structured_heading_inner(
    node: Tag,
    *,
    doc_path: str,
    sheet: CssStylesheet,
    anchors: _AnchorRegistry,
    spec: DeviceSpec,
    main_size_pt: float,
    h_align: str,
    is_italic_block: bool = False,
) -> str | None:
    """When a heading contains `display: block` child spans (e.g. chapter number + title + subtitle),
    render each segment on its own clean typographic line inside the heading block.

    Returns Typst markup to place inside the heading's outer `#block[...]`, or `None`
    when the heading has no `display: block` child segments.
    """
    has_block_child = False
    for ch in node.children:
        if isinstance(ch, Tag) and (ch.name or "").lower() not in ("script", "style", "img", "svg", "br"):
            ccss = sheet.compute(ch)
            if ccss.get("display", "").strip().lower() == "block" and _norm_ws(ch.get_text("", strip=False)):
                has_block_child = True
                break
    if not has_block_child:
        return None

    # Partition direct children into visual segments: ("inline", [nodes...]) or ("block", Tag)
    segments: list[tuple[str, Any]] = []
    inline_buf: list[Any] = []
    leading_anchors = ""

    def flush_inline() -> None:
        nonlocal inline_buf, leading_anchors
        if not inline_buf:
            return
        # Check if inline_buf has any visible text
        vis_txt = "".join(
            str(x) if isinstance(x, NavigableString) else (x.get_text("", strip=False) if isinstance(x, Tag) else "")
            for x in inline_buf
        )
        if _norm_ws(vis_txt):
            segments.append(("inline", list(inline_buf)))
        else:
            # Harvest referenced anchors from empty/pagebreak inline spans
            for x in inline_buf:
                if isinstance(x, Tag):
                    for aid in _direct_and_nested_ids(x):
                        leading_anchors += anchors.emit_anchor_markup(doc_path, aid)
        inline_buf = []

    for ch in node.children:
        if isinstance(ch, Tag) and (ch.name or "").lower() not in ("script", "style", "img", "svg", "br"):
            ccss = sheet.compute(ch)
            if ccss.get("display", "").strip().lower() == "block":
                if _norm_ws(ch.get_text("", strip=False)):
                    flush_inline()
                    segments.append(("block", ch))
                else:
                    for aid in _direct_and_nested_ids(ch):
                        leading_anchors += anchors.emit_anchor_markup(doc_path, aid)
                continue
        inline_buf.append(ch)
    flush_inline()

    if not segments:
        return None

    # Classify each segment into chapter_number | subtitle | main
    classified: list[tuple[str, str, str, bool]] = []  # (seg_role, markup, extra_anchors, is_italic)
    seen_main = False
    for seg_type, payload in segments:
        if seg_type == "inline":
            # Render inline nodes using a synthetic wrapper Tag without mutating the original DOM
            parts: list[str] = []
            for sub in payload:
                if isinstance(sub, NavigableString):
                    t = _collapse_inline_ws(str(sub))
                    if t:
                        parts.append(_typst_escape(t))
                elif isinstance(sub, Tag):
                    if sheet.compute(sub).get("display", "").strip().lower() == "none":
                        for aid in _direct_and_nested_ids(sub):
                            parts.append(anchors.emit_anchor_markup(doc_path, aid))
                        continue
                    parts.append(_emit_tag_own_anchors(sub, doc_path, anchors))
                    if (sub.name or "").lower() == "br":
                        parts.append(" \\\n")
                    else:
                        sub_txt = _render_inline_children(
                            sub,
                            doc_path=doc_path,
                            sheet=sheet,
                            anchors=anchors,
                            state=_InlineState(italic=is_italic_block, bold=True, in_heading=True, preserve_breaks=True),
                        )
                        if sub_txt:
                            # Honor inline tag styling like <i>/<em> inside the inline run
                            sub_name = (sub.name or "").lower()
                            sub_css = sheet.compute(sub)
                            sub_fs = (sub_css.get("font-style") or "").lower()
                            if (sub_name in ("em", "i", "cite") or "italic" in sub_fs) and not is_italic_block:
                                sub_txt = f'#text(style: "italic")[{sub_txt}];'
                            parts.append(sub_txt)
            rendered_seg = re.sub(r" {2,}", " ", "".join(parts)).strip(" ")
            if rendered_seg:
                plain_inline = _norm_ws("".join(
                    str(x) if isinstance(x, NavigableString) else (x.get_text("", strip=False) if isinstance(x, Tag) else "")
                    for x in payload
                ))
                if (
                    not seen_main
                    and len(segments) >= 2
                    and len(plain_inline) <= 24
                    and re.match(r"^(?:chapter|part|section|book)\s+(?:[ivxlcdm]+|\d+|one|two|three|four|five|six|seven|eight|nine|ten)\b", plain_inline, re.I)
                ):
                    classified.append(("chapter_number", rendered_seg, "", False))
                else:
                    classified.append(("main", rendered_seg, "", is_italic_block))
                    seen_main = True
        else:
            tag: Tag = payload
            cls_str = " ".join(tag.get("class") or [])
            ccss = sheet.compute(tag)
            fweight = (ccss.get("font-weight") or "").lower()
            fstyle = (ccss.get("font-style") or "").lower()
            fsize = (ccss.get("font-size") or "").lower()
            fs_em = _css_len_em(fsize) if fsize else None
            plain_seg = _norm_ws(tag.get_text("", strip=False))
            seg_is_italic = ("italic" in fstyle or "oblique" in fstyle)

            if _CLS_CHAPTER_NUM_RE.search(cls_str) and len(plain_seg) <= 40:
                seg_role = "chapter_number"
                seg_bold = False
            elif _CLS_SUBTITLE_RE.search(cls_str) or (
                seen_main and ("normal" in fweight or fweight == "400") and (fs_em is not None and fs_em < 0.92)
            ):
                seg_role = "subtitle"
                seg_bold = False
            else:
                seg_role = "main"
                seg_bold = not ("normal" in fweight or fweight == "400")
                seen_main = True

            own_anc = _emit_tag_own_anchors(tag, doc_path, anchors)
            rendered_seg = _render_inline_children(
                tag,
                doc_path=doc_path,
                sheet=sheet,
                anchors=anchors,
                state=_InlineState(
                    italic=(seg_is_italic or (is_italic_block and seg_role == "main")),
                    bold=seg_bold,
                    in_heading=True,
                    preserve_breaks=True,
                ),
            )
            if rendered_seg:
                classified.append((seg_role, rendered_seg, own_anc, seg_is_italic or (is_italic_block and seg_role == "main")))
            elif own_anc:
                leading_anchors += own_anc

    if not classified:
        return None

    pieces: list[str] = []
    if leading_anchors:
        pieces.append(leading_anchors)
    pieces.append(f"#set align({h_align}); ")
    for idx_s, (seg_role, seg_markup, seg_anc, seg_it) in enumerate(classified):
        if seg_role == "chapter_number":
            below = "calc.max(2.2*mmu, 2mm)" if idx_s + 1 < len(classified) else "0pt"
            pieces.append(
                f'#block(width: 100%, above: 0pt, below: {below})[{seg_anc}'
                f'#text(size: {round(spec.font_size_pt * 0.92, 2)}pt, weight: "regular", tracking: 0.14em, fill: luma(85))'
                f'[#smallcaps(all: true)[{seg_markup}]]]'
            )
        elif seg_role == "subtitle":
            above = "calc.max(2.0*mmu, 2mm)" if idx_s > 0 else "0pt"
            sub_size = round(max(spec.font_size_pt + 0.5, main_size_pt * 0.74), 2)
            it_attr = ', style: "italic"' if seg_it else ""
            pieces.append(
                f'#block(width: 100%, above: {above}, below: 0pt)[{seg_anc}'
                f'#text(size: {sub_size}pt, weight: "regular", fill: luma(58){it_attr}, hyphenate: false)[{seg_markup}]]'
            )
        else:
            above = "calc.max(1.6*mmu, 1.6mm)" if (idx_s > 0 and classified[idx_s - 1][0] != "chapter_number") else "0pt"
            it_attr = ', style: "italic"' if seg_it else ""
            pieces.append(
                f'#block(width: 100%, above: {above}, below: 0pt)[{seg_anc}'
                f'#text(size: {main_size_pt}pt, weight: "semibold"{it_attr}, hyphenate: false)[{seg_markup}]]'
            )
    return "".join(pieces)


def _direct_and_nested_ids(tag: Tag) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for el in [tag] + list(tag.find_all(True)):
        for k in ("id", "xml:id", "name"):
            if k == "name" and (el.name or "").lower() != "a":
                continue
            v = str(el.get(k) or "").strip()
            if v and v not in seen:
                seen.add(v)
                out.append(v)
    return out


def _scan_links_in_tag(tag: Tag, doc_path: str, anchors: _AnchorRegistry) -> None:
    doc_dir = posixpath.dirname(doc_path)
    for a in tag.find_all("a", href=True):
        href = str(a.get("href") or "").strip()
        if not href or _is_external_href(href):
            continue
        if href.startswith("#"):
            anchors.mark_referenced(doc_path, href[1:].strip())
        else:
            tgt_doc, tgt_frag = _resolve_zip_path(doc_dir, href)
            if not tgt_doc:
                tgt_doc = doc_path
            anchors.mark_referenced(tgt_doc, tgt_frag)


# -------- Helper for preparing cover & figure images inside work_dir --------

def _prepare_cover_image(epub_src: EpubRichSource, work_dir: Path | None) -> str | None:
    """Write normalized cover image into `work_dir/cover.<ext>` and return relative Typst path."""
    if work_dir is None:
        return None
    res = epub_src.cover_image_bytes()
    if not res:
        return None
    raw, orig_path = res
    try:
        with Image.open(io.BytesIO(raw)) as img:
            w, h = img.size
            if w < 50 or h < 50:
                return None
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                conv = img.convert("RGBA")
                bg.paste(conv, mask=conv.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            dst = work_dir / "cover.jpg"
            img.save(dst, format="JPEG", quality=92, optimize=True)
            return "cover.jpg"
    except Exception:
        ext = Path(orig_path).suffix.lower()
        if ext in (".jpg", ".jpeg", ".png"):
            dst = work_dir / f"cover{ext}"
            dst.write_bytes(raw)
            return dst.name
        return None


def _image_size(path: Path) -> tuple[float, float] | None:
    try:
        if path.suffix.lower() == ".svg":
            doc = pymupdf.open(str(path))
            try:
                w, h = doc[0].rect.width, doc[0].rect.height
            finally:
                doc.close()
        else:
            pix = pymupdf.Pixmap(str(path))
            w, h = pix.width, pix.height
        return (float(w), float(h)) if w > 0 and h > 0 else None
    except Exception:
        return None


def _prepare_figure_image(
    *,
    fig_dict: dict[str, Any],
    rich_block: RichBlock | None,
    figures_root: Path | None,
    epub_src: EpubRichSource | None,
    work_dir: Path | None,
    spec: DeviceSpec,
) -> str | None:
    """Copy/symlink figure image into `work_dir/figs/` and return `#image(...)` sized in Python."""
    if work_dir is None:
        return None
    fig_sub = work_dir / "figs"
    fig_sub.mkdir(exist_ok=True)

    cand_path: Path | None = None
    img_rel = fig_dict.get("image_path") if isinstance(fig_dict, dict) else None
    if img_rel and figures_root is not None:
        cand = (figures_root / img_rel).resolve()
        if cand.is_file():
            cand_path = cand

    link_dst: Path | None = None
    link_name: str | None = None

    if cand_path is not None:
        link_name = hashlib.sha256(str(cand_path).encode()).hexdigest()[:12] + cand_path.suffix.lower()
        link_dst = fig_sub / link_name
        if not link_dst.exists():
            try:
                os.symlink(cand_path, link_dst)
            except OSError:
                link_dst.write_bytes(cand_path.read_bytes())
    elif rich_block is not None and rich_block.figure_zip_path and epub_src is not None:
        raw = epub_src.extract_image_bytes(rich_block.figure_zip_path)
        if raw and rich_block.figure_zip_path.lower().endswith(".svg"):
            link_name = hashlib.sha256(rich_block.figure_zip_path.encode()).hexdigest()[:12] + ".svg"
            link_dst = fig_sub / link_name
            link_dst.write_bytes(raw)
            if _image_size(link_dst) is None:  # unreadable drawing: leave its caption, never break the book
                return None
        elif raw:
            try:
                with Image.open(io.BytesIO(raw)) as img:
                    if img.mode not in ("RGB", "RGBA"):
                        img = img.convert("RGB")
                    img.thumbnail((1400, 1400))
                    link_name = hashlib.sha256(rich_block.figure_zip_path.encode()).hexdigest()[:12] + ".png"
                    link_dst = fig_sub / link_name
                    if not link_dst.exists():
                        img.save(link_dst, format="PNG")
            except Exception:
                link_dst = None
                link_name = None

    if link_dst is None or link_name is None or not link_dst.exists():
        return None

    # Compute exact width in Python so height stays <= 85mm (Typst 0.14 has no max-height)
    fig_w = round(spec.text_width_mm * spec.figure_width_frac, 2)
    size = _image_size(link_dst)
    if size and fig_w * size[1] / size[0] > spec.figure_max_height_mm:
        fig_w = round(spec.figure_max_height_mm * size[0] / size[1], 2)
    return f'#image("figs/{link_name}", width: {fig_w}mm)'


# -------- Chapter page role classification --------

def _classify_chapter_role(
    ch_info: dict[str, Any],
    aligned: list[_AlignedBlock],
    cparas: list[dict[str, Any]],
    epub_src: EpubRichSource | None,
    toc_doc_paths: set[str],
) -> str:
    doc_path = str(ch_info.get("doc_path") or "")
    ch_title = re.sub(r"\s+", " ", str(ch_info.get("title") or "")).strip()
    non_vis = [ab.block for ab in aligned if not ab.block.is_visual_only]

    if epub_src and doc_path in epub_src.cover_doc_paths():
        return "cover"
    if _COVER_TITLE_RE.match(ch_title) and len(cparas) <= 1:
        return "cover"
    if (epub_src and doc_path in epub_src.contents_doc_paths()) or _CONTENTS_TITLE_RE.match(ch_title):
        return "contents"
    if _TITLE_PAGE_RE.match(ch_title) and len(cparas) <= 10:
        return "title_page"
    if len(cparas) <= 3 and (
        re.search(r"half[-_]?title", posixpath.basename(doc_path), re.I)
        or any("h1htp" in b.css_classes.lower() or "halftitle" in b.css_classes.lower() for b in non_vis)
    ):
        return "halftitle"
    if _DEDICATION_RE.match(ch_title) and len(cparas) <= 6:
        return "dedication"
    if _EPIGRAPH_RE.match(ch_title) and len(cparas) <= 6:
        return "epigraph_page"
    if _COPYRIGHT_TITLE_RE.match(ch_title):
        return "copyright"
    # Footnote-per-file back matter (e.g. 32_footnote_1.xhtml .. 37_footnote_6.xhtml)
    if doc_path and _FOOTNOTE_FILE_RE.search(posixpath.basename(doc_path)) and doc_path not in toc_doc_paths:
        return "footnote_group"
    # Part divider page: short chapter with Part title or part_number/part_title blocks
    total_words = sum(len((p.get("text") or "").split()) for p in cparas)
    has_part_cls = any(b.heading_role in ("part_number", "part_title") for b in non_vis)
    if (has_part_cls or _PART_TITLE_RE.match(ch_title)) and len(cparas) <= 8 and total_words <= 120:
        return "part"
    return "chapter"


# -------- Typst Table Renderer --------

def _render_table_typst(
    tdata: TableData,
    *,
    doc_path: str,
    sheet: CssStylesheet,
    anchors: _AnchorRegistry,
    spec: DeviceSpec,
    start_markers: str,
    end_markers: str,
    has_preceding_caption: bool = False,
) -> list[str]:
    """Render a parsed HTML `TableData` into clean booktabs Typst `#table(...)` or framed box."""
    lines: list[str] = []
    all_rows = tdata.header_rows + tdata.body_rows
    if not all_rows:
        return [f"{start_markers}{end_markers}"]

    # 1-column single-cell/multi-paragraph layout table -> refined framed book callout box!
    if tdata.col_count == 1 and not tdata.header_rows:
        lines.append("#v(3*mmu)")
        lines.append(
            "#block(width: 100%, inset: (x: 4.5*mmu, y: 3*mmu), "
            "stroke: (top: 0.7pt + luma(145), bottom: 0.7pt + luma(145)), fill: luma(249))["
        )
        lines.append(f"  #set text(size: {round(spec.font_size_pt * 0.92, 2)}pt)")
        lines.append("  #set par(first-line-indent: 0pt, spacing: 0.45em, justify: false)")
        lines.append(f"  {start_markers}")
        for row in tdata.body_rows:
            for cell in row:
                # Preserve inner <p> blocks if present inside the <td>
                sub_ps = cell.node.find_all(["p", "div", "li"], recursive=False)
                if sub_ps:
                    for sp in sub_ps:
                        rendered = _render_inline_children(
                            sp, doc_path=doc_path, sheet=sheet, anchors=anchors,
                            state=_InlineState(preserve_breaks=True),
                        )
                        if rendered:
                            lines.append(f"  {rendered}")
                            lines.append("")
                else:
                    rendered = _render_inline_children(
                        cell.node, doc_path=doc_path, sheet=sheet, anchors=anchors,
                        state=_InlineState(preserve_breaks=True),
                    )
                    if rendered:
                        lines.append(f"  {rendered}")
                        lines.append("")
        lines.append(f"  {end_markers}")
        lines.append("]")
        lines.append("#v(3*mmu)")
        return lines

    # Multi-column table -> clean booktabs Typst `#table(...)`
    ncols = max(1, min(tdata.col_count, 10))
    tbl_font = round(spec.font_size_pt * (0.86 if ncols <= 4 else (0.78 if ncols <= 6 else 0.70)), 2)

    lines.append("#v(1.2*mmu)" if has_preceding_caption else "#v(3*mmu)")
    lines.append(start_markers)
    if tdata.caption_node is not None and tdata.caption_text:
        cap_r = _render_inline_children(
            tdata.caption_node, doc_path=doc_path, sheet=sheet, anchors=anchors, state=_InlineState()
        )
        if cap_r:
            lines.append(
                f'#block(sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                f'#text(size: {round(spec.font_size_pt * 0.88, 2)}pt, weight: "semibold")[{cap_r}]]'
            )
            lines.append("#v(1.2*mmu)")

    # Share the width by what each column holds, so a column of short numbers never squeezes one of prose
    weights = [6] * ncols
    for row in all_rows:
        if len(row) == ncols and all(c.colspan <= 1 for c in row):
            for i, c in enumerate(row):
                txt = _norm_ws(c.node.get_text(" ", strip=True))
                longest = max((len(w) for w in txt.split()), default=0)
                weights[i] = max(weights[i], min(longest + 4, 18), min(len(txt), 30))
    # On a small page a column of years or numbers takes just the room it needs, header included
    widest = [0] * ncols
    for row in all_rows:
        if len(row) == ncols:
            for i, c in enumerate(row):
                widest[i] = max(widest[i], len(_norm_ws(c.node.get_text(" ", strip=True))))
    snug = [spec.text_width_mm < 100 and 0 < w <= 9 for w in widest]
    if all(snug) or sum(snug) > 4:
        snug = [False] * ncols
    cols_expr = "(" + ", ".join("auto" if snug[i] else f"{w}fr" for i, w in enumerate(weights)) + ("," if ncols == 1 else "") + ")"
    lines.append(f"#block(width: 100%)[")
    lines.append(f"  #set text(size: {tbl_font}pt)")
    lines.append("  #set par(justify: false, first-line-indent: 0pt, leading: 0.55em)")
    lines.append(f"  #table(")
    lines.append(f"    columns: {cols_expr},")
    lines.append("    stroke: none,")
    lines.append("    inset: (x: 2.2*mmu, y: 1.7*mmu),")
    lines.append("    table.hline(stroke: 0.8pt + luma(70)),")

    def emit_rows(rows: list[list[Any]], *, is_hdr: bool) -> list[str]:
        out: list[str] = []
        # Track active rowspan occupancy per column so malformed tables never overflow Typst grid
        occ: dict[tuple[int, int], bool] = {}
        for r_idx, row in enumerate(rows):
            c_idx = 0
            for cell in row:
                while c_idx < ncols and occ.get((r_idx, c_idx)):
                    c_idx += 1
                if c_idx >= ncols:
                    break
                cs = max(1, min(cell.colspan, ncols - c_idx))
                rs = max(1, min(cell.rowspan, len(rows) - r_idx))
                for dr in range(rs):
                    for dc in range(cs):
                        if dr > 0 or dc > 0:
                            occ[(r_idx + dr, c_idx + dc)] = True
                # Render cell inner content (preserving multiple <p> inside td as line breaks)
                sub_ps = cell.node.find_all(["p", "div", "li"], recursive=False)
                if sub_ps:
                    segs = []
                    for sp in sub_ps:
                        rtxt = _render_inline_children(
                            sp, doc_path=doc_path, sheet=sheet, anchors=anchors,
                            state=_InlineState(bold=is_hdr or cell.is_header, preserve_breaks=True),
                        )
                        if rtxt:
                            segs.append(rtxt)
                    cell_markup = " \\\n".join(segs)
                else:
                    cell_markup = _render_inline_children(
                        cell.node, doc_path=doc_path, sheet=sheet, anchors=anchors,
                        state=_InlineState(bold=is_hdr or cell.is_header, preserve_breaks=True),
                    )
                if is_hdr or cell.is_header:
                    cell_markup = f"#strong[{cell_markup}];" if cell_markup else ""
                calign = cell.align if cell.align in ("left", "center", "right") else "left"
                attrs = [f"align: {calign}"]
                if cs > 1:
                    attrs.append(f"colspan: {cs}")
                if rs > 1:
                    attrs.append(f"rowspan: {rs}")
                out.append(f"    table.cell({', '.join(attrs)})[{cell_markup}],")
                c_idx += cs
            # Fill any remaining empty slots in this row
            while c_idx < ncols:
                if not occ.get((r_idx, c_idx)):
                    out.append("    [],")
                c_idx += 1
        return out

    if tdata.header_rows:
        lines.append("    table.header(")
        for ln in emit_rows(tdata.header_rows, is_hdr=True):
            lines.append("  " + ln)
        lines.append("      table.hline(stroke: 0.5pt + luma(130)),")
        lines.append("    ),")
    if tdata.body_rows:
        for ln in emit_rows(tdata.body_rows, is_hdr=False):
            lines.append(ln)
    lines.append("    table.hline(stroke: 0.8pt + luma(70)),")
    lines.append("  )")
    lines.append(f"  {end_markers}")
    lines.append("]")
    lines.append("#v(3*mmu)")
    return lines


# -------- Main Typst document builder --------

@dataclass
class _TocPlanItem:
    toc_id: str
    level: int
    title: str
    target_doc: str
    target_frag: str
    target_label: str | None = None
    has_children: bool = False


def _build_typst_document(
    book_map: dict[str, Any],
    spec: DeviceSpec,
    *,
    title: str,
    author: str = "",
    subtitle: str = "",
    figures_root: Path | None = None,
    work_dir: Path | None = None,
    epub_path: Path | None = None,
) -> tuple[str, list[_TocPlanItem]]:
    """Build complete Typst source and resolved nested TOC plan for PyMuPDF bookmark writing."""
    short_title = _short_header(title, 36 if spec.text_width_mm >= 100 else 24)
    chapters = book_map.get("chapters") or []
    ch_by_idx = {int(c["index"]): c for c in chapters}
    paragraphs = book_map.get("paragraphs") or []

    # Group paragraphs by chapter_index in reading order
    by_ch: dict[int, list[dict[str, Any]]] = {}
    ch_order: list[int] = []
    for p in paragraphs:
        ci = int(p.get("chapter_index") or 0)
        if ci not in by_ch:
            by_ch[ci] = []
            ch_order.append(ci)
        by_ch[ci].append(p)

    epub_src: EpubRichSource | None = None
    if epub_path is not None and epub_path.is_file():
        try:
            epub_src = EpubRichSource(epub_path)
        except Exception:
            epub_src = None

    try:
        return _build_typst_document_inner(
            book_map=book_map,
            spec=spec,
            title=title,
            short_title=short_title,
            author=author,
            subtitle=subtitle,
            chapters=chapters,
            ch_by_idx=ch_by_idx,
            by_ch=by_ch,
            ch_order=ch_order,
            figures_root=figures_root,
            work_dir=work_dir,
            epub_src=epub_src,
        )
    finally:
        if epub_src is not None:
            epub_src.close()


def _build_typst_document_inner(
    *,
    book_map: dict[str, Any],
    spec: DeviceSpec,
    title: str,
    short_title: str,
    author: str,
    subtitle: str,
    chapters: list[dict[str, Any]],
    ch_by_idx: dict[int, dict[str, Any]],
    by_ch: dict[int, list[dict[str, Any]]],
    ch_order: list[int],
    figures_root: Path | None,
    work_dir: Path | None,
    epub_src: EpubRichSource | None,
) -> tuple[str, list[_TocPlanItem]]:
    anchors = _AnchorRegistry()
    cover_rel = _prepare_cover_image(epub_src, work_dir) if epub_src is not None else None
    cover_doc_paths = epub_src.cover_doc_paths() if epub_src is not None else set()

    # ---- PASS 1: Extract & align every chapter's rich blocks, build TOC plan & scan links ----
    ch_data: dict[int, dict[str, Any]] = {}
    doc_path_to_ci: dict[str, int] = {}
    raw_toc_entries: list[TocEntry] = list(epub_src.toc_entries) if (epub_src and epub_src.toc_entries) else []
    toc_doc_paths = {t.doc_path for t in raw_toc_entries}

    for ci in ch_order:
        cparas = by_ch[ci]
        ch_info = ch_by_idx.get(ci) or {}
        doc_path = str(ch_info.get("doc_path") or f"__ch_{ci}__")
        doc_path_to_ci.setdefault(doc_path, ci)

        if epub_src is not None and ch_info.get("doc_path"):
            rblks, doc_ids, sheet = epub_src.extract_chapter_blocks(doc_path)
            aligned, leftover = _align_blocks_to_paras(rblks, cparas)
        else:
            rblks, doc_ids, sheet = [], [], CssStylesheet()
            aligned, leftover = [], list(cparas)

        role = _classify_chapter_role(ch_info, aligned, cparas, epub_src, toc_doc_paths)
        ch_data[ci] = {
            "info": ch_info,
            "doc_path": doc_path,
            "title": re.sub(r"\s+", " ", str(ch_info.get("title") or f"Section {ci + 1}")).strip(),
            "cparas": cparas,
            "aligned": aligned,
            "leftover": leftover,
            "doc_ids": doc_ids,
            "sheet": sheet,
            "role": role,
        }

    # Scan all internal links across all chapters (skipping contents chapters, which we render cleanly)
    for ci in ch_order:
        cd = ch_data[ci]
        if cd["role"] in ("cover", "contents"):
            continue
        dp = cd["doc_path"]
        for ab in cd["aligned"]:
            if ab.block.node is not None:
                _scan_links_in_tag(ab.block.node, dp, anchors)
            if ab.block.figure_caption_node is not None:
                _scan_links_in_tag(ab.block.figure_caption_node, dp, anchors)

    # Check if there is an existing Contents chapter in the spine
    contents_ci: int | None = next((ci for ci in ch_order if ch_data[ci]["role"] == "contents"), None)
    has_title_page_ch = any(ch_data[ci]["role"] == "title_page" for ci in ch_order)

    # Build TOC plan (preserving exact EPUB nav/NCX nesting, or flat chapters when no EPUB TOC)
    toc_plan: list[_TocPlanItem] = []
    if raw_toc_entries:
        for idx, te in enumerate(raw_toc_entries):
            td = te.doc_path
            tf = te.fragment
            # Remap cover doc path to Page 1 cover anchor
            if td in cover_doc_paths or _COVER_TITLE_RE.match(te.title):
                td, tf = "__cover__", ""
            elif contents_ci is not None and td == ch_data[contents_ci]["doc_path"]:
                td, tf = "__contents__", ""
            elif td not in doc_path_to_ci:
                # Skip entries pointing to spine docs with 0 paragraphs that aren't cover/contents
                continue
            anchors.mark_referenced(td, tf)
            toc_plan.append(_TocPlanItem(
                toc_id=f"toc_{idx}",
                level=max(1, int(te.level)),
                title=te.title,
                target_doc=td,
                target_frag=tf,
            ))
    else:
        idx_c = 0
        if cover_rel:
            anchors.mark_referenced("__cover__", "")
            toc_plan.append(_TocPlanItem(
                toc_id=f"toc_{idx_c}", level=1, title="Cover", target_doc="__cover__", target_frag=""
            ))
            idx_c += 1
        if contents_ci is None:
            anchors.mark_referenced("__contents__", "")
            toc_plan.append(_TocPlanItem(
                toc_id=f"toc_{idx_c}", level=1, title="Contents", target_doc="__contents__", target_frag=""
            ))
            idx_c += 1
        for ci in ch_order:
            cd = ch_data[ci]
            if cd["role"] in ("cover", "footnote_group"):
                continue
            td = "__contents__" if cd["role"] == "contents" else cd["doc_path"]
            anchors.mark_referenced(td, "")
            toc_plan.append(_TocPlanItem(
                toc_id=f"toc_{idx_c}",
                level=1,
                title=cd["title"],
                target_doc=td,
                target_frag="",
            ))
            idx_c += 1

    # If we insert a synthetic Contents page (because spine has none) and raw TOC had no Contents entry, prepend it
    insert_synthetic_contents = (contents_ci is None and len(toc_plan) >= 2)
    if insert_synthetic_contents and not any(t.target_doc == "__contents__" for t in toc_plan):
        anchors.mark_referenced("__contents__", "")
        ins_at = 1 if (toc_plan and toc_plan[0].target_doc == "__cover__") else 0
        toc_plan.insert(ins_at, _TocPlanItem(
            toc_id="toc_synth_contents",
            level=1,
            title="Contents",
            target_doc="__contents__",
            target_frag="",
        ))

    # Mark TOC items that have nested children (so Parts render as distinguished section headers in Contents)
    for i, item in enumerate(toc_plan):
        if i + 1 < len(toc_plan) and toc_plan[i + 1].level > item.level:
            item.has_children = True

    # Pre-register ALL anchors that will be emitted so forward links (like Contents & footnote calls)
    # already know their target `<label>` name during single-pass Typst string generation!
    anchors.register("__cover__", "", force=True)
    anchors.register("__contents__", "", force=True)
    for ci in ch_order:
        cd = ch_data[ci]
        dp = cd["doc_path"]
        anchors.register(dp, "", force=True)
        for did in cd["doc_ids"]:
            anchors.register(dp, did)
        if cd["role"] not in ("cover", "contents"):
            for ab in cd["aligned"]:
                for aid in ab.block.ids:
                    anchors.register(dp, aid)
                if ab.block.node is not None:
                    for aid in _direct_and_nested_ids(ab.block.node):
                        anchors.register(dp, aid)

    for item in toc_plan:
        item.target_label = anchors.resolve(item.target_doc, item.target_frag)

    # ---- PASS 2: Emit Typst document ----
    lines: list[str] = [
        f"// Generated by Loam reMarkable Typesetter v{TYPESETTER_VERSION} for {spec.name}",
        f"#let mmu = {spec.unit_mm}mm",
        "#set page(",
        f"  width: {spec.page_width_mm}mm,",
        f"  height: {spec.page_height_mm}mm,",
        f"  margin: (left: {spec.margin_left_mm}mm, right: {spec.margin_right_mm}mm, top: {spec.margin_top_mm}mm, bottom: {spec.margin_bottom_mm}mm),",
        "  header-ascent: 5.5*mmu,",
        "  footer-descent: 5.5*mmu,",
        "  header: context {",
        "    let cur_pg = here().page()",
        "    let no_hdr = query(<loam_no_hdr>).filter(el => el.location().page() == cur_pg)",
        "    if cur_pg > 1 and no_hdr.len() == 0 {",
        "      let chs = query(selector(<loam_ch>).before(here()))",
        '      let ch_name = if chs.len() > 0 { chs.last().value } else { "" }',
        '      set text(font: "Libertinus Serif", size: 7.8pt, fill: luma(118))',
        "      grid(columns: (1fr, auto), gutter: 6pt,",
        f"        align(left, emph({_typst_str(short_title)})),",
        "        align(right, ch_name),",
        "      )",
        "    }",
        "  },",
        "  footer: context {",
        "    let cur_pg = here().page()",
        "    let no_ftr = query(<loam_no_ftr>).filter(el => el.location().page() == cur_pg)",
        "    if cur_pg > 1 and no_ftr.len() == 0 {",
        '      set text(font: "Libertinus Serif", size: 8.5pt, fill: luma(105))',
        "      align(center, str(cur_pg))",
        "    }",
        "  },",
        ")",
        f'#set text(font: "Libertinus Serif", size: {spec.font_size_pt}pt, lang: "en", hyphenate: true, fill: luma(24))',
        f"#set par(justify: true, leading: {spec.leading_em}em, spacing: {round(spec.leading_em + 0.04, 2)}em, first-line-indent: (amount: 1.25em, all: true))",
        "",
        '#let pmark(id, idx, ch, kind) = context [#metadata((t: "p", kind: kind, id: id, idx: idx, ch: ch, page: here().page(), x_mm: here().position().x.mm(), y_mm: here().position().y.mm())) <loam_meta>]',
        '#let tmark(id) = context [#metadata((t: "t", id: id, page: here().page(), y_mm: here().position().y.mm())) <loam_meta>]',
        '#let anchor(lbl) = [#metadata((t: "a", id: lbl)) #label(lbl)]',
        "",
    ]

    # Map every target_label -> list of toc_ids that point to it so we emit `#tmark(toc_id);` right at the destination
    toc_ids_by_label: dict[str, list[str]] = {}
    for item in toc_plan:
        if item.target_label:
            toc_ids_by_label.setdefault(item.target_label, []).append(item.toc_id)
    emitted_tmarks: set[str] = set()

    def emit_anchor_and_tmarks(doc_path: str, frag: str = "", *, force: bool = False) -> str:
        lbl = anchors.register(doc_path, frag, force=force)
        if not lbl:
            return ""
        out = ""
        if anchors.mark_emitted(lbl):
            out += f"#anchor({_typst_str(lbl)});"
        for tid in toc_ids_by_label.get(lbl, ()):
            if tid not in emitted_tmarks:
                emitted_tmarks.add(tid)
                out += f"#tmark({_typst_str(tid)});"
        return out

    def emit_para_markers(paras: list[dict[str, Any]], kind: str) -> str:
        if not paras:
            return ""
        return "".join(
            f'#pmark({_typst_str(str(p["id"]))}, {int(p.get("index") or 0)}, {int(p.get("chapter_index") or 0)}, "{kind}");'
            for p in paras
        )

    def emit_contents_page(cparas_for_contents: list[dict[str, Any]]) -> None:
        lines.append("#pagebreak(weak: true)")
        lines.append('#metadata("Contents") <loam_ch>')
        lines.append("#metadata(true) <loam_no_hdr>")
        lines.append(emit_anchor_and_tmarks("__contents__", "", force=True))
        lines.append("#v(10*mmu)")
        lines.append("#block(sticky: true, breakable: false)[")
        lines.append("  #set par(justify: false, first-line-indent: 0pt)")
        lines.append(f'  #text(size: {spec.heading_size_pt}pt, weight: "semibold", hyphenate: false)[Contents]')
        lines.append("  #v(2.5*mmu)")
        lines.append("  #line(length: 16*mmu, stroke: 0.6pt + luma(165))")
        lines.append("  #v(5*mmu)")
        lines.append("]")

        # Emit `#pmark` for any paragraphs in an existing EPUB Contents chapter so map coverage stays 100%
        if cparas_for_contents:
            lines.append(emit_para_markers(cparas_for_contents, "start"))

        toc_font_base = round(spec.font_size_pt * 0.90, 2)
        prev_toc_lvl = 1
        for item in toc_plan:
            if item.target_doc == "__contents__":
                continue
            lvl = max(1, min(item.level, 4))
            indent_mm = 0.0 if lvl == 1 else (5.5 if lvl == 2 else (10.5 if lvl == 3 else 14.5))
            if lvl == 1 and item.has_children:
                lines.append("#v(3.4*mmu)")
                t_style = f'size: {round(toc_font_base * 0.96, 2)}pt, weight: "semibold", fill: luma(28)'
            elif lvl == 1:
                lines.append("#v(3.0*mmu)" if prev_toc_lvl > 1 else "#v(0.8*mmu)")
                t_style = f'size: {toc_font_base}pt, fill: luma(28)'
            elif lvl == 2:
                t_style = f'size: {round(toc_font_base * 0.96, 2)}pt, fill: luma(38)'
            else:
                t_style = f'size: {round(toc_font_base * 0.90, 2)}pt, fill: luma(66)'
            prev_toc_lvl = lvl

            esc_title = _typst_escape(item.title)
            if item.target_label:
                lbl = item.target_label
                entry_content = (
                    f'#link(<{lbl}>)['
                    f'#text({t_style})[{esc_title}]'
                    f'#h(2.5*mmu)#box(width: 1fr, repeat[#text(size: 8.5pt, fill: luma(170))[#h(2.2pt).#h(2.2pt)]])#h(2.5*mmu)'
                    f'#text(size: {round(toc_font_base * 0.90, 2)}pt, fill: luma(90))[#context str(counter(page).at(<{lbl}>).first())]'
                    f']'
                )
            else:
                entry_content = f"#text({t_style})[{esc_title}]"
            lines.append(
                f"#block(width: 100%, inset: (left: {indent_mm}*mmu, y: 0.7*mmu), spacing: 0.15em)["
                f"#set par(justify: false, first-line-indent: 0pt); {entry_content}]"
            )

        if cparas_for_contents:
            lines.append(emit_para_markers(cparas_for_contents, "end"))

    # ---- PAGE 1: Cover Image (from EPUB) or clean typographic title page fallback ----
    cover_cparas: list[dict[str, Any]] = []
    for ci in ch_order:
        if ch_data[ci]["role"] == "cover":
            cover_cparas.extend(ch_data[ci]["cparas"])

    if cover_rel:
        lines.append("// ---- Page 1: Real EPUB Cover ----")
        lines.append("#page(margin: 0pt, header: none, footer: none)[")
        lines.append("  " + emit_anchor_and_tmarks("__cover__", "", force=True))
        if cover_cparas:
            lines.append("  " + emit_para_markers(cover_cparas, "start") + emit_para_markers(cover_cparas, "end"))
        lines.append(f'  #align(center + horizon)[#image({_typst_str(cover_rel)}, width: 100%, height: 100%, fit: "contain")]')
        lines.append("]")
    else:
        lines.append("// ---- Page 1: Typographic Title Page (no cover image in source) ----")
        lines.append("#page(header: none, footer: none)[")
        lines.append("  " + emit_anchor_and_tmarks("__cover__", "", force=True))
        if cover_cparas:
            lines.append("  " + emit_para_markers(cover_cparas, "start") + emit_para_markers(cover_cparas, "end"))
        lines.append("  #v(36*mmu)")
        lines.append("  #block(width: 100%)[")
        lines.append("    #set par(justify: false, first-line-indent: 0pt)")
        lines.append("    #set align(center)")
        lines.append(f'    #text(size: {spec.heading_size_pt + 5.5}pt, weight: "semibold", tracking: -0.01em)[{_typst_escape(title)}]')
        if subtitle:
            lines.append("    #v(4*mmu)")
            lines.append(f'    #text(size: {spec.font_size_pt + 1.5}pt, style: "italic", fill: luma(68))[{_typst_escape(subtitle)}]')
        if author:
            lines.append("    #v(10*mmu)")
            lines.append("    #line(length: 22*mmu, stroke: 0.7pt + luma(145))")
            lines.append("    #v(6*mmu)")
            lines.append(f'    #text(size: {spec.font_size_pt + 1.0}pt, fill: luma(52))[{_typst_escape(author)}]')
        lines.append("  ]")
        lines.append("]")

    # Insert synthetic Contents page right after Page 1 if the EPUB has no Contents chapter in spine
    if insert_synthetic_contents:
        emit_contents_page([])

    # ---- CHAPTERS ----
    in_footnote_group = False

    def emit_plain_fallback_para(p: dict[str, Any], ci: int, no_indent: bool) -> None:
        pid = str(p["id"])
        pidx = int(p.get("index") or 0)
        kind = str(p.get("kind") or "paragraph")
        text = str(p.get("text") or "").strip()
        if not text:
            return
        start_m = f'#pmark({_typst_str(pid)}, {pidx}, {ci}, "start");'
        end_m = f'#pmark({_typst_str(pid)}, {pidx}, {ci}, "end");'

        if kind == "heading":
            lines.append("#v(4.5*mmu)")
            lines.append(
                f'#block(sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                f'{start_m}#text(size: {spec.font_size_pt + 2.0}pt, weight: "semibold", hyphenate: false)[{_typst_escape(text)}]{end_m}]'
            )
            lines.append("#v(1.5*mmu)")
        elif kind in ("quote", "blockquote"):
            lines.append("#v(2.5*mmu)")
            lines.append(
                f'#block(inset: (left: 7.5*mmu, right: 5*mmu, y: 1.5*mmu))['
                f'#set par(first-line-indent: 0pt); #set text(size: {round(spec.font_size_pt * 0.94, 2)}pt, fill: luma(36)); '
                f'{start_m}{_typst_escape(text)}{end_m}]'
            )
            lines.append("#v(2.5*mmu)")
        elif kind == "list_item":
            lines.append(
                f'#block(inset: (left: 6*mmu), spacing: 0.35em)[#set par(first-line-indent: 0pt, hanging-indent: 0pt); '
                f'{start_m}#h(-4*mmu);#box(width: 4*mmu)[•];{_typst_escape(text)}{end_m}]'
            )
        elif kind == "figure":
            fig = p.get("figure") or {}
            img_expr = _prepare_figure_image(
                fig_dict=fig, rich_block=None, figures_root=figures_root, epub_src=epub_src, work_dir=work_dir, spec=spec
            )
            cap = fig.get("caption") or text
            cap_clean = _PLACEHOLDER_CAPTION_RE.sub("", cap or "").strip()
            if img_expr and cap_clean.lower() in ("", "image", "figure", "img", "picture", "photo"):
                cap = ""
            lines.append("#v(2.5*mmu)")
            lines.append("#block(width: 100%, breakable: false, inset: (y: 2*mmu))[")
            lines.append(f"  {start_m}")
            if img_expr:
                lines.append(f"  #align(center)[{img_expr}]")
                if cap:
                    lines.append("  #v(1.5*mmu)")
            if cap:
                lines.append(
                    f'  #set par(justify: false, first-line-indent: 0pt); '
                    f'#align(center)[#text(size: {round(spec.font_size_pt - 1.5, 2)}pt, style: "italic", fill: luma(76))[{_typst_escape(cap)}]]{end_m}'
                )
            else:
                lines.append(f"  {end_m}")
            lines.append("]")
            lines.append("#v(2.5*mmu)")
        elif kind == "table":
            tbl = p.get("table") or {}
            raw_tbl = str(tbl.get("raw_text") or "").strip()
            cap = str(tbl.get("caption") or "").strip()
            lines.append("#v(2.5*mmu)")
            lines.append("#block(width: 100%, inset: (y: 2*mmu))[")
            lines.append(f"  {start_m}")
            if cap:
                lines.append(f'  #text(size: {round(spec.font_size_pt * 0.9, 2)}pt, weight: "semibold")[{_typst_escape(cap)}]#v(1*mmu)')
            if raw_tbl:
                rows = [r.split(" | ") for r in raw_tbl.splitlines() if r.strip()]
                ncols = max((len(r) for r in rows), default=1)
                cols_expr = "(" + ", ".join(["1fr"] * ncols) + ")"
                lines.append(f"  #set text(size: {round(spec.font_size_pt * 0.85, 2)}pt)")
                lines.append("  #set par(justify: false, first-line-indent: 0pt)")
                lines.append(f"  #table(columns: {cols_expr}, stroke: none, inset: (x: 2*mmu, y: 1.5*mmu), table.hline(stroke: 0.7pt + luma(80)),")
                for r in rows:
                    padded = r + [""] * (ncols - len(r))
                    lines.append("    " + ", ".join(f"[{_typst_escape(c)}]" for c in padded) + ",")
                lines.append("    table.hline(stroke: 0.7pt + luma(80)),)")
            else:
                lines.append(f"  {_typst_escape(text)}")
            lines.append(f"  {end_m}")
            lines.append("]")
            lines.append("#v(2.5*mmu)")
        else:
            if no_indent:
                lines.append(f"#par(first-line-indent: 0pt)[{start_m}{_typst_escape(text)}{end_m}]")
            else:
                lines.append(f"{start_m}{_typst_escape(text)}{end_m}")
            lines.append("")

    for ci in ch_order:
        cd = ch_data[ci]
        role = cd["role"]
        cparas = cd["cparas"]
        dp = cd["doc_path"]
        ch_title = cd["title"]
        is_synthetic_title = bool(re.match(r"^Section\s+\d+$", ch_title))
        hdr_max = 44 if spec.text_width_mm >= 130 else (36 if spec.text_width_mm >= 100 else 24)
        short_ch = "" if is_synthetic_title else _short_header(ch_title, hdr_max)
        aligned: list[_AlignedBlock] = cd["aligned"]
        leftover: list[dict[str, Any]] = cd["leftover"]
        sheet: CssStylesheet = cd["sheet"]

        if role == "cover":
            continue
        if role == "chapter":
            _promote_styled_headings(aligned, ch_title)

        if role == "contents":
            in_footnote_group = False
            emit_contents_page(cparas)
            # Also emit any doc-level anchors from the original Contents XHTML on this page
            anc_extra = emit_anchor_and_tmarks(dp, "", force=True)
            for did in cd["doc_ids"]:
                anc_extra += emit_anchor_and_tmarks(dp, did)
            if anc_extra:
                lines.append(anc_extra)
            continue

        # Grouped standalone footnote files (e.g. 32_footnote_1.xhtml .. 37_footnote_6.xhtml)
        if role == "footnote_group":
            if not in_footnote_group:
                in_footnote_group = True
                lines.append("#pagebreak(weak: true)")
                lines.append('#metadata("Footnotes") <loam_ch>')
                lines.append("#metadata(true) <loam_no_hdr>")
                lines.append("#v(10*mmu)")
                lines.append("#block(sticky: true, breakable: false)[")
                lines.append("  #set par(justify: false, first-line-indent: 0pt)")
                lines.append(f'  #text(size: {spec.heading_size_pt}pt, weight: "semibold", hyphenate: false)[Footnotes]')
                lines.append("  #v(2.5*mmu)")
                lines.append("  #line(length: 16*mmu, stroke: 0.6pt + luma(165))")
                lines.append("  #v(5*mmu)")
                lines.append("]")
            else:
                lines.append("#v(2.5*mmu)")
                lines.append("#line(length: 18%, stroke: 0.4pt + luma(200))")
                lines.append("#v(2.5*mmu)")
            doc_anc = emit_anchor_and_tmarks(dp, "", force=True)
            for did in cd["doc_ids"]:
                doc_anc += emit_anchor_and_tmarks(dp, did)
            if doc_anc:
                lines.append(doc_anc)
        else:
            in_footnote_group = False
            lines.append("#pagebreak(weak: true)")
            lines.append(f"#metadata({_typst_str(short_ch)}) <loam_ch>")
            lines.append("#metadata(true) <loam_no_hdr>")
            if role in ("title_page", "halftitle", "dedication", "epigraph_page", "part"):
                lines.append("#metadata(true) <loam_no_ftr>")
            doc_anc = emit_anchor_and_tmarks(dp, "", force=True)
            for did in cd["doc_ids"]:
                doc_anc += emit_anchor_and_tmarks(dp, did)
            if doc_anc:
                lines.append(doc_anc)

            # Page-role opening drop & optional synthetic chapter heading
            if role == "title_page":
                lines.append("#v(24*mmu)")
            elif role == "halftitle":
                lines.append("#v(46*mmu)")
            elif role == "dedication":
                lines.append("#v(52*mmu)")
            elif role == "epigraph_page":
                lines.append("#v(46*mmu)")
            elif role == "part":
                lines.append("#v(44*mmu)")
            elif role == "copyright":
                lines.append("#v(6*mmu)")
            else:
                # Normal chapter: check whether the XHTML already starts with its own heading
                first_non_vis = [ab.block for ab in aligned if not ab.block.is_visual_only][:2]
                xhtml_has_opener_heading = any(b.kind == "heading" for b in first_non_vis)
                if xhtml_has_opener_heading or is_synthetic_title:
                    lines.append("#v(11*mmu)")
                else:
                    lines.append("#v(11*mmu)")
                    lines.append("#block(sticky: true, breakable: false)[")
                    lines.append("  #set par(justify: false, first-line-indent: 0pt)")
                    lines.append(f'  #text(size: {spec.heading_size_pt}pt, weight: "semibold", hyphenate: false)[{_typst_escape(ch_title)}]')
                    lines.append("  #v(2.5*mmu)")
                    lines.append("  #line(length: 16*mmu, stroke: 0.6pt + luma(165))")
                    lines.append("  #v(5*mmu)")
                    lines.append("]")

        # ---- Emit chapter body ----
        if not aligned:
            # Book_map-only fallback (no EPUB XHTML available)
            skip_dup = (role == "chapter")
            next_no_indent = True
            for p in leftover:
                if skip_dup and _is_duplicate_chapter_heading(p, ch_title):
                    lines.append(emit_para_markers([p], "start") + emit_para_markers([p], "end"))
                    skip_dup = False
                    continue
                skip_dup = False
                pk = str(p.get("kind") or "paragraph")
                emit_plain_fallback_para(p, ci, no_indent=next_no_indent)
                next_no_indent = pk in ("heading", "quote", "blockquote", "list_item", "figure", "table")
            continue

        # Rich XHTML rendering!
        next_no_indent = True
        opened_heading_rule_pending = (role == "chapter")
        opener_centered = False
        seen_non_heading = False
        prev_kind = ""
        is_notes_chapter = bool(re.match(r"^(?:notes|endnotes|footnotes|chapter\s+notes)$", ch_title, re.IGNORECASE))

        for idx_ab, ab in enumerate(aligned):
            blk = ab.block
            bparas = ab.paras
            start_m = emit_para_markers(bparas, "start")
            end_m = emit_para_markers(bparas, "end")

            # Emit block-level referenced anchors (excluding inline IDs already emitted inside node)
            blk_anc = ""
            for aid in blk.ids:
                blk_anc += emit_anchor_and_tmarks(dp, aid)

            # Visual / ornamental break
            if blk.kind == "break":
                if blk.is_ornament:
                    orn = _typst_escape(blk.ornament_text) if blk.ornament_text and blk.ornament_text not in ("*", "***", "* * *") else "∗ ∗ ∗"
                    lines.append("#v(3.5*mmu)")
                    lines.append(
                        f"#block(width: 100%, breakable: false)[{blk_anc}{start_m}"
                        f'#align(center)[#text(size: 9.5pt, fill: luma(105), tracking: 0.32em)[{orn}]]{end_m}]'
                    )
                    lines.append("#v(3.5*mmu)")
                elif blk.ornament_text == "rule":
                    lines.append("#v(3.5*mmu)")
                    lines.append(
                        f"#block(width: 100%, breakable: false)[{blk_anc}{start_m}"
                        f"#line(length: 24%, stroke: 0.45pt + luma(165)){end_m}]"
                    )
                    lines.append("#v(1.8*mmu)")
                else:
                    lines.append(f"{blk_anc}{start_m}{end_m}#v(5*mmu)")
                next_no_indent = True
                prev_kind = "break"
                continue

            # Figure
            if blk.kind == "figure":
                fig_meta = (bparas[0].get("figure") if bparas and isinstance(bparas[0].get("figure"), dict) else {}) or {}
                img_expr = _prepare_figure_image(
                    fig_dict=fig_meta,
                    rich_block=blk,
                    figures_root=figures_root,
                    epub_src=epub_src,
                    work_dir=work_dir,
                    spec=spec,
                )
                if img_expr and blk.figure_more_paths:
                    # Side by side on a wide page; stacked, and small enough to share one page, on a narrow one
                    n_img = 1 + len(blk.figure_more_paths[:7])
                    cols = 2 if spec.text_width_mm >= 100 else 1
                    g_spec = spec if cols > 1 else replace(spec, figure_max_height_mm=round(118.0 / min(n_img, 4), 1))
                    group = []
                    for zp in [blk.figure_zip_path, *blk.figure_more_paths[:7]]:
                        more = _prepare_figure_image(
                            fig_dict={},
                            rich_block=replace(blk, figure_zip_path=zp),
                            figures_root=None,
                            epub_src=epub_src,
                            work_dir=work_dir,
                            spec=g_spec,
                        )
                        if more:
                            group.append(more)
                    if len(group) > 1:
                        cells = ", ".join(re.sub(r"width: [\d.]+mm", "width: 100%", g.lstrip("#")) for g in group) if cols > 1 else ", ".join(g.lstrip("#") for g in group)
                        img_expr = f"#grid(columns: {cols}, gutter: 3*mmu, align: center + horizon, {cells})"
                cap_node = blk.figure_caption_node
                cap_str = blk.figure_caption or (fig_meta.get("caption") if isinstance(fig_meta, dict) else "") or ""
                if not cap_str and bparas:
                    cap_str = str(bparas[0].get("text") or "")
                cap_clean = _PLACEHOLDER_CAPTION_RE.sub("", cap_str or "").strip()
                if img_expr and cap_clean.lower() in ("", "image", "figure", "img", "picture", "photo"):
                    cap_str = ""
                    cap_node = None

                lines.append("#v(3*mmu)")
                lines.append("#block(width: 100%, breakable: false, inset: (y: 1.5*mmu))[")
                lines.append(f"  {blk_anc}{start_m}")
                if img_expr:
                    lines.append(f"  #align(center)[{img_expr}]")
                    if cap_str:
                        lines.append("  #v(1.5*mmu)")
                if cap_node is not None:
                    cap_typ = _render_inline_children(
                        cap_node, doc_path=dp, sheet=sheet, anchors=anchors, state=_InlineState(italic=True)
                    )
                    lines.append(
                        f'  #set par(justify: false, first-line-indent: 0pt); '
                        f'#align(center)[#text(size: {round(spec.font_size_pt - 1.5, 2)}pt, style: "italic", fill: luma(76))[{cap_typ}]]{end_m}'
                    )
                elif cap_str:
                    lines.append(
                        f'  #set par(justify: false, first-line-indent: 0pt); '
                        f'#align(center)[#text(size: {round(spec.font_size_pt - 1.5, 2)}pt, style: "italic", fill: luma(76))[{_typst_escape(cap_str)}]]{end_m}'
                    )
                else:
                    lines.append(f"  {end_m}")
                lines.append("]")
                lines.append("#v(3*mmu)")
                next_no_indent = True
                prev_kind = "figure"
                seen_non_heading = True
                continue

            # Table
            if blk.kind == "table" and blk.table_data is not None:
                lines.extend(_render_table_typst(
                    blk.table_data,
                    doc_path=dp,
                    sheet=sheet,
                    anchors=anchors,
                    spec=spec,
                    start_markers=blk_anc + start_m,
                    end_markers=end_m,
                    has_preceding_caption=(prev_kind == "table_caption"),
                ))
                next_no_indent = True
                prev_kind = "table"
                seen_non_heading = True
                continue

            # Add subtle rule after the chapter's opening heading group (before prose OR first level-3+ subhead)
            is_opener_heading = (
                blk.kind == "heading"
                and not seen_non_heading
                and (blk.heading_level <= 2 or blk.heading_role in ("chapter_number", "chapter_title", "subtitle"))
            )
            if opened_heading_rule_pending and not is_opener_heading and prev_kind == "heading" and not seen_non_heading:
                opened_heading_rule_pending = False
                lines.append("#v(1.2*mmu)")
                if role == "chapter":
                    rule_expr = (
                        "#align(center)[#line(length: 18*mmu, stroke: 0.6pt + luma(165))]"
                        if opener_centered
                        else "#line(length: 16*mmu, stroke: 0.6pt + luma(165))"
                    )
                    lines.append(rule_expr)
                    lines.append("#v(4.5*mmu)")

            # Render inline content for text-bearing blocks (structured headings render their own children directly
            # so any referenced inline anchors are emitted exactly once).
            struct_heading_inner: str | None = None
            struct_heading_align = "left"
            struct_is_opener = False
            if (
                role not in ("part", "halftitle", "title_page", "dedication", "epigraph_page", "copyright")
                and blk.kind == "heading"
                and blk.node is not None
                and blk.heading_role != "chapter_number"
            ):
                struct_is_opener = not seen_non_heading and is_opener_heading
                struct_heading_align = "center" if (blk.align == "center" and struct_is_opener) else "left"
                if blk.heading_level <= 1 or (struct_is_opener and blk.heading_level == 2):
                    h_main_pt = float(spec.heading_size_pt)
                elif blk.heading_level == 2:
                    h_main_pt = round(spec.font_size_pt + 2.5, 2)
                elif blk.heading_level == 3:
                    h_main_pt = round(spec.font_size_pt + 1.0, 2)
                else:
                    h_main_pt = round(spec.font_size_pt + 0.2, 2)
                struct_heading_inner = _render_structured_heading_inner(
                    blk.node,
                    doc_path=dp,
                    sheet=sheet,
                    anchors=anchors,
                    spec=spec,
                    main_size_pt=h_main_pt,
                    h_align=struct_heading_align,
                    is_italic_block=blk.is_italic_block,
                )

            if struct_heading_inner is not None:
                rendered = struct_heading_inner
            else:
                preserve_br = (
                    role in ("title_page", "halftitle", "dedication", "epigraph_page", "part", "copyright")
                    or blk.kind in ("heading", "verse", "code", "epigraph", "epigraph_source")
                )
                init_state = _InlineState(
                    italic=(blk.is_italic_block or (blk.kind == "epigraph" and not role == "title_page") or role == "dedication"),
                    bold=(blk.is_bold_block or blk.kind == "heading"),
                    smallcaps=blk.is_small_caps_block,
                    in_heading=(blk.kind == "heading"),
                    preserve_breaks=preserve_br,
                )
                if blk.node is not None:
                    rendered = _render_inline_children(
                        blk.node,
                        doc_path=dp,
                        sheet=sheet,
                        anchors=anchors,
                        state=init_state,
                        is_footnote_block=(blk.is_footnote or role == "footnote_group" or is_notes_chapter),
                    )
                else:
                    rendered = _typst_escape(blk.match_text)

            if not rendered:
                if blk_anc or start_m or end_m:
                    lines.append(f"{blk_anc}{start_m}{end_m}")
                continue

            # ---- Specialized front-matter & part pages ----
            if role == "part":
                if blk.heading_role == "part_number" or (blk.kind == "heading" and prev_kind != "heading" and len(blk.match_text) <= 24):
                    lines.append(
                        f'#block(width: 100%, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(center)[#text(size: {round(spec.font_size_pt * 0.96, 2)}pt, tracking: 0.14em, fill: luma(85))[#smallcaps(all: true)[{rendered}]]]{end_m}]'
                    )
                    lines.append("#v(3*mmu)")
                    lines.append("#align(center)[#line(length: 18*mmu, stroke: 0.6pt + luma(160))]")
                    lines.append("#v(4*mmu)")
                elif blk.kind == "heading":
                    lines.append(
                        f'#block(width: 100%, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(center)[#text(size: {spec.heading_size_pt + 4.0}pt, weight: "semibold", hyphenate: false)[{rendered}]]{end_m}]'
                    )
                    lines.append("#v(8*mmu)")
                else:
                    lines.append(
                        f'#block(width: 100%, inset: (x: 10*mmu))[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(center)[#text(size: {round(spec.font_size_pt * 0.94, 2)}pt, style: "italic", fill: luma(52))[{rendered}]]{end_m}]'
                    )
                    lines.append("#v(3*mmu)")
                prev_kind = blk.kind
                continue

            if role == "halftitle":
                lines.append(
                    f'#block(width: 100%)[#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#align(center)[#text(size: {spec.heading_size_pt + 2.0}pt, weight: "regular", tracking: 0.04em, fill: luma(42), hyphenate: false)[{rendered}]]{end_m}]'
                )
                lines.append("#v(4*mmu)")
                prev_kind = blk.kind
                continue

            if role == "title_page":
                cls_low = blk.css_classes.lower()
                if "titlepagetitle" in cls_low or (idx_ab == 0 and blk.kind == "heading"):
                    lines.append(
                        f'#block(width: 100%)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(center)[#text(size: {spec.heading_size_pt + 5.0}pt, weight: "semibold", hyphenate: false)[{rendered}]]{end_m}]'
                    )
                    lines.append("#v(4*mmu)")
                    prev_kind = blk.kind
                elif "subtitle" in cls_low:
                    lines.append(
                        f'#block(width: 100%)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(center)[#text(size: {spec.font_size_pt + 0.5}pt, tracking: 0.06em, fill: luma(60))[{rendered}]]{end_m}]'
                    )
                    lines.append("#v(12*mmu)")
                    prev_kind = blk.kind
                elif "author" in cls_low:
                    if prev_kind != "title_author":
                        lines.append("#v(4*mmu)")
                        lines.append("#align(center)[#line(length: 20*mmu, stroke: 0.6pt + luma(155))]")
                        lines.append("#v(5*mmu)")
                    else:
                        lines.append("#v(1.8*mmu)")
                    lines.append(
                        f'#block(width: 100%)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(center)[#text(size: {spec.font_size_pt + 2.5}pt, weight: "regular", fill: luma(34))[{rendered}]]{end_m}]'
                    )
                    nxt_ab = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                    if not (nxt_ab and "author" in nxt_ab.css_classes.lower()):
                        lines.append("#v(1fr)")
                    prev_kind = "title_author"
                else:
                    lines.append(
                        f'#block(width: 100%)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(center)[#text(size: {round(spec.font_size_pt * 0.86, 2)}pt, fill: luma(68))[{rendered}]]{end_m}]'
                    )
                    lines.append("#v(2*mmu)")
                    prev_kind = blk.kind
                continue

            if role == "dedication":
                lines.append(
                    f'#block(width: 100%, inset: (x: 12*mmu))[#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#align(center)[#text(size: {spec.font_size_pt}pt, style: "italic", fill: luma(36))[{rendered}]]{end_m}]'
                )
                lines.append("#v(3*mmu)")
                prev_kind = blk.kind
                continue

            if role == "epigraph_page":
                if blk.kind == "epigraph_source" or blk.align == "right":
                    lines.append(
                        f'#block(width: 100%, inset: (x: 12*mmu))[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align(right)[#text(size: {round(spec.font_size_pt * 0.90, 2)}pt, style: "normal", fill: luma(56))[{rendered}]]{end_m}]'
                    )
                else:
                    lines.append(
                        f'#block(width: 100%, inset: (x: 12*mmu))[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#text(size: {spec.font_size_pt}pt, style: "italic", fill: luma(34))[{rendered}]{end_m}]'
                    )
                    lines.append("#v(2.5*mmu)")
                prev_kind = blk.kind
                continue

            if role == "copyright":
                csize = round(spec.font_size_pt * 0.74, 2)
                lines.append(
                    f'#block(width: 100%, spacing: 0.45em)[#set par(justify: false, first-line-indent: 0pt, leading: 0.52em); '
                    f'{blk_anc}{start_m}#text(size: {csize}pt, fill: luma(62))[{rendered}]{end_m}]'
                )
                prev_kind = blk.kind
                continue

            # ---- Standard book block types ----
            if blk.kind == "heading":
                is_opener = not seen_non_heading and is_opener_heading
                h_align = "center" if (blk.align == "center" and is_opener) else "left"
                if blk.heading_role == "chapter_number" and h_align == "center":
                    # Keep "ONE" on the same edge as the title it belongs to
                    after = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                    if after is not None and after.kind == "heading" and after.align != "center":
                        h_align = "left"
                if is_opener and h_align == "center":
                    opener_centered = True

                if struct_heading_inner is not None:
                    if not is_opener:
                        lines.append("#v(6*mmu)")
                    lines.append(
                        f"#block(width: 100%, sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); "
                        f"{blk_anc}{start_m}{struct_heading_inner}{end_m}]"
                    )
                    lines.append("#v(2.5*mmu)")
                elif blk.heading_role == "chapter_number":
                    if not is_opener:
                        lines.append("#v(5*mmu)")
                    lines.append(
                        f'#block(width: 100%, sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align({h_align})[#text(size: {round(spec.font_size_pt * 0.92, 2)}pt, tracking: 0.14em, fill: luma(85))[#smallcaps(all: true)[{rendered}]]]{end_m}]'
                    )
                    lines.append("#v(1.5*mmu)")
                elif blk.heading_level <= 1 or (is_opener and blk.heading_level == 2):
                    if not is_opener:
                        lines.append("#v(6.5*mmu)")
                    lines.append(
                        f'#block(width: 100%, sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#align({h_align})[#text(size: {spec.heading_size_pt}pt, weight: "semibold", hyphenate: false)[{rendered}]]{end_m}]'
                    )
                    lines.append("#v(2.5*mmu)")
                elif blk.heading_level == 2:
                    lines.append("#v(6*mmu)")
                    lines.append(
                        f'#block(width: 100%, sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#text(size: {round(spec.font_size_pt + 2.5, 2)}pt, weight: "semibold", hyphenate: false)[{rendered}]{end_m}]'
                    )
                    lines.append("#v(2*mmu)")
                elif blk.heading_level == 3:
                    lines.append("#v(5*mmu)")
                    # ALL-CAPS subheads look ultra-refined in tracked small-caps
                    h_inner = (
                        f"#text(tracking: 0.06em)[#smallcaps(all: true)[{rendered}]]"
                        if _is_all_upper_alpha(blk.match_text) and len(blk.match_text) <= 80
                        else rendered
                    )
                    h3_style = ', style: "italic"' if blk.is_italic_block else ""
                    lines.append(
                        f'#block(width: 100%, sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#text(size: {round(spec.font_size_pt + 1.0, 2)}pt, weight: "semibold"{h3_style}, hyphenate: false)[{h_inner}]{end_m}]'
                    )
                    lines.append("#v(1.8*mmu)")
                else:
                    lines.append("#v(4*mmu)")
                    lines.append(
                        f'#block(width: 100%, sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                        f'{blk_anc}{start_m}#text(size: {round(spec.font_size_pt + 0.2, 2)}pt, weight: "semibold", style: "italic", hyphenate: false)[{rendered}]{end_m}]'
                    )
                    lines.append("#v(1.2*mmu)")
                next_no_indent = True
                prev_kind = "heading"
                continue

            seen_non_heading = True

            if blk.kind == "epigraph":
                if prev_kind != "epigraph":
                    lines.append("#v(3*mmu)")
                else:
                    lines.append("#v(1.2*mmu)")
                lines.append(
                    f'#block(width: 100%, inset: (left: 8.5*mmu, right: 7*mmu, y: 0.8*mmu))['
                    f'#set par(justify: false, first-line-indent: 0pt, leading: {round(spec.leading_em * 0.92, 2)}em); '
                    f'#set text(size: {round(spec.font_size_pt * 0.92, 2)}pt, style: "italic", fill: luma(42)); '
                    f'{blk_anc}{start_m}{rendered}{end_m}]'
                )
                # Look ahead: add bottom gap unless next block is another epigraph or epigraph_source
                nxt = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                if not nxt or nxt.kind not in ("epigraph", "epigraph_source"):
                    lines.append("#v(3.5*mmu)")
                next_no_indent = True
                prev_kind = "epigraph"
                continue

            if blk.kind == "epigraph_source":
                right_ins = "7*mmu" if prev_kind in ("epigraph", "blockquote") else "0*mmu"
                lines.append(
                    f'#block(width: 100%, inset: (left: 12*mmu, right: {right_ins}, top: 0.5*mmu, bottom: 1.5*mmu))['
                    f'#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#align(right)[#text(size: {round(spec.font_size_pt * 0.90, 2)}pt, fill: luma(58))[{rendered}]]{end_m}]'
                )
                lines.append("#v(3*mmu)")
                next_no_indent = True
                prev_kind = "epigraph_source"
                continue

            if blk.kind == "blockquote":
                if prev_kind != "blockquote":
                    lines.append("#v(2.8*mmu)")
                q_style = f'size: {round(spec.font_size_pt * 0.94, 2)}pt, fill: luma(34)'
                if blk.is_italic_block:
                    q_style += ', style: "italic"'
                box_extra = (
                    ", stroke: (left: 0.75pt + luma(170)), fill: luma(249)"
                    if blk.in_box
                    else ""
                )
                q_indent = (
                    "first-line-indent: 0pt, hanging-indent: 1.4em"
                    if blk.hanging_indent
                    else f'first-line-indent: {"0pt" if (blk.no_indent or prev_kind != "blockquote") else "1.1em"}'
                )
                lines.append(
                    f'#block(width: 100%, inset: (left: 7.5*mmu, right: 5.5*mmu, y: 1.0*mmu){box_extra})['
                    f'#set par({q_indent}); '
                    f'#set text({q_style}); '
                    f'{blk_anc}{start_m}{rendered}{end_m}]'
                )
                nxt = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                if not nxt or nxt.kind not in ("blockquote", "epigraph_source"):
                    lines.append("#v(2.8*mmu)")
                next_no_indent = True
                prev_kind = "blockquote"
                continue

            if blk.kind == "verse":
                if prev_kind != "verse":
                    lines.append("#v(2.8*mmu)")
                lines.append(
                    f'#block(width: 100%, inset: (left: 9*mmu, right: 4*mmu, y: 0.8*mmu))['
                    f'#set par(justify: false, first-line-indent: 0pt, leading: {round(spec.leading_em * 0.92, 2)}em); '
                    f'#set text(size: {round(spec.font_size_pt * 0.94, 2)}pt, fill: luma(34)); '
                    f'{blk_anc}{start_m}{rendered}{end_m}]'
                )
                nxt = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                if not nxt or nxt.kind != "verse":
                    lines.append("#v(2.8*mmu)")
                next_no_indent = True
                prev_kind = "verse"
                continue

            if blk.kind == "code":
                lines.append("#v(2.5*mmu)")
                lines.append(
                    f'#block(width: 100%, inset: 3*mmu, fill: luma(247), stroke: 0.4pt + luma(205), radius: 1.5pt)['
                    f'#set par(justify: false, first-line-indent: 0pt, leading: 0.55em); '
                    f'#set text(font: "DejaVu Sans Mono", size: {round(spec.font_size_pt * 0.78, 2)}pt); '
                    f'{blk_anc}{start_m}{rendered}{end_m}]'
                )
                lines.append("#v(2.5*mmu)")
                next_no_indent = True
                prev_kind = "code"
                continue

            if blk.kind == "list_item":
                if prev_kind != "list_item":
                    lines.append("#v(2.5*mmu)")
                left_mm = 6.5 + blk.list_depth * 5.0
                marker = _typst_escape(blk.list_marker)
                # Room for the marker itself: on a small page the scaled gap would be narrower than "1."
                marker_w = round(max(4.8 * spec.unit_mm, spec.font_size_pt * 0.3528 * 1.08), 2)
                left_mm = round(left_mm * spec.unit_mm + max(0.0, marker_w - 4.8 * spec.unit_mm), 2)
                marker_box = f"#h(-{marker_w}mm);#box(width: {marker_w}mm)[#text(fill: luma(70))[{marker}];];" if marker else ""
                lines.append(
                    f'#block(width: 100%, inset: (left: {left_mm}mm), spacing: 0.55em)['
                    f'#set par(first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}{marker_box}{rendered}{end_m}]'
                )
                nxt = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                if not nxt or nxt.kind != "list_item":
                    lines.append("#v(2.8*mmu)")
                next_no_indent = True
                prev_kind = "list_item"
                continue

            # Regular paragraph (including footnotes, notes/index hanging-indent entries, callout boxes, captions)
            nxt_blk = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
            if nxt_blk and nxt_blk.kind == "table" and len(blk.match_text) <= 220 and (
                blk.extra_top_space or re.match(r"^table\s*[\dA-Za-z.\-:]+", blk.match_text, re.I)
            ):
                lines.append("#v(3.5*mmu)")
                lines.append(
                    f'#block(width: 100%, sticky: true, breakable: false)[#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#text(size: {round(spec.font_size_pt * 0.88, 2)}pt, weight: "semibold", fill: luma(34))[{rendered}]{end_m}]'
                )
                next_no_indent = True
                prev_kind = "table_caption"
                continue

            if prev_kind == "table" and len(blk.match_text) <= 220 and re.match(r"^(?:source|note)s?:", blk.match_text, re.I):
                lines.append(
                    f'#block(width: 100%, inset: (top: 0pt, bottom: 2*mmu))[#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#text(size: {round(spec.font_size_pt * 0.80, 2)}pt, fill: luma(78))[{rendered}]{end_m}]'
                )
                lines.append("#v(2*mmu)")
                next_no_indent = True
                prev_kind = "table_source"
                continue

            if prev_kind == "figure" and _CLS_CAPTION_RE.search(blk.css_classes):
                lines.append(
                    f'#block(width: 100%, breakable: false, inset: (x: 4*mmu))[#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#align(center)[#text(size: {round(spec.font_size_pt - 1.5, 2)}pt, fill: luma(76))[{rendered}]]{end_m}]'
                )
                lines.append("#v(4.5*mmu)")
                next_no_indent = True
                prev_kind = "figure_caption"
                continue

            if blk.extra_top_space and prev_kind == "paragraph":
                lines.append("#v(2.8*mmu)")

            if blk.in_box:
                if prev_kind != "box_para":
                    lines.append("#v(2.8*mmu)")
                nxt = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                joins = (", above: 0pt" if prev_kind == "box_para" else "") + (", below: 0pt" if nxt and nxt.in_box else "")
                lines.append(
                    f'#block(width: 100%{joins}, inset: (left: 4.5*mmu, right: 4.5*mmu, y: 1.6*mmu), '
                    f'stroke: (left: 0.9pt + luma(165)), fill: luma(249))['
                    f'#set par(first-line-indent: {"0pt" if (blk.no_indent or prev_kind != "box_para") else "1.1em"}); '
                    f'#set text(size: {round(spec.font_size_pt * 0.93, 2)}pt); '
                    f'{blk_anc}{start_m}{rendered}{end_m}]'
                )
                nxt = aligned[idx_ab + 1].block if idx_ab + 1 < len(aligned) else None
                if not nxt or not nxt.in_box:
                    lines.append("#v(2.8*mmu)")
                next_no_indent = True
                prev_kind = "box_para"
                continue

            if blk.is_footnote or role == "footnote_group" or blk.hanging_indent:
                f_size = round(spec.font_size_pt * (0.84 if (blk.is_footnote or blk.is_small_text or role == "footnote_group") else 0.90), 2)
                h_ind = "1.4em" if blk.hanging_indent else "0pt"
                lines.append(
                    f'#block(width: 100%, spacing: 0.52em)['
                    f'#set par(first-line-indent: 0pt, hanging-indent: {h_ind}, leading: 0.56em); '
                    f'#set text(size: {f_size}pt, fill: luma(34)); '
                    f'{blk_anc}{start_m}{rendered}{end_m}]'
                )
                next_no_indent = True
                prev_kind = "footnote"
                continue

            if blk.align == "center":
                lines.append(
                    f'#block(width: 100%, spacing: 0.45em)[#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#align(center)[{rendered}]{end_m}]'
                )
                next_no_indent = True
                prev_kind = "center_para"
                continue

            if blk.align == "right":
                lines.append(
                    f'#block(width: 100%, spacing: 0.45em)[#set par(justify: false, first-line-indent: 0pt); '
                    f'{blk_anc}{start_m}#align(right)[{rendered}]{end_m}]'
                )
                next_no_indent = True
                prev_kind = "right_para"
                continue

            drop_indent = next_no_indent or blk.no_indent
            text_wrap_open = f'#text(size: {round(spec.font_size_pt * 0.88, 2)}pt)[' if blk.is_small_text else ""
            text_wrap_close = "];" if blk.is_small_text else ""
            if drop_indent:
                lines.append(f"#par(first-line-indent: 0pt)[{blk_anc}{start_m}{text_wrap_open}{rendered}{text_wrap_close}{end_m}]")
            else:
                lines.append(f"{blk_anc}{start_m}{text_wrap_open}{rendered}{text_wrap_close}{end_m}")
            lines.append("")
            next_no_indent = False
            prev_kind = "paragraph"

        # Guarantee 100% map coverage if any anchor-map paragraph wasn't aligned to an XHTML block
        for lp in leftover:
            emit_plain_fallback_para(lp, ci, no_indent=next_no_indent)
            next_no_indent = str(lp.get("kind") or "") in ("heading", "quote", "blockquote", "list_item", "figure", "table")

    return "\n".join(lines) + "\n", toc_plan


def generate_typst_source(
    book_map: dict[str, Any],
    spec: DeviceSpec,
    *,
    title: str,
    author: str = "",
    subtitle: str = "",
    figures_root: Path | None = None,
    work_dir: Path | None = None,
    epub_path: Path | None = None,
) -> str:
    """Build the complete Typst markup for an anchor map (+ optional EPUB source)."""
    src, _ = _build_typst_document(
        book_map,
        spec,
        title=title,
        author=author,
        subtitle=subtitle,
        figures_root=figures_root,
        work_dir=work_dir,
        epub_path=epub_path,
    )
    return src


def _build_page_map_from_markers(
    markers: list[dict[str, Any]],
    book_map: dict[str, Any],
    spec: DeviceSpec,
    page_count: int,
) -> dict[str, Any]:
    """Assemble exact `pages[page_num]` and `para_to_page[para_id]` from Typst query markers."""
    para_by_id = {p["id"]: p for p in (book_map.get("paragraphs") or [])}
    starts: dict[str, dict[str, Any]] = {}
    ends: dict[str, dict[str, Any]] = {}
    for m in markers:
        if not isinstance(m, dict) or not m.get("id"):
            continue
        if m.get("t") and m.get("t") != "p":
            continue
        if m.get("kind") == "start":
            starts[str(m["id"])] = m
        elif m.get("kind") == "end":
            ends[str(m["id"])] = m

    pages: dict[str, list[dict[str, Any]]] = {}
    para_to_page: dict[str, int] = {}
    para_spans: dict[str, dict[str, Any]] = {}
    h_mm = spec.page_height_mm
    top_mm = spec.margin_top_mm
    bot_mm = spec.page_height_mm - spec.margin_bottom_mm

    for p in book_map.get("paragraphs") or []:
        pid = str(p["id"])
        st = starts.get(pid)
        en = ends.get(pid) or st
        if not st:
            continue
        p_start = int(st["page"])
        p_end = int(en["page"])
        y0 = float(st.get("y_mm") or top_mm)
        y1 = float(en.get("y_mm") or y0)
        para_to_page[pid] = p_start
        para_spans[pid] = {
            "start_page": p_start,
            "end_page": p_end,
            "start_y_mm": round(y0, 2),
            "end_y_mm": round(y1, 2),
        }
        preview = (p.get("text") or "")[:160]
        first_line = ""
        sents = p.get("sentences") or []
        if sents:
            first_line = str(sents[0].get("text") or "")[:180]
        else:
            first_line = preview[:180]

        for pg in range(p_start, p_end + 1):
            pg_y0 = y0 if pg == p_start else top_mm
            pg_y1 = y1 if pg == p_end else bot_mm
            if pg_y1 < pg_y0:
                pg_y1 = pg_y0
            pages.setdefault(str(pg), []).append({
                "para_id": pid,
                "para_index": int(p.get("index") or 0),
                "chapter_index": int(p.get("chapter_index") or 0),
                "kind": str(p.get("kind") or "body"),
                "start_y_mm": round(pg_y0, 2),
                "end_y_mm": round(pg_y1, 2),
                "start_y_frac": round(max(0.0, min(1.0, pg_y0 / h_mm)), 4),
                "end_y_frac": round(max(0.0, min(1.0, pg_y1 / h_mm)), 4),
                "first_line": first_line,
            })

    for pg_list in pages.values():
        pg_list.sort(key=lambda item: (item["start_y_mm"], item["para_index"]))

    return {
        "version": TYPESETTER_VERSION,
        "source_format": "epub",
        "device_model": spec.id,
        "spec": spec.to_dict(),
        "page_count": page_count,
        "mapped_paragraphs": len(para_to_page),
        "total_paragraphs": len(para_by_id),
        "pages": pages,
        "para_to_page": para_to_page,
        "para_spans": para_spans,
    }


def _apply_pdf_outline(
    pdf_path: Path,
    toc_plan: list[_TocPlanItem],
    markers: list[dict[str, Any]],
    *,
    title: str,
    author: str,
) -> tuple[int, list[list[Any]]]:
    """Attach the nested PDF outline (bookmarks) & metadata using PyMuPDF, preserving all PDF links."""
    toc_pos: dict[str, tuple[int, float]] = {}
    for m in markers:
        if isinstance(m, dict) and m.get("t") == "t" and m.get("id"):
            pg = max(1, int(m.get("page") or 1))
            y_mm = float(m.get("y_mm") or 0.0)
            toc_pos[str(m["id"])] = (pg, y_mm)

    doc = pymupdf.open(str(pdf_path))
    try:
        page_count = len(doc)
        toc_entries: list[list[Any]] = []
        prev_level = 0
        for item in toc_plan:
            pos = toc_pos.get(item.toc_id)
            if pos is None:
                continue
            pg, y_mm = pos
            pg = max(1, min(page_count, pg))
            lvl = max(1, int(item.level))
            if not toc_entries:
                lvl = 1
            elif lvl > prev_level + 1:
                lvl = prev_level + 1
            prev_level = lvl
            y_pt = max(0.0, round(y_mm * 72.0 / 25.4, 2))
            toc_entries.append([lvl, item.title, pg, y_pt])

        if toc_entries:
            doc.set_toc(toc_entries)
        meta = dict(doc.metadata or {})
        meta["title"] = title or meta.get("title", "")
        if author:
            meta["author"] = author
        meta["creator"] = f"Loam reMarkable Typesetter v{TYPESETTER_VERSION}"
        doc.set_metadata(meta)

        tmp_out = pdf_path.with_suffix(".outlined.pdf.tmp")
        doc.save(str(tmp_out), deflate=True)
        os.replace(tmp_out, pdf_path)
        return page_count, [[e[0], e[1], e[2]] for e in toc_entries]
    finally:
        doc.close()


def build_standalone_pdf_map(pdf_path: Path) -> dict[str, Any]:
    """Build a standalone paragraph/sentence anchor map directly from a PDF file via PyMuPDF."""
    doc = pymupdf.open(str(pdf_path))
    paragraphs: list[dict[str, Any]] = []
    p_idx = 0
    s_idx = 0
    try:
        meta = dict(doc.metadata or {})
        page_count = len(doc)
        for pg_idx in range(page_count):
            pg = doc[pg_idx]
            for blk in pg.get_text("blocks"):
                if len(blk) < 5 or not isinstance(blk[4], str):
                    continue
                txt = _norm_ws(blk[4])
                if not txt:
                    continue
                pid = f"p{p_idx:05d}_{hashlib.sha1(f'{pg_idx}:{txt}'.encode('utf-8', errors='replace')).hexdigest()[:6]}"
                sents = []
                for stxt in split_sentences(txt):
                    sid = f"s{s_idx:06d}_{hashlib.sha1(f'{pid}:{stxt}'.encode('utf-8', errors='replace')).hexdigest()[:6]}"
                    sents.append({"id": sid, "index": s_idx, "text": stxt})
                    s_idx += 1
                paragraphs.append({
                    "id": pid,
                    "index": p_idx,
                    "chapter_index": 0,
                    "kind": "paragraph",
                    "page": pg_idx + 1,
                    "text": txt,
                    "sentences": sents,
                })
                p_idx += 1
    finally:
        doc.close()
    title = _norm_ws(str(meta.get("title") or "")) or pdf_path.stem
    author = _norm_ws(str(meta.get("author") or ""))
    return {
        "title": title,
        "author": author,
        "subtitle": "",
        "chapters": [{"index": 0, "title": title, "paragraph_count": len(paragraphs)}],
        "paragraphs": paragraphs,
    }


def typeset_book_to_pdf(
    book_map: dict[str, Any] | None = None,
    *,
    title: str = "",
    author: str = "",
    subtitle: str = "",
    device_model: str = "paper_pro",
    text_size: str = "standard",
    out_pdf_path: Path,
    out_map_path: Path | None = None,
    figures_root: Path | None = None,
    epub_path: Path | None = None,
    typst_bin: str = "",
) -> dict[str, Any]:
    """Typeset an EPUB (with an optional caller-supplied anchor map, or a standalone map built
    directly from the EPUB) into a reMarkable-sized PDF with an exact page->paragraph map."""
    if book_map is None:
        if epub_path is None or not epub_path.is_file():
            raise ValueError("Provide either `book_map` or an existing `epub_path`.")
        book_map = build_epub_anchor_map(epub_path)

    eff_title = (title or "").strip() or str(book_map.get("title") or "").strip() or (epub_path.stem if epub_path else "Untitled")
    eff_author = (author or "").strip() or str(book_map.get("author") or "").strip()
    eff_subtitle = (subtitle or "").strip() or str(book_map.get("subtitle") or "").strip()

    resolved = _resolve_typst_prefix(typst_bin)
    if not resolved:
        raise TypstMissingError(
            "Typst is not available on this server. Upload the raw EPUB instead, "
            "or install Typst / rebuild the plugin's uv environment to enable typesetting."
        )
    typst_prefix, typst_backend = resolved

    spec = spec_for_model(device_model).with_text_size(text_size)
    out_pdf_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="loam-rm-typst-") as tmp_str:
        work_dir = Path(tmp_str)
        typ_src, toc_plan = _build_typst_document(
            book_map,
            spec,
            title=eff_title,
            author=eff_author,
            subtitle=eff_subtitle,
            figures_root=figures_root,
            work_dir=work_dir,
            epub_path=epub_path,
        )
        typ_file = work_dir / "book.typ"
        typ_file.write_text(typ_src, encoding="utf-8")

        tmp_pdf = out_pdf_path.with_suffix(".pdf.tmp")
        try:
            _compile_typst(typst_prefix, typst_backend, typ_file, tmp_pdf)
        except Exception:
            tmp_pdf.unlink(missing_ok=True)
            raise
        os.replace(tmp_pdf, out_pdf_path)

        qry = _run_typst(
            [*typst_prefix, "query", "--root", str(work_dir), str(typ_file), "<loam_meta>", "--field", "value"],
            stage="query",
        )
        markers = json.loads(qry.stdout)

    page_count, outline_entries = _apply_pdf_outline(
        out_pdf_path,
        toc_plan,
        markers,
        title=eff_title,
        author=eff_author,
    )

    page_map = _build_page_map_from_markers(markers, book_map, spec, page_count)
    page_map["outline_count"] = len(outline_entries)
    page_map["typst_backend"] = typst_backend
    page_map["pdf_sha256"] = hashlib.sha256(out_pdf_path.read_bytes()).hexdigest()
    if out_map_path is not None:
        out_map_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_map = out_map_path.with_suffix(".json.tmp")
        tmp_map.write_text(json.dumps(page_map, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_map, out_map_path)
    return page_map


def build_pdf_page_map(
    book_map: dict[str, Any] | None,
    pdf_path: Path,
    *,
    device_model: str = "paper_pro",
) -> dict[str, Any]:
    """Build a page->paragraph map for an original PDF sent as-is, using each paragraph's
    `page` field (or a standalone PyMuPDF map when `book_map` is omitted) plus text block positions."""
    if book_map is None:
        book_map = build_standalone_pdf_map(pdf_path)
    spec = spec_for_model(device_model)
    doc = pymupdf.open(str(pdf_path))
    try:
        page_count = len(doc)
        page_blocks: dict[int, list[tuple[str, float, float]]] = {}
        for pg_idx in range(page_count):
            pg = doc[pg_idx]
            h = float(pg.rect.height or 1.0)
            blks = []
            for b in pg.get_text("blocks"):
                if len(b) >= 5 and isinstance(b[4], str) and b[4].strip():
                    blks.append((_norm_compact(b[4]), max(0.0, b[1] / h), min(1.0, b[3] / h)))
            page_blocks[pg_idx + 1] = blks
    finally:
        doc.close()

    pages: dict[str, list[dict[str, Any]]] = {}
    para_to_page: dict[str, int] = {}
    for p in book_map.get("paragraphs") or []:
        pid = str(p["id"])
        pg_num = int(p.get("page") or 1)
        para_to_page[pid] = pg_num
        sents = p.get("sentences") or []
        first_line = str(sents[0]["text"] if sents else (p.get("text") or ""))[:180]
        p_norm = _norm_compact(p.get("text") or "")[:60]

        y0_f, y1_f = None, None
        for b_norm, by0, by1 in page_blocks.get(pg_num, []):
            if p_norm and (p_norm[:32] in b_norm or b_norm[:32] in p_norm):
                y0_f, y1_f = by0, by1
                break
        pages.setdefault(str(pg_num), []).append({
            "para_id": pid,
            "para_index": int(p.get("index") or 0),
            "chapter_index": int(p.get("chapter_index") or 0),
            "kind": str(p.get("kind") or "body"),
            "start_y_frac": round(y0_f, 4) if y0_f is not None else None,
            "end_y_frac": round(y1_f, 4) if y1_f is not None else None,
            "first_line": first_line,
        })

    for pg_list in pages.values():
        n = max(1, len(pg_list))
        for i, item in enumerate(pg_list):
            if item["start_y_frac"] is None:
                item["start_y_frac"] = round(0.08 + 0.84 * (i / n), 4)
                item["end_y_frac"] = round(0.08 + 0.84 * ((i + 1) / n), 4)

    return {
        "version": TYPESETTER_VERSION,
        "source_format": "pdf",
        "device_model": spec.id,
        "spec": spec.to_dict(),
        "page_count": page_count,
        "mapped_paragraphs": len(para_to_page),
        "total_paragraphs": len(book_map.get("paragraphs") or []),
        "pages": pages,
        "para_to_page": para_to_page,
    }


# -------- Exact mapping helpers (reMarkable page/y/highlight -> anchor para_id/sent_id) --------

def first_paragraph_on_page(page_map: dict[str, Any], pdf_page: int) -> dict[str, Any] | None:
    """Find the first readable paragraph on `pdf_page` (or nearest subsequent page)."""
    pages = page_map.get("pages") or {}
    for delta in (0, 1, -1, 2, -2):
        entries = pages.get(str(pdf_page + delta))
        if entries:
            for item in entries:
                if item.get("kind") not in ("figure", "table"):
                    return item
            return entries[0]
    return None


def last_paragraph_on_page(page_map: dict[str, Any], pdf_page: int) -> dict[str, Any] | None:
    """Find the last markable paragraph on `pdf_page` (for anchoring inserted blank pages after p. N)."""
    pages = page_map.get("pages") or {}
    for delta in (0, -1, 1, -2):
        entries = pages.get(str(pdf_page + delta))
        if entries:
            for item in reversed(entries):
                if item.get("kind") not in ("figure", "table"):
                    return item
            return entries[-1]
    return None


def match_y_to_paragraph(page_map: dict[str, Any], pdf_page: int, y_frac: float) -> dict[str, Any] | None:
    """Find the markable paragraph on `pdf_page` vertically closest to `y_frac` (0.0..1.0)."""
    entries = (page_map.get("pages") or {}).get(str(pdf_page)) or []
    candidates = [e for e in entries if e.get("kind") not in ("figure", "table")] or entries
    if not candidates:
        return first_paragraph_on_page(page_map, pdf_page)

    best = candidates[0]
    best_dist = 999.0
    for item in candidates:
        y0 = float(item.get("start_y_frac") or 0.0)
        y1 = float(item.get("end_y_frac") or y0)
        if y0 <= y_frac <= y1:
            return item
        dist = min(abs(y_frac - y0), abs(y_frac - y1))
        if dist < best_dist:
            best_dist = dist
            best = item
    return best


def match_highlight_to_anchor(
    page_map: dict[str, Any],
    book_map: dict[str, Any],
    highlight_text: str,
    pdf_page: int,
    *,
    y_frac: float | None = None,
) -> dict[str, Any] | None:
    """Match a highlighted snippet from `pdf_page` to the exact `(para_id, sent_id, scope)`."""
    needle = _norm_compact(highlight_text)
    needle_words = set(needle.split())
    para_by_id = {p["id"]: p for p in (book_map.get("paragraphs") or [])}

    def _score_para(para: dict[str, Any]) -> tuple[float, str | None, int]:
        if para.get("kind") in ("figure", "table"):
            return (0.0, None, 1)
        p_norm = _norm_compact(para.get("text") or "")
        sents = para.get("sentences") or []
        if not sents:
            return (0.0, None, 1)

        # 1. Exact full-needle substring match in a single sentence
        for s in sents:
            s_norm = _norm_compact(s.get("text") or "")
            if needle and needle in s_norm:
                return (1.0, s["id"], 1)

        # 2. Exact full-needle substring match spanning multiple sentences in this paragraph
        if needle and needle in p_norm:
            best_sid = sents[0]["id"]
            best_ov = -1
            for s in sents:
                ov = len(needle_words & set(_norm_words(s.get("text") or "")))
                if ov > best_ov:
                    best_ov = ov
                    best_sid = s["id"]
            matched_sents = sum(
                1 for s in sents if len(needle_words & set(_norm_words(s.get("text") or ""))) >= 2
            )
            scope = 3 if matched_sents >= 3 else (2 if matched_sents == 2 else 1)
            return (0.98, best_sid, scope)

        # 2b. Single sentence fully contained inside a longer highlight needle
        best_sub_score = 0.0
        best_sub_sid = None
        for s in sents:
            s_norm = _norm_compact(s.get("text") or "")
            if needle and len(s_norm) >= 12 and s_norm in needle:
                cov = min(1.0, len(s_norm) / max(1, len(needle)))
                sc = 0.72 + 0.23 * cov
                if sc > best_sub_score:
                    best_sub_score = sc
                    best_sub_sid = s["id"]
        if best_sub_sid is not None:
            return (best_sub_score, best_sub_sid, 1)

        # 3. Token overlap (handles hyphenation / line-wrap / superscript footnote markers)
        if not needle_words:
            return (0.0, None, 1)
        p_words = set(_norm_words(para.get("text") or ""))
        overlap = len(needle_words & p_words)
        recall = overlap / max(1, len(needle_words))
        if recall < 0.35:
            return (0.0, None, 1)

        best_sid = sents[0]["id"]
        best_s_score = -1.0
        for s in sents:
            sw = set(_norm_words(s.get("text") or ""))
            if not sw:
                continue
            ov = len(needle_words & sw)
            sc = ov / max(1, min(len(needle_words), len(sw)))
            if sc > best_s_score:
                best_s_score = sc
                best_sid = s["id"]
        return (round(0.85 * recall, 4), best_sid, 1)

    pages = page_map.get("pages") or {}
    candidate_ids: list[str] = []
    for delta in (0, -1, 1):
        for entry in pages.get(str(pdf_page + delta)) or []:
            pid = entry["para_id"]
            if pid not in candidate_ids:
                candidate_ids.append(pid)

    best_match: dict[str, Any] | None = None
    best_score = 0.0
    for pid in candidate_ids:
        para = para_by_id.get(pid)
        if not para:
            continue
        sc, sid, scope = _score_para(para)
        if sc > best_score and sid:
            best_score = sc
            best_match = {"para_id": pid, "sent_id": sid, "scope": scope, "score": sc}

    if best_match and best_score >= 0.45:
        return best_match

    if page_map.get("source_format") == "pdf" and len(needle_words) >= 4:
        for para in book_map.get("paragraphs") or []:
            sc, sid, scope = _score_para(para)
            if sc > best_score and sid:
                best_score = sc
                best_match = {"para_id": para["id"], "sent_id": sid, "scope": scope, "score": sc}
        if best_match and best_score >= 0.7:
            return best_match

    if y_frac is not None:
        entry = match_y_to_paragraph(page_map, pdf_page, y_frac)
    else:
        entry = first_paragraph_on_page(page_map, pdf_page)
    if entry:
        para = para_by_id.get(entry["para_id"])
        if para and para.get("sentences"):
            return {
                "para_id": para["id"],
                "sent_id": para["sentences"][0]["id"],
                "scope": 1,
                "score": 0.25,
            }
    return None
