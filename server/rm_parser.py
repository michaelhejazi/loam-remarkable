"""Parse reMarkable v6 `.rm` files via `rmscene`, cluster margin handwriting, and render PNGs."""
from __future__ import annotations

import hashlib
import io
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf
from PIL import Image, ImageDraw
import rmscene
from rmscene import scene_items as si
from rmscene.text import TextDocument

from config import DEVICE_SPECS, spec_for_model

# Xochitl v3 places PDF pages in `.rm` scene space at 227 DPI (`227/72` units per PDF pt),
# horizontally centered at `x = 0` (`pdf_x = pdf_w / 2`) and top-aligned at `y = 0`.
RM_PDF_DPI = 227.0
RM_UNITS_PER_PT = RM_PDF_DPI / 72.0

# Paper Pro / firmware 3.14+ exact RGBA highlight colors observed in rmscene fixtures
_EXACT_RGBA_COLORS: dict[tuple[int, int, int], str] = {
    (255, 237, 117): "yellow",
    (190, 234, 254): "blue",
    (242, 158, 255): "pink",
    (255, 195, 140): "orange",
    (172, 255, 133): "green",
    (199, 199, 198): "gray",
    (255, 213, 79): "yellow",
    (169, 250, 92): "green",
    (255, 173, 210): "pink",
}

_PEN_COLOR_NAMES: dict[int, str] = {
    int(si.PenColor.BLACK): "black",
    int(si.PenColor.GRAY): "gray",
    int(si.PenColor.WHITE): "white",
    int(si.PenColor.YELLOW): "yellow",
    int(si.PenColor.GREEN): "green",
    int(si.PenColor.PINK): "pink",
    int(si.PenColor.BLUE): "blue",
    int(si.PenColor.RED): "red",
    int(si.PenColor.GRAY_OVERLAP): "gray",
    int(si.PenColor.HIGHLIGHT): "yellow",
    int(si.PenColor.GREEN_2): "green",
    int(si.PenColor.CYAN): "cyan",
    int(si.PenColor.MAGENTA): "magenta",
    int(si.PenColor.YELLOW_2): "yellow",
}

_PEN_DRAW_RGB: dict[int, tuple[int, int, int]] = {
    int(si.PenColor.BLACK): (24, 24, 28),
    int(si.PenColor.GRAY): (118, 118, 124),
    int(si.PenColor.WHITE): (255, 255, 255),
    int(si.PenColor.YELLOW): (216, 178, 30),
    int(si.PenColor.GREEN): (34, 128, 72),
    int(si.PenColor.PINK): (208, 76, 156),
    int(si.PenColor.BLUE): (34, 92, 194),
    int(si.PenColor.RED): (194, 48, 48),
    int(si.PenColor.GRAY_OVERLAP): (138, 138, 142),
    int(si.PenColor.HIGHLIGHT): (236, 204, 62),
    int(si.PenColor.GREEN_2): (34, 136, 86),
    int(si.PenColor.CYAN): (28, 148, 186),
    int(si.PenColor.MAGENTA): (176, 46, 146),
    int(si.PenColor.YELLOW_2): (224, 184, 34),
}


def classify_highlight_color(color: si.PenColor | int, color_rgba: tuple[int, int, int, int] | None) -> str:
    """Map an rmscene `PenColor` + optional `color_rgba` to a clean color name."""
    if color_rgba is not None and len(color_rgba) >= 3:
        r, g, b = int(color_rgba[0]), int(color_rgba[1]), int(color_rgba[2])
        if (r, g, b) in _EXACT_RGBA_COLORS:
            return _EXACT_RGBA_COLORS[(r, g, b)]
        # Nearest perceptual match among named highlight colors
        mx, mn = max(r, g, b), min(r, g, b)
        if mx - mn < 24:
            return "gray"
        # Compute hue in degrees [0, 360)
        d = mx - mn
        if mx == r:
            hue = (60 * ((g - b) / d)) % 360
        elif mx == g:
            hue = (60 * ((b - r) / d + 2)) % 360
        else:
            hue = (60 * ((r - g) / d + 4)) % 360
        if hue < 15 or hue >= 335:
            return "pink" if mn > 120 else "red"
        if hue < 42:
            return "orange"
        if hue < 72:
            return "yellow"
        if hue < 165:
            return "green"
        if hue < 200:
            return "cyan"
        if hue < 260:
            return "blue"
        return "pink"
    return _PEN_COLOR_NAMES.get(int(color), "yellow")


def infer_device_from_paper_size(paper_size: tuple[int, int] | None) -> str | None:
    if not paper_size or len(paper_size) != 2:
        return None
    w, h = int(paper_size[0]), int(paper_size[1])
    if (w, h) == (1620, 2160) or (h, w) == (1620, 2160):
        return "paper_pro"
    if (w, h) == (1404, 1872) or (h, w) == (1404, 1872):
        return "rm2"
    return None


@dataclass
class ExtractedHighlight:
    text: str
    color: str
    color_rgba: tuple[int, int, int, int] | None
    rects: list[tuple[float, float, float, float]]  # canvas pixel coords (x, y, w, h)
    y_frac: float
    content_hash: str
    raw_rects: list[tuple[float, float, float, float]] = field(default_factory=list)  # raw .rm coords (x centered at 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "color": self.color,
            "color_rgba": list(self.color_rgba) if self.color_rgba else None,
            "y_frac": round(self.y_frac, 4),
            "rects": [[round(v, 1) for v in r] for r in self.rects],
            "content_hash": self.content_hash,
        }


@dataclass
class StrokeItem:
    tool: int
    color: int
    color_rgba: tuple[int, int, int, int] | None
    thickness_scale: float
    points: list[tuple[float, float, float]]  # canvas pixel coords (x, y, width)
    bbox: tuple[float, float, float, float]   # (x0, y0, x1, y1) in canvas pixels
    is_highlighter: bool
    raw_points: list[tuple[float, float, float]] = field(default_factory=list)  # raw .rm coords (x centered at 0)


@dataclass
class StrokeGroup:
    group_index: int
    strokes: list[StrokeItem]
    bbox: tuple[float, float, float, float]   # (x0, y0, x1, y1) in canvas pixels
    x_frac: float
    y_frac: float
    region: str  # "margin" | "body" | "full_page"
    content_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_index": self.group_index,
            "stroke_count": len(self.strokes),
            "bbox": [round(v, 1) for v in self.bbox],
            "x_frac": round(self.x_frac, 4),
            "y_frac": round(self.y_frac, 4),
            "region": self.region,
            "content_hash": self.content_hash,
        }


@dataclass
class ParsedRmPage:
    canvas_width: int
    canvas_height: int
    detected_model: str | None
    highlights: list[ExtractedHighlight]
    writing_strokes: list[StrokeItem]
    highlighter_strokes: list[StrokeItem]
    stroke_groups: list[StrokeGroup]
    typed_text: str

    def to_summary(self) -> dict[str, Any]:
        return {
            "canvas_width": self.canvas_width,
            "canvas_height": self.canvas_height,
            "detected_model": self.detected_model,
            "highlight_count": len(self.highlights),
            "highlights": [h.to_dict() for h in self.highlights],
            "writing_stroke_count": len(self.writing_strokes),
            "highlighter_stroke_count": len(self.highlighter_strokes),
            "stroke_groups": [g.to_dict() for g in self.stroke_groups],
            "typed_text": self.typed_text,
        }


def _extract_typed_text(root_text: si.Text | None) -> str:
    if root_text is None:
        return ""
    try:
        doc = TextDocument.from_scene_item(root_text)
        lines: list[str] = []
        for para in doc.contents:
            txt = str(para).strip()
            if not txt:
                continue
            style = getattr(para.style, "value", None)
            if style == si.ParagraphStyle.HEADING:
                lines.append(f"## {txt}")
            elif style in (si.ParagraphStyle.BULLET, si.ParagraphStyle.BULLET2):
                lines.append(f"- {txt}")
            elif style == si.ParagraphStyle.CHECKBOX:
                lines.append(f"- [ ] {txt}")
            elif style == si.ParagraphStyle.CHECKBOX_CHECKED:
                lines.append(f"- [x] {txt}")
            else:
                lines.append(txt)
        return "\n".join(lines).strip()
    except Exception:
        return ""


def _hash_strokes(strokes: list[StrokeItem]) -> str:
    h = hashlib.sha256()
    for s in strokes:
        h.update(f"{s.tool}:{s.color}:{len(s.points)}:".encode())
        for x, y, _w in s.points[:: max(1, len(s.points) // 16)]:
            h.update(f"{int(round(x))},{int(round(y))};".encode())
    return h.hexdigest()[:16]


def cluster_strokes(
    strokes: list[StrokeItem],
    *,
    canvas_width: int,
    canvas_height: int,
    margin_x_frac: float = 0.68,
) -> list[StrokeGroup]:
    """Group writing strokes spatially by position using bbox dilation connected components."""
    if not strokes:
        return []

    pad_x = canvas_width * 0.065
    pad_y = canvas_height * 0.042

    n = len(strokes)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    for i in range(n):
        ax0, ay0, ax1, ay1 = strokes[i].bbox
        for j in range(i + 1, n):
            bx0, by0, bx1, by1 = strokes[j].bbox
            if ax0 - pad_x <= bx1 and bx0 - pad_x <= ax1 and ay0 - pad_y <= by1 and by0 - pad_y <= ay1:
                union(i, j)

    buckets: dict[int, list[StrokeItem]] = {}
    for idx, s in enumerate(strokes):
        buckets.setdefault(find(idx), []).append(s)

    groups: list[StrokeGroup] = []
    for items in buckets.values():
        x0 = min(s.bbox[0] for s in items)
        y0 = min(s.bbox[1] for s in items)
        x1 = max(s.bbox[2] for s in items)
        y1 = max(s.bbox[3] for s in items)
        # Skip tiny accidental pen taps (< 8px both axes and 1 stroke)
        if len(items) == 1 and (x1 - x0) < 8 and (y1 - y0) < 8 and len(items[0].points) <= 3:
            continue
        cx_frac = max(0.0, min(1.0, ((x0 + x1) * 0.5) / max(1, canvas_width)))
        cy_frac = max(0.0, min(1.0, ((y0 + y1) * 0.5) / max(1, canvas_height)))
        region = "margin" if (cx_frac >= margin_x_frac or x0 / max(1, canvas_width) >= margin_x_frac - 0.04) else "body"
        groups.append(
            StrokeGroup(
                group_index=0,
                strokes=items,
                bbox=(x0, y0, x1, y1),
                x_frac=cx_frac,
                y_frac=cy_frac,
                region=region,
                content_hash=_hash_strokes(items),
            )
        )

    # Sort top-to-bottom, then left-to-right
    groups.sort(key=lambda g: (g.bbox[1], g.bbox[0]))
    for idx, g in enumerate(groups):
        g.group_index = idx
    return groups


def parse_rm_bytes(
    rm_bytes: bytes,
    *,
    device_model: str = "paper_pro",
    margin_x_frac: float | None = None,
    pdf_page_size_pt: tuple[float, float] | None = None,
) -> ParsedRmPage:
    """Parse a v6 `.rm` binary file into highlights, strokes, margin groups, and typed text."""
    spec = spec_for_model(device_model)
    canvas_w = spec.px_width
    canvas_h = spec.px_height
    detected_model: str | None = None

    raw_items: list[Any] = []
    root_text: si.Text | None = None

    try:
        tree = rmscene.read_tree(io.BytesIO(rm_bytes))
        if tree.scene_info is not None and getattr(tree.scene_info, "paper_size", None):
            ps = tree.scene_info.paper_size
            detected_model = infer_device_from_paper_size(ps)
            if isinstance(ps, tuple) and len(ps) == 2 and ps[0] > 0 and ps[1] > 0:
                canvas_w, canvas_h = int(ps[0]), int(ps[1])
        root_text = tree.root_text
        raw_items = list(tree.walk())
    except Exception:
        # Resilient fallback: scan blocks directly if tree assembly encounters an unknown CRDT block
        for blk in rmscene.read_blocks(io.BytesIO(rm_bytes)):
            if isinstance(blk, rmscene.SceneInfo) and getattr(blk, "paper_size", None):
                ps = blk.paper_size
                detected_model = infer_device_from_paper_size(ps)
                if isinstance(ps, tuple) and len(ps) == 2 and ps[0] > 0 and ps[1] > 0:
                    canvas_w, canvas_h = int(ps[0]), int(ps[1])
            elif isinstance(blk, rmscene.RootTextBlock):
                root_text = blk.value
            elif hasattr(blk, "item") and getattr(blk.item, "value", None) is not None:
                raw_items.append(blk.item.value)

    # On PDF pages, Xochitl writes legacy paper_size=(1404, 1872) even on Paper Pro,
    # while positioning all GlyphRange/Line coordinates in 227-DPI PDF scene space.
    if pdf_page_size_pt is not None and pdf_page_size_pt[0] > 0 and pdf_page_size_pt[1] > 0:
        canvas_w = max(1, int(round(float(pdf_page_size_pt[0]) * RM_UNITS_PER_PT)))
        canvas_h = max(1, int(round(float(pdf_page_size_pt[1]) * RM_UNITS_PER_PT)))
        if detected_model == "rm2":
            detected_model = None

    half_w = canvas_w / 2.0
    m_x_frac = margin_x_frac if margin_x_frac is not None else spec.margin_x_frac

    highlights: list[ExtractedHighlight] = []
    writing_strokes: list[StrokeItem] = []
    highlighter_strokes: list[StrokeItem] = []

    for item in raw_items:
        if isinstance(item, si.GlyphRange):
            clean_text = " ".join((item.text or "").replace("\xa0", " ").split())
            if not clean_text:
                continue
            color_name = classify_highlight_color(item.color, item.color_rgba)
            rects: list[tuple[float, float, float, float]] = []
            raw_rects: list[tuple[float, float, float, float]] = []
            for r in item.rectangles or []:
                rx, ry, rw, rh = float(r.x), float(r.y), float(r.w), float(r.h)
                raw_rects.append((rx, ry, rw, rh))
                rects.append((rx + half_w, ry, rw, rh))
            if rects:
                avg_y = sum(r[1] + r[3] * 0.5 for r in rects) / len(rects)
                y_frac = max(0.0, min(1.0, avg_y / max(1, canvas_h)))
            else:
                y_frac = 0.0
            chash = hashlib.sha256(f"{clean_text}|{color_name}|{round(y_frac, 2)}".encode("utf-8")).hexdigest()[:16]
            highlights.append(
                ExtractedHighlight(
                    text=clean_text,
                    color=color_name,
                    color_rgba=tuple(int(c) for c in item.color_rgba) if item.color_rgba else None,
                    rects=rects,
                    y_frac=y_frac,
                    content_hash=chash,
                    raw_rects=raw_rects,
                )
            )
        elif isinstance(item, si.Line):
            tool_val = int(item.tool)
            if tool_val in (int(si.Pen.ERASER), int(si.Pen.ERASER_AREA)):
                continue
            pts: list[tuple[float, float, float]] = []
            raw_pts: list[tuple[float, float, float]] = []
            for pt in item.points or []:
                rx = float(pt.x)
                ry = float(pt.y)
                pw = max(1.0, float(pt.width) * 0.25 * max(0.5, float(item.thickness_scale or 1.0)))
                raw_pts.append((rx, ry, pw))
                pts.append((rx + half_w, ry, pw))
            if not pts:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            is_hl = bool(si.Pen.is_highlighter(tool_val) or tool_val == int(si.Pen.SHADER))
            s_item = StrokeItem(
                tool=tool_val,
                color=int(item.color),
                color_rgba=tuple(int(c) for c in item.color_rgba) if item.color_rgba else None,
                thickness_scale=float(item.thickness_scale or 1.0),
                points=pts,
                bbox=(min(xs), min(ys), max(xs), max(ys)),
                is_highlighter=is_hl,
                raw_points=raw_pts,
            )
            if is_hl:
                highlighter_strokes.append(s_item)
            else:
                writing_strokes.append(s_item)

    highlights.sort(key=lambda h: (h.y_frac, h.text))
    groups = cluster_strokes(
        writing_strokes,
        canvas_width=canvas_w,
        canvas_height=canvas_h,
        margin_x_frac=m_x_frac,
    )
    typed_text = _extract_typed_text(root_text)

    return ParsedRmPage(
        canvas_width=canvas_w,
        canvas_height=canvas_h,
        detected_model=detected_model,
        highlights=highlights,
        writing_strokes=writing_strokes,
        highlighter_strokes=highlighter_strokes,
        stroke_groups=groups,
        typed_text=typed_text,
    )


# -------- PNG Rendering (stroke crops & full page composites) --------

def _stroke_rgb(s: StrokeItem) -> tuple[int, int, int]:
    if s.color_rgba and len(s.color_rgba) >= 3:
        return (int(s.color_rgba[0]), int(s.color_rgba[1]), int(s.color_rgba[2]))
    return _PEN_DRAW_RGB.get(s.color, (28, 30, 34))


def render_stroke_group_png(
    group: StrokeGroup,
    *,
    pad: int = 32,
    max_width: int = 900,
    bg_rgb: tuple[int, int, int] = (252, 250, 246),
) -> bytes:
    """Render a crisp 2x supersampled PNG crop of one handwritten margin note group."""
    x0, y0, x1, y1 = group.bbox
    raw_w = max(24.0, (x1 - x0) + pad * 2)
    raw_h = max(24.0, (y1 - y0) + pad * 2)
    scale = min(1.0, max_width / raw_w)
    ss = 2.0  # 2x supersampling for crisp ink antialiasing
    img_w = max(48, int(math.ceil(raw_w * scale * ss)))
    img_h = max(48, int(math.ceil(raw_h * scale * ss)))

    img = Image.new("RGB", (img_w, img_h), bg_rgb)
    draw = ImageDraw.Draw(img)
    ox = x0 - pad
    oy = y0 - pad
    mul = scale * ss

    for s in group.strokes:
        rgb = _stroke_rgb(s)
        pts = [((p[0] - ox) * mul, (p[1] - oy) * mul) for p in s.points]
        if len(pts) == 1:
            r = max(2.0, s.points[0][2] * 0.45 * mul)
            px, py = pts[0]
            draw.ellipse((px - r, py - r, px + r, py + r), fill=rgb)
        else:
            for i in range(len(pts) - 1):
                w = max(2, int(round(max(2.2, min(9.0, s.points[i][2] * 0.55)) * mul)))
                draw.line([pts[i], pts[i + 1]], fill=rgb, width=w, joint="curve")

    out_w = max(24, int(round(img_w / ss)))
    out_h = max(24, int(round(img_h / ss)))
    img = img.resize((out_w, out_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_page_png(
    parsed: ParsedRmPage | None,
    *,
    pdf_bytes: bytes | None = None,
    pdf_page_index: int | None = None,
    device_model: str = "paper_pro",
    target_width: int = 1100,
) -> bytes:
    """Render a full page PNG (optional PDF page background + highlights + strokes)."""
    spec = spec_for_model(device_model)
    cw = parsed.canvas_width if parsed else spec.px_width
    ch = parsed.canvas_height if parsed else spec.px_height
    pdf_w_pt: float | None = None
    pdf_zoom: float | None = None

    if pdf_bytes is not None and pdf_page_index is not None:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            if 0 <= pdf_page_index < len(doc):
                pg = doc[pdf_page_index]
                pdf_w_pt = max(1.0, float(pg.rect.width))
                pdf_zoom = target_width / pdf_w_pt
                pix = pg.get_pixmap(matrix=pymupdf.Matrix(pdf_zoom, pdf_zoom), alpha=False)
                base = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            else:
                out_h = int(round(target_width * (ch / max(1, cw))))
                base = Image.new("RGB", (target_width, out_h), (252, 250, 246))
        finally:
            doc.close()
    else:
        out_h = int(round(target_width * (ch / max(1, cw))))
        base = Image.new("RGB", (target_width, out_h), (252, 250, 246))

    if parsed is None:
        buf = io.BytesIO()
        base.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    if pdf_w_pt is not None and pdf_zoom is not None:
        # Exact Xochitl v3 PDF scene transform: 227 DPI centered at raw x = 0, top at y = 0
        rm_scale = pdf_zoom / RM_UNITS_PER_PT
        x_off = (pdf_w_pt * 0.5) * pdf_zoom
        use_pdf_transform = True
        sx = rm_scale
        sy = rm_scale
    else:
        use_pdf_transform = False
        rm_scale = 1.0
        x_off = 0.0
        sx = base.width / max(1, cw)
        sy = base.height / max(1, ch)

    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # 1. GlyphRange highlights (translucent)
    hl_rgb_map = {
        "yellow": (255, 232, 92, 92),
        "green": (122, 224, 134, 92),
        "pink": (244, 148, 212, 92),
        "blue": (146, 212, 252, 92),
        "orange": (255, 184, 118, 92),
        "gray": (184, 184, 184, 80),
        "cyan": (118, 222, 240, 92),
        "magenta": (228, 132, 216, 92),
    }
    half_cw = cw / 2.0
    for hl in parsed.highlights:
        rgba = hl_rgb_map.get(hl.color, (255, 232, 92, 92))
        if use_pdf_transform:
            rlist = hl.raw_rects or [(rx - half_cw, ry, rw, rh) for rx, ry, rw, rh in hl.rects]
            for rx, ry, rw, rh in rlist:
                x0 = x_off + rx * rm_scale
                y0 = ry * rm_scale
                x1 = x_off + (rx + rw) * rm_scale
                y1 = (ry + rh) * rm_scale
                odraw.rectangle([x0, y0, x1, y1], fill=rgba)
        else:
            for rx, ry, rw, rh in hl.rects:
                odraw.rectangle([rx * sx, ry * sy, (rx + rw) * sx, (ry + rh) * sy], fill=rgba)

    def _map_pts(stroke: StrokeItem) -> list[tuple[float, float]]:
        if use_pdf_transform:
            rpts = stroke.raw_points or [(p[0] - half_cw, p[1], p[2]) for p in stroke.points]
            return [(x_off + p[0] * rm_scale, p[1] * rm_scale) for p in rpts]
        return [(p[0] * sx, p[1] * sy) for p in stroke.points]

    # 2. Freehand highlighter strokes
    for s in parsed.highlighter_strokes:
        rgb = _stroke_rgb(s)
        rgba = (rgb[0], rgb[1], rgb[2], 78)
        pts = _map_pts(s)
        for i in range(len(pts) - 1):
            w = max(6, int(round(s.points[i][2] * 1.4 * sx)))
            odraw.line([pts[i], pts[i + 1]], fill=rgba, width=w)

    # 3. Writing ink strokes
    for s in parsed.writing_strokes:
        rgb = _stroke_rgb(s)
        rgba = (rgb[0], rgb[1], rgb[2], 245)
        pts = _map_pts(s)
        if len(pts) == 1:
            r = max(1.5, s.points[0][2] * 0.4 * sx)
            odraw.ellipse((pts[0][0] - r, pts[0][1] - r, pts[0][0] + r, pts[0][1] + r), fill=rgba)
        else:
            for i in range(len(pts) - 1):
                w = max(2, int(round(max(1.8, min(7.0, s.points[i][2] * 0.55)) * sx)))
                odraw.line([pts[i], pts[i + 1]], fill=rgba, width=w)

    composed = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
    buf = io.BytesIO()
    composed.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
