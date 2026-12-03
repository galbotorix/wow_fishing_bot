from collections import deque
from pathlib import Path
from typing import Optional

import cv2
import numpy as np

from core.screenshot_frame import ScreenshotFrame
from support.app_error_handling import TemplateNotFoundError, handle_errors
from support.app_logging import get_logger
from support.constants import assets_dir_name, templates_dir_name, bobber_template_file_name, \
    use_bobber_marker, bobber_marker_template_file_name, bobber_marker_match_threshold, bobber_marker_scales, \
    bobber_offset_from_marker, bobber_search_window_below_marker, bobber_near_marker_match_threshold, \
    bobber_near_marker_max_distance, \
    bobber_match_threshold, bobber_match_scales, bobber_search_region_x_fraction, \
    bobber_search_region_y_fraction, bobber_motion_check_radius, \
    bobber_motion_min_diff, bobber_color_check_radius, bobber_color_min_saturation, bobber_color_min_value, \
    bobber_color_blue_hue_range, bobber_color_red_hue_ranges, bobber_color_min_blue_pixels, \
    bobber_color_red_min_saturation, \
    bobber_color_min_red_pixels, bobber_color_fallback_min_blob_area, bobber_color_fallback_max_pair_distance, \
    bobber_color_fallback_search_radius, bobber_fallback_seed_candidates, bobber_fallback_seed_min_distance, \
    splash_region_radius, splash_brightness_threshold, splash_pixel_ratio_threshold, \
    splash_detection_mode, splash_motion_region_radius, splash_motion_baseline_frames, \
    splash_motion_spike_factor, splash_motion_min_diff, splash_motion_pixel_threshold, \
    splash_motion_min_changed_ratio, splash_motion_background_min_diff, \
    splash_motion_background_min_changed_ratio, splash_motion_background_history, \
    splash_motion_radius_per_bobber_height, splash_motion_min_radius, splash_motion_max_radius, \
    splash_motion_use_calm_check, live_capture_margin

logger = get_logger(__name__)


class ObjectDetection:
    """
    Classic (non-ML) computer-vision detection used by the fishing state
    machine:
      - find_bobber(): locates the bobber via multi-scale template
        matching over the whole frame.
      - detect_splash(): detects a splash via a bright-pixel-ratio
        heuristic in a small region around the known bobber position.
        A rigid template match was tried first but is fundamentally
        unreliable for this: the splash is a randomly-scattered
        particle/foam effect whose exact pixel layout differs every
        time, even though its general brightness/density is a
        consistent and repeatable signal across real gameplay sessions.
    """

    def __init__(self):
        project_root = Path(__file__).parent.parent
        templates_dir = project_root / assets_dir_name / templates_dir_name

        self.bobber_template_gray: Optional[np.ndarray] = self.__load_template_gray(
            templates_dir / bobber_template_file_name
        )
        self.bobber_marker_template_gray: Optional[np.ndarray] = self.__load_template_gray(
            templates_dir / bobber_marker_template_file_name
        ) if use_bobber_marker else None

        # How the last find_bobber() result was obtained: "marker+template",
        # "marker", "template", "color" (or None if not found).
        self.last_bobber_source: Optional[str] = None
        # Where the last find_bobber_marker() found the cog (screen coords), if any.
        self.last_marker_position: Optional[tuple[int, int]] = None

        # Height in pixels of the last template match found by find_bobber()
        # (None if unknown, e.g. found via the color fallback). Used to scale
        # the motion-splash watch area to how big the bobber looks on screen.
        self.last_bobber_height: Optional[int] = None

        # State for motion-based splash detection; cleared before every cast.
        self._previous_splash_region: Optional[np.ndarray] = None
        self._motion_baseline_diffs: list[float] = []
        self._calm_regions: list[np.ndarray] = []
        self._motion_radius: Optional[int] = None
        # Live mode (frames much closer together than the tuning spacing):
        # recent (timestamp, region) pairs to pick a comparison frame from,
        # and when the baseline / calm picture last learned from a frame.
        self._motion_history: deque = deque()
        self._last_learn_time: Optional[float] = None
        # Numbers from the last motion check, for the bot's once-a-second
        # summary log: mean_diff, required_diff, changed_ratio, learning.
        self.last_motion_check: Optional[dict] = None

    @staticmethod
    def __load_template_gray(template_path: Path) -> Optional[np.ndarray]:
        """
        Loads a template image as grayscale. Returns None (and logs a
        warning) if the file doesn't exist yet, so the bot can still run
        before a real template image is supplied.
        """
        if not template_path.exists():
            logger.warning(
                "Template not found at %s; detection using it will always return a negative "
                "result until a template image is placed there.", template_path
            )
            return None

        template = cv2.imread(str(template_path), cv2.IMREAD_GRAYSCALE)
        if template is None:
            logger.error("Failed to load template image at %s (file exists but could not be decoded)",
                         template_path)
            raise TemplateNotFoundError(f"Failed to load template image at {template_path}")

        return template

    @staticmethod
    def __multi_scale_match(search_image_gray: np.ndarray, template_gray: np.ndarray,
                             scales: list[float]) -> tuple[float, tuple[int, int], tuple[int, int]]:
        """
        Runs cv2.matchTemplate at several scaled versions of
        `template_gray` against `search_image_gray`, returning the best
        (score, top_left_location, (template_height, template_width))
        found across all scales. This makes matching robust to the
        template having been captured at a different camera zoom level
        than the current one.
        """
        best_score = -1.0
        best_loc = (0, 0)
        best_shape = template_gray.shape[:2]

        search_height, search_width = search_image_gray.shape[:2]
        original_height, original_width = template_gray.shape[:2]

        for scale in scales:
            scaled_height = max(1, int(original_height * scale))
            scaled_width = max(1, int(original_width * scale))
            if scaled_height >= search_height or scaled_width >= search_width:
                continue

            resized_template = cv2.resize(template_gray, (scaled_width, scaled_height))
            result = cv2.matchTemplate(search_image_gray, resized_template, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(result)

            if max_val > best_score:
                best_score = max_val
                best_loc = max_loc
                best_shape = (scaled_height, scaled_width)

        return best_score, best_loc, best_shape

    @staticmethod
    def __top_n_match_locations(search_image_gray: np.ndarray, template_gray: np.ndarray,
                                 scales: list[float], n: int,
                                 min_distance: int) -> list[tuple[float, tuple[int, int], tuple[int, int]]]:
        """
        Like __multi_scale_match, but returns up to `n` distinct
        (score, top_left_location, (height, width)) results across all
        scales, sorted best-first, instead of just the single best.

        "Distinct" means mutually separated by at least `min_distance`
        pixels -- otherwise matches from adjacent scales/pixels at
        essentially the same spot would dominate the top-N instead of
        genuinely different candidate locations. This matters because
        the single global-best-scoring location is not always the real
        bobber: an unrelated spot elsewhere can occasionally score
        almost identically, so trying several distinct candidates as
        fallback seeds is far more robust than trusting only the best one.
        """
        all_results = []
        search_height, search_width = search_image_gray.shape[:2]
        original_height, original_width = template_gray.shape[:2]

        for scale in scales:
            scaled_height = max(1, int(original_height * scale))
            scaled_width = max(1, int(original_width * scale))
            if scaled_height >= search_height or scaled_width >= search_width:
                continue

            resized_template = cv2.resize(template_gray, (scaled_width, scaled_height))
            result = cv2.matchTemplate(search_image_gray, resized_template, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(result)
            all_results.append((max_val, max_loc, (scaled_height, scaled_width)))

        all_results.sort(key=lambda r: r[0], reverse=True)

        selected: list[tuple[float, tuple[int, int], tuple[int, int]]] = []
        for score, loc, shape in all_results:
            if len(selected) >= n:
                break
            is_distinct = all(
                ((loc[0] - other_loc[0]) ** 2 + (loc[1] - other_loc[1]) ** 2) ** 0.5 >= min_distance
                for _, other_loc, _ in selected
            )
            if is_distinct:
                selected.append((score, loc, shape))

        return selected

    def find_bobber_marker(self, frame: ScreenshotFrame,
                           frame_gray_full: Optional[np.ndarray] = None) -> Optional[tuple[tuple[int, int], float]]:
        """
        Finds the addon's cog icon drawn above the bobber, anywhere on the
        screen. Returns ((x, y) in screen coordinates, matched scale) or None.
        """
        self.last_marker_position = None
        if self.bobber_marker_template_gray is None:
            return None
        if frame_gray_full is None:
            frame_gray_full = cv2.cvtColor(frame.image, cv2.COLOR_BGR2GRAY)

        best = (-1.0, None, 1.0, (0, 0))
        for scale in bobber_marker_scales:
            template = cv2.resize(self.bobber_marker_template_gray, None, fx=scale, fy=scale,
                                  interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
            if template.shape[0] > frame_gray_full.shape[0] or template.shape[1] > frame_gray_full.shape[1]:
                continue
            result = cv2.matchTemplate(frame_gray_full, template, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(result)
            if max_val > best[0]:
                best = (max_val, max_loc, scale, template.shape[:2])

        score, loc, scale, (h, w) = best
        if loc is None or score < bobber_marker_match_threshold:
            logger.info("Bobber marker (cog) not found: best score %.3f < %.3f.", max(score, 0.0),
                        bobber_marker_match_threshold)
            return None
        position = (frame.origin[0] + loc[0] + w // 2, frame.origin[1] + loc[1] + h // 2)
        self.last_marker_position = position
        logger.info("Bobber marker (cog) found at screen %s, score %.3f, scale %.1f.", position, score, scale)
        return position, scale

    def __find_bobber_below_marker(self, frame: ScreenshotFrame, frame_gray_full: np.ndarray,
                                   marker_position: tuple[int, int], marker_scale: float) -> tuple[int, int]:
        """
        Looks for the bobber image in a small window just below the cog,
        with a looser threshold (the cog already pins it down). If even
        that fails -- e.g. the bobber is half under a wave -- uses the
        measured average offset from the cog, which is close enough to
        watch for the bite.
        """
        mx = marker_position[0] - frame.origin[0]
        my = marker_position[1] - frame.origin[1]
        left, right, top, bottom = (int(round(v * marker_scale)) for v in bobber_search_window_below_marker)
        height, width = frame_gray_full.shape[:2]
        x0, x1 = max(0, mx + left), min(width, mx + right)
        y0, y1 = max(0, my + top), min(height, my + bottom)
        window = frame_gray_full[y0:y1, x0:x1]

        best = (-1.0, None, (0, 0))
        if self.bobber_template_gray is not None and window.size:
            for scale in bobber_match_scales:
                template = cv2.resize(self.bobber_template_gray, None, fx=scale, fy=scale)
                if template.shape[0] > window.shape[0] or template.shape[1] > window.shape[1]:
                    continue
                _, max_val, _, max_loc = cv2.minMaxLoc(cv2.matchTemplate(window, template, cv2.TM_CCOEFF_NORMED))
                if max_val > best[0]:
                    best = (max_val, max_loc, template.shape[:2])

        dx, dy = bobber_offset_from_marker
        usual = (marker_position[0] + int(round(dx * marker_scale)), marker_position[1] + int(round(dy * marker_scale)))

        score, loc, (th, tw) = best
        position = None
        if loc is not None:
            position = (frame.origin[0] + x0 + loc[0] + tw // 2, frame.origin[1] + y0 + loc[1] + th // 2)
        close_enough = position is not None and max(abs(position[0] - usual[0]), abs(position[1] - usual[1])) \
            <= bobber_near_marker_max_distance * marker_scale
        if close_enough and score >= bobber_near_marker_match_threshold:
            self.last_bobber_height = int(th)
            self.last_bobber_source = "marker+template"
            logger.info("Bobber found below the cog at screen %s, score %.3f, size %dpx tall.", position, score, th)
            return position

        self.last_bobber_height = int(round(45 * marker_scale))  # typical bobber size seen with the cog
        self.last_bobber_source = "marker"
        logger.info("Bobber image not clear below the cog (best %.3f at %s); using the usual offset: %s.",
                    max(score, 0.0), position, usual)
        return usual

    @handle_errors()
    def find_bobber(self, frame: ScreenshotFrame) -> Optional[tuple[int, int]]:
        """
        Locates the bobber inside `frame` via multi-scale template
        matching (robust to camera zoom differences between when
        bobber.jpg was captured and the current session). Returns the
        bobber's (x, y) position in absolute screen coordinates, or None
        if no sufficiently confident match is found at any scale and the
        color-blob fallback (see below) also fails.

        The search is restricted to a central bounding box
        (`bobber_search_region_x_fraction` / `_y_fraction`), confirmed
        directly against real gameplay: the bobber only ever lands
        within a fairly constrained central region, never near the
        screen edges/corners (sky/wall/UI elements, the action bar,
        etc. all live outside this box) -- several of which were
        confirmed to otherwise produce persistent false-positive matches.
        """
        full_height, full_width = frame.image.shape[:2]
        x_start, x_end = self.__fraction_bounds(full_width, bobber_search_region_x_fraction)
        y_start, y_end = self.__fraction_bounds(full_height, bobber_search_region_y_fraction)

        if self.bobber_template_gray is None:
            logger.info("Bobber template not loaded; cannot locate the bobber.")
            return None

        frame_gray_full = cv2.cvtColor(frame.image, cv2.COLOR_BGR2GRAY)
        self.last_bobber_source = None

        # Preferred: find the addon's cog marker, then the bobber just below it.
        marker = self.find_bobber_marker(frame, frame_gray_full)
        if marker is not None:
            return self.__find_bobber_below_marker(frame, frame_gray_full, *marker)

        frame_gray = frame_gray_full[y_start:y_end, x_start:x_end]
        template_height, template_width = self.bobber_template_gray.shape[:2]

        if frame_gray.shape[0] < template_height or frame_gray.shape[1] < template_width:
            logger.warning("Search region is smaller than the bobber template; skipping template match.")
            return None

        candidates = self.__top_n_match_locations(
            frame_gray, self.bobber_template_gray, bobber_match_scales,
            bobber_fallback_seed_candidates, bobber_fallback_seed_min_distance
        )
        if not candidates:
            logger.info("Bobber NOT found (no template match candidates at all).")
            return None

        best_val, best_loc, (best_matched_height, best_matched_width) = candidates[0]
        self.last_bobber_height = None
        best_local_x = best_loc[0] + best_matched_width // 2 + x_start
        best_local_y = best_loc[1] + best_matched_height // 2 + y_start
        best_screen_x = frame.origin[0] + best_local_x
        best_screen_y = frame.origin[1] + best_local_y

        if best_val >= bobber_match_threshold:
            self.last_bobber_height = int(best_matched_height)
            self.last_bobber_source = "template"
            logger.info("Bobber found at screen (%d, %d), score %.3f (threshold %.3f), size %dpx tall",
                        best_screen_x, best_screen_y, best_val, bobber_match_threshold, best_matched_height)
            return best_screen_x, best_screen_y

        logger.info(
            "Template match below threshold: best score %.3f < %.3f (best guess was at screen (%d, %d)); "
            "trying color-blob fallback near %d candidate location(s).",
            best_val, bobber_match_threshold, best_screen_x, best_screen_y, len(candidates)
        )

        # The single global-best-scoring location is not always the real
        # bobber -- an unrelated location elsewhere can occasionally
        # score almost identically. Try each distinct candidate as a
        # fallback seed in turn, not just the best one.
        for score, loc, (matched_height, matched_width) in candidates:
            local_x = loc[0] + matched_width // 2 + x_start
            local_y = loc[1] + matched_height // 2 + y_start
            seed_position = (local_x, local_y)

            fallback_position = self.__find_bobber_by_color(frame, x_start, x_end, y_start, y_end, seed_position)
            if fallback_position is not None:
                self.last_bobber_height = int(matched_height)
                self.last_bobber_source = "color"
                logger.info("Bobber found via color-blob fallback at screen %s (seed score %.3f).",
                            fallback_position, score)
                return fallback_position

        logger.info("Bobber NOT found (template match and color-blob fallback both failed).")
        return None

    @staticmethod
    def __fraction_bounds(size: int, fraction_range: tuple[float, float]) -> tuple[int, int]:
        """Converts a (low, high) fraction range into (start, end) pixel bounds for a dimension of length `size`."""
        low, high = fraction_range
        return int(size * low), int(size * high)

    @staticmethod
    def __find_bobber_by_color(frame: ScreenshotFrame, x_start: int, x_end: int, y_start: int, y_end: int,
                                seed_position: Optional[tuple[int, int]]) -> Optional[tuple[int, int]]:
        """
        Locates the bobber by looking for a blue-ish blob positioned
        near a red-ish blob (the two feathers), independent of exact
        template shape/size -- far more robust to camera zoom/angle
        changes than grayscale template matching, since hue is much
        more stable than silhouette across those changes.

        If `seed_position` is given (the template match's rough guess,
        in local frame coordinates), the color search is narrowed down
        to just `bobber_color_fallback_search_radius` around it instead
        of the whole central bounding box. This matters a lot in
        practice: real gameplay screenshots contain many small stray
        blue/red specks (water highlights, distant foliage, etc.), and
        scanning the full central region made the nearest-pair heuristic
        prone to latching onto unrelated noise far from the real
        bobber. Falls back to the full central region only if no seed
        is available (template not loaded at all).

        Returns the midpoint between the closest blue/red blob pair (in
        absolute screen coordinates) if one is found within
        `bobber_color_fallback_max_pair_distance`, else None.
        """
        if seed_position is not None:
            seed_x, seed_y = seed_position
            r = bobber_color_fallback_search_radius
            x_start = max(x_start, seed_x - r)
            x_end = min(x_end, seed_x + r)
            y_start = max(y_start, seed_y - r)
            y_end = min(y_end, seed_y + r)

        region_bgr = frame.image[y_start:y_end, x_start:x_end]
        if region_bgr.size == 0:
            return None

        hsv = cv2.cvtColor(region_bgr, cv2.COLOR_BGR2HSV)
        saturation_value_lower = (bobber_color_min_saturation, bobber_color_min_value)

        blue_low, blue_high = bobber_color_blue_hue_range
        blue_mask = cv2.inRange(hsv, (blue_low,) + saturation_value_lower, (blue_high, 255, 255))

        # Red feather: require strong saturation, so dull orange shore /
        # reflections can't stand in for it.
        red_lower = (max(bobber_color_min_saturation, bobber_color_red_min_saturation), bobber_color_min_value)
        red_mask = np.zeros(hsv.shape[:2], dtype=np.uint8)
        for red_low, red_high in bobber_color_red_hue_ranges:
            red_mask |= cv2.inRange(hsv, (red_low,) + red_lower, (red_high, 255, 255))

        blue_centroids = ObjectDetection.__blob_centroids(blue_mask)
        red_centroids = ObjectDetection.__blob_centroids(red_mask)

        if not blue_centroids or not red_centroids:
            return None

        best_distance = float("inf")
        best_pair = None
        for bx, by in blue_centroids:
            for rx, ry in red_centroids:
                distance = ((bx - rx) ** 2 + (by - ry) ** 2) ** 0.5
                if distance < best_distance:
                    best_distance = distance
                    best_pair = ((bx, by), (rx, ry))

        if best_pair is None or best_distance > bobber_color_fallback_max_pair_distance:
            return None

        (bx, by), (rx, ry) = best_pair
        local_x = int((bx + rx) / 2) + x_start
        local_y = int((by + ry) / 2) + y_start
        return frame.origin[0] + local_x, frame.origin[1] + local_y

    @staticmethod
    def __blob_centroids(mask: np.ndarray) -> list[tuple[float, float]]:
        """Returns the (x, y) centroid of every connected component in `mask` at least bobber_color_fallback_min_blob_area pixels large."""
        num_labels, _, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
        return [
            (centroids[i][0], centroids[i][1])
            for i in range(1, num_labels)
            if stats[i, cv2.CC_STAT_AREA] >= bobber_color_fallback_min_blob_area
        ]

    @handle_errors()
    def is_bobber_candidate_static(self, frame_a: ScreenshotFrame, frame_b: ScreenshotFrame,
                                    position: tuple[int, int]) -> bool:
        """
        Returns True if the small area around `position` is suspiciously
        frozen (near pixel-identical) between `frame_a` and `frame_b`.

        Template matching can occasionally lock onto a static background
        or UI element that happens to resemble the bobber template --
        real water (with a real bobber floating on it) always has at
        least subtle ripple motion, so a completely static match is a
        strong signal of a false positive.
        """
        region_a = self.__extract_region(frame_a, position, bobber_motion_check_radius)
        region_b = self.__extract_region(frame_b, position, bobber_motion_check_radius)
        if region_a is None or region_b is None or region_a.shape != region_b.shape:
            # Can't compare -- don't block on an inconclusive check.
            return False

        diff = cv2.absdiff(region_a, region_b)
        max_diff = int(diff.sum(axis=2).max())
        is_static = max_diff < bobber_motion_min_diff

        logger.info("Motion check near %s: max pixel diff=%d (min required=%d) -> %s",
                    position, max_diff, bobber_motion_min_diff, "STATIC (likely false positive)" if is_static
                    else "moving (real water)")
        return is_static

    @handle_errors()
    def has_bobber_feather_colors(self, frame: ScreenshotFrame, position: tuple[int, int]) -> bool:
        """
        Returns True if a small area around `position` contains both a
        blue-ish and a red-ish pixel cluster, matching the bobber's two
        distinctive feather colors.

        Template matching works purely on grayscale and ignores color
        entirely. Plain water never has these saturated colors, so this
        is a strong additional confirmation signal (alongside the motion
        check) to reject false positives. Calibrated directly against
        the real bobber.jpg template (100 blue / 25 red pixels out of
        644 total) vs. a plain water patch (0 of each).
        """
        region = self.__extract_region(frame, position, bobber_color_check_radius)
        if region is None:
            # Can't check -- don't block on an inconclusive check.
            return True

        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        saturation_value_lower = (0, bobber_color_min_saturation, bobber_color_min_value)
        saturation_value_upper = (0, 255, 255)

        blue_low, blue_high = bobber_color_blue_hue_range
        blue_mask = cv2.inRange(
            hsv, (blue_low,) + saturation_value_lower[1:], (blue_high,) + saturation_value_upper[1:]
        )
        blue_count = int(np.count_nonzero(blue_mask))

        red_count = 0
        red_min_saturation = max(bobber_color_min_saturation, bobber_color_red_min_saturation)
        for red_low, red_high in bobber_color_red_hue_ranges:
            red_mask = cv2.inRange(
                hsv, (red_low, red_min_saturation, bobber_color_min_value), (red_high,) + saturation_value_upper[1:]
            )
            red_count += int(np.count_nonzero(red_mask))

        has_colors = blue_count >= bobber_color_min_blue_pixels and red_count >= bobber_color_min_red_pixels

        logger.info(
            "Color check near %s: blue=%d (min %d), red=%d (min %d) -> %s",
            position, blue_count, bobber_color_min_blue_pixels, red_count, bobber_color_min_red_pixels,
            "feather colors present" if has_colors else "MISSING (likely false positive)"
        )
        return has_colors

    @staticmethod
    def __extract_region(frame: ScreenshotFrame, position: tuple[int, int], radius: int) -> Optional[np.ndarray]:
        """Crops a square BGR region of the given radius around `position` (absolute screen coordinates)."""
        local_x = position[0] - frame.origin[0]
        local_y = position[1] - frame.origin[1]

        height, width = frame.image.shape[:2]
        x_start = max(0, local_x - radius)
        x_end = min(width, local_x + radius)
        y_start = max(0, local_y - radius)
        y_end = min(height, local_y + radius)

        if x_start >= x_end or y_start >= y_end:
            return None

        return frame.image[y_start:y_end, x_start:x_end]

    def reset_splash_watch(self) -> None:
        """
        Forgets everything the motion detector learned about the previous
        cast. Must be called before every new cast, since the bobber lands
        somewhere new and the water there moves differently.
        """
        self._previous_splash_region = None
        self._motion_baseline_diffs = []
        self._calm_regions = []
        self._motion_radius = None
        self._motion_history = deque()
        self._last_learn_time = None
        self.last_motion_check = None

    def splash_watch_radius(self) -> int:
        """
        Half-size of the box the live splash watch needs to grab around the
        bobber: enough for both detectors' watch areas plus a margin.
        """
        motion_radius = self._motion_radius or self.motion_radius_for_bobber_height(self.last_bobber_height)
        return max(motion_radius, splash_region_radius) + live_capture_margin

    @handle_errors()
    def detect_splash(self, frame: ScreenshotFrame, bobber_position: tuple[int, int],
                      mode: Optional[str] = None, compare_interval: Optional[float] = None) -> bool:
        """
        Detects a bite using the detector chosen by `splash_detection_mode`
        ("motion", "brightness" or "either"), or by `mode` if given.

        The motion detector needs to see consecutive frames from the same
        cast, so call this once per captured frame and call
        reset_splash_watch() before each new cast.

        `compare_interval` (seconds) is for live watching, where frames come
        faster than the motion thresholds were tuned for: see
        detect_splash_by_motion().
        """
        mode = mode or splash_detection_mode
        if mode == "brightness":
            return self.detect_splash_by_brightness(frame, bobber_position, quiet=compare_interval is not None)
        if mode == "motion":
            return self.detect_splash_by_motion(frame, bobber_position, compare_interval)
        if mode == "either":
            # Evaluate both so the motion detector always sees every frame.
            by_motion = self.detect_splash_by_motion(frame, bobber_position, compare_interval)
            by_brightness = self.detect_splash_by_brightness(frame, bobber_position,
                                                             quiet=compare_interval is not None)
            return by_motion or by_brightness
        raise ValueError(f"Unknown splash_detection_mode: {mode!r} (use 'motion', 'brightness' or 'either')")

    @staticmethod
    def motion_radius_for_bobber_height(bobber_height: Optional[int]) -> int:
        """Size of the motion watch area for a bobber that looks `bobber_height` pixels tall."""
        if not bobber_height:
            return splash_motion_region_radius
        radius = int(round(bobber_height * splash_motion_radius_per_bobber_height))
        return max(splash_motion_min_radius, min(splash_motion_max_radius, radius))

    @handle_errors()
    def detect_splash_by_motion(self, frame: ScreenshotFrame, bobber_position: tuple[int, int],
                                compare_interval: Optional[float] = None) -> bool:
        """
        Detects a bite as a sudden burst of movement around the bobber,
        regardless of what the splash animation looks like.

        Each frame is compared with an earlier one. The first
        `splash_motion_baseline_frames` comparisons learn how much the
        water normally changes (ripples, bobber bobbing). After that, a
        frame counts as a bite when its change is both
          - at least `splash_motion_spike_factor` x the normal change, and
          - above the absolute floors `splash_motion_min_diff` and
            `splash_motion_min_changed_ratio`,
        so tiny noise on perfectly still water can't trigger it.

        Without `compare_interval` the earlier frame is simply the previous
        one (the bot used to check every ~0.1-0.2s, which the thresholds
        were tuned on). With it -- live watching, e.g. 30 frames a second --
        every frame is compared with the frame from about `compare_interval`
        seconds before it (by frame.timestamp), so the change measured is
        the same as at the tuned spacing, just checked on every frame. The
        learned baseline is also only updated once per `compare_interval`,
        so it still covers the same stretch of time as before.
        """
        live = bool(compare_interval)
        log = logger.debug if live else logger.info  # live: ~30 checks/s, too many for the log
        if self._motion_radius is None:
            self._motion_radius = self.motion_radius_for_bobber_height(self.last_bobber_height)
        region_gray = self.__extract_region_gray(frame, bobber_position, self._motion_radius)
        if region_gray is None:
            return False
        # Light blur so compression noise / single-pixel shimmer doesn't count as motion.
        region_gray = cv2.GaussianBlur(region_gray, (5, 5), 0)

        if live:
            now = frame.timestamp
            # Small tolerance so frames ~exactly compare_interval apart count (timer jitter).
            min_age = compare_interval * 0.9
            previous = None
            for t, region in reversed(self._motion_history):
                if now - t >= min_age:
                    previous = region
                    break
            self._motion_history.append((now, region_gray))
            # Keep only the newest frame that's already old enough, plus everything newer.
            while len(self._motion_history) >= 2 and now - self._motion_history[1][0] >= min_age:
                self._motion_history.popleft()
            learn_now = self._last_learn_time is None or now - self._last_learn_time >= min_age
        else:
            previous = self._previous_splash_region
            self._previous_splash_region = region_gray
            now = None
            learn_now = True

        if previous is None or previous.shape != region_gray.shape:
            if not live or not self._calm_regions:
                self._calm_regions = [region_gray]
                log("Motion splash check near %s: first frame, learning water motion (watch radius %dpx).",
                    bobber_position, self._motion_radius)
            self.last_motion_check = {"mean_diff": 0.0, "required_diff": 0.0, "changed_ratio": 0.0,
                                      "learning": True}
            return False

        # Check 1: sudden change since the earlier frame.
        abs_diff = cv2.absdiff(region_gray, previous)
        mean_diff = float(abs_diff.mean())
        changed_ratio = float(np.count_nonzero(abs_diff > splash_motion_pixel_threshold)) / abs_diff.size

        if len(self._motion_baseline_diffs) < splash_motion_baseline_frames:
            if learn_now:
                self._motion_baseline_diffs.append(mean_diff)
                self._calm_regions.append(region_gray)
                self._last_learn_time = now
                log("Motion splash check near %s: learning water motion (%d/%d), diff=%.2f",
                    bobber_position, len(self._motion_baseline_diffs), splash_motion_baseline_frames, mean_diff)
            self.last_motion_check = {"mean_diff": mean_diff, "required_diff": 0.0, "changed_ratio": changed_ratio,
                                      "learning": True}
            return False

        baseline = float(np.median(self._motion_baseline_diffs))
        required_diff = max(splash_motion_min_diff, baseline * splash_motion_spike_factor)
        spike = mean_diff >= required_diff and changed_ratio >= splash_motion_min_changed_ratio

        # Check 2: how different this screenshot is from the calm water.
        calm = np.median(np.stack(self._calm_regions), axis=0).astype(np.uint8)
        bg_diff = cv2.absdiff(region_gray, calm)
        bg_mean = float(bg_diff.mean())
        bg_ratio = float(np.count_nonzero(bg_diff > splash_motion_pixel_threshold)) / bg_diff.size
        disturbed = splash_motion_use_calm_check and \
            bg_mean >= splash_motion_background_min_diff and \
            bg_ratio >= splash_motion_background_min_changed_ratio

        is_splash = spike or disturbed
        self.last_motion_check = {"mean_diff": mean_diff, "required_diff": required_diff,
                                  "changed_ratio": changed_ratio, "learning": False}
        (logger.info if is_splash else log)(
            "Motion splash check near %s: frame-diff=%.2f (need %.2f) changed=%.3f (need %.3f) | "
            "vs-calm=%.2f (need %.2f) changed=%.3f (need %.3f) -> %s",
            bobber_position, mean_diff, required_diff, changed_ratio, splash_motion_min_changed_ratio,
            bg_mean, splash_motion_background_min_diff, bg_ratio,
            splash_motion_background_min_changed_ratio, "SPLASH" if is_splash else "no splash")

        if not is_splash and learn_now:
            # Keep both references current (lighting, slow drift) with rolling windows.
            self._motion_baseline_diffs.append(mean_diff)
            self._motion_baseline_diffs = self._motion_baseline_diffs[-max(splash_motion_baseline_frames, 8):]
            self._calm_regions.append(region_gray)
            self._calm_regions = self._calm_regions[-splash_motion_background_history:]
            self._last_learn_time = now
        return is_splash

    @handle_errors()
    def detect_splash_by_brightness(self, frame: ScreenshotFrame, bobber_position: tuple[int, int],
                                    quiet: bool = False) -> bool:
        """
        Detects a splash via a bright-pixel-ratio heuristic in a small
        region around `bobber_position` (absolute screen coordinates).

        Normal water/bobber pixels are rarely above
        `splash_brightness_threshold`, while a real splash's white
        foam/particles push a small but consistent fraction of pixels
        in the region above it. Validated against 3 independent real
        screenshots: ratio was exactly 0.0 on every non-splash frame
        and 0.004-0.009 on every confirmed real splash frame.
        """
        region_gray = self.__extract_region_gray(frame, bobber_position, splash_region_radius)
        if region_gray is None:
            return False

        bright_pixel_count = int(np.count_nonzero(region_gray > splash_brightness_threshold))
        bright_ratio = bright_pixel_count / region_gray.size if region_gray.size else 0.0

        is_splash = bright_ratio >= splash_pixel_ratio_threshold
        (logger.debug if quiet and not is_splash else logger.info)("Splash check near %s: bright_ratio=%.4f, threshold=%.4f -> %s",
                    bobber_position, bright_ratio, splash_pixel_ratio_threshold,
                    "SPLASH" if is_splash else "no splash")
        return is_splash

    @staticmethod
    def __extract_region_gray(frame: ScreenshotFrame, bobber_position: tuple[int, int],
                              radius: int) -> Optional[np.ndarray]:
        """
        Crops a square grayscale region of `radius` pixels around
        `bobber_position`, converted from absolute screen coordinates to
        frame-local pixel coordinates.
        """
        local_x = bobber_position[0] - frame.origin[0]
        local_y = bobber_position[1] - frame.origin[1]

        height, width = frame.image.shape[:2]
        x_start = max(0, local_x - radius)
        x_end = min(width, local_x + radius)
        y_start = max(0, local_y - radius)
        y_end = min(height, local_y + radius)

        if x_start >= x_end or y_start >= y_end:
            logger.warning("Bobber position %s is outside the captured frame; skipping splash check.",
                            bobber_position)
            return None

        region = frame.image[y_start:y_end, x_start:x_end]
        return cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
