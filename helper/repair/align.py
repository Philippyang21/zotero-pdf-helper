"""Refine block-level OCR results (e.g. PaddleOCR-VL-1.8) into line/cell-level quads.

Pure Python + PyMuPDF (no numpy/PIL required). Leaves line-level results such as
PP-StructureV3 (overall_ocr_res) completely untouched.
"""
import math
import re
from functools import lru_cache
from html.parser import HTMLParser
import pymupdf as fitz

ALIGN_MODES = ('pixel', 'det', 'off')
_FONT = fitz.Font('cjk')
_MAX_RENDER_EDGE = 1600.0


@lru_cache(maxsize=16384)
def _char_width(ch):
    w = _FONT.text_length(ch, fontsize=1)
    return w if w > 0 else 0.5


def _text_width(text):
    return sum(_char_width(ch) for ch in text)


def _is_cjk_char(ch):
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
        or 0x3000 <= code <= 0x303F
        or 0xFF00 <= code <= 0xFFEF
        or 0x20000 <= code <= 0x2A6DF
    )


def _is_cjk_dominant(text):
    compact = ''.join(ch for ch in text if not ch.isspace())
    if not compact:
        return False
    if re.search(r'[A-Za-z]{4,}', compact):
        return False
    cjk_count = sum(1 for ch in compact if _is_cjk_char(ch) or ch in '，。、；：？！「」『』（）《》〈〉—…·')
    return (cjk_count / len(compact)) >= 0.7


def _bilerp(q, u, v):
    tl, tr, br, bl = q
    top_x = tl[0] + (tr[0] - tl[0]) * u
    top_y = tl[1] + (tr[1] - tl[1]) * u
    bot_x = bl[0] + (br[0] - bl[0]) * u
    bot_y = bl[1] + (br[1] - bl[1]) * u
    return [top_x + (bot_x - top_x) * v, top_y + (bot_y - top_y) * v]


def _subquad(q, u0, u1, v0, v1):
    u0 = max(0.0, min(1.0, u0))
    u1 = max(u0 + 1e-4, min(1.0, u1))
    v0 = max(0.0, min(1.0, v0))
    v1 = max(v0 + 1e-4, min(1.0, v1))
    return [
        _bilerp(q, u0, v0),
        _bilerp(q, u1, v0),
        _bilerp(q, u1, v1),
        _bilerp(q, u0, v1),
    ]


def _vertical_subquad(q, u0, u1, v0, v1):
    """Return a 4-point quad whose writing direction (TL->TR) runs top-to-bottom."""
    u0 = max(0.0, min(1.0, u0))
    u1 = max(u0 + 1e-4, min(1.0, u1))
    v0 = max(0.0, min(1.0, v0))
    v1 = max(v0 + 1e-4, min(1.0, v1))
    # Rotate +90 deg clockwise in screen space:
    # TL = top-right, TR = bottom-right, BR = bottom-left, BL = top-left
    return [
        _bilerp(q, u1, v0),
        _bilerp(q, u1, v1),
        _bilerp(q, u0, v1),
        _bilerp(q, u0, v0),
    ]


def _quad_bbox(q):
    xs = [p[0] for p in q]
    ys = [p[1] for p in q]
    return min(xs), min(ys), max(xs), max(ys)


def _quad_size(q):
    w = (math.dist(q[0], q[1]) + math.dist(q[3], q[2])) * 0.5
    h = (math.dist(q[0], q[3]) + math.dist(q[1], q[2])) * 0.5
    return max(w, 1e-3), max(h, 1e-3)


def _distribute_text(text, weights):
    """Split text across N lines proportionally to physical line lengths."""
    text = text.strip()
    n = len(weights)
    if n <= 1 or not text:
        return [text] if text else []
    if len(text) <= n:
        chars = [c for c in text if not c.isspace()]
        if not chars:
            return [text]
        out = []
        for idx in range(min(n, len(chars))):
            out.append(chars[idx])
        return out

    widths = [_char_width(ch) for ch in text]
    cum = [0.0]
    acc = 0.0
    for w in widths:
        acc += w
        cum.append(acc)
    total_w = acc
    if total_w <= 0:
        return [text]

    total_weight = sum(max(1e-3, float(w)) for w in weights)
    if total_weight <= 0:
        return [text]

    parts = []
    prev = 0
    acc_weight = 0.0
    length = len(text)
    for k in range(n - 1):
        acc_weight += max(1e-3, float(weights[k]))
        target = total_w * (acc_weight / total_weight)
        min_idx = prev + 1
        max_idx = length - (n - 1 - k)
        if min_idx >= max_idx:
            idx = min_idx
        else:
            # Binary search for closest cumulative width
            lo, hi = min_idx, max_idx
            while lo < hi:
                mid = (lo + hi) // 2
                if cum[mid] < target:
                    lo = mid + 1
                else:
                    hi = mid
            idx = lo
            if idx > min_idx and abs(cum[idx - 1] - target) <= abs(cum[idx] - target):
                idx -= 1
            # Avoid splitting an ASCII word mid-word when a space/punctuation is nearby
            if 0 < idx < length and text[idx - 1].isascii() and text[idx - 1].isalnum() and text[idx].isascii() and text[idx].isalnum():
                best = idx
                best_dist = 999
                window = min(8, max(2, (max_idx - min_idx) // 3))
                for cand in range(max(min_idx, idx - window), min(max_idx, idx + window) + 1):
                    if text[cand - 1].isspace() or not (text[cand - 1].isascii() and text[cand - 1].isalnum()):
                        d = abs(cand - idx)
                        if d < best_dist:
                            best_dist = d
                            best = cand
                    elif text[cand].isspace():
                        d = abs(cand - idx)
                        if d < best_dist:
                            best_dist = d
                            best = cand
                idx = best
        seg = text[prev:idx].strip()
        parts.append(seg)
        prev = idx
    parts.append(text[prev:].strip())
    return parts


def _estimate_line_count(text, w, h):
    total_w = _text_width(text)
    if total_w <= 0 or w <= 0 or h <= 0:
        return 1
    return max(1, int(round(math.sqrt(max(0.1, total_w * h / (w * 1.45))))))


def _geometric_split(text, q, w, h, vertical=False):
    """Fallback geometric line-wrap splitter when pixel ink projection is unusable."""
    text = text.strip()
    if not text:
        return []
    if vertical:
        n = _estimate_line_count(text, h, w)
        n = min(n, max(1, len(text)))
        if n <= 1:
            return [(text, _vertical_subquad(q, 0.0, 1.0, 0.0, 1.0))]
        weights = [1.0] * (n - 1) + [0.75]
        parts = _distribute_text(text, weights)
        max_w = max((_text_width(p) for p in parts[:-1]), default=_text_width(parts[0])) or 1.0
        out = []
        for idx, part in enumerate(parts):
            if not part:
                continue
            # Right-to-left columns
            col_right = 1.0 - idx / len(parts)
            col_left = 1.0 - (idx + 1) / len(parts)
            if idx == len(parts) - 1:
                v1 = min(1.0, max(0.15, _text_width(part) / max_w))
            else:
                v1 = 1.0
            out.append((part, _vertical_subquad(q, col_left, col_right, 0.0, v1)))
        return out

    n = _estimate_line_count(text, w, h)
    n = min(n, max(1, len(text)))
    if n <= 1:
        return [(text, q)]
    weights = [1.0] * (n - 1) + [0.75]
    parts = _distribute_text(text, weights)
    non_empty = [p for p in parts if p]
    if len(non_empty) <= 1:
        return [(text, q)]
    max_w = max((_text_width(p) for p in non_empty[:-1]), default=_text_width(non_empty[0])) or 1.0
    out = []
    for idx, part in enumerate(non_empty):
        v0 = idx / len(non_empty)
        v1 = (idx + 1) / len(non_empty)
        if idx == len(non_empty) - 1:
            u1 = min(1.0, max(0.15, _text_width(part) / max_w))
        else:
            u1 = 1.0
        out.append((part, _subquad(q, 0.0, u1, v0, v1)))
    return out


# Precomputed 64-bin quantization table for fast C-speed histogramming
_QUANT64_LUT = bytes(v >> 2 for v in range(256))


def _crop_gray_mask(samples, pm_w, pm_h, x0, y0, x1, y1):
    """Crop grayscale bytes and compute an adaptive ink mask (b'\\x01' = ink, b'\\x00' = bg)."""
    ix0 = max(0, min(pm_w - 1, int(math.floor(x0))))
    iy0 = max(0, min(pm_h - 1, int(math.floor(y0))))
    ix1 = max(ix0 + 1, min(pm_w, int(math.ceil(x1))))
    iy1 = max(iy0 + 1, min(pm_h, int(math.ceil(y1))))
    cw = ix1 - ix0
    ch = iy1 - iy0
    if cw < 4 or ch < 4:
        return None

    rows = [samples[y * pm_w + ix0 : y * pm_w + ix1] for y in range(iy0, iy1)]
    buf = b''.join(rows)
    total = cw * ch

    # Fast 64-bin histogram via C-level translate + count
    qbuf = buf.translate(_QUANT64_LUT)
    hist = [qbuf.count(b) for b in range(64)]
    non_zero = [i for i, c in enumerate(hist) if c]
    if not non_zero or (non_zero[-1] - non_zero[0]) < 5:
        return None  # Near-uniform brightness (blank or solid block)

    # Otsu threshold on 64 bins
    total_sum = sum(i * hist[i] for i in range(64))
    w_bg = 0
    sum_bg = 0.0
    max_var = -1.0
    best_bin = (non_zero[0] + non_zero[-1]) // 2
    for b in range(64):
        w_bg += hist[b]
        if w_bg == 0:
            continue
        w_fg = total - w_bg
        if w_fg == 0:
            break
        sum_bg += b * hist[b]
        m_bg = sum_bg / w_bg
        m_fg = (total_sum - sum_bg) / w_fg
        diff = m_bg - m_fg
        var = w_bg * w_fg * diff * diff
        if var > max_var:
            max_var = var
            best_bin = b

    # Estimate paper background mode (brightest major peak)
    bg_bin = max(range(32, 64), key=lambda i: hist[i]) if sum(hist[32:]) > total * 0.2 else non_zero[-1]
    thresh = (best_bin + 1) * 4
    bg_val = bg_bin * 4 + 2
    ink_min = non_zero[0] * 4
    thresh = min(thresh, max(ink_min + 12, bg_val - 18))
    thresh = max(1, min(254, int(thresh)))

    lut = bytes(1 if v < thresh else 0 for v in range(256))
    mask = buf.translate(lut)
    ink = mask.count(1)
    ink_ratio = ink / total
    if ink_ratio < 0.002 or ink_ratio > 0.65:
        return None
    return mask, cw, ch, ix0, iy0


def _extract_bands(profile, other_span):
    """Find contiguous ink bands from a 1D projection profile, merging split strokes and splitting merged lines."""
    length = len(profile)
    if length < 3:
        return []
    thresh = max(2, int(other_span * 0.004))
    raw = []
    in_band = False
    start = 0
    for i, val in enumerate(profile):
        if val >= thresh:
            if not in_band:
                start = i
                in_band = True
        else:
            if in_band:
                raw.append([start, i])
                in_band = False
    if in_band:
        raw.append([start, length])
    if not raw:
        return []

    # Drop isolated 1-pixel specks
    if len(raw) > 1:
        max_h = max(b[1] - b[0] for b in raw)
        if max_h >= 6:
            cleaned = []
            for idx, b in enumerate(raw):
                bh = b[1] - b[0]
                if bh == 1:
                    near_prev = idx > 0 and (b[0] - raw[idx - 1][1]) <= 3
                    near_next = idx + 1 < len(raw) and (raw[idx + 1][0] - b[1]) <= 3
                    if not (near_prev or near_next):
                        continue
                cleaned.append(b)
            if cleaned:
                raw = cleaned

    # Merge tiny intra-character splits (e.g. '二', '三', 'i', punctuation accents)
    heights = sorted(b[1] - b[0] for b in raw)
    est_h = heights[len(heights) * 2 // 3]  # robust against short fragments
    merge_gap = max(2, int(est_h * 0.22))
    merged = [raw[0][:]]
    for b in raw[1:]:
        prev = merged[-1]
        gap = b[0] - prev[1]
        prev_h = prev[1] - prev[0]
        cur_h = b[1] - b[0]
        if gap <= 1 or (gap <= merge_gap and (prev_h < est_h * 0.65 or cur_h < est_h * 0.65)):
            prev[1] = b[1]
        else:
            merged.append(b[:])

    # Drop tiny noise bands after merging if much smaller than typical line height
    if len(merged) > 1:
        m_heights = sorted(b[1] - b[0] for b in merged)
        med_h = m_heights[len(m_heights) // 2]
        filtered = [b for b in merged if (b[1] - b[0]) >= max(2, int(med_h * 0.22))]
        if filtered:
            merged = filtered

    # Split accidentally touching double-height bands at their deepest interior valley
    if len(merged) >= 2:
        m_heights = sorted(b[1] - b[0] for b in merged)
        med_h = m_heights[len(m_heights) // 2]
        if med_h >= 8:
            split_out = []
            for b in merged:
                bh = b[1] - b[0]
                if bh >= med_h * 1.85:
                    lo = b[0] + int(bh * 0.3)
                    hi = b[0] + int(bh * 0.7)
                    if hi > lo + 1:
                        valley_i = min(range(lo, hi), key=lambda i: profile[i])
                        peak = max(profile[b[0]:b[1]])
                        if profile[valley_i] <= peak * 0.35:
                            split_out.append([b[0], valley_i])
                            split_out.append([valley_i + 1, b[1]])
                            continue
                split_out.append(b)
            merged = split_out
    return merged


def _scan_span_bounds(mask, cw, ch, band_start, band_end, *, horizontal=True):
    """Find tight ink extent along the orthogonal axis for a single line/column band."""
    if horizontal:
        proj = [mask[band_start * cw + x : band_end * cw + x : cw].count(1) for x in range(cw)]
        limit = cw
    else:
        proj = [mask[y * cw + band_start : y * cw + band_end].count(1) for y in range(ch)]
        limit = ch
    if not proj:
        return 0, limit

    left = None
    for i in range(limit):
        if proj[i] >= 1 and sum(proj[i : min(limit, i + 3)]) >= 2:
            left = i
            break
    if left is None:
        left = next((i for i, v in enumerate(proj) if v > 0), 0)

    right = None
    for i in range(limit - 1, -1, -1):
        if proj[i] >= 1 and sum(proj[max(0, i - 2) : i + 1]) >= 2:
            right = i + 1
            break
    if right is None:
        right = next((i + 1 for i in range(limit - 1, -1, -1) if proj[i] > 0), limit)

    if right <= left:
        return 0, limit
    pad = max(1, int((band_end - band_start) * 0.08))
    return max(0, left - pad), min(limit, right + pad)


def _median(vals):
    if not vals:
        return 0.0
    s = sorted(vals)
    m = len(s) // 2
    return float(s[m]) if len(s) % 2 else (s[m - 1] + s[m]) * 0.5


def _horizontal_rule_rows(row_ink, cw, ch):
    """Identify thin horizontal border/ruling lines spanning most of the block width."""
    if cw < 40:
        return set()
    rule_thresh = max(6, int(cw * 0.72))
    max_thick = max(6, int(ch * 0.04))
    rule_rows = set()
    in_run = False
    start = 0
    for y, val in enumerate(row_ink):
        if val >= rule_thresh:
            if not in_run:
                start = y
                in_run = True
        else:
            if in_run:
                if (y - start) <= max_thick:
                    rule_rows.update(range(start, y))
                in_run = False
    if in_run and (len(row_ink) - start) <= max_thick:
        rule_rows.update(range(start, len(row_ink)))
    return rule_rows


def _filter_vertical_rules(v_bands, mask, cw, ch):
    """Drop thin tall vertical divider lines (e.g. classical 乌丝栏) from column bands."""
    if len(v_bands) < 2 or ch < 40:
        return v_bands
    widths = sorted(b[1] - b[0] for b in v_bands)
    # Use upper quartile (NOT median) because N columns with N+1 dividers have more dividers than columns.
    ref_w = widths[int(len(widths) * 0.75)]
    max_rule_w = max(5, int(ref_w * 0.38))
    max_abs_w = max(6, int(ch * 0.04))
    kept = []
    for cx0, cx1 in v_bands:
        bw = cx1 - cx0
        if bw <= max_rule_w and bw <= max_abs_w:
            filled_rows = sum(1 for y in range(ch) if 1 in mask[y * cw + cx0 : y * cw + cx1])
            if filled_rows >= ch * 0.65:
                continue
        kept.append([cx0, cx1])
    return kept if kept else v_bands


def _detect_vertical(text, cw, ch, h_bands, v_bands, *, force_vertical=False):
    """Conservatively decide whether a block is vertical classical Chinese text."""
    compact_len = len(re.sub(r'\s+', '', text))
    if compact_len < 2:
        return False
    if force_vertical:
        return True
    if not _is_cjk_dominant(text):
        return False

    # Case 1: Single tall vertical column (also tolerate 2-band split radicals)
    if ch > cw * 1.65 and compact_len >= 2:
        if len(v_bands) == 1:
            vb_w = v_bands[0][1] - v_bands[0][0]
            if vb_w <= ch / max(1.6, compact_len * 0.45):
                return True
        elif len(v_bands) == 2 and ch > cw * 1.8:
            total_w = v_bands[-1][1] - v_bands[0][0]
            gap = v_bands[1][0] - v_bands[0][1]
            if total_w <= ch / max(1.6, compact_len * 0.45) and gap <= cw * 0.25:
                return True

    # Case 2: Multiple vertical columns where inter-column gaps clearly exceed inter-row gaps
    if len(v_bands) >= 2:
        v_gaps = [v_bands[i + 1][0] - v_bands[i][1] for i in range(len(v_bands) - 1)]
        h_gaps = [h_bands[i + 1][0] - h_bands[i][1] for i in range(len(h_bands) - 1)]
        med_vg = _median(v_gaps)
        med_hg = _median(h_gaps)
        if len(h_bands) <= 1 and ch > cw * 0.6:
            return True
        v_widths = [b[1] - b[0] for b in v_bands]
        med_vw = _median(v_widths)
        if med_vg >= 3 and med_vw > 0:
            if (not h_gaps or med_vg > med_hg * 1.35) and ch / med_vw >= 2.2:
                return True
            if (not h_gaps or med_vg >= med_hg * 1.15) and ch / med_vw >= 3.0:
                return True
    return False


def _align_block_pixel(text, q, pixmap_info, page_w, page_h, *, force_vertical=False):
    """Align a single text block using PyMuPDF grayscale ink projection, with geometric fallback."""
    bw, bh = _quad_size(q)
    bx0, by0, bx1, by1 = _quad_bbox(q)

    # Handle explicit newlines if present
    explicit = [s.strip() for s in text.splitlines() if s.strip()]
    if len(explicit) > 1 and not force_vertical:
        # Process each explicit paragraph/line if block has explicit breaks
        joined_fallback = []
        if pixmap_info is None:
            for idx, part in enumerate(explicit):
                v0, v1 = idx / len(explicit), (idx + 1) / len(explicit)
                sq = _subquad(q, 0.0, 1.0, v0, v1)
                sw, sh = _quad_size(sq)
                joined_fallback.extend(_geometric_split(part, sq, sw, sh))
            return joined_fallback

    fallback_vertical = force_vertical or (
        bh > bw * 1.65 and _is_cjk_dominant(text) and len(re.sub(r'\s+', '', text)) >= 2
    )
    if pixmap_info is None:
        return _geometric_split(text, q, bw, bh, vertical=fallback_vertical)

    samples, pm_w, pm_h = pixmap_info
    sx = pm_w / page_w
    sy = pm_h / page_h
    cropped = _crop_gray_mask(samples, pm_w, pm_h, bx0 * sx, by0 * sy, bx1 * sx, by1 * sy)
    if cropped is None:
        return _geometric_split(text, q, bw, bh, vertical=fallback_vertical)

    mask, cw, ch, ix0, iy0 = cropped
    row_ink = [mask[y * cw : (y + 1) * cw].count(1) for y in range(ch)]
    h_rule_rows = _horizontal_rule_rows(row_ink, cw, ch)
    scan_mask = mask
    if h_rule_rows and len(h_rule_rows) < ch * 0.3:
        zero_row = bytes(cw)
        buf = bytearray(mask)
        for y in h_rule_rows:
            buf[y * cw : (y + 1) * cw] = zero_row
        scan_mask = bytes(buf)
        row_ink = [0 if y in h_rule_rows else v for y, v in enumerate(row_ink)]
    col_ink = [scan_mask[x::cw].count(1) for x in range(cw)]
    h_bands = _extract_bands(row_ink, cw)
    v_bands = _filter_vertical_rules(_extract_bands(col_ink, ch), mask, cw, ch)

    if _detect_vertical(text, cw, ch, h_bands, v_bands, force_vertical=force_vertical):
        n_est = _estimate_line_count(text, bh, bw)
        if len(v_bands) == 2 and ch > cw * 1.8 and n_est <= 1 and (v_bands[1][0] - v_bands[0][1]) <= cw * 0.25:
            v_bands = [[v_bands[0][0], v_bands[-1][1]]]
        if not v_bands or (n_est >= 2 and len(v_bands) > max(4, n_est * 3)):
            return _geometric_split(text, q, bw, bh, vertical=True)
        # Classical Chinese vertical columns read right-to-left
        ordered_cols = list(reversed(v_bands))
        col_boxes = []
        weights = []
        for idx, (cx0, cx1) in enumerate(ordered_cols):
            # Clamp vertical band padding without overlapping neighbors
            pad = max(1, int((cx1 - cx0) * 0.06))
            left_limit = ordered_cols[idx + 1][1] if idx + 1 < len(ordered_cols) else 0
            right_limit = ordered_cols[idx - 1][0] if idx > 0 else cw
            lx0 = max(left_limit, cx0 - pad)
            lx1 = min(right_limit, cx1 + pad)
            ty0, ty1 = _scan_span_bounds(scan_mask, cw, ch, cx0, cx1, horizontal=False)
            col_boxes.append((lx0 / cw, lx1 / cw, ty0 / ch, ty1 / ch))
            weights.append(max(1.0, float(ty1 - ty0)))
        if len(explicit) > 1 and len(explicit) == len(col_boxes):
            parts = explicit
        else:
            parts = _distribute_text(re.sub(r'\s*\n\s*', '', text), weights)
        out = []
        for part, (u0, u1, v0, v1) in zip(parts, col_boxes):
            if part:
                out.append((part, _vertical_subquad(q, u0, u1, v0, v1)))
        return out or _geometric_split(text, q, bw, bh, vertical=True)

    # Horizontal paragraph alignment
    clean_flat = re.sub(r'\s*\n\s*', ' ', text).strip() if len(explicit) <= 1 else text
    n_est = _estimate_line_count(clean_flat, bw, bh)
    if not h_bands or (n_est >= 2.2 and len(h_bands) == 1) or len(h_bands) > max(4, int(n_est * 3.0)):
        if len(explicit) > 1:
            out = []
            for idx, part in enumerate(explicit):
                sq = _subquad(q, 0.0, 1.0, idx / len(explicit), (idx + 1) / len(explicit))
                sw, sh = _quad_size(sq)
                out.extend(_geometric_split(part, sq, sw, sh))
            return out
        return _geometric_split(clean_flat, q, bw, bh)

    # Tight per-line bounding boxes (preserving first-line indent & short trailing last lines)
    ends_cjk_punct = bool(text.rstrip()) and text.rstrip()[-1] in '。，、；：！？）】》」』'
    line_boxes = []
    weights = []
    for idx, (ry0, ry1) in enumerate(h_bands):
        bh_line = ry1 - ry0
        pad_y = max(1, int(bh_line * 0.06))
        prev_end = h_bands[idx - 1][1] if idx > 0 else 0
        next_start = h_bands[idx + 1][0] if idx + 1 < len(h_bands) else ch
        ly0 = max(prev_end, ry0 - pad_y)
        ly1 = min(next_start, ry1 + pad_y)
        lx0, lx1 = _scan_span_bounds(scan_mask, cw, ch, ry0, ry1, horizontal=True)
        # Full-width CJK punctuation sits in the left half of its 1-em advance box.
        if idx == len(h_bands) - 1 and ends_cjk_punct:
            lx1 = min(cw, lx1 + int(round(bh_line * 0.45)))
        line_boxes.append((lx0 / cw, lx1 / cw, ly0 / ch, ly1 / ch))
        weights.append(max(1.0, float(lx1 - lx0)))

    if len(explicit) > 1 and len(explicit) == len(line_boxes):
        parts = explicit
    elif len(explicit) > 1 and len(line_boxes) > len(explicit):
        # Allocate bands across explicit lines proportionally to each explicit line's natural width
        exp_weights = [max(1.0, _text_width(s)) for s in explicit]
        total_ew = sum(exp_weights)
        alloc = [1] * len(explicit)
        rem = len(line_boxes) - len(explicit)
        while rem > 0:
            best_i = max(range(len(explicit)), key=lambda i: exp_weights[i] / alloc[i])
            alloc[best_i] += 1
            rem -= 1
        parts = []
        cursor = 0
        for s, cnt in zip(explicit, alloc):
            parts.extend(_distribute_text(s, weights[cursor : cursor + cnt]))
            cursor += cnt
    else:
        parts = _distribute_text(re.sub(r'\s*\n\s*', ' ', text).strip(), weights)

    out = []
    for part, (u0, u1, v0, v1) in zip(parts, line_boxes):
        if part:
            out.append((part, _subquad(q, u0, u1, v0, v1)))
    return out or _geometric_split(clean_flat, q, bw, bh)


class _HTMLTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._cur_row = None
        self._in_cell = False
        self._cell_text = []
        self._colspan = 1
        self._rowspan = 1

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == 'tr':
            self._cur_row = []
            self.rows.append(self._cur_row)
        elif tag in ('td', 'th'):
            if self._cur_row is None:
                self._cur_row = []
                self.rows.append(self._cur_row)
            attr_map = dict(attrs)
            try:
                cs = max(1, min(50, int(attr_map.get('colspan', '1') or 1)))
            except ValueError:
                cs = 1
            try:
                rs = max(1, min(50, int(attr_map.get('rowspan', '1') or 1)))
            except ValueError:
                rs = 1
            self._in_cell = True
            self._cell_text = []
            self._colspan = cs
            self._rowspan = rs
        elif tag == 'br' and self._in_cell:
            self._cell_text.append('\n')

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ('td', 'th') and self._in_cell:
            text = re.sub(r'[ \t]+', ' ', ''.join(self._cell_text)).strip()
            self._cur_row.append((text, self._rowspan, self._colspan))
            self._in_cell = False
            self._cell_text = []
        elif tag == 'tr':
            self._cur_row = None

    def handle_data(self, data):
        if self._in_cell:
            self._cell_text.append(data)


def _parse_html_table(raw_html):
    parser = _HTMLTableParser()
    parser.feed(raw_html)
    parser.close()
    occupied = set()
    cells = []
    max_r = 0
    max_c = 0
    for r, row in enumerate(parser.rows):
        c = 0
        for text, rs, cs in row:
            while (r, c) in occupied:
                c += 1
            for dr in range(rs):
                for dc in range(cs):
                    occupied.add((r + dr, c + dc))
            cells.append((r, r + rs, c, c + cs, text))
            max_r = max(max_r, r + rs)
            max_c = max(max_c, c + cs)
            c += cs
    return max_r, max_c, cells


def _detect_rule_positions(profile, span_other, expected_intervals):
    """Detect horizontal/vertical table border lines if they cleanly match expected row/col count."""
    length = len(profile)
    if length < 8 or expected_intervals < 2:
        return None
    rule_thresh = max(4, int(span_other * 0.55))
    runs = []
    in_run = False
    start = 0
    for i, val in enumerate(profile):
        if val >= rule_thresh:
            if not in_run:
                start = i
                in_run = True
        else:
            if in_run:
                runs.append((start + i) * 0.5)
                in_run = False
    if in_run:
        runs.append((start + length) * 0.5)
    # Deduplicate closely spaced double rules
    dedup = []
    min_step = length / max(expected_intervals * 3.5, 4.0)
    for pos in runs:
        if not dedup or (pos - dedup[-1]) >= min_step:
            dedup.append(pos)
    if len(dedup) == expected_intervals + 1:
        return [p / length for p in dedup]
    if len(dedup) == expected_intervals - 1 and dedup[0] > min_step and (length - dedup[-1]) > min_step:
        return [0.0] + [p / length for p in dedup] + [1.0]
    return None


def _align_table_block(raw_html, q, pixmap_info, page_w, page_h):
    """Split an HTML table block into cell-level (and line-level within tall cells) quads."""
    num_rows, num_cols, cells = _parse_html_table(raw_html)
    non_empty = [cell for cell in cells if cell[4].strip()]
    if num_rows < 1 or num_cols < 1 or not non_empty:
        return None

    row_edges = None
    col_edges = None
    if pixmap_info is not None:
        samples, pm_w, pm_h = pixmap_info
        bx0, by0, bx1, by1 = _quad_bbox(q)
        sx, sy = pm_w / page_w, pm_h / page_h
        cropped = _crop_gray_mask(samples, pm_w, pm_h, bx0 * sx, by0 * sy, bx1 * sx, by1 * sy)
        if cropped is not None:
            mask, cw, ch, _, _ = cropped
            row_ink = [mask[y * cw : (y + 1) * cw].count(1) for y in range(ch)]
            col_ink = [mask[x::cw].count(1) for x in range(cw)]
            row_edges = _detect_rule_positions(row_ink, cw, num_rows)
            col_edges = _detect_rule_positions(col_ink, ch, num_cols)

    if row_edges is None:
        row_edges = [r / num_rows for r in range(num_rows + 1)]
    if col_edges is None:
        # Estimate column widths from max text width per single-span column (clamped for stability)
        col_w = [1.0] * num_cols
        for _, _, c0, c1, txt in non_empty:
            if c1 - c0 == 1 and txt.strip():
                col_w[c0] = max(col_w[c0], min(24.0, _text_width(txt.strip())))
        avg_w = sum(col_w) / num_cols
        col_w = [max(avg_w * 0.45, min(avg_w * 2.4, w)) for w in col_w]
        tot = sum(col_w)
        col_edges = [0.0]
        acc = 0.0
        for w in col_w:
            acc += w / tot
            col_edges.append(min(1.0, acc))
        col_edges[-1] = 1.0

    out = []
    for r0, r1, c0, c1, txt in non_empty:
        u0, u1 = col_edges[c0], col_edges[c1]
        v0, v1 = row_edges[r0], row_edges[r1]
        # Inset to stay clear of grid border rules
        du = (u1 - u0) * 0.06
        dv = (v1 - v0) * 0.12
        cell_q = _subquad(q, u0 + du, u1 - du, v0 + dv, v1 - dv)
        # Snap single/multi-line cell content tightly to actual ink inside the cell when available
        if pixmap_info is not None:
            samples, pm_w, pm_h = pixmap_info
            cb = _quad_bbox(cell_q)
            sx, sy = pm_w / page_w, pm_h / page_h
            cell_crop = _crop_gray_mask(samples, pm_w, pm_h, cb[0] * sx, cb[1] * sy, cb[2] * sx, cb[3] * sy)
            if cell_crop is not None:
                cmask, ccw, cch, _, _ = cell_crop
                crow_ink = [cmask[y * ccw : (y + 1) * ccw].count(1) for y in range(cch)]
                cbands = _extract_bands(crow_ink, ccw)
                if cbands:
                    explicit = [s.strip() for s in txt.splitlines() if s.strip()]
                    flat = ' '.join(explicit)
                    c_boxes = []
                    c_weights = []
                    for idx_b, (ry0, ry1) in enumerate(cbands):
                        bh_c = ry1 - ry0
                        py = max(1, int(bh_c * 0.08))
                        ly0 = max(0, ry0 - py)
                        ly1 = min(cch, ry1 + py)
                        lx0, lx1 = _scan_span_bounds(cmask, ccw, cch, ry0, ry1, horizontal=True)
                        c_boxes.append((lx0 / ccw, lx1 / ccw, ly0 / cch, ly1 / cch))
                        c_weights.append(max(1.0, float(lx1 - lx0)))
                    c_parts = explicit if len(explicit) == len(c_boxes) else _distribute_text(flat, c_weights)
                    added = False
                    for part, (cu0, cu1, cv0, cv1) in zip(c_parts, c_boxes):
                        if part:
                            out.append((part, _subquad(cell_q, cu0, cu1, cv0, cv1)))
                            added = True
                    if added:
                        continue
        cw_cell, ch_cell = _quad_size(cell_q)
        # Preserve explicit <br> breaks or wrap multi-line cells cleanly
        explicit = [s.strip() for s in txt.splitlines() if s.strip()]
        if len(explicit) > 1:
            for idx, part in enumerate(explicit):
                sq = _subquad(cell_q, 0.0, 1.0, idx / len(explicit), (idx + 1) / len(explicit))
                sw, sh = _quad_size(sq)
                out.extend(_geometric_split(part, sq, sw, sh))
        else:
            flat = ' '.join(explicit)
            n_est = _estimate_line_count(flat, cw_cell, ch_cell)
            if n_est >= 2:
                out.extend(_geometric_split(flat, cell_q, cw_cell, ch_cell))
            else:
                natural = _text_width(flat)
                max_fit = (cw_cell / max(1e-3, ch_cell)) * 1.15
                if natural > 0 and max_fit > natural * 1.35:
                    frac = max(0.18, min(1.0, natural / max_fit))
                    cell_q = _subquad(cell_q, 0.0, frac, 0.0, 1.0)
                out.append((flat, cell_q))
    return out


def _bbox_overlap_ratio(inner, outer):
    ix0 = max(inner[0], outer[0])
    iy0 = max(inner[1], outer[1])
    ix1 = min(inner[2], outer[2])
    iy1 = min(inner[3], outer[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area = max(1e-6, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return inter / area


def _align_block_det(text, q, det_page, page_w, page_h, *, force_vertical=False):
    """Match a block against precomputed neural TextDetection quads."""
    if not det_page:
        return None
    det_w = float(det_page.get('width') or 0)
    det_h = float(det_page.get('height') or 0)
    polys = det_page.get('polys') or []
    if det_w <= 0 or det_h <= 0 or not polys:
        return None

    sx = page_w / det_w
    sy = page_h / det_h
    bb = _quad_bbox(q)
    bw, bh = _quad_size(q)
    # Slight tolerance for boxes touching the block boundary
    pad_x = max(2.0, bw * 0.02)
    pad_y = max(2.0, bh * 0.02)
    outer = (bb[0] - pad_x, bb[1] - pad_y, bb[2] + pad_x, bb[3] + pad_y)

    matched = []
    for raw_poly in polys:
        if not isinstance(raw_poly, (list, tuple)) or len(raw_poly) != 4:
            continue
        scaled = [[p[0] * sx, p[1] * sy] for p in raw_poly]
        if math.dist(scaled[0], scaled[1]) <= 0 or math.dist(scaled[0], scaled[3]) <= 0:
            continue
        sb = _quad_bbox(scaled)
        cx = (sb[0] + sb[2]) * 0.5
        cy = (sb[1] + sb[3]) * 0.5
        if (outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]) or _bbox_overlap_ratio(sb, outer) >= 0.5:
            matched.append((scaled, sb))

    if not matched:
        return None

    # Guard against det collapsing a multi-line/multi-column block into 1 unsplit box
    if len(matched) == 1 and _bbox_overlap_ratio(matched[0][1], bb) >= 0.75:
        compact_flat = re.sub(r'\s+', '', text)
        if _estimate_line_count(compact_flat, bw, bh) >= 2 and _estimate_line_count(compact_flat, bh, bw) >= 2:
            return None

    # Determine whether matched boxes are vertical columns or horizontal lines (weighted by major-axis length)
    v_score = sum((sb[3] - sb[1]) for _, sb in matched if (sb[3] - sb[1]) > (sb[2] - sb[0]) * 1.4)
    h_score = sum((sb[2] - sb[0]) for _, sb in matched if (sb[2] - sb[0]) > (sb[3] - sb[1]) * 1.4)
    if force_vertical:
        is_vertical = True
    elif v_score > 0 or h_score > 0:
        is_vertical = _is_cjk_dominant(text) and v_score > h_score
    else:
        is_vertical = _is_cjk_dominant(text) and bh > bw * 1.65

    if is_vertical:
        # Drop tiny side-punctuation/noise boxes (both much shorter and narrower than real columns)
        max_col_h = max((sb[3] - sb[1]) for _, sb in matched)
        col_cands = [item for item in matched if (item[1][3] - item[1][1]) >= max_col_h * 0.25]
        if col_cands and len(col_cands) < len(matched):
            col_w_med = _median([item[1][2] - item[1][0] for item in col_cands])
            filtered = [
                item for item in matched
                if (item[1][3] - item[1][1]) >= max_col_h * 0.2
                or (item[1][2] - item[1][0]) >= col_w_med * 0.65
            ]
            if filtered:
                matched = filtered
        # Sort right-to-left, grouping boxes in the same vertical column top-to-bottom
        matched.sort(key=lambda item: -(item[1][0] + item[1][2]) * 0.5)
        columns = []
        for quad_pt, sb in matched:
            placed = False
            for col in columns:
                ref_sb = col[0][1]
                overlap_x = min(sb[2], ref_sb[2]) - max(sb[0], ref_sb[0])
                min_w = max(1e-3, min(sb[2] - sb[0], ref_sb[2] - ref_sb[0]))
                if overlap_x / min_w >= 0.45:
                    col.append((quad_pt, sb))
                    placed = True
                    break
            if not placed:
                columns.append([(quad_pt, sb)])
        ordered = []
        for col in columns:
            col.sort(key=lambda item: item[1][1])
            for quad_pt, sb in col:
                # Ensure top-to-bottom orientation for vertical strips
                vq = [[sb[2], sb[1]], [sb[2], sb[3]], [sb[0], sb[3]], [sb[0], sb[1]]]
                ordered.append((vq, max(1.0, sb[3] - sb[1])))
    else:
        # Sort top-to-bottom, grouping horizontally adjacent boxes on the same line left-to-right
        matched.sort(key=lambda item: (item[1][1] + item[1][3]) * 0.5)
        rows = []
        for quad_pt, sb in matched:
            placed = False
            for row in rows:
                ref_sb = row[0][1]
                overlap_y = min(sb[3], ref_sb[3]) - max(sb[1], ref_sb[1])
                min_h = max(1e-3, min(sb[3] - sb[1], ref_sb[3] - ref_sb[1]))
                if overlap_y / min_h >= 0.45:
                    row.append((quad_pt, sb))
                    placed = True
                    break
            if not placed:
                rows.append([(quad_pt, sb)])
        ordered = []
        for row in rows:
            row.sort(key=lambda item: item[1][0])
            for quad_pt, sb in row:
                # Ensure TL->TR runs left-to-right
                if quad_pt[1][0] < quad_pt[0][0]:
                    quad_pt = [[sb[0], sb[1]], [sb[2], sb[1]], [sb[2], sb[3]], [sb[0], sb[3]]]
                ordered.append((quad_pt, max(1.0, math.dist(quad_pt[0], quad_pt[1]))))

    total_len = sum(w for _, w in ordered)
    if is_vertical:
        if total_len < bh * 0.15:
            return None
    elif total_len < bw * 0.15:
        return None

    explicit = [s.strip() for s in text.splitlines() if s.strip()]
    if is_vertical:
        if len(explicit) > 1 and len(explicit) == len(ordered):
            parts = explicit
        else:
            parts = _distribute_text(re.sub(r'\s*\n\s*', '', text).strip(), [w for _, w in ordered])
    else:
        clean_text = re.sub(r'\s*\n\s*', ' ', text).strip()
        parts = _distribute_text(clean_text, [w for _, w in ordered])
    out = []
    for part, (quad_pt, _) in zip(parts, ordered):
        if part:
            out.append((part, quad_pt))
    return out or None


def has_block_lines(pages):
    return any(line.get('block') for page in pages for line in page.get('lines', []))


def align_pages(doc, pages, *, mode='pixel', det_pages=None, warnings=None):
    """Refine block-level lines in normalized pages into physical lines/cells."""
    if mode not in ALIGN_MODES:
        mode = 'pixel'
    if mode == 'off':
        return pages

    det_by_index = {}
    if isinstance(det_pages, dict):
        for entry in det_pages.get('pages', []):
            if isinstance(entry, dict) and isinstance(entry.get('index'), int):
                det_by_index[entry['index']] = entry
    elif isinstance(det_pages, list):
        for entry in det_pages:
            if isinstance(entry, dict) and isinstance(entry.get('index'), int):
                det_by_index[entry['index']] = entry

    refined_pages = []
    for data in pages:
        lines = data.get('lines', [])
        if not any(line.get('block') for line in lines):
            refined_pages.append(data)
            continue

        page = doc[data['index']]
        pixmap_info = None
        if data.get('space', 'display') == 'display' or page.rotation == 0:
            longest = max(page.rect.width, page.rect.height)
            scale = min(2.0, _MAX_RENDER_EDGE / longest) if longest > 0 else 1.5
            pm = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csGRAY, alpha=False)
            pixmap_info = (pm.samples, pm.width, pm.height)

        det_page = det_by_index.get(data['index']) if mode == 'det' else None
        new_lines = []
        page_refined = False

        for line in lines:
            if not line.get('block'):
                new_lines.append(line)
                continue

            q = line['quad']
            text = line['text']
            label = line.get('label', '')
            raw_html = line.get('html', '')
            sub_items = None

            if label == 'table' and raw_html and '<tr' in raw_html.lower():
                sub_items = _align_table_block(raw_html, q, pixmap_info, data['width'], data['height'])

            force_vertical = label == 'vertical_text' or 'vertical' in label.lower()
            if sub_items is None and mode == 'det' and det_page is not None:
                sub_items = _align_block_det(text, q, det_page, data['width'], data['height'], force_vertical=force_vertical)

            if sub_items is None:
                sub_items = _align_block_pixel(text, q, pixmap_info, data['width'], data['height'], force_vertical=force_vertical)

            if sub_items:
                page_refined = True
                for sub_idx, (sub_text, sub_quad) in enumerate(sub_items):
                    if sub_text.strip():
                        new_lines.append(dict(text=sub_text, quad=sub_quad, order=(line['order'], sub_idx)))
            else:
                new_lines.append(line)

        if page_refined and warnings is not None:
            stale = f"第 {data['index']+1} 页仅有块级定位，复制范围可能较宽"
            while stale in warnings:
                warnings.remove(stale)

        new_page = dict(data)
        new_page['lines'] = new_lines
        refined_pages.append(new_page)

    return refined_pages
