import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from admet.engines.acquisition.camera import (
    Camera,
    CameraAcquisitionThread,
    PypylonUnavailableError,
    VideoWorker,
)
from admet.engines.acquisition.camera.acquisition import grab_buffers


class FakeParam:
    def __init__(self, value=None, minimum=None, maximum=None, inc=None, symbolics=None):
        self.Value = value
        self.Min = minimum
        self.Max = maximum
        self.Inc = inc
        self.Symbolics = symbolics

    def SetValue(self, value):
        self.Value = value

    def Execute(self):
        self.Value = "executed"


class FakeFloatWithoutIncrement:
    """pylon's Gain and frame-rate nodes: a value, a range, and an increment that raises."""

    def __init__(self, value, minimum, maximum):
        self.Value, self.Min, self.Max = value, minimum, maximum

    @property
    def Inc(self):
        raise RuntimeError("Node has no increment")


class FakeTransportDevice:
    def GetModelName(self):
        return "Basler Test"

    def GetSerialNumber(self):
        return "123"


class FakeTransportLayer:
    def GetFriendlyName(self):
        return "Basler Camera Emulator"

    def GetDeviceClass(self):
        return "BaslerCamEmu"


class FakeGrabResult:
    def __init__(self, frame, ticks=0, number=0):
        self.frame = frame
        self.released = False
        self.ticks, self.number = ticks, number

    def GrabSucceeded(self):
        return True

    def GetArray(self):
        return self.frame

    def GetTimeStamp(self):
        return self.ticks

    def GetBlockID(self):
        return self.number

    def Release(self):
        self.released = True


class FakeTenBitResult(FakeGrabResult):
    def GetPixelType(self):
        return "Mono10"


class FakeConverter:
    OutputPixelFormat = None

    def Convert(self, result):
        return FakeGrabResult((result.frame >> 2).astype(np.uint8))


class FakeInstantCamera:
    def __init__(self, device):
        self.transport_device = device
        self.opened = False
        self.grabbing = False
        self.strategy = None
        self.frame = np.array([[1, 2], [3, 4]], dtype=np.uint8)
        self.result = None
        self.UserSetSelector = FakeParam()
        self.UserSetLoad = FakeParam()
        self.DeviceLinkThroughputLimitMode = FakeParam("On")
        self.MaxNumBuffer = FakeParam(10)
        self.ExposureAuto = FakeParam("Continuous")
        self.GainAuto = FakeParam("Continuous")
        self.BalanceWhiteAuto = FakeParam("Continuous")
        self.ResultingFrameRate = FakeParam(120.0)

    def Open(self):
        self.opened = True

    def IsOpen(self):
        return self.opened

    def Close(self):
        self.opened = False

    def GetDeviceInfo(self):
        return self.transport_device

    def IsGrabbing(self):
        return self.grabbing

    def StartGrabbing(self, strategy):
        self.strategy = strategy
        self.grabbing = True

    def StopGrabbing(self):
        self.grabbing = False

    def RetrieveResult(self, timeout_ms, timeout_handling):
        return self.result or FakeGrabResult(self.frame)


class FakeTlFactory:
    def __init__(self):
        self.devices = [FakeTransportDevice()]

    def EnumerateDevices(self):
        return list(self.devices)

    def CreateDevice(self, device):
        return device

    def EnumerateTls(self):
        return [FakeTransportLayer()]


class FakePylon:
    GrabStrategy_LatestImageOnly = "latest"
    GrabStrategy_OneByOne = "one_by_one"
    TimeoutHandling_Return = "return"

    class TlFactory:
        factory = FakeTlFactory()

        @classmethod
        def GetInstance(cls):
            return cls.factory

    InstantCamera = FakeInstantCamera
    ImageFormatConverter = FakeConverter
    PixelType_Mono8 = "Mono8"


class EmptyFakePylon:
    GrabStrategy_LatestImageOnly = "latest"
    GrabStrategy_OneByOne = "one_by_one"
    TimeoutHandling_Return = "return"

    class TlFactory:
        factory = FakeTlFactory()
        factory.devices = []

        @classmethod
        def GetInstance(cls):
            return cls.factory

    InstantCamera = FakeInstantCamera


class CameraTests(unittest.TestCase):
    def test_missing_pypylon_is_reported_lazily(self):
        camera = Camera()

        with patch("builtins.__import__", side_effect=ImportError("missing")):
            with self.assertRaises(PypylonUnavailableError):
                camera.enumerate_cameras()

    def test_open_apply_settings_and_grab_frame(self):
        camera = Camera(FakePylon)

        self.assertEqual(camera.enumerate_cameras(), ["Basler Test (123)"])
        self.assertTrue(camera.open())
        self.assertEqual(camera.device.ExposureAuto.Value, "Off")
        self.assertTrue(camera.apply_settings({"MaxNumBuffer": 25}))
        self.assertEqual(camera.get_parameter("MaxNumBuffer")["value"], 25)

        camera.start_grabbing(latest_only=False)
        self.assertEqual(camera.device.strategy, "one_by_one")
        self.assertTrue(np.array_equal(camera.grab_frame(), camera.device.frame))
        camera.device.result = FakeGrabResult(camera.device.frame, ticks=5_000_000, number=17)
        frame, ticks, number = camera.grab()
        self.assertTrue(np.array_equal(frame, camera.device.frame))
        self.assertEqual((ticks, number), (5_000_000, 17))
        camera.device.result = None
        self.assertEqual(camera.grab()[1:], (0, 0))                      # a source without stamps says 0
        self.assertEqual(camera.get_resulting_framerate(), 120.0)

        camera.close()
        self.assertIsNone(camera.device)

    def test_a_ten_bit_frame_is_converted_to_mono8_at_grab(self):
        camera = Camera(FakePylon)
        self.assertTrue(camera.open())
        camera.start_grabbing()
        camera.device.result = FakeTenBitResult(np.full((2, 2), 800, dtype=np.uint16))

        frame = camera.grab_frame()

        self.assertEqual(frame.dtype, np.uint8)
        self.assertEqual(int(frame.max()), 200)
        self.assertEqual(camera._to_mono8().OutputPixelFormat, "Mono8")
        camera.close()

    def test_grabbing_sizes_the_buffers_by_the_frame(self):
        self.assertEqual(grab_buffers(320 * 60), 1000)                 # a small ROI: the cap, 19 MB
        self.assertEqual(grab_buffers(640 * 480), 218)                 # a full frame: the 64 MB budget
        self.assertEqual(grab_buffers(10 ** 9), 50)                    # never below the floor
        camera = Camera(FakePylon)
        self.assertTrue(camera.open())
        camera.device.Width, camera.device.Height = FakeParam(320), FakeParam(60)
        camera.device.PixelFormat = FakeParam("Mono8")
        camera.start_grabbing()
        self.assertEqual(camera.device.MaxNumBuffer.Value, 1000)
        camera.stop_grabbing()
        camera.start_grabbing(buffers=50)
        self.assertEqual(camera.device.MaxNumBuffer.Value, 50)
        camera.close()

    def test_a_float_without_an_increment_still_reports_its_value(self):
        camera = Camera(FakePylon)
        self.assertTrue(camera.open())
        camera.device.Gain = FakeFloatWithoutIncrement(value=6.0, minimum=0.0, maximum=24.0)

        read = camera.get_parameter("Gain")

        self.assertEqual((read["value"], read["min"], read["max"]), (6.0, 0.0, 24.0))
        self.assertNotIn("inc", read)
        self.assertEqual(camera.get_parameter("Gain", value_only=True), {"value": 6.0})
        camera.close()

    def test_preflight_treats_no_devices_as_refreshable_state(self):
        camera = Camera(EmptyFakePylon)

        status = camera.preflight()

        self.assertTrue(status.pypylon_available)
        self.assertTrue(status.refresh_ok)
        self.assertEqual(status.camera_count, 0)
        self.assertIn("refresh", status.message)

    def test_preflight_reports_transport_layers(self):
        camera = Camera(EmptyFakePylon)

        status = camera.preflight()

        self.assertIn("Basler Camera Emulator / BaslerCamEmu", status.transport_layers)


class CountingCamera:
    """A connected camera that counts how often its parameters are read."""

    def __init__(self):
        self.connected = True
        self.reads = 0

    def get_settings(self, names):
        self.reads += 1
        return {name: {"value": 1.0} for name in names}

    def get_resulting_framerate(self):
        return 4032.0


class StatusReadTests(unittest.TestCase):
    def test_the_status_line_asks_the_camera_once_a_second_and_never_while_recording(self):
        from admet.engines.acquisition.camera.controller import CameraController

        controller = CameraController(CountingCamera())
        controller.status_metadata()
        controller.status_metadata()
        self.assertEqual(controller.camera.reads, 1)                  # the second one is within the second
        controller._parameters_read_at -= 2
        self.assertEqual(controller.status_metadata()["camera_fps"], 4032.0)
        self.assertEqual(controller.camera.reads, 2)
        controller._stats["recording"] = True
        controller._parameters_read_at -= 2
        metadata = controller.status_metadata()
        self.assertEqual(controller.camera.reads, 2)                  # recording: nothing asked over USB
        self.assertEqual(metadata["camera_parameters"]["Gain"]["value"], 1.0)
        self.assertEqual(metadata["camera_fps"], 4032.0)

    def test_a_qc_summary_is_shown_and_goes_to_the_runs_timeline_named_after_the_recording(self):
        from types import SimpleNamespace

        from admet.engines.acquisition.camera.controller import CameraController
        from admet.engines.acquisition.camera.qc import QCSummary

        controller = CameraController(CountingCamera())
        rows = []
        controller.qc_row_sink = lambda at, record, summary: rows.append((at, record.get("recording_id"), summary.state))
        controller._recording_started(SimpleNamespace(record={"recording_id": "run_a_step01", "step": 1}))
        summary = QCSummary(at=42.0, rate_hz=1170.0, rate_half=21.0, count=1.0, diameter=124.0, diameter_half=0.5,
                            diameter_unit="um", cv_percent=2.7, cv_half=0.3, n=200, bursts=5,
                            speed_px_frame=48.0, spacing_px=128.0, state="STABLE")
        controller._on_qc(summary)

        self.assertEqual(rows, [(42.0, "run_a_step01", "STABLE")])
        self.assertEqual(controller.status_metadata()["camera_qc"]["state"], "STABLE")
        controller._recording_stopped()
        self.assertIsNone(controller.status_metadata()["camera_qc"])
        controller._on_qc(summary)                                    # between recordings: no row written
        self.assertEqual(len(rows), 1)

    def test_the_qc_burst_and_window_are_set_with_the_cameras_settings_and_reach_a_running_qc(self):
        from types import SimpleNamespace

        from admet.engines.acquisition.camera.controller import CameraController
        from admet.engines.acquisition.camera.qc import BURST_FRAMES, WINDOW_S

        controller = CameraController(CountingCamera())
        self.assertEqual((controller.qc_burst_frames, controller.qc_window_s), (BURST_FRAMES, WINDOW_S))
        controller._acquisition = SimpleNamespace(burst_frames=BURST_FRAMES, qc_sink=None)
        controller._start_qc()
        controller.set_qc_shape(24, 3.0, "caps")                      # while live: from the next burst on
        self.assertEqual(controller._acquisition.burst_frames, 24)
        self.assertEqual(controller._qc.qc.window_s, 3.0)
        self.assertEqual(controller._qc.qc.detection["method"], "caps")
        controller._stop_qc()
        controller._start_qc()                                        # a QC started later keeps them
        self.assertEqual(controller._qc.qc.window_s, 3.0)
        self.assertEqual(controller._qc.qc.detection["method"], "caps")
        controller._stop_qc()

    def test_the_qc_burst_interval_is_set_with_the_cameras_settings_and_reaches_a_running_acquisition(self):
        from types import SimpleNamespace

        from admet.engines.acquisition.camera.controller import CameraController
        from admet.engines.acquisition.camera.qc import BURST_INTERVAL_S
        from admet.engines.acquisition.settings import CAMERA_SETTINGS

        self.assertEqual(CAMERA_SETTINGS.defaults()["camera_qc_burst_interval_s"], BURST_INTERVAL_S)
        controller = CameraController(CountingCamera())
        self.assertEqual(controller.qc_burst_interval_s, BURST_INTERVAL_S)
        controller._acquisition = SimpleNamespace(burst_frames=16, burst_interval_s=BURST_INTERVAL_S, qc_sink=None)
        controller.set_qc_shape(16, 5.0, burst_interval_s=0.1)       # while live: from the next burst on
        self.assertEqual(controller._acquisition.burst_interval_s, 0.1)
        controller.set_qc_shape(16, 5.0)                              # the other settings leave it as it is
        self.assertEqual(controller.qc_burst_interval_s, 0.1)
        controller._acquisition = None
        with patch("admet.engines.acquisition.camera.controller.CameraAcquisitionThread",
                   lambda *args, **kwargs: SimpleNamespace(start=lambda: None, stop=lambda: None, is_alive=lambda: False)):
            controller.start_live()                                   # a live view started later takes it
        self.assertEqual(controller.acquisition.burst_interval_s, 0.1)
        controller.stop_live()


class VideoWorkerTests(unittest.TestCase):
    def test_writes_one_raw_file_and_encodes_it_once_every_frame_is_written(self):
        import threading

        encoded = {}

        def fake_encoder(raw, video, width, height, fps):
            encoded["bytes"] = raw.read_bytes()
            encoded["shape"] = (width, height, fps)
            video.write_bytes(b"AVI")
            return True, ""

        finished = threading.Event()
        with tempfile.TemporaryDirectory() as tmpdir:
            worker = VideoWorker(tmpdir, "sample", 2, 2, 30.0, encoder=fake_encoder)
            worker.on_finished = lambda path, ok, reason: finished.set()
            self.assertTrue(worker.start())
            self.assertTrue(worker.write(np.array([[0, 256], [512, 1024]], dtype=np.uint16)))
            self.assertTrue(worker.write(np.array([[3, 3], [3, 3]], dtype=np.uint8)))
            path = Path(worker.stop())
            self.assertTrue(finished.wait(5))

            self.assertTrue(path.exists())
            self.assertEqual(encoded["bytes"], bytes([0, 1, 2, 4, 3, 3, 3, 3]))
            self.assertEqual(encoded["shape"], (2, 2, 30.0))
            self.assertFalse((Path(tmpdir) / "sample.raw").exists())          # gone once the video is whole
            self.assertFalse((Path(tmpdir) / "sample.video.json").exists())   # the video carries the record now

    def test_a_writer_told_to_wait_keeps_its_raw_file_until_encode_is_called(self):
        import threading

        encoded = []

        def fake_encoder(raw, video, width, height, fps):
            encoded.append(raw.read_bytes())
            video.write_bytes(b"AVI")
            return True, ""

        with tempfile.TemporaryDirectory() as tmpdir:
            worker = VideoWorker(tmpdir, "later", 2, 2, 30.0, encoder=fake_encoder)
            worker.encode_at_stop = False
            finished = threading.Event()
            worker.on_finished = lambda path, ok, reason: finished.set()
            self.assertTrue(worker.start())
            self.assertTrue(worker.write(np.full((2, 2), 7, dtype=np.uint8)))
            path = Path(worker.stop())
            self.assertTrue(worker.wait(5))

            raw, info = Path(tmpdir) / "later.raw", Path(tmpdir) / "later.video.json"
            self.assertTrue(raw.exists())
            self.assertEqual(json.loads(info.read_text())["status"], "recorded")
            self.assertEqual(encoded, [])
            self.assertFalse(finished.is_set())

            self.assertEqual(worker.encode(), (True, ""))

            self.assertEqual(encoded, [bytes([7, 7, 7, 7])])
            self.assertTrue(path.exists() and finished.is_set())
            self.assertFalse(raw.exists() or info.exists())
            self.assertEqual(worker.encode(), (False, "nothing recorded"))     # done once

    def test_stop_returns_at_once_and_the_frames_reach_the_disk_behind_it(self):
        """A step's end must not wait for a slow disk: stop() returns, the writer thread finishes."""
        import threading

        from admet.engines.acquisition.camera.video import wait_for_writers

        encoded = threading.Event()

        def fake_encoder(raw, video, width, height, fps):
            video.write_bytes(b"AVI")
            encoded.set()
            return True, ""

        class SlowFile:
            def __init__(self, handle):
                self.handle = handle

            def write(self, data):
                time.sleep(0.02)                                 # a disk that takes 20 ms a batch
                return self.handle.write(data)

            def close(self):
                self.handle.close()

        with tempfile.TemporaryDirectory() as tmpdir:
            worker = VideoWorker(tmpdir, "slow", 2, 2, 30.0, encoder=fake_encoder)
            self.assertTrue(worker.start())
            worker._file = SlowFile(worker._file)
            for value in range(40):
                self.assertTrue(worker.write(np.full((2, 2), value, dtype=np.uint8)))
            started = time.perf_counter()
            path = worker.stop()
            self.assertLess(time.perf_counter() - started, 0.05)        # back before the disk is done
            self.assertEqual(Path(path).name, "slow.avi")
            self.assertTrue(worker.thread.is_alive() or worker.written == 40)
            self.assertGreaterEqual(wait_for_writers(5), 0)
            self.assertTrue(worker.wait(5))
            self.assertEqual(worker.written, 40)
            self.assertTrue(encoded.wait(5))

    def test_a_recording_left_unencoded_is_finished_later_with_its_whole_frames(self):
        import json

        from admet.engines.acquisition.camera.video import encode_leftovers

        seen = {}

        def fake_encoder(raw, video, width, height, fps):
            seen["size"] = raw.stat().st_size
            video.write_bytes(b"AVI")
            return True, ""

        with tempfile.TemporaryDirectory() as tmpdir:
            camera = Path(tmpdir)
            (camera / "cut.raw").write_bytes(bytes(4 * 3 + 2))                 # three whole 2x2 frames, then half
            (camera / "cut.video.json").write_text(json.dumps(
                {"video": "cut.avi", "raw": "cut.raw", "width": 2, "height": 2, "fps": 24.0, "status": "recording"}))
            done = encode_leftovers(camera, encoder=fake_encoder)

            self.assertEqual(done, [str(camera / "cut.avi")])
            self.assertEqual(seen["size"], 12)
            self.assertFalse((camera / "cut.video.json").exists())             # finished: nothing left to hold
            self.assertEqual(encode_leftovers(camera, encoder=fake_encoder), [])   # nothing left


class FakeRecordingCamera:
    def __init__(self):
        self.strategies = []
        self.grabbing = False

    def start_grabbing(self, *, latest_only=True):
        self.strategies.append(latest_only)
        self.grabbing = True

    def stop_grabbing(self):
        self.grabbing = False

    def grab_frame(self, timeout_ms=5):
        return np.ones((2, 2), dtype=np.uint8)


class FakeWriter:
    def __init__(self):
        self.started = False
        self.stopped = False
        self.frames = []
        self.frame_count = 0

    def start(self):
        self.started = True
        return True

    def write(self, frame):
        self.frames.append(frame.copy())
        self.frame_count += 1
        return True

    def stop(self):
        self.stopped = True
        return "video.avi"


class CameraAcquisitionThreadTests(unittest.TestCase):
    def test_recording_writes_frames_and_switches_grab_strategy(self):
        camera = FakeRecordingCamera()
        writer = FakeWriter()
        previews = []
        complete_calls = []
        acquisition = CameraAcquisitionThread(camera, preview_callback=previews.append)
        acquisition.set_recording_complete_callback(lambda: complete_calls.append(True))

        self.assertTrue(acquisition.start_recording(writer, max_frames=2))
        acquisition.process_frame(np.ones((2, 2), dtype=np.uint8))
        acquisition.frame_processed()
        acquisition.process_frame(np.ones((2, 2), dtype=np.uint8))

        self.assertFalse(acquisition.recording)
        self.assertTrue(writer.started)
        self.assertTrue(writer.stopped)
        self.assertEqual(len(writer.frames), 2)
        self.assertEqual(previews[0].shape, (2, 2))
        self.assertEqual(camera.strategies, [False, True])
        self.assertEqual(complete_calls, [True])
        self.assertEqual(acquisition.last_recording_frames, 2)
        self.assertEqual(acquisition.last_writer_frame_count, 2)

    def test_bursts_of_consecutive_frames_go_to_the_qc_sink_only_while_recording(self):
        camera = FakeRecordingCamera()
        bursts = []
        acquisition = CameraAcquisitionThread(camera, preview_callback=lambda frame: None)
        acquisition.qc_sink = lambda frames, fps, at: bursts.append((len(frames), fps))
        acquisition.burst_frames, acquisition.burst_interval_s = 3, 0.05
        acquisition.frame_rate_hint = 4032.0

        for value in range(5):                                      # live, not recording: nothing measured
            acquisition.process_frame(np.full((2, 2), value, dtype=np.uint8))
        self.assertEqual(bursts, [])

        self.assertTrue(acquisition.start_recording(FakeWriter(), max_frames=100))
        for value in range(5):                                      # one burst, then two frames of waiting
            acquisition.process_frame(np.full((2, 2), value, dtype=np.uint8))
        self.assertEqual(bursts, [(3, 4032.0)])
        time.sleep(0.06)
        for value in range(3):
            acquisition.process_frame(np.full((2, 2), value, dtype=np.uint8))
        self.assertEqual(bursts, [(3, 4032.0), (3, 4032.0)])
        acquisition.stop_recording()
        time.sleep(0.06)
        for value in range(3):
            acquisition.process_frame(np.full((2, 2), value, dtype=np.uint8))
        self.assertEqual(len(bursts), 2)

    def test_a_short_burst_interval_takes_that_many_bursts_a_second(self):
        acquisition = CameraAcquisitionThread(FakeRecordingCamera(), preview_callback=lambda frame: None)
        bursts = []
        acquisition.qc_sink = lambda frames, fps, at: bursts.append(at)
        acquisition.burst_frames, acquisition.burst_interval_s = 4, 0.1
        self.assertTrue(acquisition.start_recording(FakeWriter(), max_frames=100_000))
        frame = np.zeros((2, 2), dtype=np.uint8)
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            acquisition.process_frame(frame)
            time.sleep(0.002)
        acquisition.stop_recording()
        self.assertIn(len(bursts), range(9, 12))

    def test_the_camera_clock_is_measured_from_consecutive_frames_and_counts_the_skipped(self):
        from admet.engines.acquisition.camera.acquisition import CLOCK_SAMPLES, FrameClock

        clock = FrameClock()
        period_ticks, fps = 250_000, 4000.0                             # 1 GHz ticks, 250 µs a frame
        for k in range(CLOCK_SAMPLES):
            arrived = 100.0 + k * 0.00025 + (0.0005 if k % 7 else 0.0001)   # latency 0.1 to 0.5 ms
            clock.observe(1_000_000 + k * period_ticks, 10 + k, arrived, fps)
        self.assertAlmostEqual(clock.tick_hz, 1e9, delta=1)
        self.assertAlmostEqual(clock.offset_s, 100.0 - 0.001 + 0.0001, places=6)   # the least latency
        self.assertAlmostEqual(clock.time_of(1_000_000 + 10 * period_ticks), 100.0 + 0.0025 + 0.0001, places=6)
        self.assertEqual(clock.skipped, 0)
        clock.observe(1_000_000 + 60 * period_ticks, 10 + 60, 100.02, fps)          # 20 numbers missing
        self.assertEqual(clock.skipped, 20)
        facts = clock.facts()
        self.assertEqual((facts["first_frame_ticks"], facts["first_frame_number"], facts["frames_skipped"]),
                         (1_000_000, 10, 20))
        self.assertEqual(facts["camera_timestamp_hz"], 1_000_000_000)
        self.assertRegex(facts["first_frame_at"], r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}")
        clock.reset_recording()
        self.assertEqual((clock.skipped, clock.first), (0, None))
        self.assertIsNotNone(clock.offset_s)                                        # the clock itself stays

    def test_a_recording_record_carries_the_cameras_time_and_the_skipped_frames(self):
        camera = FakeRecordingCamera()
        writer = FakeWriter()
        writer.record = {"recording_id": "r"}
        acquisition = CameraAcquisitionThread(camera, preview_callback=lambda frame: None)
        acquisition.frame_rate_hint = 4000.0
        self.assertTrue(acquisition.start_recording(writer, max_frames=3))
        acquisition.process_frame(np.ones((2, 2), dtype=np.uint8), ticks=1_000_000, number=100)
        acquisition.process_frame(np.ones((2, 2), dtype=np.uint8), ticks=1_250_000, number=101)
        acquisition.process_frame(np.ones((2, 2), dtype=np.uint8), ticks=2_000_000, number=104)   # 102, 103 lost

        self.assertTrue(writer.stopped)
        self.assertEqual((writer.record["first_frame_number"], writer.record["frames_skipped"]), (100, 2))
        self.assertEqual(writer.record["first_frame_ticks"], 1_000_000)

    def test_the_recording_hooks_bracket_the_writer(self):
        camera = FakeRecordingCamera()
        writer = FakeWriter()
        seen = []
        acquisition = CameraAcquisitionThread(camera, preview_callback=lambda frame: None)
        acquisition.on_recording_started = lambda w: seen.append(("started", w is writer))
        acquisition.on_recording_stopped = lambda: seen.append(("stopped", True))

        self.assertTrue(acquisition.start_recording(writer, max_frames=1))
        acquisition.process_frame(np.ones((2, 2), dtype=np.uint8))

        self.assertEqual(seen, [("started", True), ("stopped", True)])

    def test_preview_can_be_disabled(self):
        previews = []
        acquisition = CameraAcquisitionThread(
            FakeRecordingCamera(),
            preview_callback=previews.append,
        )
        acquisition.set_preview_enabled(False)

        acquisition.process_frame(np.ones((2, 2), dtype=np.uint8))

        self.assertEqual(previews, [])


if __name__ == "__main__":
    unittest.main()


class BlockWriterTests(unittest.TestCase):
    """Frames gathered into blocks, a block one write, the waiting ones held in memory up to a limit."""

    def test_every_frame_reaches_the_file_in_order_however_the_blocks_fall(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker = VideoWorker(tmpdir, "order", 3, 2, 30.0, encoder=lambda *args: (True, ""))   # 7 frames a block
            worker.encode_at_stop = False
            self.assertTrue(worker.start())
            frames = [np.full((2, 3), value, dtype=np.uint8) for value in range(100)]
            for frame in frames:
                self.assertTrue(worker.write(frame))
            worker.stop()                                                   # 100 = 14 blocks and 2 left over
            self.assertTrue(worker.wait(5))
            self.assertFalse(worker.write(frames[0]))                       # after the stop: not taken
            self.assertEqual((worker.frame_count, worker.written), (100, 100))
            self.assertEqual(worker.raw_path.read_bytes(), b"".join(frame.tobytes() for frame in frames))

    def test_a_slow_disk_fills_the_memory_up_to_its_limit_and_the_rest_is_dropped_and_counted(self):
        class SlowFile:
            def __init__(self, handle):
                self.handle = handle

            def write(self, data):
                time.sleep(0.05)
                return self.handle.write(data)

            def close(self):
                self.handle.close()

        with tempfile.TemporaryDirectory() as tmpdir:
            frame_bytes = 60 * 320
            worker = VideoWorker(tmpdir, "slow", 320, 60, 400.0, encoder=lambda *args: (True, ""),
                                 memory_limit=300 * frame_bytes)
            worker.encode_at_stop = False
            self.assertTrue(worker.start())
            worker._file = SlowFile(worker._file)
            for value in range(2000):
                self.assertTrue(worker.write(np.full((60, 320), value % 256, dtype=np.uint8)))
            worker.stop()
            self.assertTrue(worker.wait(30))
            dropped = worker.frame_count - worker.written
            self.assertGreater(dropped, 0)
            self.assertEqual(worker.frame_count, 2000)
            self.assertLessEqual(worker.peak_held, 300 * frame_bytes)
            self.assertEqual(worker.raw_path.stat().st_size, worker.written * frame_bytes)   # whole frames only
            info = worker._info("recorded")
            self.assertEqual((info["frames_dropped"], info["memory_limit_mb"]), (dropped, round(300 * frame_bytes / 2**20, 1)))
            self.assertGreater(info["memory_peak_mb"], 0)

    def test_a_frame_of_another_size_is_written_as_it_came(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            worker = VideoWorker(tmpdir, "sizes", 2, 2, 1000.0, encoder=lambda *args: (True, ""))
            worker.encode_at_stop = False
            self.assertTrue(worker.start())
            frames = [np.full((2, 2), 1, np.uint8), np.full((3, 2), 2, np.uint8), np.full((2, 2), 3, np.uint8)]
            for frame in frames:
                worker.write(frame)
            worker.stop()
            self.assertTrue(worker.wait(5))
            self.assertEqual(worker.raw_path.read_bytes(), b"".join(frame.tobytes() for frame in frames))

    def test_a_block_holds_a_quarter_second_or_sixteen_megabytes_and_the_limit_comes_from_the_free_memory(self):
        from admet.engines.acquisition.camera.video import block_frames, default_memory_limit

        self.assertEqual(block_frames((60, 320), 4032.0), (16 << 20) // (60 * 320))     # 873 frames, 16 MB
        self.assertEqual(block_frames((60, 320), 30.0), 7)                             # a quarter second
        self.assertEqual(block_frames((60, 320), 0.0), (16 << 20) // (60 * 320))
        limit = default_memory_limit()
        self.assertTrue(0 < limit <= 8 << 30)


class SimulatedCameraTests(unittest.TestCase):
    def test_the_simulated_camera_shows_an_empty_channel_its_walls_moved_by_the_offsets(self):
        from admet.engines.acquisition.camera.simulated import simulated_pylon
        from admet.engines.opencv.scale import wall_rows

        camera = Camera(pylon_module=simulated_pylon())
        self.assertEqual(camera.preflight().camera_count, 1)
        self.assertTrue(camera.open(0))
        self.assertTrue(camera.apply_settings({"Width": 320, "Height": 80, "OffsetX": 0, "OffsetY": 0,
                                               "ExposureTime": 59.0, "Gain": 1.0}))
        self.assertAlmostEqual(camera.get_resulting_framerate(), 3640.0)
        camera.start_grabbing()
        frame, ticks, number = camera.grab(100)
        later = camera.grab(100)
        self.assertEqual((frame.shape, frame.dtype), ((80, 320), np.uint8))
        self.assertEqual(later[2], number + 1)
        self.assertAlmostEqual((later[1] - ticks) / 1e9, 1 / 3640, places=6)
        top, bottom = wall_rows(frame)
        self.assertAlmostEqual(bottom - top, 50, delta=1)
        self.assertAlmostEqual((top + bottom) / 2, 40, delta=2)
        self.assertGreater(float(np.median(frame[30:50])), float(np.median(frame[round(top)])) + 50)

        camera.apply_settings({"OffsetY": 6})
        moved = wall_rows(camera.grab(100)[0])
        self.assertAlmostEqual(moved[0], top - 6, delta=0.5)
        camera.apply_settings({"Width": 640, "Height": 480, "OffsetY": 0})
        sensor = camera.grab(100)[0]
        self.assertEqual(sensor.shape, (480, 640))
        np.testing.assert_allclose(wall_rows(sensor[:80, :320]), (top, bottom), atol=0.5)
        camera.close()
