import cv2
import numpy as np
from typing import Optional, Tuple, Union
from phonotaxis.videosource import VideoSource, FrameInfo
from phonotaxis.timing import now_ns


class PySpinVideoSource(VideoSource):
    """PySpin (FLIR Spinnaker) video source implementation for USB3/GigE cameras.

    Hardware metadata: ``read_frame`` reports the image's timestamp and frame
    ID from ``GetTimeStamp()`` / ``GetFrameID()`` (for USB3 Vision these come
    from the image leader and need no camera configuration).  With
    ``enable_chunks=True`` the camera's Timestamp/FrameID chunk data is also
    enabled and used when the leader values read 0.  On the Blackfly S the timestamp is in
    ns on the camera clock and is latched at the start of exposure (to be
    confirmed with devel/devel_e2e_latency.py).  The framework validates the
    timestamps at run time and falls back to host time if they are invalid.
    """

    provides_hw_timestamps = True
    provides_frame_ids = True

    def __init__(self, camera_index: int = 0, enable_chunks: bool = False):
        super().__init__()
        self.enable_chunks = enable_chunks
        self.chunks_enabled = False
        # Lazy import to prevent crash if PySpin SDK is not installed
        try:
            global PySpin
            import PySpin
        except ImportError as e:
            raise ImportError(
                "PySpin module not found. Please install the FLIR Spinnaker SDK "
                "and its corresponding Python bindings."
            ) from e

        self.camera_index = camera_index
        self.system: Optional[PySpin.System] = None
        self.cam_list: Optional[PySpin.CameraList] = None
        self.cam: Optional[PySpin.Camera] = None
        self._fps: float = 30.0
        self._width: int = 0
        self._height: int = 0

    def open(self) -> bool:
        if self.cam is not None:
            return True
            
        try:
            self.system = PySpin.System.GetInstance()
            self.cam_list = self.system.GetCameras()
            
            if self.cam_list.GetSize() <= self.camera_index:
                self.release()
                return False
                
            self.cam = self.cam_list.GetByIndex(self.camera_index)
            self.cam.Init()
            
            nodemap = self.cam.GetNodeMap()
            handling_mode = PySpin.CEnumerationPtr(nodemap.GetNode("AcquisitionMode"))
            if PySpin.IsAvailable(handling_mode) and PySpin.IsWritable(handling_mode):
                mode_continuous = handling_mode.GetEntryByName("Continuous")
                if PySpin.IsAvailable(mode_continuous) and PySpin.IsReadable(mode_continuous):
                    handling_mode.SetIntValue(mode_continuous.GetValue())
            
            self._width = int(PySpin.CIntegerPtr(nodemap.GetNode("Width")).GetValue())
            self._height = int(PySpin.CIntegerPtr(nodemap.GetNode("Height")).GetValue())

            if self.enable_chunks:
                self.chunks_enabled = self._enable_chunk_data(nodemap)
            
            # Apply initial settings if specified
            if self._target_fps is not None:
                self.set_fps(self._target_fps)
            if self._target_exposure is not None:
                self.set_exposure(self._target_exposure)
            if self._target_gain is not None:
                self.set_gain(self._target_gain)

            fps_node = PySpin.CFloatPtr(nodemap.GetNode("AcquisitionFrameRate"))
            if PySpin.IsAvailable(fps_node) and PySpin.IsReadable(fps_node):
                self._fps = fps_node.GetValue()

            self.cam.BeginAcquisition()
            return True
        except PySpin.SpinnakerException:
            self.release()
            return False

    @staticmethod
    def _enable_chunk_data(nodemap) -> bool:
        """Enable the Timestamp and FrameID chunks. Returns False if not possible."""
        try:
            active = PySpin.CBooleanPtr(nodemap.GetNode("ChunkModeActive"))
            selector = PySpin.CEnumerationPtr(nodemap.GetNode("ChunkSelector"))
            enable = PySpin.CBooleanPtr(nodemap.GetNode("ChunkEnable"))
            if not (PySpin.IsWritable(active) and PySpin.IsAvailable(selector)):
                return False
            active.SetValue(True)
            ok = True
            for name in ("Timestamp", "FrameID"):
                entry = selector.GetEntryByName(name)
                if not (PySpin.IsAvailable(entry) and PySpin.IsReadable(entry)):
                    ok = False
                    continue
                selector.SetIntValue(entry.GetValue())
                if PySpin.IsWritable(enable):
                    enable.SetValue(True)
                else:
                    ok = ok and PySpin.IsReadable(enable) and enable.GetValue()
            return ok
        except PySpin.SpinnakerException:
            return False

    def _grab(self):
        """Return (frame, hw_timestamp_ns, camera_frame_id, arrival_ns) or None."""
        image_result = self.cam.GetNextImage(1000)
        arrival = now_ns()
        try:
            if image_result.IsIncomplete():
                return None
            hw = int(image_result.GetTimeStamp())
            fid = int(image_result.GetFrameID())
            if self.chunks_enabled and (hw == 0 or fid == 0):
                chunk = image_result.GetChunkData()
                hw = hw or int(chunk.GetTimestamp())
                fid = fid or int(chunk.GetFrameID())
            converted_image = image_result.Convert(PySpin.PixelFormat_BGR8, PySpin.HQ_LINEAR)
            frame = converted_image.GetNDArray().copy()
            return frame, hw, fid, arrival
        finally:
            image_result.Release()

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        info = self.read_frame()
        return info.ok, info.image

    def read_frame(self) -> FrameInfo:
        if self.cam is None:
            return FrameInfo(False, None, now_ns())
        try:
            got = self._grab()
        except PySpin.SpinnakerException:
            got = None
        if got is None:
            return FrameInfo(False, None, now_ns())
        frame, hw, fid, arrival = got
        return FrameInfo(True, frame, arrival, hw_timestamp_ns=hw, camera_frame_id=fid)

    def release(self) -> None:
        try:
            if self.cam is not None:
                if self.cam.IsStreaming():
                    self.cam.EndAcquisition()
                self.cam.DeInit()
                self.cam = None
            if self.cam_list is not None:
                self.cam_list.Clear()
                self.cam_list = None
            if self.system is not None:
                self.system.ReleaseInstance()
                self.system = None
        except PySpin.SpinnakerException:
            pass

    @property
    def fps(self) -> float:
        return self._fps

    @property
    def frame_width(self) -> int:
        return self._width

    @property
    def frame_height(self) -> int:
        return self._height

    @property
    def exposure(self) -> float:
        if self.cam is not None:
            try:
                nodemap = self.cam.GetNodeMap()
                exposure_time_node = PySpin.CFloatPtr(nodemap.GetNode("ExposureTime"))
                if PySpin.IsAvailable(exposure_time_node) and PySpin.IsReadable(exposure_time_node):
                    return exposure_time_node.GetValue()
            except PySpin.SpinnakerException:
                pass
        return 0.0

    @property
    def gain(self) -> float:
        if self.cam is not None:
            try:
                nodemap = self.cam.GetNodeMap()
                gain_node = PySpin.CFloatPtr(nodemap.GetNode("Gain"))
                if PySpin.IsAvailable(gain_node) and PySpin.IsReadable(gain_node):
                    return gain_node.GetValue()
            except PySpin.SpinnakerException:
                pass
        return 0.0

    def set_fps(self, fps: float) -> bool:
        self._target_fps = fps
        if self.cam is None:
            return False
        try:
            nodemap = self.cam.GetNodeMap()
            rate_enable_node = PySpin.CBooleanPtr(nodemap.GetNode("AcquisitionFrameRateEnable"))
            if PySpin.IsAvailable(rate_enable_node) and PySpin.IsWritable(rate_enable_node):
                rate_enable_node.SetValue(True)
            elif PySpin.IsAvailable(nodemap.GetNode("AcquisitionFrameRateAuto")):
                auto_rate_node = PySpin.CEnumerationPtr(nodemap.GetNode("AcquisitionFrameRateAuto"))
                if PySpin.IsAvailable(auto_rate_node) and PySpin.IsWritable(auto_rate_node):
                    off_entry = auto_rate_node.GetEntryByName("Off")
                    if PySpin.IsAvailable(off_entry) and PySpin.IsReadable(off_entry):
                        auto_rate_node.SetIntValue(off_entry.GetValue())

            fps_node = PySpin.CFloatPtr(nodemap.GetNode("AcquisitionFrameRate"))
            if PySpin.IsAvailable(fps_node) and PySpin.IsWritable(fps_node):
                val = fps
                if PySpin.IsReadable(fps_node):
                    val = max(fps_node.GetMin(), min(fps_node.GetMax(), fps))
                fps_node.SetValue(val)
                self._fps = val
                return True
        except PySpin.SpinnakerException:
            pass
        return False

    def set_exposure(self, exposure: float) -> bool:
        self._target_exposure = exposure
        if self.cam is None:
            return False
        try:
            nodemap = self.cam.GetNodeMap()
            exposure_auto_node = PySpin.CEnumerationPtr(nodemap.GetNode("ExposureAuto"))
            if PySpin.IsAvailable(exposure_auto_node) and PySpin.IsWritable(exposure_auto_node):
                off_entry = exposure_auto_node.GetEntryByName("Off")
                if PySpin.IsAvailable(off_entry) and PySpin.IsReadable(off_entry):
                    exposure_auto_node.SetIntValue(off_entry.GetValue())

            exposure_time_node = PySpin.CFloatPtr(nodemap.GetNode("ExposureTime"))
            if PySpin.IsAvailable(exposure_time_node) and PySpin.IsWritable(exposure_time_node):
                val = exposure
                if PySpin.IsReadable(exposure_time_node):
                    val = max(exposure_time_node.GetMin(), min(exposure_time_node.GetMax(), exposure))
                exposure_time_node.SetValue(val)
                return True
        except PySpin.SpinnakerException:
            pass
        return False

    def set_gain(self, gain: float) -> bool:
        self._target_gain = gain
        if self.cam is None:
            return False
        try:
            nodemap = self.cam.GetNodeMap()
            gain_auto_node = PySpin.CEnumerationPtr(nodemap.GetNode("GainAuto"))
            if PySpin.IsAvailable(gain_auto_node) and PySpin.IsWritable(gain_auto_node):
                off_entry = gain_auto_node.GetEntryByName("Off")
                if PySpin.IsAvailable(off_entry) and PySpin.IsReadable(off_entry):
                    gain_auto_node.SetIntValue(off_entry.GetValue())

            gain_node = PySpin.CFloatPtr(nodemap.GetNode("Gain"))
            if PySpin.IsAvailable(gain_node) and PySpin.IsWritable(gain_node):
                val = gain
                if PySpin.IsReadable(gain_node):
                    val = max(gain_node.GetMin(), min(gain_node.GetMax(), gain))
                gain_node.SetValue(val)
                return True
        except PySpin.SpinnakerException:
            pass
        return False


class PylonVideoSource(VideoSource):
    """pypylon (Basler pylon) video source implementation for USB3/GigE cameras.

    Hardware metadata: ``read_frame`` reports the grab result's ``TimeStamp``
    and ``BlockID``.  On USB3 cameras (and ace 2 GigE) the timestamp is in ns
    on the camera clock; on older GigE cameras it is in ticks of
    ``GevTimestampTickFrequency``, which is read at open() and used to convert
    to ns.  With ``enable_chunks=True`` the camera's Timestamp and
    FrameID/FrameCounter chunks are also enabled and ``ChunkTimestamp`` is used
    when the grab result's timestamp reads 0.  The framework validates the
    timestamps at run time and falls back to host time if they are invalid.

    Mono8 frames are returned as 2-D grayscale arrays (as in
    AravisVideoSource); every other pixel format is converted to BGR8.
    """

    provides_hw_timestamps = True
    provides_frame_ids = True

    def __init__(self, camera_index: int = 0, enable_chunks: bool = False):
        super().__init__()
        self.enable_chunks = enable_chunks
        self.chunks_enabled = False
        # Lazy import to prevent crash if pypylon is not installed
        try:
            global pylon, genicam
            from pypylon import pylon, genicam
        except ImportError as e:
            raise ImportError(
                "pypylon module not found. Install it with 'pip install pypylon' "
                "(it bundles the required pylon runtime)."
            ) from e

        self.camera_index = camera_index
        self.cam = None  # pylon.InstantCamera
        self._converter = None  # pylon.ImageFormatConverter
        self._ts_scale: float = 1.0  # camera timestamp ticks -> ns
        self._fps: float = 30.0
        self._width: int = 0
        self._height: int = 0
        self.last_error: Optional[str] = None  # why the last open() failed

    # --- GenICam node helpers (names differ between camera generations) ---

    def _node(self, *names):
        """First available node among ``names`` (e.g. ExposureTime/ExposureTimeAbs), or None."""
        nodemap = self.cam.GetNodeMap()
        for name in names:
            try:
                node = nodemap.GetNode(name)
            except Exception:
                node = None
            if node is not None and genicam.IsAvailable(node):
                return node
        return None

    def _read(self, *names) -> Optional[float]:
        node = self._node(*names)
        if node is not None and genicam.IsReadable(node):
            return node.GetValue()
        return None

    def _write_clamped(self, value: float, *names) -> Optional[float]:
        """Write ``value`` (clamped to the node's range) to the first writable node; return it."""
        node = self._node(*names)
        if node is None or not genicam.IsWritable(node):
            return None
        val = value
        if genicam.IsReadable(node):
            val = max(node.GetMin(), min(node.GetMax(), value))
            if isinstance(node.GetValue(), int):
                val = int(round(val))
        node.SetValue(val)
        return val

    def _set_enum(self, value: str, *names) -> bool:
        node = self._node(*names)
        if node is None or not genicam.IsWritable(node):
            return False
        try:
            node.FromString(value)
            return True
        except Exception:
            return False

    # --- lifecycle ---

    def open(self) -> bool:
        if self.cam is not None:
            return True
        self.last_error = None

        try:
            tl_factory = pylon.TlFactory.GetInstance()
            devices = tl_factory.EnumerateDevices()
            if len(devices) <= self.camera_index:
                self.last_error = (f"no pylon device #{self.camera_index} "
                                   f"({len(devices)} device(s) found)")
                return False

            self.cam = pylon.InstantCamera(tl_factory.CreateDevice(devices[self.camera_index]))
            self.cam.Open()

            self._set_enum("Continuous", "AcquisitionMode")

            self._width = int(self._read("Width") or 0)
            self._height = int(self._read("Height") or 0)

            # GigE (GEV) cameras may count timestamps in ticks rather than ns.
            tick_freq = self._read("GevTimestampTickFrequency")
            self._ts_scale = 1e9 / tick_freq if tick_freq else 1.0

            if self.enable_chunks:
                self.chunks_enabled = self._enable_chunk_data()

            self._converter = pylon.ImageFormatConverter()
            self._converter.OutputPixelFormat = pylon.PixelType_BGR8packed
            self._converter.OutputBitAlignment = pylon.OutputBitAlignment_MsbAligned

            # Apply initial settings if specified
            if self._target_fps is not None:
                self.set_fps(self._target_fps)
            if self._target_exposure is not None:
                self.set_exposure(self._target_exposure)
            if self._target_gain is not None:
                self.set_gain(self._target_gain)

            fps = self._read("ResultingFrameRate", "ResultingFrameRateAbs",
                             "AcquisitionFrameRate", "AcquisitionFrameRateAbs")
            if fps:
                self._fps = float(fps)

            # OneByOne keeps every frame in order, so frame IDs reveal drops.
            self.cam.StartGrabbing(pylon.GrabStrategy_OneByOne)
            return True
        except Exception as e:
            # Typically the device is held by another process (pylon Viewer,
            # another paradigm run) or was just re-plugged.
            self.last_error = f"{type(e).__name__}: {e}"
            self.release()
            return False

    def _enable_chunk_data(self) -> bool:
        """Enable the Timestamp and FrameID chunks. Returns False if not possible."""
        try:
            active = self._node("ChunkModeActive")
            selector = self._node("ChunkSelector")
            enable = self._node("ChunkEnable")
            if active is None or selector is None or enable is None:
                return False
            if not genicam.IsWritable(active):
                return False
            active.SetValue(True)
            ok = True
            # ace 2 / boost name the counter "FrameID"; classic ace "FrameCounter".
            for names in (("Timestamp",), ("FrameID", "FrameCounter")):
                selected = False
                for name in names:
                    try:
                        selector.FromString(name)
                        selected = True
                        break
                    except Exception:
                        continue
                if not selected:
                    ok = False
                    continue
                if genicam.IsWritable(enable):
                    enable.SetValue(True)
                else:
                    ok = ok and genicam.IsReadable(enable) and enable.GetValue()
            return ok
        except Exception as e:
            print(f"[PylonVideoSource] chunk data not enabled: {e}")
            return False

    def _grab_metadata(self, grab):
        """(hw_timestamp_ns, camera_frame_id) of a grab result; None where unavailable."""
        try:
            hw = int(grab.TimeStamp)
        except Exception:
            hw = 0
        if hw == 0 and self.chunks_enabled:
            try:
                hw = int(grab.ChunkTimestamp.Value)
            except Exception:
                pass
        hw = int(hw * self._ts_scale) if hw else None
        try:
            fid = int(grab.BlockID)
        except Exception:
            try:
                fid = int(grab.ImageNumber)
            except Exception:
                fid = None
        return hw, fid

    def _decode(self, grab) -> Optional[np.ndarray]:
        """Convert a grab result to an image (a copy), or None if it is not usable."""
        if grab.GetPixelType() == pylon.PixelType_Mono8:
            return grab.GetArray().copy()
        converted = self._converter.Convert(grab)
        return converted.GetArray().copy()

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        info = self.read_frame()
        return info.ok, info.image

    def read_frame(self) -> FrameInfo:
        if self.cam is None or not self.cam.IsGrabbing():
            return FrameInfo(False, None, now_ns())
        try:
            grab = self.cam.RetrieveResult(1000, pylon.TimeoutHandling_Return)
        except Exception:
            return FrameInfo(False, None, now_ns())
        arrival = now_ns()
        if grab is None or not grab.IsValid():
            return FrameInfo(False, None, arrival)
        try:
            if not grab.GrabSucceeded():
                return FrameInfo(False, None, arrival)
            frame = self._decode(grab)
            if frame is None:
                return FrameInfo(False, None, arrival)
            hw, fid = self._grab_metadata(grab)
            return FrameInfo(True, frame, arrival, hw_timestamp_ns=hw, camera_frame_id=fid)
        except Exception:
            return FrameInfo(False, None, arrival)
        finally:
            # Only give the buffer back once its image and metadata have been read.
            grab.Release()

    def release(self) -> None:
        if self.cam is not None:
            try:
                if self.cam.IsGrabbing():
                    self.cam.StopGrabbing()
                if self.cam.IsOpen():
                    self.cam.Close()
                self.cam.DestroyDevice()
            except Exception:
                pass
            self.cam = None
        self._converter = None

    @property
    def fps(self) -> float:
        return self._fps

    @property
    def frame_width(self) -> int:
        return self._width

    @property
    def frame_height(self) -> int:
        return self._height

    @property
    def exposure(self) -> float:
        if self.cam is not None:
            try:
                val = self._read("ExposureTime", "ExposureTimeAbs")
                if val is not None:
                    return float(val)
            except Exception:
                pass
        return 0.0

    @property
    def gain(self) -> float:
        if self.cam is not None:
            try:
                val = self._read("Gain", "GainRaw")
                if val is not None:
                    return float(val)
            except Exception:
                pass
        return 0.0

    def set_fps(self, fps: float) -> bool:
        self._target_fps = fps
        if self.cam is None:
            return False
        try:
            enable = self._node("AcquisitionFrameRateEnable")
            if enable is not None and genicam.IsWritable(enable):
                enable.SetValue(True)
            val = self._write_clamped(fps, "AcquisitionFrameRate", "AcquisitionFrameRateAbs")
            if val is not None:
                self._fps = float(val)
                return True
        except Exception:
            pass
        return False

    def set_exposure(self, exposure: float) -> bool:
        """Set the exposure time in microseconds (auto exposure is turned off)."""
        self._target_exposure = exposure
        if self.cam is None:
            return False
        try:
            self._set_enum("Off", "ExposureAuto")
            return self._write_clamped(exposure, "ExposureTime", "ExposureTimeAbs") is not None
        except Exception:
            pass
        return False

    def set_gain(self, gain: float) -> bool:
        """Set the gain (dB on most cameras; raw units on classic ace GigE). Auto gain is turned off."""
        self._target_gain = gain
        if self.cam is None:
            return False
        try:
            self._set_enum("Off", "GainAuto")
            return self._write_clamped(gain, "Gain", "GainRaw") is not None
        except Exception:
            pass
        return False


class AravisVideoSource(VideoSource):
    """Aravis (glib-gi) video source implementation for generic GigE/USB3 Vision cameras.

    Hardware metadata: ``read_frame`` reports ``buffer.get_timestamp()`` (ns,
    camera clock; for USB3 Vision taken from the image leader, so no camera
    configuration is needed) and ``buffer.get_frame_id()``.  With
    ``enable_chunks=True`` the camera's Timestamp/FrameID chunk data is also
    enabled and ``ChunkTimestamp`` is used when the buffer timestamp reads 0.  The framework validates the timestamps at run time and
    falls back to host time if they are invalid.
    """

    provides_hw_timestamps = True
    provides_frame_ids = True

    def __init__(self, camera_number: int = 0, enable_chunks: bool = False):
        super().__init__()
        self.enable_chunks = enable_chunks
        self._chunk_parser = None
        # Lazy import using GObject Introspection
        try:
            global Aravis
            import gi
            gi.require_version('Aravis', '0.8')
            from gi.repository import Aravis
        except (ImportError, ValueError) as e:
            raise ImportError(
                "Aravis dependencies missing. Ensure 'gi' is installed and "
                "the Aravis-0.8 library/typelib is available on your system."
            ) from e

        self.camera_number = camera_number
        self.camera_id = Aravis.get_device_id(camera_number)
        self.camera: Optional[Aravis.Camera] = None
        self.stream: Optional[Aravis.Stream] = None
        self._fps: float = 30.0
        self.last_error: Optional[str] = None  # why the last open() failed

    def open(self) -> bool:
        if self.camera is not None:
            return True
        self.last_error = None
            
        try:
            Aravis.update_device_list()
            if self.camera_id is None:
                self.camera_id = Aravis.get_device_id(self.camera_number)
            if self.camera_id is None:
                self.last_error = (f"no Aravis device #{self.camera_number} "
                                   f"({Aravis.get_n_devices()} device(s) found)")
                return False
            self.camera = Aravis.Camera.new(self.camera_id)
            if self.camera is None:
                self.last_error = f"Aravis.Camera.new({self.camera_id!r}) returned None"
                return False
                
            self.stream = self.camera.create_stream(None, None)
            if self.stream is None:
                self.last_error = "create_stream() returned None (camera busy?)"
                self.release()
                return False
                
            if self.enable_chunks:
                self._chunk_parser = self._enable_chunk_data()

            payload = self.camera.get_payload()   # after chunks: they enlarge the payload
            for _ in range(5):
                self.stream.push_buffer(Aravis.Buffer.new_allocate(payload))
                
            # Apply initial settings if specified
            if self._target_fps is not None:
                self.set_fps(self._target_fps)
            if self._target_exposure is not None:
                self.set_exposure(self._target_exposure)
            if self._target_gain is not None:
                self.set_gain(self._target_gain)

            self._fps = self.camera.get_frame_rate()
            self.camera.start_acquisition()
            return True
        except Exception as e:
            # GLib errors here typically mean the device is held by another
            # process (another paradigm run, SpinView) or was just re-plugged.
            self.last_error = f"{type(e).__name__}: {e}"
            self.release()
            return False

    def _enable_chunk_data(self):
        """Enable the Timestamp and FrameID chunks; return a chunk parser or None."""
        try:
            self.camera.set_chunk_mode(True)
            self.camera.set_chunks("Timestamp,FrameID")
            return self.camera.create_chunk_parser()
        except Exception as e:  # feature not available on this camera/driver
            print(f"[AravisVideoSource] chunk data not enabled: {e}")
            try:
                self.camera.set_chunk_mode(False)
            except Exception:
                pass
            return None

    def _buffer_metadata(self, buffer):
        """(hw_timestamp_ns, camera_frame_id) of a buffer; None where unavailable."""
        try:
            hw = int(buffer.get_timestamp())
        except Exception:
            hw = 0
        try:
            fid = int(buffer.get_frame_id())
        except Exception:
            fid = None
        if hw == 0 and self._chunk_parser is not None:
            try:
                hw = int(self._chunk_parser.get_integer_value(buffer, "ChunkTimestamp"))
            except Exception:
                pass
        return (hw or None), fid

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        info = self.read_frame()
        return info.ok, info.image

    def read_frame(self) -> FrameInfo:
        if self.stream is None or self.camera is None:
            return FrameInfo(False, None, now_ns())

        buffer = self.stream.timeout_pop_buffer(1000000)
        arrival = now_ns()
        if buffer is None:
            return FrameInfo(False, None, arrival)
        try:
            frame = self._decode(buffer)
            if frame is None:
                return FrameInfo(False, None, arrival)
            hw, fid = self._buffer_metadata(buffer)
            return FrameInfo(True, frame, arrival, hw_timestamp_ns=hw, camera_frame_id=fid)
        finally:
            # Only give the buffer back once its image and metadata have been read.
            self.stream.push_buffer(buffer)

    @staticmethod
    def _decode(buffer) -> Optional[np.ndarray]:
        """Convert a buffer to an image (a copy), or None if it is not usable."""
        try:
            if buffer.get_status() != Aravis.BufferStatus.SUCCESS:
                return None
            data = buffer.get_data()
            width = buffer.get_image_width()
            height = buffer.get_image_height()
            pixel_format = buffer.get_image_pixel_format()
            n = width * height   # the payload can also hold chunk data after the image

            if pixel_format == Aravis.PIXEL_FORMAT_MONO_8:
                return np.frombuffer(data, dtype=np.uint8, count=n).reshape((height, width)).copy()
            if pixel_format in (Aravis.PIXEL_FORMAT_BAYER_RG_8, Aravis.PIXEL_FORMAT_BAYER_BG_8,
                                Aravis.PIXEL_FORMAT_BAYER_GB_8, Aravis.PIXEL_FORMAT_BAYER_GR_8):
                raw = np.frombuffer(data, dtype=np.uint8, count=n).reshape((height, width))
                conversion_map = {
                    Aravis.PIXEL_FORMAT_BAYER_RG_8: cv2.COLOR_BayerRG2BGR,
                    Aravis.PIXEL_FORMAT_BAYER_BG_8: cv2.COLOR_BayerBG2BGR,
                    Aravis.PIXEL_FORMAT_BAYER_GB_8: cv2.COLOR_BayerGB2BGR,
                    Aravis.PIXEL_FORMAT_BAYER_GR_8: cv2.COLOR_BayerGR2BGR
                }
                return cv2.cvtColor(raw, conversion_map[pixel_format])
            return np.frombuffer(data, dtype=np.uint8).copy()
        except Exception:
            return None

    def release(self) -> None:
        if self.camera is not None:
            try:
                self.camera.stop_acquisition()
            except Exception:
                pass
            self.camera = None
            
        if self.stream is not None:
            self.stream = None

    @property
    def fps(self) -> float:
        if self.camera is not None:
            try:
                self._fps = self.camera.get_frame_rate()
            except Exception:
                pass
        return self._fps

    @property
    def frame_width(self) -> int:
        if self.camera is not None:
            try:
                _, _, width, _ = self.camera.get_region()
                return width
            except Exception:
                return 0
        return 0

    @property
    def frame_height(self) -> int:
        if self.camera is not None:
            try:
                _, _, _, height = self.camera.get_region()
                return height
            except Exception:
                return 0
        return 0

    @property
    def exposure(self) -> float:
        if self.camera is not None:
            try:
                if self.camera.is_exposure_time_available():
                    return self.camera.get_exposure_time()
            except Exception:
                pass
        return 0.0

    @property
    def gain(self) -> float:
        if self.camera is not None:
            try:
                if self.camera.is_gain_available():
                    return self.camera.get_gain()
            except Exception:
                pass
        return 0.0

    def set_fps(self, fps: float) -> bool:
        self._target_fps = fps
        if self.camera is None:
            return False
        try:
            if self.camera.is_frame_rate_available():
                self.camera.set_frame_rate(fps)
                self._fps = fps
                return True
        except Exception:
            pass
        return False

    def set_exposure(self, exposure: float) -> bool:
        self._target_exposure = exposure
        if self.camera is None:
            return False
        try:
            if self.camera.is_exposure_time_available():
                if self.camera.is_exposure_auto_available():
                    self.camera.set_exposure_time_auto(Aravis.Auto.OFF)
                self.camera.set_exposure_time(exposure)
                return True
        except Exception:
            pass
        return False

    def set_gain(self, gain: float) -> bool:
        self._target_gain = gain
        if self.camera is None:
            return False
        try:
            if self.camera.is_gain_available():
                if self.camera.is_gain_auto_available():
                    self.camera.set_gain_auto(Aravis.Auto.OFF)
                self.camera.set_gain(gain)
                return True
        except Exception:
            pass
        return False