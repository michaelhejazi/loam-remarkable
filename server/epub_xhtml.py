"""Read-only EPUB XHTML, CSS, cover, and nested TOC extractor for the reMarkable typesetter.

Preserves inline and block formatting (italics, bold, small caps, headings by level,
epigraphs, block quotes, callout boxes, lists, verse, centred/ornamental breaks,
tables, no-indent rules, internal/external links, and footnote/endnote back-links)
while computing normalized `match_text` so every block aligns 1:1 with either its
own built-in EPUB anchor map or a caller-supplied paragraph/sentence map.
"""
from __future__ import annotations

import hashlib
import io
import posixpath
import re
import warnings
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)


# -------- Regex helpers (for clean text normalization and 1:1 block alignment) --------

_NOTEREF_HINT_RE = re.compile(r"(?:noteref|fnref|footnote|endnote|ftn|nts|_fn|fn\d|note[_-]?\d)", re.IGNORECASE)
_SHORT_NOTE_MARKER_RE = re.compile(
    r"^\s*(?:[\*\†\‡§#]+|[\[\(]?[\*\†\‡§#]?\d{1,4}(?:[\s,–-]+\d{1,4})*[\]\)]?)\s*$"
)
_ORDINAL_OR_TM_RE = re.compile(r"^\s*(?:st|nd|rd|th|®|™|©)\s*$", re.IGNORECASE)
_MATH_PRECEDE_RE = re.compile(
    r"(?:\d|[=^×·/\(]|\b(?:cm|mm|km|ft|in|yd|mi|mc|kg|mg|ms|hz|m|x|y|z|n|r|R|e|c|π))\s*$"
)
_SPACE_BEFORE_PUNCT_RE = re.compile(r"(?<=[^\s.])\s+([,.;:!?])(?=\s|$|[”’\"'\)\]])")
_DECORATIVE_NAME_RE = re.compile(
    r"(?:cover|logo|publisher|colophon|ornament|dingbat|divider|flourish|bullet|icon|spacer|bar|line|star|arrow|backad|advertisement|promo|title[\s_-]*page|sign[\s_-]*up)",
    re.IGNORECASE,
)
_FILENAME_ALT_RE = re.compile(r"^[\w\-./]+\.(?:jpe?g|png|gif|svg|webp|bmp|tif|tiff)$", re.IGNORECASE)
_FIGURE_CAPTION_RE = re.compile(
    r"^(?:figure|fig\.?|chart|diagram|exhibit|graph|map|illustration|plate|scheme)\s*[\dA-Za-z.\-:]+",
    re.IGNORECASE,
)

_ORNAMENT_TEXT_RE = re.compile(
    r"^[\s\*\•\·\~\-\—\–\=\+\#\§\†\‡\❦\❧\❖\◆\◇\✦\✧\★\☆\∗\◦\○\●\▪\▫\■\□\♦\♣\♠\♥\※\⁂\⁃\‧\∙\⋅]{1,20}$"
)

_BLOCK_TAGS = frozenset({
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "blockquote", "li", "figure", "table", "pre", "hr",
})

# Class-name heuristics (supplementing parsed CSS declarations)
_CLS_SMALLCAPS_RE = re.compile(r"(?:small[-_]?caps?|smcap|\bsc\b)", re.IGNORECASE)
_CLS_EPIGRAPH_RE = re.compile(r"epigraph", re.IGNORECASE)
_CLS_ATTRIBUTION_RE = re.compile(
    r"(?:epigraph[-_]?source|quote[-_]?source|review[-_]?page[-_]?source|box[-_]?source|"
    r"poem[-_]?source|attribution|auuthor|quote[-_]?author|epigraph[-_]?author|source[-_]?line)",
    re.IGNORECASE,
)
_CLS_QUOTE_RE = re.compile(r"(?:^|[-_])(extract|blockquote|block[-_]?quote|pull[-_]?quote|quotation|quote)(?:$|[-_0-9])", re.IGNORECASE)
_CLS_BOX_RE = re.compile(r"(?:^|[-_])(box|boxc|sidebar|callout|aside[-_]?box|shaded)(?:$|[-_0-9])", re.IGNORECASE)
_CLS_BREAK_RE = re.compile(r"(?:space[-_]?break|scene[-_]?break|section[-_]?break|space[-_]?ornament|ornament|asterism|divider|dingbat|line[-_]?space)", re.IGNORECASE)
_CLS_NO_INDENT_RE = re.compile(r"(?:no[-_]?indent|full[-_]?out|flush|opener|first[-_]?para|\bfirst\b|para[-_]?no[-_]?indent|body[-_]?first|tx1|\btx\b|noindent)", re.IGNORECASE)
_CLS_VERSE_RE = re.compile(r"(?:^|[-_])(verse|poem|stanza|poetry|lyric)(?:$|[-_0-9])", re.IGNORECASE)
_CLS_FOOTNOTE_RE = re.compile(r"(?:footnote|endnote|\bnote\d*\b|fn[-_]?note|fn[-_]?text|en[-_]?text|bib[-_]?item|bibliography)", re.IGNORECASE)
_CLS_TABLE_CAP_RE = re.compile(r"(?:table[-_]?cap|table[-_]?title|tab[-_]?cap)", re.IGNORECASE)
_CLS_TABLE_SRC_RE = re.compile(r"(?:table[-_]?source|tab[-_]?source|source[-_]?note)", re.IGNORECASE)
_CLS_BULLET_RE = re.compile(r"(?:^|[-_])(bullet|list[-_]?item)(?:$|[-_0-9a-z]{0,2}$)", re.IGNORECASE)
_CLS_DROPCAP_RE = re.compile(r"(?:drop[-_]?cap|opener[-_]?first[-_]?letter|first[-_]?letter|initial[-_]?cap)", re.IGNORECASE)
_CLS_CHAPTER_NUM_RE = re.compile(r"(?:chapter[-_]?num|chap[-_]?num|ch[-_]?num|part[-_]?num|\bcn\b)", re.IGNORECASE)
_CLS_CHAPTER_TITLE_RE = re.compile(r"(?:chapter[-_]?title|chap[-_]?title|ch[-_]?title|part[-_]?title|\bct\b)", re.IGNORECASE)
_CLS_SUBTITLE_RE = re.compile(r"(?:sub[-_]?tit(?:le)?|ch[-_]?sub[-_]?tit(?:le)?)", re.IGNORECASE)
_CLS_SUBHEAD_RE = re.compile(r"(?:sub[-_]?head|sec[-_]?head|head[-_]?[abc]\b|\bsec\d)", re.IGNORECASE)
_CLS_HEADING_P_RE = re.compile(
    r"(?:chapter|section|endnotes?|notes|sidebar|review[-_]?page|acknowledge|backmatter|about\w+|"
    r"foreword|glossary|index|contents|epigraph|box|extract|poem|part|half[-_]?title)"
    r"[-_]?(?:head(?:[abc123])?|sub[-_]?head|title\d?|sub[-_]?title|num(?:ber)?)$",
    re.IGNORECASE,
)
_CLS_TITLEPAGE_RE = re.compile(r"title[-_]?page", re.IGNORECASE)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\xa0", " ")).strip()


def _resolve_zip_path(base_dir: str, href: str) -> tuple[str, str]:
    """Resolve an EPUB relative href into `(normalized_zip_path, fragment)`."""
    raw = (href or "").strip()
    if not raw:
        return "", ""
    path_part, sep, frag = raw.partition("#")
    path_part = unquote(path_part.split("?", 1)[0]).strip()
    frag = unquote(frag).strip() if sep else ""
    if not path_part:
        return "", frag
    if base_dir:
        joined = posixpath.normpath(posixpath.join(base_dir, path_part))
    else:
        joined = posixpath.normpath(path_part)
    return joined.lstrip("/"), frag


def _is_external_href(href: str) -> bool:
    low = (href or "").strip().lower()
    return low.startswith(("http://", "https://", "mailto:", "tel:", "ftp://"))


def _css_len_em(val: str) -> float | None:
    """Convert a simple CSS length value to approximate `em` units."""
    v = (val or "").strip().lower()
    if not v or v in ("auto", "none", "inherit", "initial"):
        return None
    if v == "0":
        return 0.0
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*(em|rem|px|pt|%|ex|cm|mm|in)?$", v)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2) or ""
    if unit in ("em", "rem"):
        return num
    if unit == "ex":
        return num * 0.5
    if unit == "pt":
        return num / 12.0
    if unit == "px":
        return num / 16.0
    if unit == "%":
        return num * 0.32  # ~32em text line width
    if unit == "mm":
        return num / 4.2
    if unit == "cm":
        return num * 2.38
    if unit == "in":
        return num * 6.0
    return num if num == 0 else None


def _parse_margin_shorthand(val: str) -> tuple[float | None, float | None, float | None, float | None]:
    """Return `(top_em, right_em, bottom_em, left_em)` from a CSS margin/padding shorthand."""
    parts = [p for p in (val or "").split() if p]
    vals = [_css_len_em(p) for p in parts[:4]]
    if not vals:
        return (None, None, None, None)
    if len(vals) == 1:
        return (vals[0], vals[0], vals[0], vals[0])
    if len(vals) == 2:
        return (vals[0], vals[1], vals[0], vals[1])
    if len(vals) == 3:
        return (vals[0], vals[1], vals[2], vals[1])
    return (vals[0], vals[1], vals[2], vals[3])


_VISIBLE_BORDER_STYLES = frozenset({
    "solid", "dashed", "dotted", "double", "groove", "ridge", "inset", "outset",
})
_BORDER_LEN_RE = re.compile(r"^(-?\d+(?:\.\d+)?)(?:px|pt|em|rem|ex|cm|mm|in|%)?$")


def _border_val_is_visible(val: str | None) -> bool:
    """Return True only when a CSS border shorthand actually draws a visible border.

    Rejects CSS resets and zero/none shorthands such as `0`, `0px`, `none`, `hidden`,
    `currentColor none 0`, `currentColor none medium`, `currentColor solid 0`,
    `0px solid #000`, `1px solid transparent`, and bare `medium` (implicit style `none`).
    """
    if not val:
        return False
    tokens = re.findall(r"rgba?\([^)]*\)|hsla?\([^)]*\)|[^\s]+", val.strip().lower())
    if not tokens:
        return False
    has_style = False
    for tok in tokens:
        if tok in ("none", "hidden", "transparent"):
            return False
        if tok in ("inherit", "initial", "unset"):
            continue
        if tok in _VISIBLE_BORDER_STYLES:
            has_style = True
            continue
        m = _BORDER_LEN_RE.match(tok)
        if m:
            if float(m.group(1)) <= 0.0:
                return False
    return has_style


def _css_has_visible_border(css: dict[str, str], prop_names: tuple[str, ...] = ("border", "border-top")) -> bool:
    """Return True if any listed border property in computed `css` draws a visible border."""
    if not css:
        return False
    b_style_override = (css.get("border-style") or "").strip().lower()
    b_width_override = (css.get("border-width") or "").strip().lower()
    b_color_override = (css.get("border-color") or "").strip().lower()
    disabled_by_longhand = (
        b_style_override in ("none", "hidden")
        or b_color_override == "transparent"
        or (
            bool(b_width_override)
            and all(
                bool(_BORDER_LEN_RE.match(t)) and float(_BORDER_LEN_RE.match(t).group(1)) <= 0.0
                for t in b_width_override.split()
            )
        )
    )
    for prop in prop_names:
        raw = css.get(prop)
        if raw and _border_val_is_visible(raw):
            if prop == "border" and disabled_by_longhand:
                continue
            side_style = (css.get(f"{prop}-style") or "").strip().lower()
            side_width = (css.get(f"{prop}-width") or "").strip().lower()
            if side_style in ("none", "hidden"):
                continue
            if side_width:
                m = _BORDER_LEN_RE.match(side_width)
                if m and float(m.group(1)) <= 0.0:
                    continue
            return True
    # Also support longhand `border-style: solid; border-width: 1px` without shorthand `border`
    if "border" in prop_names and not disabled_by_longhand:
        if any(t in _VISIBLE_BORDER_STYLES for t in b_style_override.split()):
            return True
    return False


def _parse_declarations(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for decl in (body or "").split(";"):
        if ":" not in decl:
            continue
        prop, _, val = decl.partition(":")
        p = prop.strip().lower()
        v = re.sub(r"\s*!important\s*$", "", val.strip(), flags=re.IGNORECASE).strip()
        if p and v:
            out[p] = v
    return out


class CssStylesheet:
    """Lightweight EPUB CSS cascade supporting tag, `.class`, `tag.class`, simple descendant, and inline `style`."""

    def __init__(self) -> None:
        self._by_tag: dict[str, list[tuple[int, dict[str, str]]]] = {}
        self._by_class: dict[str, list[tuple[int, str | None, dict[str, str]]]] = {}
        self._descendant: list[tuple[str, str, int, dict[str, str]]] = []
        self._order = 0

    def add_css(self, css_text: str) -> None:
        if not css_text:
            return
        # Remove /* comments */
        cleaned = re.sub(r"/\*.*?\*/", " ", css_text, flags=re.DOTALL)
        # Remove @rules with nested blocks (@media, @supports) or simple blocks (@page, @font-face)
        # For @media print/screen/all, keep inner rules; strip @page, @font-face, @namespace, @import
        cleaned = re.sub(r"@(?:import|namespace|charset)[^;]*;", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"@(?:page|font-face|keyframes|viewport)[^{]*\{[^{}]*\}", " ", cleaned, flags=re.IGNORECASE)
        # Unwrap simple @media wrappers if present
        cleaned = re.sub(r"@media[^{]*\{", " ", cleaned, flags=re.IGNORECASE)

        for m in re.finditer(r"([^{}@;]+)\{([^{}]+)\}", cleaned):
            sel_group = m.group(1).strip()
            decls = _parse_declarations(m.group(2))
            if not decls:
                continue
            for raw_sel in sel_group.split(","):
                sel = raw_sel.strip()
                if not sel or ":" in sel or "[" in sel or "*" in sel:
                    continue
                self._order += 1
                parts = re.split(r"\s*>\s*|\s+", sel)
                if len(parts) == 1:
                    self._add_simple(parts[0], decls)
                elif len(parts) == 2:
                    self._descendant.append((parts[0].lower(), parts[1].lower(), self._order, decls))

    def _add_simple(self, sel: str, decls: dict[str, str]) -> None:
        s = sel.strip()
        if not s or "#" in s:
            return
        if "." in s:
            tag_part, _, cls_part = s.partition(".")
            cls = cls_part.split(".")[0].strip()
            tag = tag_part.strip().lower() or None
            if cls:
                self._by_class.setdefault(cls, []).append((self._order, tag, decls))
        else:
            self._by_tag.setdefault(s.lower(), []).append((self._order, decls))

    @staticmethod
    def _matches_simple(tag: Tag, sel: str) -> bool:
        tname = (tag.name or "").lower()
        classes = [c.lower() for c in (tag.get("class") or [])]
        if "." in sel:
            tp, _, cp = sel.partition(".")
            if tp and tp != tname:
                return False
            return cp in classes
        return sel == tname

    def compute(self, tag: Tag) -> dict[str, str]:
        """Compute direct CSS properties on `tag` (not full DOM inheritance; caller tracks inherited text state)."""
        tname = (tag.name or "").lower()
        classes = list(tag.get("class") or [])
        matched: list[tuple[int, int, dict[str, str]]] = []  # (specificity, order, decls)

        for order, decls in self._by_tag.get(tname, ()):
            matched.append((1, order, decls))
        for cls in classes:
            for order, req_tag, decls in self._by_class.get(cls, ()):
                if req_tag is None:
                    matched.append((10, order, decls))
                elif req_tag == tname:
                    matched.append((11, order, decls))
        if self._descendant:
            for anc_sel, child_sel, order, decls in self._descendant:
                if not self._matches_simple(tag, child_sel):
                    continue
                cur = tag.parent
                depth = 0
                while isinstance(cur, Tag) and depth < 4:
                    if self._matches_simple(cur, anc_sel):
                        matched.append((20, order, decls))
                        break
                    cur = cur.parent
                    depth += 1

        matched.sort(key=lambda x: (x[0], x[1]))
        out: dict[str, str] = {}
        for _, _, decls in matched:
            out.update(decls)

        inline = tag.get("style")
        if inline:
            out.update(_parse_declarations(str(inline)))
        return out


# -------- Data structures for rich EPUB blocks & nested TOC --------

@dataclass
class TocEntry:
    level: int        # 1-based outline nesting depth
    title: str
    doc_path: str     # normalized EPUB zip path (e.g. "OEBPS/xhtml/10_One.xhtml")
    fragment: str     # optional anchor ID without "#"


@dataclass
class TableCellData:
    node: Tag
    is_header: bool = False
    colspan: int = 1
    rowspan: int = 1
    align: str = "left"


@dataclass
class TableData:
    caption_node: Tag | None = None
    caption_text: str = ""
    header_rows: list[list[TableCellData]] = field(default_factory=list)
    body_rows: list[list[TableCellData]] = field(default_factory=list)
    col_count: int = 1


@dataclass
class RichBlock:
    kind: str  # heading|paragraph|blockquote|epigraph|epigraph_source|list_item|verse|code|table|figure|break
    node: Tag | None
    match_text: str
    ids: list[str] = field(default_factory=list)
    heading_level: int = 2
    heading_role: str = ""  # "" | "chapter_number" | "chapter_title" | "part_number" | "part_title" | "subtitle"
    align: str | None = None  # left|center|right|justify
    no_indent: bool = False
    hanging_indent: bool = False
    is_italic_block: bool = False
    is_bold_block: bool = False
    is_small_caps_block: bool = False
    is_small_text: bool = False
    in_box: bool = False
    is_footnote: bool = False
    is_visual_only: bool = False
    is_ornament: bool = False
    ornament_text: str = ""
    extra_top_space: bool = False
    list_ordered: bool = False
    list_marker: str = "•"
    list_depth: int = 0
    css_classes: str = ""
    figure_zip_path: str = ""
    figure_alt: str = ""
    figure_caption: str = ""
    figure_caption_node: Tag | None = None
    figure_more_paths: list[str] = field(default_factory=list)  # further images sharing one <figure>
    table_data: TableData | None = None


# -------- Normalized plain-text extraction (for 1:1 para_id alignment) --------

_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "big", "br", "cite", "code", "del", "dfn", "em", "font", "i", "ins", "kbd",
    "math", "q", "s", "samp", "small", "span", "strike", "strong", "sub", "sup", "tt", "u", "var",
})


def _wrap_loose_text(node: Tag) -> None:
    """Give bare text beside block children (`<li>Tools<ul>…`) its own `<p>`, so no words are lost."""
    run: list[Any] = []

    def flush() -> None:
        if any(type(c) is NavigableString and _norm_ws(str(c)) for c in run):
            p = Tag(name="p")
            run[0].insert_before(p)
            for c in run:
                p.append(c.extract())
        run.clear()

    for ch in list(node.children):
        if type(ch) is NavigableString or (
            isinstance(ch, Tag) and (ch.name or "").lower() in _INLINE_TAGS and not ch.find(list(_BLOCK_TAGS | {"img"}))
        ):
            run.append(ch)
        else:
            flush()
    flush()


def _is_noteref_element(el: Tag) -> bool:
    epub_type = str(el.get("epub:type") or el.get("type") or "").lower()
    role = str(el.get("role") or "").lower()
    if "noteref" in epub_type or role == "doc-noteref":
        return True
    if "pagebreak" in epub_type or role == "doc-pagebreak":
        return True
    return False


def _preceding_text_in_block(node: Tag, root: Tag) -> str:
    chunks: list[str] = []
    cur: Any = node
    while cur is not None and cur is not root:
        sib = cur.previous_sibling
        while sib is not None:
            if isinstance(sib, NavigableString):
                chunks.append(str(sib))
            elif isinstance(sib, Tag):
                chunks.append(sib.get_text("", strip=False))
            if sum(len(c) for c in chunks) >= 16:
                break
            sib = sib.previous_sibling
        if sum(len(c) for c in chunks) >= 16:
            break
        cur = cur.parent
    return "".join(reversed(chunks))[-16:]


def _parse_soup(raw: bytes | str) -> BeautifulSoup:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        return BeautifulSoup(raw, "lxml")


def clean_block_text(tag: Tag) -> str:
    """Compute normalized plain text on a clone of `tag` without mutating `tag`."""
    work = _parse_soup(str(tag))
    root = work.body.contents[0] if (work.body and work.body.contents) else work
    if isinstance(root, Tag):
        for el in list(root.find_all(True)):
            if el.parent is None:
                continue
            if _is_noteref_element(el):
                el.decompose()
        for a in list(root.find_all("a")):
            if a.parent is None:
                continue
            txt = _norm_ws(a.get_text("", strip=False))
            if not txt:
                continue
            has_sup_only = bool(a.find("sup")) and _norm_ws(
                "".join(s.get_text("", strip=False) for s in a.find_all("sup"))
            ) == txt
            href = str(a.get("href") or "")
            cls = " ".join(a.get("class") or [])
            aid = str(a.get("id") or "")
            hint = _NOTEREF_HINT_RE.search(f"{href} {cls} {aid}") is not None
            if (has_sup_only and len(txt) <= 10 and not _ORDINAL_OR_TM_RE.match(txt)) or (
                hint and _SHORT_NOTE_MARKER_RE.match(txt)
            ):
                a.decompose()
        for sup in list(root.find_all("sup")):
            if sup.parent is None:
                continue
            txt = _norm_ws(sup.get_text("", strip=False))
            if not txt or _ORDINAL_OR_TM_RE.match(txt):
                continue
            if sup.find("a") and _SHORT_NOTE_MARKER_RE.match(txt):
                sup.decompose()
                continue
            if _SHORT_NOTE_MARKER_RE.match(txt):
                if re.match(r"^[\*\†\‡§#\[\(]", txt):
                    sup.decompose()
                    continue
                prev = _preceding_text_in_block(sup, root)
                if not _MATH_PRECEDE_RE.search(prev):
                    sup.decompose()
        for br in list(root.find_all("br")):
            br.replace_with(" ")
        raw = root.get_text("", strip=False)
    else:
        raw = str(root)
    cleaned = _norm_ws(raw)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    return cleaned


def _collect_ids(tag: Tag) -> list[str]:
    """Collect `id`, `xml:id`, and `<a name>` from `tag` and all descendants."""
    seen: set[str] = set()
    out: list[str] = []

    def add(v: Any) -> None:
        s = str(v or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)

    add(tag.get("id"))
    add(tag.get("xml:id"))
    if (tag.name or "").lower() == "a":
        add(tag.get("name"))
    for el in tag.find_all(True):
        add(el.get("id"))
        add(el.get("xml:id"))
        if (el.name or "").lower() == "a":
            add(el.get("name"))
    return out


def _format_list_marker(style_type: str, num: int) -> str:
    st = (style_type or "decimal").strip().lower()
    if st == "none":
        return ""
    if st in ("lower-alpha", "lower-latin"):
        idx = (num - 1) % 26
        return f"{chr(ord('a') + idx)}."
    if st in ("upper-alpha", "upper-latin"):
        idx = (num - 1) % 26
        return f"{chr(ord('A') + idx)}."
    if st in ("lower-roman", "upper-roman"):
        vals = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
                (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
                (5, "V"), (4, "IV"), (1, "I")]
        n = max(1, min(num, 3999))
        res = []
        for v, sym in vals:
            while n >= v:
                res.append(sym)
                n -= v
        s = "".join(res)
        return (s.lower() if st == "lower-roman" else s) + "."
    return f"{num}."


class EpubRichSource:
    """Read-only inspector of an EPUB archive providing cover, nested TOC, CSS, and rich chapter blocks."""

    def __init__(self, epub_path: Path) -> None:
        self.epub_path = epub_path
        self._zf = zipfile.ZipFile(epub_path, "r")
        self._names = set(self._zf.namelist())
        self._opf = self._parse_opf()
        self.metadata: dict[str, str] = dict(self._opf.get("metadata") or {})
        self.toc_entries: list[TocEntry] = self._parse_nested_toc()
        self.landmarks: dict[str, str] = self._parse_landmarks()
        self.cover_image_path: str | None = self._find_cover_image()
        self._css_cache: dict[str, CssStylesheet] = {}
        self._global_css: CssStylesheet | None = None

    def close(self) -> None:
        self._zf.close()

    def __enter__(self) -> "EpubRichSource":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _find_opf_path(self) -> str:
        if "META-INF/container.xml" in self._names:
            try:
                root = ET.fromstring(self._zf.read("META-INF/container.xml"))
                for el in root.iter():
                    if _local(el.tag) == "rootfile":
                        fp = el.attrib.get("full-path", "").strip()
                        if fp and fp in self._names:
                            return fp
            except ET.ParseError:
                pass
        for n in self._zf.namelist():
            if n.lower().endswith(".opf"):
                return n
        raise ValueError("EPUB has no OPF package document")

    def _parse_opf(self) -> dict[str, Any]:
        opf_path = self._find_opf_path()
        opf_dir = posixpath.dirname(opf_path)
        root = ET.fromstring(self._zf.read(opf_path))

        manifest: dict[str, dict[str, str]] = {}
        spine_ids: list[str] = []
        toc_id: str | None = None
        cover_meta_id: str | None = None
        guide_refs: dict[str, str] = {}
        titles: list[tuple[str, str]] = []
        title_types: dict[str, str] = {}
        creators: list[str] = []
        language = "en"

        for el in root:
            lt = _local(el.tag)
            if lt == "metadata":
                for child in el:
                    ct = _local(child.tag)
                    if ct == "meta":
                        if child.attrib.get("name", "").lower() == "cover" and child.attrib.get("content"):
                            cover_meta_id = child.attrib["content"].strip()
                        refines = (child.attrib.get("refines") or "").lstrip("#").strip()
                        prop = (child.attrib.get("property") or "").strip().lower()
                        if refines and prop == "title-type" and child.text:
                            title_types[refines] = child.text.strip().lower()
                    elif ct == "title":
                        txt = _norm_ws("".join(child.itertext()))
                        if txt:
                            titles.append((child.attrib.get("id", "").strip(), txt))
                    elif ct == "creator":
                        txt = _norm_ws("".join(child.itertext()))
                        if txt and txt not in creators:
                            creators.append(txt)
                    elif ct == "language":
                        txt = _norm_ws("".join(child.itertext()))
                        if txt:
                            language = txt.split("-", 1)[0].lower() or "en"
            elif lt == "manifest":
                for item in el:
                    if _local(item.tag) != "item":
                        continue
                    iid = item.attrib.get("id", "").strip()
                    href = item.attrib.get("href", "").strip()
                    if not iid or not href:
                        continue
                    zp, _ = _resolve_zip_path(opf_dir, href)
                    manifest[iid] = {
                        "id": iid,
                        "href": href,
                        "path": zp,
                        "media_type": item.attrib.get("media-type", "").lower(),
                        "properties": item.attrib.get("properties", ""),
                    }
            elif lt == "spine":
                toc_id = el.attrib.get("toc")
                for itemref in el:
                    if _local(itemref.tag) != "itemref":
                        continue
                    idref = itemref.attrib.get("idref", "").strip()
                    if idref:
                        spine_ids.append(idref)
            elif lt == "guide":
                for ref in el:
                    if _local(ref.tag) != "reference":
                        continue
                    rtype = (ref.attrib.get("type") or "").strip().lower()
                    href = (ref.attrib.get("href") or "").strip()
                    if rtype and href:
                        zp, _ = _resolve_zip_path(opf_dir, href)
                        if zp:
                            guide_refs.setdefault(rtype, zp)

        main_title = ""
        subtitle = ""
        for tid, txt in titles:
            ttype = title_types.get(tid, "")
            if ttype == "main" and not main_title:
                main_title = txt
            elif ttype == "subtitle" and not subtitle:
                subtitle = txt
        if not main_title and titles:
            main_title = titles[0][1]

        return {
            "opf_dir": opf_dir,
            "manifest": manifest,
            "spine_ids": spine_ids,
            "toc_id": toc_id,
            "cover_meta_id": cover_meta_id,
            "guide_refs": guide_refs,
            "metadata": {
                "title": main_title,
                "subtitle": subtitle,
                "author": ", ".join(creators),
                "language": language,
            },
        }

    def spine_doc_paths(self) -> list[str]:
        """Return ordered manifest zip paths for every readable XHTML/HTML spine item."""
        manifest = self._opf["manifest"]
        out: list[str] = []
        for idref in self._opf["spine_ids"]:
            item = manifest.get(idref)
            if not item:
                continue
            zp = item["path"]
            if zp not in self._names:
                continue
            mt = item["media_type"]
            if "html" in mt or "xml" in mt or zp.lower().endswith((".xhtml", ".html", ".htm")):
                out.append(zp)
        return out

    def _parse_landmarks(self) -> dict[str, str]:
        out: dict[str, str] = dict(self._opf.get("guide_refs") or {})
        for item in self._opf["manifest"].values():
            if "nav" not in item["properties"].split() or item["path"] not in self._names:
                continue
            try:
                soup = _parse_soup(self._zf.read(item["path"]))
                base = posixpath.dirname(item["path"])
                for nav in soup.find_all("nav"):
                    nt = str(nav.get("epub:type") or nav.get("type") or "").lower()
                    if "landmarks" not in nt:
                        continue
                    for a in nav.find_all("a", href=True):
                        ltype = str(a.get("epub:type") or a.get("type") or "").strip().lower()
                        zp, _ = _resolve_zip_path(base, a["href"])
                        if ltype and zp:
                            out.setdefault(ltype, zp)
            except Exception:
                pass
        return out

    def _find_cover_image(self) -> str | None:
        manifest = self._opf["manifest"]
        opf_dir = self._opf["opf_dir"]
        cover_meta_id = self._opf.get("cover_meta_id")

        # 1. EPUB3 manifest properties="cover-image"
        for item in manifest.values():
            if "cover-image" in item["properties"].split() and item["media_type"].startswith("image/"):
                if item["path"] in self._names:
                    return item["path"]

        # 2. EPUB2 <meta name="cover" content="...">
        if cover_meta_id:
            if cover_meta_id in manifest and manifest[cover_meta_id]["media_type"].startswith("image/"):
                if manifest[cover_meta_id]["path"] in self._names:
                    return manifest[cover_meta_id]["path"]
            cand, _ = _resolve_zip_path(opf_dir, cover_meta_id)
            if cand in self._names and not cand.lower().endswith((".xhtml", ".html", ".htm")):
                return cand

        # 3. Cover XHTML page (from landmarks/guide or first spine doc if named cover)
        cover_htmls: list[str] = []
        if self.landmarks.get("cover"):
            cover_htmls.append(self.landmarks["cover"])
        if self._opf["spine_ids"]:
            first_item = manifest.get(self._opf["spine_ids"][0])
            if first_item and "cover" in (first_item["id"] + " " + first_item["path"]).lower():
                if first_item["path"] not in cover_htmls:
                    cover_htmls.append(first_item["path"])
        for ch_path in cover_htmls:
            if ch_path not in self._names:
                continue
            try:
                soup = _parse_soup(self._zf.read(ch_path))
                base = posixpath.dirname(ch_path)
                for tag in soup.find_all(["img", "image"]):
                    src = tag.get("src") or tag.get("xlink:href") or tag.get("href") or ""
                    zp, _ = _resolve_zip_path(base, str(src))
                    if zp in self._names:
                        return zp
            except Exception:
                pass

        # 4. Manifest image whose id or href mentions "cover"
        for item in manifest.values():
            if item["media_type"].startswith("image/") and "cover" in (item["id"] + " " + item["href"]).lower():
                if item["path"] in self._names:
                    return item["path"]
        return None

    def cover_image_bytes(self) -> tuple[bytes, str] | None:
        if not self.cover_image_path or self.cover_image_path not in self._names:
            return None
        return self._zf.read(self.cover_image_path), self.cover_image_path

    def extract_image_bytes(self, zip_path: str) -> bytes | None:
        if not zip_path or zip_path not in self._names:
            return None
        return self._zf.read(zip_path)

    def cover_doc_paths(self) -> set[str]:
        out: set[str] = set()
        if self.landmarks.get("cover"):
            out.add(self.landmarks["cover"])
        if self._opf["spine_ids"]:
            first_item = self._opf["manifest"].get(self._opf["spine_ids"][0])
            if first_item and re.search(r"(?:^|[_/-])cover(?:[_.-]|$)", posixpath.basename(first_item["path"]), re.I):
                out.add(first_item["path"])
        return out

    def contents_doc_paths(self) -> set[str]:
        out: set[str] = set()
        if self.landmarks.get("toc"):
            out.add(self.landmarks["toc"])
        return out

    def _parse_nested_toc(self) -> list[TocEntry]:
        """Parse nested TOC preserving hierarchy from EPUB3 nav or EPUB2 toc.ncx."""
        # 1. Try EPUB3 nav document
        for item in self._opf["manifest"].values():
            if "nav" in item["properties"].split() and item["path"] in self._names:
                try:
                    soup = _parse_soup(self._zf.read(item["path"]))
                    nav = soup.find("nav", attrs={"epub:type": re.compile(r"\btoc\b", re.I)}) or soup.find("nav")
                    if nav:
                        base = posixpath.dirname(item["path"])
                        entries: list[TocEntry] = []

                        def walk_ol(ol: Tag, level: int) -> None:
                            for li in ol.find_all("li", recursive=False):
                                a = li.find("a", href=True, recursive=False)
                                if a is None:
                                    # Sometimes wrapped in span/div before nested ol
                                    for ch in li.children:
                                        if isinstance(ch, Tag) and (ch.name or "").lower() != "ol":
                                            found = ch.find("a", href=True) if ch.name != "a" else ch
                                            if found and found.get("href"):
                                                a = found
                                                break
                                if a is not None and a.get("href"):
                                    lbl = _norm_ws(a.get_text(" ", strip=True))
                                    zp, frag = _resolve_zip_path(base, str(a["href"]))
                                    if lbl and zp:
                                        entries.append(TocEntry(level=level, title=lbl, doc_path=zp, fragment=frag))
                                for sub_ol in li.find_all("ol", recursive=False):
                                    walk_ol(sub_ol, level + 1)

                        for top_ol in nav.find_all("ol", recursive=False):
                            walk_ol(top_ol, 1)
                        if not entries:
                            first_ol = nav.find("ol")
                            if first_ol:
                                walk_ol(first_ol, 1)
                        if entries:
                            return entries
                except Exception:
                    pass

        # 2. Try EPUB2 toc.ncx
        ncx_path: str | None = None
        toc_id = self._opf.get("toc_id")
        if toc_id and toc_id in self._opf["manifest"]:
            ncx_path = self._opf["manifest"][toc_id]["path"]
        if not ncx_path:
            for item in self._opf["manifest"].values():
                if "ncx" in item["media_type"] or item["path"].lower().endswith(".ncx"):
                    ncx_path = item["path"]
                    break
        if ncx_path and ncx_path in self._names:
            try:
                root = ET.fromstring(self._zf.read(ncx_path))
                base = posixpath.dirname(ncx_path)
                entries = []

                def walk_np(parent: ET.Element, level: int) -> None:
                    for ch in parent:
                        lt = _local(ch.tag)
                        if lt == "navmap":
                            walk_np(ch, 1)
                        elif lt == "navpoint":
                            lbl = ""
                            src = ""
                            for sub in ch:
                                st = _local(sub.tag)
                                if st == "navlabel":
                                    for t in sub.iter():
                                        if _local(t.tag) == "text" and t.text:
                                            lbl = _norm_ws(t.text)
                                            break
                                elif st == "content":
                                    src = sub.attrib.get("src", "")
                            if lbl and src:
                                zp, frag = _resolve_zip_path(base, src)
                                if zp:
                                    entries.append(TocEntry(level=level, title=lbl, doc_path=zp, fragment=frag))
                            walk_np(ch, level + 1)

                walk_np(root, 1)
                if entries:
                    return entries
            except Exception:
                pass
        return []

    def _sheet_for_doc(self, doc_path: str, soup: BeautifulSoup) -> CssStylesheet:
        doc_dir = posixpath.dirname(doc_path)
        css_paths: list[str] = []
        for link in soup.find_all("link"):
            rel = " ".join(link.get("rel") or []).lower()
            href = str(link.get("href") or "").strip()
            if href and ("stylesheet" in rel or href.lower().endswith(".css")):
                zp, _ = _resolve_zip_path(doc_dir, href)
                if zp in self._names and zp not in css_paths:
                    css_paths.append(zp)

        inline_styles = [st.get_text() for st in soup.find_all("style") if st.get_text()]
        cache_key = "|".join(css_paths)
        if not inline_styles and cache_key in self._css_cache:
            return self._css_cache[cache_key]

        sheet = CssStylesheet()
        if css_paths:
            for cp in css_paths:
                try:
                    sheet.add_css(self._zf.read(cp).decode("utf-8", errors="replace"))
                except Exception:
                    pass
        else:
            # Fallback to any CSS in the EPUB manifest
            if self._global_css is None:
                gs = CssStylesheet()
                for item in self._opf["manifest"].values():
                    if ("css" in item["media_type"] or item["path"].lower().endswith(".css")) and item["path"] in self._names:
                        try:
                            gs.add_css(self._zf.read(item["path"]).decode("utf-8", errors="replace"))
                        except Exception:
                            pass
                self._global_css = gs
            if not inline_styles:
                return self._global_css
            sheet = CssStylesheet()
            for item in self._opf["manifest"].values():
                if ("css" in item["media_type"] or item["path"].lower().endswith(".css")) and item["path"] in self._names:
                    try:
                        sheet.add_css(self._zf.read(item["path"]).decode("utf-8", errors="replace"))
                    except Exception:
                        pass

        for st in inline_styles:
            sheet.add_css(st)

        if not inline_styles:
            self._css_cache[cache_key] = sheet
        return sheet

    def _image_dimensions(self, zip_path: str) -> tuple[int, int]:
        if not zip_path or zip_path not in self._names:
            return (0, 0)
        try:
            from PIL import Image

            with Image.open(io.BytesIO(self._zf.read(zip_path))) as img:
                return img.size
        except Exception:
            return (0, 0)

    def extract_chapter_blocks(self, doc_path: str) -> tuple[list[RichBlock], list[str], CssStylesheet]:
        """Extract rich blocks, document-level anchor IDs, and computed CSS stylesheet for `doc_path`."""
        if doc_path not in self._names:
            return [], [], CssStylesheet()
        raw_html = self._zf.read(doc_path)
        soup = _parse_soup(raw_html)
        sheet = self._sheet_for_doc(doc_path, soup)

        for dead in soup(["script", "style", "head", "noscript"]):
            dead.decompose()
        body = soup.body or soup
        doc_dir = posixpath.dirname(doc_path)

        doc_ids: list[str] = []
        if isinstance(body, Tag):
            for k in ("id", "xml:id"):
                v = str(body.get(k) or "").strip()
                if v and v not in doc_ids:
                    doc_ids.append(v)

        blocks: list[RichBlock] = []
        pending_ids: list[str] = []

        def take_ids(tag: Tag) -> list[str]:
            nonlocal pending_ids
            ids = list(pending_ids)
            pending_ids = []
            for i in _collect_ids(tag):
                if i not in ids:
                    ids.append(i)
            return ids

        def is_hidden(tag: Tag) -> bool:
            css = sheet.compute(tag)
            return css.get("display", "").strip().lower() == "none"

        def inspect_img(img_tag: Tag, explicit_caption: str = "", cap_node: Tag | None = None) -> RichBlock | None:
            src = (img_tag.get("src") or img_tag.get("xlink:href") or "").strip()
            alt = _norm_ws(img_tag.get("alt") or "")
            img_zip, _ = _resolve_zip_path(doc_dir, src) if src else ("", "")
            if img_zip and self.cover_image_path and img_zip == self.cover_image_path:
                return None
            # A described picture ("a bar across the cove", "line chart of…") is content, not ornament
            hint = posixpath.basename(img_zip or src) + (" " + alt if len(alt.split()) == 1 else "")
            if _DECORATIVE_NAME_RE.search(hint) and not explicit_caption:
                # Check if it's a decorative divider/ornament image
                if re.search(r"(?:ornament|divider|flourish|dingbat|star|bar|line)", hint, re.I):
                    return RichBlock(
                        kind="break",
                        node=None,
                        match_text="",
                        ids=take_ids(img_tag),
                        is_visual_only=True,
                        is_ornament=True,
                    )
                return None
            if _FILENAME_ALT_RE.match(alt):
                alt = ""
            if img_zip and img_zip in self._names:
                w, h = self._image_dimensions(img_zip)
                if (w and h) and (w < 120 or h < 120) and not explicit_caption:
                    if w > h * 2 and h <= 60:
                        return RichBlock(
                            kind="break",
                            node=None,
                            match_text="",
                            ids=take_ids(img_tag),
                            is_visual_only=True,
                            is_ornament=True,
                        )
                    return None
            elif not explicit_caption and not alt:
                return None
            cap = _norm_ws(explicit_caption)
            mtxt = f"[Figure] {cap}" if cap else (f"[Figure] {alt}" if alt else "[Figure]")
            return RichBlock(
                kind="figure",
                node=img_tag,
                match_text=mtxt,
                ids=take_ids(img_tag),
                figure_zip_path=img_zip,
                figure_alt=alt,
                figure_caption=cap,
                figure_caption_node=cap_node,
            )

        def parse_table(tbl_tag: Tag) -> TableData:
            cap_tag = tbl_tag.find("caption")
            cap_text = clean_block_text(cap_tag) if cap_tag else ""
            header_rows: list[list[TableCellData]] = []
            body_rows: list[list[TableCellData]] = []
            max_cols = 1

            thead = tbl_tag.find("thead")
            all_trs = tbl_tag.find_all("tr")
            for idx, tr in enumerate(all_trs):
                cells: list[TableCellData] = []
                in_thead = thead is not None and tr.find_parent("thead") is thead
                col_sum = 0
                raw_cells = tr.find_all(["th", "td"], recursive=False)
                if not raw_cells:
                    raw_cells = tr.find_all(["th", "td"])
                for c in raw_cells:
                    try:
                        cs = max(1, int(c.get("colspan") or 1))
                    except (TypeError, ValueError):
                        cs = 1
                    try:
                        rs = max(1, int(c.get("rowspan") or 1))
                    except (TypeError, ValueError):
                        rs = 1
                    ccss = sheet.compute(c)
                    calign = (ccss.get("text-align") or str(c.get("align") or "")).strip().lower()
                    if calign not in ("left", "center", "right", "justify"):
                        calign = "left"
                    cells.append(TableCellData(
                        node=c,
                        is_header=(c.name == "th" or in_thead),
                        colspan=cs,
                        rowspan=rs,
                        align=calign,
                    ))
                    col_sum += cs
                if not cells:
                    continue
                max_cols = max(max_cols, col_sum)
                # Also promote row 0 to header if multi-column and all cells have a bottom border rule or bold styling
                row0_styled_hdr = False
                if idx == 0 and col_sum >= 2 and not header_rows and len(all_trs) >= 2:
                    all_bordered = all(
                        _css_has_visible_border(sheet.compute(c.node), ("border-bottom",))
                        or any("tbl" in cl.lower() or "head" in cl.lower() for cl in (c.node.get("class") or []))
                        for c in cells
                    )
                    if all_bordered:
                        row0_styled_hdr = True
                if in_thead or (idx == 0 and (all(c.is_header for c in cells) or row0_styled_hdr) and not header_rows):
                    for c in cells:
                        c.is_header = True
                    header_rows.append(cells)
                else:
                    body_rows.append(cells)

            return TableData(
                caption_node=cap_tag,
                caption_text=cap_text,
                header_rows=header_rows,
                body_rows=body_rows,
                col_count=max_cols,
            )

        def classify_block(
            tag: Tag,
            base_kind: str,
            ctx: dict[str, Any],
            match_text: str,
        ) -> RichBlock:
            tname = (tag.name or "").lower()
            cls_str = " ".join(tag.get("class") or [])
            anc_cls = ctx.get("anc_classes", "")
            full_cls = f"{anc_cls} {cls_str}".strip()
            css = sheet.compute(tag)
            epub_type = str(tag.get("epub:type") or tag.get("type") or "").lower()
            role = str(tag.get("role") or "").lower()

            # Text alignment
            align = (css.get("text-align") or str(tag.get("align") or "")).strip().lower()
            if align not in ("left", "center", "right", "justify"):
                align = ctx.get("align")

            # Text indent
            ti_raw = css.get("text-indent")
            ti_em = _css_len_em(ti_raw) if ti_raw is not None else None
            no_indent = False
            hanging_indent = False
            if ti_em is not None:
                if ti_em < -0.25:
                    hanging_indent = True
                    no_indent = True
                elif ti_em <= 0.05:
                    no_indent = True
            if _CLS_NO_INDENT_RE.search(cls_str):
                no_indent = True

            # Margins for blockquote / space detection
            mt, mr, mb, ml = _parse_margin_shorthand(css.get("margin", ""))
            if "margin-top" in css:
                mt = _css_len_em(css["margin-top"])
            if "margin-left" in css:
                ml = _css_len_em(css["margin-left"])
            if "margin-right" in css:
                mr = _css_len_em(css["margin-right"])
            extra_top = bool(
                (mt is not None and mt >= 0.85)
                or _CLS_TABLE_CAP_RE.search(cls_str)
                or _CLS_TABLE_SRC_RE.search(cls_str)
            )
            if _CLS_TABLE_CAP_RE.search(cls_str) or _CLS_TABLE_SRC_RE.search(cls_str):
                no_indent = True

            # Font styles on block itself
            fstyle = (css.get("font-style") or "").lower()
            fweight = (css.get("font-weight") or "").lower()
            fvar = (css.get("font-variant") or "").lower()
            fsize = (css.get("font-size") or "").lower()
            is_italic = ("italic" in fstyle or "oblique" in fstyle)
            is_bold = ("bold" in fweight or fweight in ("600", "700", "800", "900"))
            is_sc = ("small-caps" in fvar) or bool(_CLS_SMALLCAPS_RE.search(cls_str))
            is_small = False
            if fsize in ("x-small", "xx-small", "small", "smaller"):
                is_small = True
            else:
                fs_em = _css_len_em(fsize)
                if fs_em is not None and 0.1 < fs_em < 0.92:
                    is_small = True

            in_box = bool(
                ctx.get("in_box")
                or _CLS_BOX_RE.search(cls_str)
                or _css_has_visible_border(css, ("border", "border-top"))
            )
            is_fn = bool(
                ctx.get("in_footnote")
                or _CLS_FOOTNOTE_RE.search(cls_str)
                or "footnote" in epub_type
                or "endnote" in epub_type
                or role in ("doc-footnote", "doc-endnote")
            )

            kind = base_kind
            h_level = 2
            h_role = ""
            is_orn = False
            orn_txt = ""

            if base_kind == "heading":
                try:
                    h_level = int(tname[1])
                except (ValueError, IndexError):
                    h_level = 2
                if re.search(r"part[-_]?num", cls_str, re.I):
                    h_level = 2
                    h_role = "part_number"
                elif re.search(r"part[-_]?title", cls_str, re.I):
                    h_level = 1
                    h_role = "part_title"
                elif _CLS_CHAPTER_NUM_RE.search(cls_str):
                    h_level = 2
                    h_role = "chapter_number"
                elif _CLS_CHAPTER_TITLE_RE.search(cls_str):
                    h_level = 1
                    h_role = "chapter_title"
                elif re.search(r"sub[-_]?title", cls_str, re.I):
                    h_level = 3
                    h_role = "subtitle"
                elif _CLS_SUBHEAD_RE.search(cls_str):
                    h_level = max(h_level, 3)
            elif base_kind == "paragraph" and any(_CLS_HEADING_P_RE.search(c) for c in (tag.get("class") or [])) and len(match_text) <= 220:
                kind = "heading"
                no_indent = True
                if re.search(r"part[-_]?num", cls_str, re.I):
                    h_level = 2
                    h_role = "part_number"
                elif re.search(r"part[-_]?title", cls_str, re.I):
                    h_level = 1
                    h_role = "part_title"
                elif _CLS_CHAPTER_NUM_RE.search(cls_str):
                    h_level = 2
                    h_role = "chapter_number"
                elif _CLS_CHAPTER_TITLE_RE.search(cls_str):
                    h_level = 1
                    h_role = "chapter_title"
                elif re.search(r"sub[-_]?title", cls_str, re.I):
                    h_level = 3
                    h_role = "subtitle"
                elif re.search(r"(?:head[-_]?c|sub[-_]?head)", cls_str, re.I):
                    h_level = 4
                elif re.search(r"(?:head[-_]?b)", cls_str, re.I):
                    h_level = 3
                elif re.search(r"(?:head[-_]?a|box[-_]?title|sidebar[-_]?head|endnotes?[-_]?head)", cls_str, re.I):
                    h_level = 3
                else:
                    h_level = 2
            elif base_kind == "pre":
                kind = "code"
                no_indent = True
            elif _ORNAMENT_TEXT_RE.match(match_text) or (_CLS_BREAK_RE.search(cls_str) and len(match_text) <= 20):
                kind = "break"
                is_orn = True
                orn_txt = match_text
                no_indent = True
            elif _CLS_ATTRIBUTION_RE.search(cls_str) or (
                align == "right" and len(match_text) <= 120 and (ctx.get("in_epigraph") or ctx.get("in_blockquote") or match_text.startswith(("—", "–", "-")))
            ):
                kind = "epigraph_source"
                no_indent = True
                align = "right"
            elif ctx.get("in_epigraph") or _CLS_EPIGRAPH_RE.search(cls_str):
                kind = "epigraph"
                no_indent = True
            elif ctx.get("in_verse") or _CLS_VERSE_RE.search(cls_str):
                kind = "verse"
                no_indent = True
            elif base_kind == "blockquote" or ctx.get("in_blockquote") or _CLS_QUOTE_RE.search(cls_str):
                kind = "blockquote"
                no_indent = True
            elif base_kind == "list_item":
                kind = "list_item"
                no_indent = True
            elif _CLS_BULLET_RE.search(cls_str) and not in_box:
                kind = "list_item"
                no_indent = True
            elif (
                base_kind == "paragraph"
                and not is_fn
                and not in_box
                and ml is not None
                and mr is not None
                and ml >= 1.5
                and mr >= 1.2
                and not hanging_indent
            ):
                kind = "blockquote"
                no_indent = True

            # List marker resolution
            list_stack = ctx.get("list_stack") or []
            l_ordered = False
            l_marker = "•"
            l_depth = max(0, len(list_stack) - 1)
            if kind == "list_item" and list_stack:
                lkind, lstyle, lnum, first_in_li = list_stack[-1]
                l_ordered = (lkind == "ol")
                if not first_in_li:
                    l_marker = ""
                elif l_ordered:
                    l_marker = _format_list_marker(lstyle, lnum)
                else:
                    l_marker = "" if lstyle == "none" else ("–" if l_depth > 0 else "•")
            elif kind == "list_item" and _CLS_BULLET_RE.search(cls_str):
                # Publisher CSS bullet paragraph that already begins with a bullet glyph?
                if match_text.startswith(("•", "–", "-", "▪", "◦", "*")):
                    l_marker = ""

            return RichBlock(
                kind=kind,
                node=tag,
                match_text=match_text,
                ids=take_ids(tag),
                heading_level=h_level,
                heading_role=h_role,
                align=align,
                no_indent=no_indent,
                hanging_indent=hanging_indent,
                is_italic_block=is_italic,
                is_bold_block=is_bold,
                is_small_caps_block=is_sc,
                is_small_text=is_small,
                in_box=in_box,
                is_footnote=is_fn,
                is_ornament=is_orn,
                ornament_text=orn_txt,
                extra_top_space=extra_top,
                list_ordered=l_ordered,
                list_marker=l_marker,
                list_depth=l_depth,
                css_classes=full_cls,
            )

        def walk(node: Tag, ctx: dict[str, Any]) -> None:
            nonlocal pending_ids
            _wrap_loose_text(node)
            for child in node.children:
                if isinstance(child, NavigableString):
                    continue
                if not isinstance(child, Tag):
                    continue
                name = (child.name or "").lower()
                if name in ("script", "style", "svg"):
                    # Keep SVG cover check skipped, harvest any IDs inside hidden wrappers
                    continue
                if is_hidden(child):
                    for aid in _collect_ids(child):
                        if aid not in pending_ids:
                            pending_ids.append(aid)
                    continue
                # Standalone empty anchor `<a id="..."/>` between blocks
                if name == "a" and not _norm_ws(child.get_text("", strip=False)) and not child.find("img"):
                    for aid in _collect_ids(child):
                        if aid not in pending_ids:
                            pending_ids.append(aid)
                    continue
                if name == "hr":
                    blocks.append(RichBlock(
                        kind="break",
                        node=None,
                        match_text="",
                        ids=take_ids(child),
                        is_visual_only=True,
                        is_ornament=True,
                    ))
                    continue
                if name == "figure":
                    cap_tag = child.find("figcaption")
                    cap_text = clean_block_text(cap_tag) if cap_tag else ""
                    img = child.find("img")
                    fig = inspect_img(img, cap_text, cap_tag) if img else None
                    if fig:
                        for aid in _collect_ids(child):
                            if aid not in fig.ids:
                                fig.ids.append(aid)
                        for im in child.find_all("img")[1:]:
                            more = inspect_img(im, cap_text or "figure")
                            if more and more.figure_zip_path:
                                fig.figure_more_paths.append(more.figure_zip_path)
                        blocks.append(fig)
                    elif cap_text:
                        blocks.append(classify_block(cap_tag or child, "paragraph", ctx, cap_text))
                    continue
                if name == "table":
                    tdata = parse_table(child)
                    if tdata.header_rows or tdata.body_rows:
                        n_rows = len(tdata.body_rows)
                        row_word = "row" if n_rows == 1 else "rows"
                        mtxt = f"[Table] {tdata.caption_text}" if tdata.caption_text else f"[Table · {n_rows} {row_word}]"
                        blocks.append(RichBlock(
                            kind="table",
                            node=child,
                            match_text=mtxt,
                            ids=take_ids(child),
                            table_data=tdata,
                            no_indent=True,
                        ))
                    continue
                if name == "img":
                    fig = inspect_img(child)
                    if fig:
                        blocks.append(fig)
                    continue
                if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
                    txt = clean_block_text(child)
                    if txt:
                        blocks.append(classify_block(child, "heading", ctx, txt))
                    else:
                        pending_ids.extend(i for i in _collect_ids(child) if i not in pending_ids)
                    continue
                if name in ("ul", "ol"):
                    ccss = sheet.compute(child)
                    lstyle = (ccss.get("list-style-type") or "").strip().lower()
                    if not lstyle:
                        lstyle = "decimal" if name == "ol" else "disc"
                    try:
                        counter = int(child.get("start") or 1)
                    except (TypeError, ValueError):
                        counter = 1
                    for li in child.children:
                        if not isinstance(li, Tag):
                            continue
                        if (li.name or "").lower() == "li":
                            try:
                                if li.get("value") is not None:
                                    counter = int(li["value"])
                            except (TypeError, ValueError):
                                pass
                            sub_ctx = dict(ctx)
                            sub_ctx["list_stack"] = list(ctx.get("list_stack") or []) + [(name, lstyle, counter, True)]
                            if li.find(["p", "figure", "table", "ul", "ol"]):
                                # Capture li's own IDs before descending
                                for aid in (li.get("id"), li.get("xml:id")):
                                    s = str(aid or "").strip()
                                    if s and s not in pending_ids:
                                        pending_ids.append(s)
                                # Walk li children; mark first emitted block with marker, subsequent blocks in same li without marker
                                before_len = len(blocks)
                                walk(li, sub_ctx)
                                if len(blocks) > before_len + 1:
                                    for b_after in blocks[before_len + 1:]:
                                        if b_after.kind == "list_item" and b_after.list_depth == len(sub_ctx["list_stack"]) - 1:
                                            b_after.list_marker = ""
                            else:
                                txt = clean_block_text(li)
                                if txt:
                                    blocks.append(classify_block(li, "list_item", sub_ctx, txt))
                                else:
                                    pending_ids.extend(i for i in _collect_ids(li) if i not in pending_ids)
                            counter += 1
                        else:
                            walk(li, ctx)
                    continue
                if name in ("p", "blockquote", "li", "pre"):
                    if name == "blockquote" and child.find(["p", "figure", "table", "ul", "ol"]):
                        sub_ctx = dict(ctx)
                        sub_ctx["in_blockquote"] = True
                        sub_ctx["anc_classes"] = (ctx.get("anc_classes", "") + " " + " ".join(child.get("class") or [])).strip()
                        for aid in (child.get("id"), child.get("xml:id")):
                            s = str(aid or "").strip()
                            if s and s not in pending_ids:
                                pending_ids.append(s)
                        walk(child, sub_ctx)
                        continue
                    if name == "li" and child.find(["p", "figure", "table", "ul", "ol"]):
                        walk(child, ctx)
                        continue
                    imgs = child.find_all("img")
                    txt = clean_block_text(child)
                    cls_str = " ".join(child.get("class") or [])
                    if not txt and not imgs:
                        p_css = sheet.compute(child)
                        has_rule = (
                            name == "p"
                            and (
                                _css_has_visible_border(p_css, ("border-top", "border-bottom"))
                                or re.search(r"(?:^|[-_])(?:line|rule|fn[-_]?line)(?:$|[-_0-9])", cls_str, re.I)
                            )
                        )
                        # Empty/nbsp `<p class="spaceBreak">` or footnote divider `<p class="line"/>` -> visual break!
                        if has_rule:
                            blocks.append(RichBlock(
                                kind="break",
                                node=None,
                                match_text="",
                                ids=take_ids(child),
                                is_visual_only=True,
                                is_ornament=False,
                                ornament_text="rule",
                            ))
                        elif _CLS_BREAK_RE.search(cls_str) or ("\xa0" in child.get_text("", strip=False) and name == "p"):
                            blocks.append(RichBlock(
                                kind="break",
                                node=None,
                                match_text="",
                                ids=take_ids(child),
                                is_visual_only=True,
                                is_ornament=False,
                            ))
                        else:
                            pending_ids.extend(i for i in _collect_ids(child) if i not in pending_ids)
                        continue
                    if imgs and not txt:
                        for im in imgs:
                            fig = inspect_img(im)
                            if fig:
                                for aid in _collect_ids(child):
                                    if aid not in fig.ids:
                                        fig.ids.append(aid)
                                blocks.append(fig)
                        continue
                    if txt:
                        bkind = "blockquote" if name == "blockquote" else ("list_item" if name == "li" else ("pre" if name == "pre" else "paragraph"))
                        blocks.append(classify_block(child, bkind, ctx, txt))
                    if imgs and txt:
                        for im in imgs:
                            fig = inspect_img(im, txt if _FIGURE_CAPTION_RE.match(txt) else "")
                            if fig:
                                blocks.append(fig)
                    continue

                # Generic container (div, section, article, aside, center, dl, etc.)
                cls_str = " ".join(child.get("class") or [])
                ccss = sheet.compute(child)
                sub_ctx = dict(ctx)
                sub_ctx["anc_classes"] = (ctx.get("anc_classes", "") + " " + cls_str).strip()
                if _CLS_EPIGRAPH_RE.search(cls_str):
                    sub_ctx["in_epigraph"] = True
                if _CLS_QUOTE_RE.search(cls_str):
                    sub_ctx["in_blockquote"] = True
                if _CLS_BOX_RE.search(cls_str) or _css_has_visible_border(ccss, ("border", "border-top")):
                    sub_ctx["in_box"] = True
                if _CLS_VERSE_RE.search(cls_str):
                    sub_ctx["in_verse"] = True
                if _CLS_FOOTNOTE_RE.search(cls_str):
                    sub_ctx["in_footnote"] = True
                calign = (ccss.get("text-align") or str(child.get("align") or "")).strip().lower()
                if name == "center":
                    calign = "center"
                if calign in ("left", "center", "right", "justify"):
                    sub_ctx["align"] = calign

                has_block_desc = child.find(list(_BLOCK_TAGS | {"img", "ul", "ol"})) is not None
                if has_block_desc:
                    for aid in (child.get("id"), child.get("xml:id")):
                        s = str(aid or "").strip()
                        if s and s not in pending_ids:
                            pending_ids.append(s)
                    walk(child, sub_ctx)
                else:
                    txt = clean_block_text(child)
                    if txt:
                        blocks.append(classify_block(child, "paragraph", sub_ctx, txt))
                    else:
                        pending_ids.extend(i for i in _collect_ids(child) if i not in pending_ids)

        if isinstance(body, Tag):
            walk(body, {})

        # Attach trailing pending IDs to last block or doc_ids
        if pending_ids:
            if blocks:
                for aid in pending_ids:
                    if aid not in blocks[-1].ids:
                        blocks[-1].ids.append(aid)
            else:
                for aid in pending_ids:
                    if aid not in doc_ids:
                        doc_ids.append(aid)

        # Merge standalone "Figure X..." caption paragraph onto preceding figure
        merged: list[RichBlock] = []
        for blk in blocks:
            if (
                blk.kind == "paragraph"
                and merged
                and merged[-1].kind == "figure"
                and not merged[-1].figure_caption
                and _FIGURE_CAPTION_RE.match(blk.match_text)
            ):
                merged[-1].figure_caption = blk.match_text
                merged[-1].figure_caption_node = blk.node
                merged[-1].match_text = f"[Figure] {blk.match_text}"
                for aid in blk.ids:
                    if aid not in merged[-1].ids:
                        merged[-1].ids.append(aid)
                continue
            merged.append(blk)

        return merged, doc_ids, sheet


_ABBREV_RE = re.compile(
    r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|e\.g|i\.e|Fig|No|Vol|Ch|pp|Inc|Ltd|Co|U\.S|U\.K))\.$",
    re.IGNORECASE,
)
_SENT_SPLIT_RE = re.compile(r'(?<=[.!?…])(?:["”’\)\]]*)(?=\s+(?:["“‘\(\[]*[A-Z0-9]))')


def split_sentences(text: str) -> list[str]:
    """Split a paragraph into clean, deterministic sentences."""
    cleaned = _norm_ws(text)
    if not cleaned:
        return []
    parts = _SENT_SPLIT_RE.split(cleaned)
    out: list[str] = []
    for part in parts:
        p = part.strip()
        if not p:
            continue
        if out and (_ABBREV_RE.search(out[-1]) or len(out[-1]) <= 3):
            out[-1] = f"{out[-1]} {p}"
        else:
            out.append(p)
    return out or [cleaned]


def _stable_id(prefix: str, idx: int, text: str, width: int) -> str:
    h = hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:6]
    return f"{prefix}{idx:0{width}d}_{h}"


def build_epub_anchor_map(epub_path: Path) -> dict[str, Any]:
    """Build a standalone chapter/paragraph/sentence anchor map directly from an EPUB archive.

    Used whenever an EPUB is typeset without a caller-supplied anchor map so the
    reMarkable plugin produces identical book typography and exact page->paragraph maps
    completely on its own.
    """
    with EpubRichSource(epub_path) as src:
        meta = dict(src.metadata)
        toc_by_doc: dict[str, str] = {}
        for entry in src.toc_entries:
            if entry.doc_path and entry.doc_path not in toc_by_doc and entry.title:
                toc_by_doc[entry.doc_path] = entry.title

        chapters: list[dict[str, Any]] = []
        paragraphs: list[dict[str, Any]] = []
        p_idx = 0
        s_idx = 0

        for doc_path in src.spine_doc_paths():
            rich_blocks, _doc_ids, _sheet = src.extract_chapter_blocks(doc_path)
            non_vis = [b for b in rich_blocks if not b.is_visual_only and _norm_ws(b.match_text)]
            ch_title = toc_by_doc.get(doc_path, "")
            if not ch_title:
                first_h = next((b.match_text for b in non_vis if b.kind == "heading"), "")
                ch_title = _norm_ws(first_h)[:120]
            if not ch_title:
                stem = posixpath.splitext(posixpath.basename(doc_path))[0].replace("_", " ").replace("-", " ").strip()
                ch_title = stem.title() if stem else f"Section {len(chapters) + 1}"

            ci = len(chapters)
            start_p = p_idx
            for blk in non_vis:
                txt = _norm_ws(blk.match_text)
                if not txt:
                    continue
                if blk.kind == "heading":
                    pkind = "heading"
                elif blk.kind in ("figure", "table"):
                    pkind = blk.kind
                elif blk.kind in ("blockquote", "epigraph"):
                    pkind = "quote"
                elif blk.kind == "list_item":
                    pkind = "list_item"
                else:
                    pkind = "paragraph"

                pid = _stable_id("p", p_idx, f"{ci}:{txt}", 5)
                sents_out: list[dict[str, Any]] = []
                if pkind in ("figure", "table"):
                    sents_out.append({
                        "id": _stable_id("s", s_idx, f"{pid}:{txt}", 6),
                        "index": s_idx,
                        "text": txt,
                    })
                    s_idx += 1
                else:
                    for stxt in split_sentences(txt):
                        sents_out.append({
                            "id": _stable_id("s", s_idx, f"{pid}:{stxt}", 6),
                            "index": s_idx,
                            "text": stxt,
                        })
                        s_idx += 1

                p_entry: dict[str, Any] = {
                    "id": pid,
                    "index": p_idx,
                    "chapter_index": ci,
                    "kind": pkind,
                    "text": txt,
                    "sentences": sents_out,
                }
                if pkind == "figure":
                    p_entry["figure"] = {
                        "caption": blk.figure_caption or "",
                        "alt": blk.figure_alt or "",
                    }
                elif pkind == "table" and blk.table_data is not None:
                    p_entry["table"] = {
                        "caption": blk.table_data.caption_text or "",
                        "rows": len(blk.table_data.body_rows),
                    }
                paragraphs.append(p_entry)
                p_idx += 1

            chapters.append({
                "index": ci,
                "title": ch_title,
                "doc_path": doc_path,
                "paragraph_count": p_idx - start_p,
            })

    return {
        "title": meta.get("title") or epub_path.stem,
        "subtitle": meta.get("subtitle") or "",
        "author": meta.get("author") or "",
        "language": meta.get("language") or "en",
        "chapters": chapters,
        "paragraphs": paragraphs,
    }
