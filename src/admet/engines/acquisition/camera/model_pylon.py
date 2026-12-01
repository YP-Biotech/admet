"""pylon, as far as ADMET's Camera uses it, with the modelled camera behind it.

The Camera class takes the pylon module it talks to. Given this one, everything above it runs as on
the rig: connecting, the live view, the acquisition thread, recordings and the live QC; only the
frames come from a ModelCamera, numbered and timed as the real camera's are. admet bench uses it to
put the whole software path under the rig's frame rate on any computer.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from .model import ModelCamera


class _Param:
    def __init__(self, value: Any = None, minimum: Any = None, maximum: Any = None) -> None:
        self.Value, self.Min, self.Max = value, minimum, maximum

    def SetValue(self, value: Any) -> None:
        self.Value = value

    def Execute(self) -> None:
        pass


class _Device:
    def GetModelName(self) -> str:
        return "Modelled camera"

    def GetSerialNumber(self) -> str:
        return "MODEL"

    def GetFriendlyName(self) -> str:
        return "Modelled camera (MODEL)"


class _TransportLayer:
    def GetFriendlyName(self) -> str:
        return "Model"

    def GetDeviceClass(self) -> str:
        return "Model"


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
        return self._grabbed[2] + 1           # the camera counts from 1

    def GetPixelType(self) -> str:
        return "Mono8"

    def Release(self) -> None:
        pass


def model_pylon(camera: ModelCamera) -> Any:
    """A pylon module whose one camera is CAMERA."""

    class InstantCamera:
        def __init__(self, device: Any) -> None:
            self._device, self._open, self._grabbing = device, False, False
            self.UserSetSelector, self.UserSetLoad = _Param("Default"), _Param()
            self.MaxNumBuffer = _Param(10, 1, 4096)
            self.Width, self.Height = _Param(camera.width, 1, camera.width), _Param(camera.height, 1, camera.height)
            self.OffsetX, self.OffsetY = _Param(0, 0, 0), _Param(0, 0, 0)
            self.ExposureTime, self.Gain = _Param(59.0, 10.0, 1e6), _Param(0.0, 0.0, 24.0)
            self.ResultingFrameRate = _Param(camera.fps)
            self.PixelFormat = _Param("Mono8")

        def Open(self) -> None:
            self._open = True

        def IsOpen(self) -> bool:
            return self._open

        def Close(self) -> None:
            self._open = False

        def GetDeviceInfo(self) -> Any:
            return self._device

        def IsGrabbing(self) -> bool:
            return self._grabbing

        def StartGrabbing(self, strategy: Any) -> None:
            camera.start_grabbing()
            self._grabbing = True

        def StopGrabbing(self) -> None:
            camera.stop_grabbing()
            self._grabbing = False

        def RetrieveResult(self, timeout_ms: int, handling: Any) -> _Result:
            return _Result(camera.grab(int(timeout_ms)))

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

    Module.InstantCamera = InstantCamera
    Module.TlFactory = TlFactory
    return Module
