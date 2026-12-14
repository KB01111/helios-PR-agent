"""Deterministic perceptual pixel comparison (Pixelmatch YIQ algorithm) & PNG validation.

Provides:
- Strict security validation for untrusted PNG artifacts (magic header, size limit,
  dimension bounds, decompression bomb protection).
- Deterministic Pixelmatch YIQ color-distance comparison with anti-aliasing detection,
  reviewed mask-region exclusion, diff PNG rendering, and visual heatmap PNG rendering.
- Explicit handling of dimension mismatches, missing baselines, newly introduced routes,
  removed routes, and intentional vs unexpected visual changes.
- Fast path using Pillow (PIL) when installed, with a pure-Python stdlib zlib/struct PNG
  fallback so deterministic comparison works identically even in minimal environments.
"""
from __future__ import annotations

import io
import math
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any

from .models import MaskRegion, VisualDiffClassification

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB hard ceiling
MAX_IMAGE_DIMENSION = 8192
MAX_TOTAL_PIXELS = 25_000_000  # 25 MP decompression bomb limit
DEFAULT_YIQ_THRESHOLD = 0.1  # matches pixelmatch default (0..1)
DEFAULT_CHANGED_RATIO_THRESHOLD = 0.001  # 0.1% pixels changed


class ArtifactValidationError(ValueError):
    """Raised when an image artifact fails security or structural validation."""


@dataclass
class PixelDiffResult:
    changed_pixels: int | None
    total_pixels: int
    changed_ratio: float | None
    changed_percent: float | None
    before_dimensions: tuple[int, int] | None
    after_dimensions: tuple[int, int] | None
    dimensions_match: bool
    classification: VisualDiffClassification
    classification_reason: str
    diff_png: bytes | None = None
    heatmap_png: bytes | None = None
    masks_applied: list[MaskRegion] = field(default_factory=list)
    masked_pixel_count: int = 0


def validate_png_bytes(
    data: bytes,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    max_dim: int = MAX_IMAGE_DIMENSION,
) -> tuple[int, int]:
    """Validate PNG magic bytes, IHDR header, size ceiling and dimension bounds.

    Returns ``(width, height)`` or raises :class:`ArtifactValidationError`.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33:
        raise ArtifactValidationError("Artifact is empty or too small to be a valid PNG.")
    if len(data) > max_bytes:
        raise ArtifactValidationError(f"PNG artifact exceeds maximum allowed size ({max_bytes} bytes).")
    if bytes(data[:8]) != PNG_SIGNATURE:
        raise ArtifactValidationError("Artifact does not have a valid PNG signature.")
    length = struct.unpack(">I", data[8:12])[0]
    chunk_type = bytes(data[12:16])
    if chunk_type != b"IHDR" or length != 13:
        raise ArtifactValidationError("PNG missing valid IHDR header chunk.")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise ArtifactValidationError("PNG has non-positive dimensions.")
    if width > max_dim or height > max_dim:
        raise ArtifactValidationError(f"PNG dimensions {width}x{height} exceed limit {max_dim}px.")
    if width * height > MAX_TOTAL_PIXELS:
        raise ArtifactValidationError(
            f"PNG pixel count ({width * height}) exceeds safety cap ({MAX_TOTAL_PIXELS})."
        )
    return width, height


def decode_png_rgba(data: bytes) -> tuple[int, int, bytearray]:
    """Decode PNG bytes into ``(width, height, rgba_bytes)`` safely."""
    width, height = validate_png_bytes(data)
    try:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as img:
                if img.size != (width, height):
                    raise ArtifactValidationError("PNG IHDR dimensions disagree with decoded image.")
                rgba = img.convert("RGBA")
                return width, height, bytearray(rgba.tobytes())
        except ImportError:
            return _decode_png_stdlib(data)
    except ArtifactValidationError:
        raise
    except Exception as exc:
        raise ArtifactValidationError(f"Failed to decode PNG image ({type(exc).__name__}).") from exc


def encode_png_rgba(width: int, height: int, rgba: bytes | bytearray) -> bytes:
    """Encode RGBA buffer into a valid PNG byte string."""
    expected = width * height * 4
    if len(rgba) != expected:
        raise ValueError(f"RGBA buffer length {len(rgba)} != expected {expected}.")
    try:
        from PIL import Image

        img = Image.frombytes("RGBA", (width, height), bytes(rgba))
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=False)
        return buf.getvalue()
    except ImportError:
        return _encode_png_stdlib(width, height, rgba)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_png_stdlib(width: int, height: int, rgba: bytes | bytearray) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        start = y * stride
        raw.extend(rgba[start : start + stride])
    compressed = zlib.compress(bytes(raw), level=6)
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _decode_png_stdlib(data: bytes) -> tuple[int, int, bytearray]:
    """Minimal stdlib decoder for 8-bit RGB/RGBA non-interlaced PNGs."""
    width, height = validate_png_bytes(data)
    bit_depth, color_type, compression, flt, interlace = struct.unpack(">BBBBB", data[24:29])
    if bit_depth != 8 or color_type not in (2, 6) or compression != 0 or flt != 0 or interlace != 0:
        raise ArtifactValidationError("Unsupported PNG encoding without Pillow installed.")
    pos = 8
    idat = bytearray()
    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk_end = pos + 8 + length
        if chunk_end + 4 > len(data):
            raise ArtifactValidationError("Truncated PNG chunk.")
        if ctype == b"IDAT":
            idat.extend(data[pos + 8 : chunk_end])
        elif ctype == b"IEND":
            break
        pos = chunk_end + 4
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    expected_inflated = height * (stride + 1)
    decompressor = zlib.decompressobj()
    try:
        raw = decompressor.decompress(bytes(idat), expected_inflated + 1)
        if not decompressor.unconsumed_tail:
            tail = decompressor.flush()
            if tail:
                raw += tail
    except zlib.error as exc:
        raise ArtifactValidationError(f"Invalid PNG compressed payload ({type(exc).__name__}).") from exc
    if decompressor.unconsumed_tail or len(raw) > expected_inflated:
        raise ArtifactValidationError("Decompressed PNG payload exceeds expected image size.")
    if not decompressor.eof or len(raw) != expected_inflated:
        raise ArtifactValidationError("Decompressed PNG payload is incomplete or has unexpected size.")
    recon = bytearray(height * stride)
    for y in range(height):
        f_type = raw[y * (stride + 1)]
        row_in = raw[y * (stride + 1) + 1 : (y + 1) * (stride + 1)]
        row_out_off = y * stride
        for x in range(stride):
            a = recon[row_out_off + x - bpp] if x >= bpp else 0
            b = recon[row_out_off - stride + x] if y > 0 else 0
            c = recon[row_out_off - stride + x - bpp] if (x >= bpp and y > 0) else 0
            val = row_in[x]
            if f_type == 0:
                out_b = val
            elif f_type == 1:
                out_b = (val + a) & 0xFF
            elif f_type == 2:
                out_b = (val + b) & 0xFF
            elif f_type == 3:
                out_b = (val + ((a + b) >> 1)) & 0xFF
            elif f_type == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                out_b = (val + pr) & 0xFF
            else:
                raise ArtifactValidationError(f"Unsupported PNG filter {f_type}.")
            recon[row_out_off + x] = out_b
    if color_type == 6:
        return width, height, recon
    rgba = bytearray(width * height * 4)
    for i in range(width * height):
        rgba[i * 4] = recon[i * 3]
        rgba[i * 4 + 1] = recon[i * 3 + 1]
        rgba[i * 4 + 2] = recon[i * 3 + 2]
        rgba[i * 4 + 3] = 255
    return width, height, rgba


def make_solid_png(width: int, height: int, rgba_color: tuple[int, int, int, int]) -> bytes:
    """Create a deterministic solid-color PNG (useful for tests & synthetic fixtures)."""
    r, g, b, a = rgba_color
    buf = bytes((r, g, b, a)) * (width * height)
    return encode_png_rgba(width, height, buf)


def _blend(c: int, a: float) -> float:
    return 255.0 + (c - 255.0) * a


def _color_delta(
    img1: bytearray,
    img2: bytearray,
    k1: int,
    k2: int | None = None,
    *,
    y_only: bool = False,
) -> float:
    """Mapbox Pixelmatch YIQ perceptual color distance (Kotsarenko & Ramos 2010)."""
    idx2 = k1 if k2 is None else k2
    r1, g1, b1, a1 = img1[k1], img1[k1 + 1], img1[k1 + 2], img1[k1 + 3]
    r2, g2, b2, a2 = img2[idx2], img2[idx2 + 1], img2[idx2 + 2], img2[idx2 + 3]
    if r1 == r2 and g1 == g2 and b1 == b2 and a1 == a2:
        return 0.0
    if a1 < 255:
        af = a1 / 255.0
        r1 = _blend(r1, af)
        g1 = _blend(g1, af)
        b1 = _blend(b1, af)
    if a2 < 255:
        af = a2 / 255.0
        r2 = _blend(r2, af)
        g2 = _blend(g2, af)
        b2 = _blend(b2, af)
    y1 = r1 * 0.29889531 + g1 * 0.58662247 + b1 * 0.11448223
    y2 = r2 * 0.29889531 + g2 * 0.58662247 + b2 * 0.11448223
    y = y1 - y2
    if y_only:
        return y
    i = (r1 * 0.59597799 - g1 * 0.27417610 - b1 * 0.32180189) - (
        r2 * 0.59597799 - g2 * 0.27417610 - b2 * 0.32180189
    )
    q = (r1 * 0.21147017 - g1 * 0.52261711 + b1 * 0.31114694) - (
        r2 * 0.21147017 - g2 * 0.52261711 + b2 * 0.31114694
    )
    delta = 0.5053 * y * y + 0.299 * i * i + 0.1957 * q * q
    return -delta if y1 > y2 else delta


def _has_many_siblings(img: bytearray, x1: int, y1: int, width: int, height: int) -> bool:
    x0 = max(x1 - 1, 0)
    y0 = max(y1 - 1, 0)
    x2 = min(x1 + 1, width - 1)
    y2 = min(y1 + 1, height - 1)
    pos = (y1 * width + x1) * 4
    zeroes = 1 if (x1 == x0 or x1 == x2 or y1 == y0 or y1 == y2) else 0
    for x in range(x0, x2 + 1):
        for y in range(y0, y2 + 1):
            if x == x1 and y == y1:
                continue
            p2 = (y * width + x) * 4
            if (
                img[pos] == img[p2]
                and img[pos + 1] == img[p2 + 1]
                and img[pos + 2] == img[p2 + 2]
                and img[pos + 3] == img[p2 + 3]
            ):
                zeroes += 1
                if zeroes > 2:
                    return True
    return False


def _is_antialiased(
    img: bytearray,
    x1: int,
    y1: int,
    width: int,
    height: int,
    img2: bytearray,
) -> bool:
    """Detect whether a pixel is likely part of anti-aliasing (Vyshniauskas 2009)."""
    x0 = max(x1 - 1, 0)
    y0 = max(y1 - 1, 0)
    x2 = min(x1 + 1, width - 1)
    y2 = min(y1 + 1, height - 1)
    zeroes = 1 if (x1 == x0 or x1 == x2 or y1 == y0 or y1 == y2) else 0
    min_d = 0.0
    max_d = 0.0
    min_x = 0
    min_y = 0
    max_x = 0
    max_y = 0
    center_k = (y1 * width + x1) * 4
    for x in range(x0, x2 + 1):
        for y in range(y0, y2 + 1):
            if x == x1 and y == y1:
                continue
            delta = _color_delta(img, img, center_k, (y * width + x) * 4, y_only=True)
            if delta == 0.0:
                zeroes += 1
                if zeroes > 2:
                    return False
            elif delta < min_d:
                min_d = delta
                min_x, min_y = x, y
            elif delta > max_d:
                max_d = delta
                max_x, max_y = x, y
    if min_d == 0.0 or max_d == 0.0:
        return False
    return (
        (_has_many_siblings(img, min_x, min_y, width, height) and _has_many_siblings(img2, min_x, min_y, width, height))
        or (_has_many_siblings(img, max_x, max_y, width, height) and _has_many_siblings(img2, max_x, max_y, width, height))
    )


def _build_mask_grid(width: int, height: int, masks: list[MaskRegion]) -> tuple[bytearray, list[MaskRegion], int]:
    """Rasterize reviewed rectangular masks into a width*height boolean grid."""
    grid = bytearray(width * height)
    applied: list[MaskRegion] = []
    masked_count = 0
    for mask in masks:
        if not mask.reviewed_in_base:
            continue
        if mask.x is None or mask.y is None or mask.width is None or mask.height is None:
            # Selector-only masks are resolved to bounding boxes by the browser runner before comparison.
            continue
        x0 = max(0, min(width, mask.x))
        y0 = max(0, min(height, mask.y))
        x1 = max(0, min(width, mask.x + mask.width))
        y1 = max(0, min(height, mask.y + mask.height))
        if x1 <= x0 or y1 <= y0:
            continue
        applied.append(mask)
        for y in range(y0, y1):
            row_start = y * width + x0
            for idx in range(row_start, row_start + (x1 - x0)):
                if grid[idx] == 0:
                    grid[idx] = 1
                    masked_count += 1
    return grid, applied, masked_count


def enforce_trusted_masks(
    base_masks: list[MaskRegion],
    candidate_masks: list[MaskRegion] | None = None,
    *,
    base_threshold: float = DEFAULT_YIQ_THRESHOLD,
    candidate_threshold: float | None = None,
) -> tuple[list[MaskRegion], float, list[str]]:
    """Prevent candidate PRs from silently adding masks or weakening diff thresholds.

    Returns ``(effective_masks, effective_threshold, warnings)``.
    """
    warnings: list[str] = []
    trusted_masks = [m.model_copy(update={"reviewed_in_base": True}) for m in base_masks]
    if candidate_masks:
        trusted_ids = {m.id for m in trusted_masks}
        extra = [m for m in candidate_masks if m.id not in trusted_ids]
        if extra:
            warnings.append(
                f"Rejected {len(extra)} unreviewed candidate mask(s); masks must be approved in the base branch policy."
            )
    eff_threshold = max(0.0, min(1.0, float(base_threshold)))
    if candidate_threshold is not None:
        cand_t = float(candidate_threshold)
        if cand_t > eff_threshold:
            warnings.append(
                f"Rejected candidate diff_threshold ({cand_t}) looser than trusted base policy ({eff_threshold})."
            )
    return trusted_masks, eff_threshold, warnings


def compare_screenshots(
    before_png: bytes | None,
    after_png: bytes | None,
    *,
    yiq_threshold: float = DEFAULT_YIQ_THRESHOLD,
    changed_ratio_threshold: float = DEFAULT_CHANGED_RATIO_THRESHOLD,
    masks: list[MaskRegion] | None = None,
    include_aa: bool = False,
    is_new_route: bool = False,
    is_removed_route: bool = False,
    intentional_change: bool = False,
    has_functional_regression: bool = False,
    has_a11y_regression: bool = False,
) -> PixelDiffResult:
    """Deterministically compare baseline and candidate PNG bytes.

    Handles missing baseline/candidate, new/removed routes, dimension mismatches,
    reviewed masks, and perceptual pixelmatch diff + heatmap rendering.
    """
    if before_png is None and after_png is None:
        return PixelDiffResult(
            changed_pixels=0,
            total_pixels=0,
            changed_ratio=0.0,
            changed_percent=0.0,
            before_dimensions=None,
            after_dimensions=None,
            dimensions_match=False,
            classification=VisualDiffClassification.INCOMPLETE_VERIFICATION,
            classification_reason="Neither baseline nor candidate screenshot is available.",
        )

    if before_png is None and after_png is not None:
        w2, h2, _ = decode_png_rgba(after_png)
        after_dims = (w2, h2)
        if is_new_route:
            return PixelDiffResult(
                changed_pixels=0,
                total_pixels=after_dims[0] * after_dims[1],
                changed_ratio=0.0,
                changed_percent=0.0,
                before_dimensions=None,
                after_dimensions=after_dims,
                dimensions_match=False,
                classification=VisualDiffClassification.NEWLY_INTRODUCED_UI,
                classification_reason="Newly introduced route or UI surface with no baseline counterpart.",
            )
        return PixelDiffResult(
            changed_pixels=0,
            total_pixels=after_dims[0] * after_dims[1],
            changed_ratio=0.0,
            changed_percent=0.0,
            before_dimensions=None,
            after_dimensions=after_dims,
            dimensions_match=False,
            classification=VisualDiffClassification.BASELINE_UNAVAILABLE,
            classification_reason="Baseline screenshot is unavailable; cannot verify visual delta.",
        )

    if before_png is not None and after_png is None:
        w1, h1, _ = decode_png_rgba(before_png)
        before_dims = (w1, h1)
        if is_removed_route:
            return PixelDiffResult(
                changed_pixels=0,
                total_pixels=before_dims[0] * before_dims[1],
                changed_ratio=0.0,
                changed_percent=0.0,
                before_dimensions=before_dims,
                after_dimensions=None,
                dimensions_match=False,
                classification=VisualDiffClassification.REMOVED_UI,
                classification_reason="Route or UI surface was removed in candidate revision.",
            )
        return PixelDiffResult(
            changed_pixels=0,
            total_pixels=before_dims[0] * before_dims[1],
            changed_ratio=0.0,
            changed_percent=0.0,
            before_dimensions=before_dims,
            after_dimensions=None,
            dimensions_match=False,
            classification=VisualDiffClassification.CANDIDATE_UNAVAILABLE,
            classification_reason="Candidate screenshot capture failed or is unavailable.",
        )

    assert before_png is not None and after_png is not None
    w1, h1, buf1 = decode_png_rgba(before_png)
    w2, h2, buf2 = decode_png_rgba(after_png)

    if (w1, h1) != (w2, h2):
        # Explicitly handle dimension mismatch without silently truncating or fabricating a pixel delta.
        return PixelDiffResult(
            changed_pixels=None,
            total_pixels=max(w1 * h1, w2 * h2),
            changed_ratio=None,
            changed_percent=None,
            before_dimensions=(w1, h1),
            after_dimensions=(w2, h2),
            dimensions_match=False,
            classification=VisualDiffClassification.INCOMPARABLE,
            classification_reason=(
                f"Screenshot dimensions differ: baseline is {w1}x{h1} while candidate is {w2}x{h2}."
            ),
        )

    width, height = w1, h1
    total_pixels = width * height
    max_delta = 35215.0 * (max(0.0, min(1.0, float(yiq_threshold))) ** 2)
    mask_grid, applied_masks, masked_pixels = _build_mask_grid(width, height, masks or [])

    diff_buf = bytearray(total_pixels * 4)
    heat_buf = bytearray(total_pixels * 4)
    changed = 0

    for y in range(height):
        row_px = y * width
        for x in range(width):
            px_idx = row_px + x
            k = px_idx * 4
            if mask_grid[px_idx]:
                # Render masked regions in translucent slate blue so reviewers see what was masked.
                diff_buf[k] = 59
                diff_buf[k + 1] = 130
                diff_buf[k + 2] = 246
                diff_buf[k + 3] = 160
                heat_buf[k] = 59
                heat_buf[k + 1] = 130
                heat_buf[k + 2] = 246
                heat_buf[k + 3] = 160
                continue

            delta = _color_delta(buf1, buf2, k)
            abs_delta = abs(delta)
            if abs_delta > max_delta:
                if not include_aa and (
                    _is_antialiased(buf1, x, y, width, height, buf2)
                    or _is_antialiased(buf2, x, y, width, height, buf1)
                ):
                    # Anti-aliased edge pixel: tint subtle amber, do not count as regression pixel.
                    diff_buf[k] = 255
                    diff_buf[k + 1] = 255
                    diff_buf[k + 2] = 0
                    diff_buf[k + 3] = 180
                    heat_buf[k] = 250
                    heat_buf[k + 1] = 204
                    heat_buf[k + 2] = 21
                    heat_buf[k + 3] = 120
                else:
                    changed += 1
                    # Diff PNG: magenta/crimson highlight
                    diff_buf[k] = 255
                    diff_buf[k + 1] = 36
                    diff_buf[k + 2] = 92
                    diff_buf[k + 3] = 255
                    # Heatmap PNG: intensity ramp from amber -> orange -> bright red
                    intensity = min(1.0, math.sqrt(abs_delta / 35215.0))
                    heat_buf[k] = 255
                    heat_buf[k + 1] = max(0, int(round(220 * (1.0 - intensity))))
                    heat_buf[k + 2] = 20
                    heat_buf[k + 3] = max(140, int(round(255 * (0.55 + 0.45 * intensity))))
            else:
                # Dimmed grayscale background of baseline for visual spatial context
                gray = int(round(0.299 * buf1[k] + 0.587 * buf1[k + 1] + 0.114 * buf1[k + 2]))
                dim = int(round(255 - (255 - gray) * 0.25))
                diff_buf[k] = dim
                diff_buf[k + 1] = dim
                diff_buf[k + 2] = dim
                diff_buf[k + 3] = 255
                # Darkened backdrop on heatmap so hot regions pop cleanly
                dark = int(round(gray * 0.28))
                heat_buf[k] = dark
                heat_buf[k + 1] = dark
                heat_buf[k + 2] = dark
                heat_buf[k + 3] = 255

    effective_total = max(1, total_pixels - masked_pixels)
    ratio = changed / effective_total
    percent = round(ratio * 100.0, 4)

    diff_png = encode_png_rgba(width, height, diff_buf)
    heatmap_png = encode_png_rgba(width, height, heat_buf)

    if changed == 0 or ratio < changed_ratio_threshold:
        classification = VisualDiffClassification.UNCHANGED
        reason = "No meaningful pixel differences detected."
    elif has_functional_regression or has_a11y_regression:
        classification = VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE
        reason = (
            f"{percent:.2f}% pixels changed ({changed} px) accompanied by confirmed functional "
            "or accessibility regression."
        )
    elif intentional_change:
        classification = VisualDiffClassification.EXPECTED_VISUAL_CHANGE
        reason = (
            f"{percent:.2f}% pixels changed ({changed} px) matching PR visual intent with no "
            "confirmed functional or accessibility regressions."
        )
    else:
        classification = VisualDiffClassification.UNEXPECTED_VISUAL_CHANGE
        reason = (
            f"{percent:.2f}% pixels changed ({changed} px) exceeding threshold "
            f"({changed_ratio_threshold * 100:.2f}%)."
        )

    return PixelDiffResult(
        changed_pixels=changed,
        total_pixels=total_pixels,
        changed_ratio=round(ratio, 6),
        changed_percent=percent,
        before_dimensions=(w1, h1),
        after_dimensions=(w2, h2),
        dimensions_match=True,
        classification=classification,
        classification_reason=reason,
        diff_png=diff_png,
        heatmap_png=heatmap_png,
        masks_applied=applied_masks,
        masked_pixel_count=masked_pixels,
    )
