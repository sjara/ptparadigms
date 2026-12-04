import cv2
import numpy as np
from typing import Optional, Tuple, Union
from phonotaxis.videosource import VideoSource


class PySpinVideoSource(VideoSource):
    """PySpin (FLIR Spinnaker) video source implementation for USB3/GigE cameras."""
    
    def __init__(self, camera_index: int = 0):
        super().__init__()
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

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        if self.cam is None:
            return False, None
            
        try:
            image_result = self.cam.GetNextImage(1000)
            if image_result.IsIncomplete():
                image_result.Release()
                return False, None
                
            converted_image = image_result.Convert(PySpin.PixelFormat_BGR8, PySpin.HQ_LINEAR)
            frame = converted_image.GetNDArray().copy()
            
            image_result.Release()
            return True, frame
        except PySpin.SpinnakerException:
            return False, None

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


class AravisVideoSource(VideoSource):
    """Aravis (glib-gi) video source implementation for generic GigE/USB3 Vision cameras."""
    
    def __init__(self, camera_number: int = 0):
        super().__init__()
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
                
            payload = self.camera.get_payload()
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

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        if self.stream is None or self.camera is None:
            return False, None
            
        buffer = self.stream.timeout_pop_buffer(1000000)
        if buffer is None:
            return False, None
            
        try:
            if buffer.get_status() == Aravis.BufferStatus.SUCCESS:
                data = buffer.get_data()
                width = buffer.get_image_width()
                height = buffer.get_image_height()
                pixel_format = buffer.get_image_pixel_format()
                
                if pixel_format == Aravis.PIXEL_FORMAT_MONO_8:
                    frame = np.frombuffer(data, dtype=np.uint8).reshape((height, width))
                elif pixel_format in (Aravis.PIXEL_FORMAT_BAYER_RG_8, Aravis.PIXEL_FORMAT_BAYER_BG_8, 
                                      Aravis.PIXEL_FORMAT_BAYER_GB_8, Aravis.PIXEL_FORMAT_BAYER_GR_8):
                    raw = np.frombuffer(data, dtype=np.uint8).reshape((height, width))
                    conversion_map = {
                        Aravis.PIXEL_FORMAT_BAYER_RG_8: cv2.COLOR_BayerRG2BGR,
                        Aravis.PIXEL_FORMAT_BAYER_BG_8: cv2.COLOR_BayerBG2BGR,
                        Aravis.PIXEL_FORMAT_BAYER_GB_8: cv2.COLOR_BayerGB2BGR,
                        Aravis.PIXEL_FORMAT_BAYER_GR_8: cv2.COLOR_BayerGR2BGR
                    }
                    frame = cv2.cvtColor(raw, conversion_map[pixel_format])
                else:
                    frame = np.frombuffer(data, dtype=np.uint8)
                
                self.stream.push_buffer(buffer)
                return True, frame
            else:
                self.stream.push_buffer(buffer)
                return False, None
        except Exception:
            self.stream.push_buffer(buffer)
            return False, None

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