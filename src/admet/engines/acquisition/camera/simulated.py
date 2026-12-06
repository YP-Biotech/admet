"""A simulated Basler camera behind a stand-in pylon module, for `admet agent --simulated`.

The Camera class takes the pylon module it talks to. Given this one, everything above it runs as on
the rig (connecting, the live view, recordings, the live QC); the frames show an empty straight
channel, two dark walls WALL_GAP_PX apart on a light interior with the sensor's noise, cut from a
640×480 sensor at the region's offsets. Frames come on the PC's clock at the camera's rate, numbered
and stamped as a Basler camera does, kept in a buffer of MaxNumBuffer frames; when Python takes them
slower than they come, the oldest are lost and the gap shows in the numbers, as on the real camera.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np

SENSOR = (640, 480)                 # the full sensor, px
WALLS = (15.0, 65.0)                # the walls' rows on the sensor: the 320×80 region at (0, 0) centres them
FPS = 3640.0                        # frames a second at 80 rows or fewer; fewer rows do not go faster
FPS_ROWS = 80
CYCLE = 32                          # distinct noisy frames made, then shown again in turn
CHANNEL_LEVEL, WALL_DEPTH, WALL_SIGMA, NOISE = 200.0, 120.0, 1.5, 4.0


def sensor_image() -> np.ndarray:
    """The empty channel on the whole sensor, without noise."""
    rows = np.arange(SENSOR[1], dtype=np.float32)
    profile = CHANNEL_LEVEL - sum(WALL_DEPTH * np.exp(-0.5 * ((rows - wall) / WALL_SIGMA) ** 2) for wall in WALLS)
    return np.repeat(profile[:, None], SENSOR[0], axis=1)


def frames_at(width: int, height: int, offset_x: int, offset_y: int, count: int = CYCLE,
              seed: int = 0) -> list[np.ndarray]:
    """COUNT Mono8 frames of the region WIDTH×HEIGHT at the offsets, each with its own noise."""
    width, height = max(1, min(int(width), SENSOR[0])), max(1, min(int(height), SENSOR[1]))
    x = max(0, min(int(offset_x), SENSOR[0] - width))
    y = max(0, min(int(offset_y), SENSOR[1] - height))
    region = sensor_image()[y:y + height, x:x + width]
    rng = np.random.default_rng(seed)
    return [np.clip(region + rng.normal(0, NOISE, region.shape), 0, 255).astype(np.uint8) for _ in range(count)]


def frame_rate(height: int) -> float:
    """The camera's rate for a region of HEIGHT rows: a taller region is read out slower."""
    return FPS * min(1.0, FPS_ROWS / max(int(height), 1))


class _Param:
    def __init__(self, value: Any = None, minimum: Any = None, maximum: Any = None, inc: Any = None) -> None:
        self.Value, self.Min, self.Max = value, minimum, maximum
        if inc is not None:
            self.Inc = inc

    def SetValue(self, value: Any) -> None:
        self.Value = value

    def Execute(self) -> None:
        pass


class _Rate:
    """ResultingFrameRate, read from the region's height as it is now."""

    def __init__(self, height: _Param) -> None:
        self._height = height

    @property
    def Value(self) -> float:
        return frame_rate(self._height.Value)


class _Device:
    def GetModelName(self) -> str:
        return "Simulated camera"

    def GetSerialNumber(self) -> str:
        return "SIMULATED"

    def GetFriendlyName(self) -> str:
        return "Simulated camera (SIMULATED)"


class _TransportLayer:
    def GetFriendlyName(self) -> str:
        return "Simulated"

    def GetDeviceClass(self) -> str:
        return "Simulated"


class _Result:
    def __init__(self, grabbed: tuple[np.ndarray, int, int] | None) -> None:
        self._grabbed = grabbed

    def GrabSucceeded(self) -> bool:
        return self._grabbed is not None

    def GetArray(self) -> np.ndarray:
        return self._grabbed[0]

    def GetTimeStamp(self) -> int:
        return self._grabbed[1]

    def GetBlockID(self) -> int:
        return self._grabbed[2] + 1                 # the camera counts from 1

    def GetPixelType(self) -> str:
        return "Mono8"

    def Release(self) -> None:
        pass


class SimulatedCamera:
    """pylon's InstantCamera, as far as Camera uses it, with the simulated sensor behind it."""

    def __init__(self, device: Any = None) -> None:
        self._device, self._open, self._grabbing = device, False, False
        self.UserSetSelector, self.UserSetLoad = _Param("Default"), _Param()
        self.MaxNumBuffer = _Param(1000, 1, 4096)
        self.Width, self.Height = _Param(320, 16, SENSOR[0], 16), _Param(80, 1, SENSOR[1], 2)
        self.OffsetX, self.OffsetY = _Param(0, 0, SENSOR[0] - 16, 16), _Param(0, 0, SENSOR[1] - 1, 2)
        self.ExposureTime, self.Gain = _Param(59.0, 10.0, 1e6), _Param(0.0, 0.0, 24.0)
        self.PixelFormat = _Param("Mono8")
        self.ResultingFrameRate = _Rate(self.Height)
        self._frames: list[np.ndarray] = []
        self._shape: tuple[int, ...] = ()
        self._fps = FPS
        self._epoch = time.perf_counter()           # the camera's clock starts at 0 here
        self._origin, self._first = self._epoch, 0  # this grab's start and the number of its first frame
        self._next = 0                              # the number of the next frame handed over
        self.lost = 0                               # frames pushed out of the buffer before Python took them

    def Open(self) -> None:
        self._open = True

    def IsOpen(self) -> bool:
        return self._open

    def Close(self) -> None:
        self._grabbing, self._open = False, False

    def GetDeviceInfo(self) -> Any:
        return self._device

    def IsGrabbing(self) -> bool:
        return self._grabbing

    def StartGrabbing(self, strategy: Any = None) -> None:
        shape = (self.Width.Value, self.Height.Value, self.OffsetX.Value, self.OffsetY.Value)
        if shape != self._shape:
            self._frames, self._shape = frames_at(*shape), shape
        self._fps = frame_rate(self.Height.Value)
        self._origin, self._first = time.perf_counter(), self._next     # the buffer starts empty
        self._grabbing = True

    def StopGrabbing(self) -> None:
        self._grabbing = False

    def _made_at(self, number: int) -> float:
        return self._origin + (number - self._first + 1) / self._fps

    def RetrieveResult(self, timeout_ms: int, handling: Any = None) -> _Result:
        """The next frame with its time in nanoseconds and its number, waiting for it to be made;
        the frames the buffer could not hold are skipped, so their numbers never arrive."""
        if not self._grabbing:
            return _Result(None)
        now = time.perf_counter()
        made = self._first + int((now - self._origin) * self._fps)
        oldest_kept = made - max(1, int(self.MaxNumBuffer.Value or 1))
        if self._next < oldest_kept:
            self.lost += oldest_kept - self._next
            self._next = oldest_kept
        wait = self._made_at(self._next) - now
        if wait > timeout_ms / 1000:
            time.sleep(timeout_ms / 1000)
            return _Result(None)
        if wait > 0:
            time.sleep(wait)
        number = self._next
        self._next += 1
        ticks = round((self._made_at(number) - self._epoch) * 1e9)
        return _Result((self._frames[number % len(self._frames)].copy(), ticks, number))


def simulated_pylon() -> Any:
    """A pylon module whose one camera is a SimulatedCamera."""

    class TlFactory:
        _instance = None

        @classmethod
        def GetInstance(cls) -> Any:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

        def EnumerateDevices(self) -> list[_Device]:
            return [_Device()]

        def CreateDevice(self, device: Any) -> Any:
            return device

        def EnumerateTls(self) -> list[_TransportLayer]:
            return [_TransportLayer()]

    class Module:
        GrabStrategy_LatestImageOnly = "latest"
        GrabStrategy_OneByOne = "one_by_one"
        TimeoutHandling_Return = "return"
        PixelType_Mono8 = "Mono8"

    Module.InstantCamera = SimulatedCamera
    Module.TlFactory = TlFactory
    return Module
