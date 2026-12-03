import threading
from collections import deque
from pathlib import Path
from time import perf_counter, strftime, time
from typing import Optional

import cv2
import mss.tools
import numpy as np
from mss import MSS
from mss.base import MSSBase

from core.screenshot_frame import ScreenshotFrame
from support.app_error_handling import InvalidMonitorError, handle_errors
from support.app_logging import get_logger
from support.constants import monitor_number_where_the_screenshot_is_taken, \
    screenshot_area, screenshots_output_dir_name, capture_full_screen, auto_select_monitor_from_game_window, \
    bite_clip_seconds, max_saved_bite_clips
from support.window_utils import get_game_window, get_window_rect


logger = get_logger(__name__)


class ScreenshotCapture:
    def __init__(self):
        # Choose where screenshots are saved; created automatically if it doesn't exist
        project_root = Path(__file__).parent.parent
        self.output_dir = project_root / screenshots_output_dir_name
        self.output_dir.mkdir(exist_ok=True)
        self._last_logged_monitor: Optional[int] = None
        # Screen rectangle of the monitor used by the last full capture; live
        # watch-area grabs are kept inside it.
        self._last_monitor_rect: Optional[dict] = None
        # Long-lived mss session for the live watch-area grabs. mss sessions
        # belong to the thread that opened them (GDI handles on Windows), and
        # the bot runs on a background thread, so one is kept per thread.
        self._live = threading.local()
        # Recent live frames (perf_counter time, grayscale image, origin) for bite clips.
        self._clip_frames: deque = deque()
        self._clip_start_time: Optional[float] = None

    @staticmethod
    def monitor_index_for_point(monitors: list[dict], x: int, y: int) -> Optional[int]:
        """
        Index (1..n, mss numbering) of the monitor containing screen point
        (x, y), or None. monitors[0] is mss's "all monitors" box and is skipped.
        """
        for index, mon in enumerate(monitors[1:], start=1):
            if mon["left"] <= x < mon["left"] + mon["width"] and mon["top"] <= y < mon["top"] + mon["height"]:
                return index
        return None

    def __choose_monitor_number(self, sct: MSSBase) -> int:
        """
        The monitor the game window is on (by the window's centre), when
        auto_select_monitor_from_game_window is on and a game window is
        known; otherwise monitor_number_where_the_screenshot_is_taken.
        """
        chosen = monitor_number_where_the_screenshot_is_taken
        reason = "configured"
        if auto_select_monitor_from_game_window:
            rect = get_window_rect(get_game_window())
            if rect is not None:
                left, top, right, bottom = rect
                index = self.monitor_index_for_point(sct.monitors, (left + right) // 2, (top + bottom) // 2)
                if index is not None:
                    chosen, reason = index, "game window is on it"
        if chosen != self._last_logged_monitor:
            mon = sct.monitors[chosen] if 0 <= chosen < len(sct.monitors) else {}
            logger.info("Capturing monitor %d (%s): %s", chosen, reason,
                        {k: mon.get(k) for k in ("left", "top", "width", "height")})
            self._last_logged_monitor = chosen
        return chosen

    @staticmethod
    def __get_information_of_monitor(
        sct: MSSBase, monitor_number: int = monitor_number_where_the_screenshot_is_taken
    ) -> dict:
        """
        Returns mss's monitor info dict (top/left/width/height/...) for
        the given monitor index, reusing an already-open MSS session.
        """
        try:
            mon = sct.monitors[monitor_number]
        except IndexError as error:
            raise InvalidMonitorError(
                f"Invalid monitor_number {monitor_number}; "
                f"available monitors: 0..{len(sct.monitors) - 1}"
            ) from error

        logger.debug("Monitor %s info: %s", monitor_number, mon)
        return mon

    @handle_errors()
    def capture_screenshot(self, screenshot_number: int, save: bool = True) -> ScreenshotFrame:
        """
        Grabs the configured monitor/region. With save=False the image is
        only kept in memory (much faster -- writing a 1080p PNG is most of
        the cost of a capture), which lets the splash watch sample often.
        """
        with MSS() as sct:
            # Get information of the configured monitor (single session,
            # reused for every grab below).
            monitor_number = self.__choose_monitor_number(sct)
            mon = self.__get_information_of_monitor(sct, monitor_number)

            # Capture either the entire monitor, or a cropped region
            # offset from the monitor's top-left corner by the
            # configured pixel amounts, depending on capture_full_screen.
            if capture_full_screen:
                region = {
                    "top": mon["top"],
                    "left": mon["left"],
                    "width": mon["width"],
                    "height": mon["height"],
                }
            else:
                region = {
                    "top": mon["top"] + screenshot_area["pixels_from_top"],
                    "left": mon["left"] + screenshot_area["pixels_from_left"],
                    "width": screenshot_area["width"],
                    "height": screenshot_area["height"],
                }

            # Include the iteration index so each screenshot gets a unique filename
            filename = "sct-mon{mon}_{top}x{left}_{width}x{height}_{screenshot_number}.png".format(
                mon=monitor_number, screenshot_number=screenshot_number, **region
            )
            output = self.output_dir / filename

            self._last_monitor_rect = {k: mon[k] for k in ("left", "top", "width", "height")}

            # Grab the data
            sct_img = sct.grab(region)

            # Save to the picture file
            if save:
                mss.tools.to_png(sct_img.rgb, sct_img.size, output=str(output))
                logger.info("Saved screenshot: %s", output)

            # yield the single screenshot
            return ScreenshotFrame(
                image=cv2.cvtColor(np.array(sct_img), cv2.COLOR_BGRA2BGR),
                timestamp=time(),
                origin=(region["left"], region["top"])
            )

    @staticmethod
    def live_region(center: tuple[int, int], radius: int, monitor_rect: Optional[dict]) -> dict:
        """
        The square of `radius` pixels around `center` (screen coordinates),
        moved/clipped so it stays inside `monitor_rect` when that's known.
        """
        size = 2 * radius
        left, top = center[0] - radius, center[1] - radius
        if monitor_rect is not None:
            width = min(size, monitor_rect["width"])
            height = min(size, monitor_rect["height"])
            left = max(monitor_rect["left"], min(left, monitor_rect["left"] + monitor_rect["width"] - width))
            top = max(monitor_rect["top"], min(top, monitor_rect["top"] + monitor_rect["height"] - height))
        else:
            width = height = size
        return {"left": int(left), "top": int(top), "width": int(width), "height": int(height)}

    def __live_session(self) -> MSSBase:
        session = getattr(self._live, "sct", None)
        if session is None:
            session = MSS()
            self._live.sct = session
            logger.debug("Opened live capture session on thread %s", threading.current_thread().name)
        return session

    def close_live_session(self) -> None:
        """Closes this thread's live capture session (call from the thread that used it)."""
        session = getattr(self._live, "sct", None)
        if session is not None:
            self._live.sct = None
            try:
                session.close()
            except Exception:  # closing is best-effort
                logger.debug("Error closing live capture session", exc_info=True)

    @handle_errors()
    def capture_region(self, center: tuple[int, int], radius: int, record: bool = False) -> ScreenshotFrame:
        """
        Fast in-memory grab of just the box around `center` (the bobber),
        reusing one capture session -- for the live splash watch. Never
        writes to disk. With record=True the frame is also kept for
        save_bite_clip().
        """
        region = self.live_region(center, radius, self._last_monitor_rect)
        try:
            sct_img = self.__live_session().grab(region)
        except Exception:
            # The session can go stale (display change, remote session
            # reconnect): reopen it once and retry.
            logger.warning("Live capture failed; reopening the capture session and retrying.", exc_info=True)
            self.close_live_session()
            sct_img = self.__live_session().grab(region)

        image = cv2.cvtColor(np.array(sct_img), cv2.COLOR_BGRA2BGR)
        frame = ScreenshotFrame(image=image, timestamp=perf_counter(), origin=(region["left"], region["top"]))
        if record:
            self.__record_clip_frame(frame)
        return frame

    def reset_clip(self) -> None:
        """Forgets the recorded watch-area frames (call before each cast)."""
        self._clip_frames.clear()
        self._clip_start_time = None

    def __record_clip_frame(self, frame: ScreenshotFrame) -> None:
        if self._clip_start_time is None:
            self._clip_start_time = frame.timestamp
        gray = cv2.cvtColor(frame.image, cv2.COLOR_BGR2GRAY)
        self._clip_frames.append((frame.timestamp, gray, frame.origin))
        while self._clip_frames and frame.timestamp - self._clip_frames[0][0] > bite_clip_seconds:
            self._clip_frames.popleft()

    @handle_errors(reraise=False)  # a failed debug save must never stop the bot
    def save_bite_clip(self, label: str, bobber_position: tuple[int, int],
                       bobber_height: Optional[int] = None) -> Optional[Path]:
        """
        Saves the recorded watch-area frames as one compressed .npz in the
        screenshots folder (same keys as the test fixtures: frames, times,
        origin -- plus bobber_position and bobber_height), then deletes the
        oldest clips beyond max_saved_bite_clips. Returns the file path.
        """
        if not self._clip_frames:
            return None
        # Only frames with the same box (it never moves during a cast, but be safe).
        last_origin = self._clip_frames[-1][2]
        frames = [(t, g) for t, g, o in self._clip_frames if o == last_origin and g.shape == self._clip_frames[-1][1].shape]
        times = np.array([t - self._clip_start_time for t, _ in frames], dtype=np.float64)
        path = self.output_dir / f"clip_{strftime('%Y%m%d-%H%M%S')}_{label}.npz"
        np.savez_compressed(
            path,
            frames=np.stack([g for _, g in frames]),
            times=times,
            origin=np.array(last_origin, dtype=np.int64),
            bobber_position=np.array(bobber_position, dtype=np.int64),
            bobber_height=np.array(bobber_height if bobber_height else 0, dtype=np.int64),
        )
        logger.info("Saved %s clip (%d frames, %.1fs): %s", label, len(frames),
                    times[-1] - times[0] if len(times) else 0.0, path)

        clips = sorted(self.output_dir.glob("clip_*.npz"), key=lambda p: p.stat().st_mtime)
        for old in clips[:-max_saved_bite_clips] if max_saved_bite_clips > 0 else []:
            old.unlink(missing_ok=True)
        return path

    @handle_errors(reraise=False)  # a failed debug save must never stop the bot
    def save_frame(self, frame: ScreenshotFrame, name: str) -> Path:
        """Saves one in-memory frame as a PNG in the screenshots folder (for debugging)."""
        path = self.output_dir / f"{name}.png"
        cv2.imwrite(str(path), frame.image)
        logger.info("Saved screenshot: %s", path)
        return path

    @handle_errors()
    def clear_screenshots(self) -> None:
        """
        Deletes every screenshot and bite clip saved so far in output_dir. Intended to
        be called when the bot stops, since the screenshots are only a
        debugging/analysis aid during a run and can pile up quickly
        (one file every wait_time_between_screenshots while watching
        for a splash).
        """
        deleted_count = 0
        for pattern in ("*.png", "clip_*.npz"):
            for saved_file in self.output_dir.glob(pattern):
                saved_file.unlink()
                deleted_count += 1
        logger.info("Cleared %d screenshot(s) from %s", deleted_count, self.output_dir)
