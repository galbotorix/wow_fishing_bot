"""
Live splash watch capture: small in-memory grabs around the bobber from a
reused capture session, and bite clips saved as .npz. Uses a fake mss
session, so no real display is needed.
"""
import numpy as np
import pytest

import core.screenshot_capture as screenshot_capture_module
from core.screenshot_capture import ScreenshotCapture


class FakeMSS:
    """Stands in for mss.MSS: grab() returns a BGRA array whose pixels encode the region."""
    instances = []

    def __init__(self):
        self.grabs = []
        self.closed = False
        self.fail_next = False
        FakeMSS.instances.append(self)

    def grab(self, region):
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("stale session")
        self.grabs.append(dict(region))
        image = np.zeros((region["height"], region["width"], 4), dtype=np.uint8)
        image[..., 0] = len(self.grabs) % 256  # changes every grab
        return image

    def close(self):
        self.closed = True


@pytest.fixture
def capture(monkeypatch, tmp_path):
    FakeMSS.instances = []
    monkeypatch.setattr(screenshot_capture_module, "MSS", FakeMSS)
    sc = ScreenshotCapture()
    sc.output_dir = tmp_path
    sc._last_monitor_rect = {"left": 0, "top": 0, "width": 1920, "height": 1080}
    return sc


def test_live_region_is_centred_on_the_bobber():
    region = ScreenshotCapture.live_region((500, 400), 50, {"left": 0, "top": 0, "width": 1920, "height": 1080})
    assert region == {"left": 450, "top": 350, "width": 100, "height": 100}


def test_live_region_stays_inside_the_monitor():
    monitor = {"left": 1920, "top": 0, "width": 1920, "height": 1080}  # second monitor
    region = ScreenshotCapture.live_region((1925, 1078), 50, monitor)
    assert region == {"left": 1920, "top": 980, "width": 100, "height": 100}


def test_capture_region_reuses_one_session_and_writes_nothing(capture, tmp_path):
    frames = [capture.capture_region((500, 400), 40) for _ in range(5)]

    assert len(FakeMSS.instances) == 1  # one session for every grab
    assert len(FakeMSS.instances[0].grabs) == 5
    assert list(tmp_path.iterdir()) == []  # nothing saved to disk
    assert frames[0].image.shape == (80, 80, 3)
    assert frames[0].origin == (460, 360)
    assert frames[1].timestamp >= frames[0].timestamp


def test_capture_region_reopens_a_stale_session_once(capture):
    capture.capture_region((500, 400), 40)
    FakeMSS.instances[0].fail_next = True

    frame = capture.capture_region((500, 400), 40)

    assert frame.image.shape == (80, 80, 3)
    assert FakeMSS.instances[0].closed
    assert len(FakeMSS.instances) == 2


def test_close_live_session_closes_it(capture):
    capture.capture_region((500, 400), 40)
    capture.close_live_session()
    assert FakeMSS.instances[0].closed
    capture.close_live_session()  # closing twice is harmless


def test_bite_clip_round_trips_in_fixture_format(capture, tmp_path):
    for _ in range(6):
        capture.capture_region((500, 400), 40, record=True)

    path = capture.save_bite_clip("bite", (500, 400), 52)

    data = np.load(path)
    assert data["frames"].shape == (6, 80, 80)
    assert data["frames"].dtype == np.uint8
    assert data["times"][0] == 0.0 and np.all(np.diff(data["times"]) >= 0)
    assert tuple(data["origin"]) == (460, 360)
    assert tuple(data["bobber_position"]) == (500, 400)
    assert int(data["bobber_height"]) == 52


def test_bite_clip_keeps_only_the_last_few_seconds(capture, monkeypatch):
    clock = iter(np.arange(0, 10, 0.5))
    monkeypatch.setattr(screenshot_capture_module, "perf_counter", lambda: float(next(clock)))
    monkeypatch.setattr(screenshot_capture_module, "bite_clip_seconds", 2.0)
    for _ in range(20):  # 10 seconds of frames
        capture.capture_region((500, 400), 40, record=True)

    data = np.load(capture.save_bite_clip("bite", (500, 400)))

    assert data["times"][-1] - data["times"][0] <= 2.0
    assert len(data["frames"]) == 5


def test_reset_clip_forgets_frames(capture):
    capture.capture_region((500, 400), 40, record=True)
    capture.reset_clip()
    assert capture.save_bite_clip("bite", (500, 400)) is None


def test_old_clips_are_deleted_beyond_the_limit(capture, tmp_path, monkeypatch):
    monkeypatch.setattr(screenshot_capture_module, "max_saved_bite_clips", 2)
    for i in range(4):
        capture.reset_clip()
        capture.capture_region((500, 400), 40, record=True)
        monkeypatch.setattr(screenshot_capture_module, "strftime", lambda fmt, i=i: f"t{i}")
        capture.save_bite_clip("bite", (500, 400))

    assert sorted(p.name for p in tmp_path.glob("clip_*.npz")) == ["clip_t2_bite.npz", "clip_t3_bite.npz"]


def test_clear_screenshots_also_removes_clips(capture, tmp_path):
    capture.capture_region((500, 400), 40, record=True)
    capture.save_bite_clip("bite", (500, 400))
    frame = capture.capture_region((500, 400), 40)
    capture.save_frame(frame, "bobber_not_found_000001")

    capture.clear_screenshots()

    assert list(tmp_path.iterdir()) == []
