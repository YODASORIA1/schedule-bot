"""Pure-Pillow visual detector for school Excel-screenshot timetables."""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image

MIN_WIDTH = 450
MIN_HEIGHT = 220
MIN_ASPECT = 1.25
MAX_ASPECT = 3.6
TARGET_SAMPLE_WIDTH = 640

WHITE_MIN_CHANNEL = 200
WHITE_MAX_SAT = 30
LOW_SAT_MAX_DIFF = 35
LINE_GRAY_THRESHOLD = 185

MIN_WHITE_RATIO = 0.45
MIN_LOW_SAT_RATIO = 0.80
MIN_H_LINES = 6
MIN_V_LINES = 6


@dataclass(frozen=True)
class DetectionResult:
    """Diagnostic output of schedule table detection."""

    is_schedule: bool
    reason: str
    width: int
    height: int
    aspect_ratio: float
    white_ratio: float
    low_sat_ratio: float
    h_lines: int
    v_lines: int


def _count_grouped_lines(flags: list[bool], max_gap: int = 3) -> int:
    """Count distinct lines by grouping consecutive True indices separated by <= max_gap."""
    count = 0
    in_run = False
    gap = 0
    for matched in flags:
        if matched:
            if not in_run:
                count += 1
                in_run = True
            gap = 0
        elif in_run:
            gap += 1
            if gap > max_gap:
                in_run = False
    return count


def _max_dark_run(seq: list[int], threshold: int) -> tuple[int, int]:
    """Return (dark_count, max_contiguous_dark_run) for a 1D pixel slice."""
    dark_count = 0
    cur_run = 0
    best_run = 0
    for val in seq:
        if val < threshold:
            dark_count += 1
            cur_run += 1
            if cur_run > best_run:
                best_run = cur_run
        else:
            cur_run = 0
    return dark_count, best_run


def analyze_schedule_image(image_bytes: bytes) -> DetectionResult:
    """Analyze image bytes to determine if it looks like a school timetable."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            width, height = img.size
            if width < MIN_WIDTH or height < MIN_HEIGHT:
                return DetectionResult(
                    is_schedule=False,
                    reason=f"small_size({width}x{height})",
                    width=width,
                    height=height,
                    aspect_ratio=round(width / max(height, 1), 2),
                    white_ratio=0.0,
                    low_sat_ratio=0.0,
                    h_lines=0,
                    v_lines=0,
                )

            aspect = width / height
            if not (MIN_ASPECT <= aspect <= MAX_ASPECT):
                return DetectionResult(
                    is_schedule=False,
                    reason=f"aspect({aspect:.2f})",
                    width=width,
                    height=height,
                    aspect_ratio=round(aspect, 2),
                    white_ratio=0.0,
                    low_sat_ratio=0.0,
                    h_lines=0,
                    v_lines=0,
                )

            rgb = img.convert("RGB")
            if width > TARGET_SAMPLE_WIDTH:
                new_h = max(1, round(height * TARGET_SAMPLE_WIDTH / width))
                rgb = rgb.resize(
                    (TARGET_SAMPLE_WIDTH, new_h), Image.Resampling.BILINEAR
                )

            sw, sh = rgb.size
            get_pixels = getattr(rgb, "get_flattened_data", rgb.getdata)
            pixels = list(get_pixels())
            total = sw * sh
            white_count = 0
            low_sat_count = 0
            for r, g, b in pixels:
                mx = r if r >= g and r >= b else (g if g >= b else b)
                mn = r if r <= g and r <= b else (g if g <= b else b)
                diff = mx - mn
                if diff <= LOW_SAT_MAX_DIFF:
                    low_sat_count += 1
                    if mn >= WHITE_MIN_CHANNEL and diff <= WHITE_MAX_SAT:
                        white_count += 1

            white_ratio = white_count / total
            low_sat_ratio = low_sat_count / total

            gray_img = rgb.convert("L")
            get_gray = getattr(gray_img, "get_flattened_data", gray_img.getdata)
            gray_pixels = list(get_gray())

            row_flags: list[bool] = []
            min_row_frac = 0.28 * sw
            min_row_run = 0.25 * sw
            for y in range(sh):
                row = gray_pixels[y * sw : (y + 1) * sw]
                dark_cnt, best_run = _max_dark_run(row, LINE_GRAY_THRESHOLD)
                row_flags.append(dark_cnt >= min_row_frac or best_run >= min_row_run)

            col_flags: list[bool] = []
            min_col_frac = 0.20 * sh
            min_col_run = 0.20 * sh
            for x in range(sw):
                col = gray_pixels[x::sw]
                dark_cnt, best_run = _max_dark_run(col, LINE_GRAY_THRESHOLD)
                col_flags.append(dark_cnt >= min_col_frac or best_run >= min_col_run)

            h_lines = _count_grouped_lines(row_flags, max_gap=3)
            v_lines = _count_grouped_lines(col_flags, max_gap=3)

            passed = (
                white_ratio >= MIN_WHITE_RATIO
                and low_sat_ratio >= MIN_LOW_SAT_RATIO
                and h_lines >= MIN_H_LINES
                and v_lines >= MIN_V_LINES
            )
            reason = (
                f"grid_ok(w={white_ratio:.2f},ls={low_sat_ratio:.2f},h={h_lines},v={v_lines})"
                if passed
                else f"grid_miss(w={white_ratio:.2f},ls={low_sat_ratio:.2f},h={h_lines},v={v_lines})"
            )
            return DetectionResult(
                is_schedule=passed,
                reason=reason,
                width=width,
                height=height,
                aspect_ratio=round(aspect, 2),
                white_ratio=round(white_ratio, 3),
                low_sat_ratio=round(low_sat_ratio, 3),
                h_lines=h_lines,
                v_lines=v_lines,
            )
    except Exception as exc:
        return DetectionResult(
            is_schedule=False,
            reason=f"invalid_image({exc})",
            width=0,
            height=0,
            aspect_ratio=0.0,
            white_ratio=0.0,
            low_sat_ratio=0.0,
            h_lines=0,
            v_lines=0,
        )


def has_schedule_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    """Check if message text contains any configured keyword (case-insensitive)."""
    if not text or not keywords:
        return False
    lowered = text.lower()
    return any(kw in lowered for kw in keywords)


def should_accept_message(
    text: str,
    image_bytes: bytes,
    filter_mode: str,
    keywords: tuple[str, ...],
) -> tuple[bool, str]:
    """Decide whether an image message should be accepted as a schedule."""
    if filter_mode == "all":
        return True, "mode=all"

    kw_match = has_schedule_keyword(text, keywords)
    if filter_mode == "keywords":
        return (True, "keyword_match") if kw_match else (False, "no_keyword")

    # filter_mode == "smart"
    if kw_match:
        return True, "keyword_match"

    detection = analyze_schedule_image(image_bytes)
    return detection.is_schedule, detection.reason
