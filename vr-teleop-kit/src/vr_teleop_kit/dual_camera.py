"""双臂项目的相机采集和同机原始帧传输。"""

from __future__ import annotations

from collections import deque
import json
import logging
import math
from pathlib import Path
import socket
import struct
import threading
import time

import cv2
import numpy as np

CAMERA_REQUEST_FPS = 30
IMAGE_SHAPE = (480, 640, 3)
CAMERA_TIMEOUT = 0.5
CAPTURE_FAILURE_TIMEOUT = 2.0
CAMERAS = {
    "camera1": "/dev/v4l/by-id/usb-CN02KX4NLG0004ABK00_USB_Camera_CN02KX4NLG0004ABK00-video-index0",
    "camera2": "/dev/v4l/by-id/usb-Generic_RMONCAM_FHD_1080P_200901010001-video-index0",
}

FRAME_HEADER = struct.Struct("!dI")
FRAME_BYTES = math.prod(IMAGE_SHAPE)
logger = logging.getLogger(__name__)


class CameraReader:
    """独立读取一个 V4L2 相机，缓存短时带时间戳的画面。"""

    def __init__(self, path, history_size=32):
        self.path = path
        self.frames = deque(maxlen=history_size)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.error = None
        self.format = "尚未打开"
        self.failed_reads = 0

    def __enter__(self):
        self.thread = threading.Thread(target=self._read, name="so101-camera", daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join(timeout=1)

    def _read(self):
        capture = None
        try:
            capture = cv2.VideoCapture(self.path, cv2.CAP_V4L2)
            if not capture.isOpened():
                raise RuntimeError(f"无法打开相机 {self.path}")
            capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, IMAGE_SHAPE[1])
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, IMAGE_SHAPE[0])
            # 相机继续使用已验证可出画面的模式，录制按较低频率选择最近帧。
            capture.set(cv2.CAP_PROP_FPS, CAMERA_REQUEST_FPS)
            capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            code = capture.get(cv2.CAP_PROP_FOURCC)
            fourcc = int(code).to_bytes(4, "little").decode("ascii", errors="replace") if math.isfinite(code) and code > 0 else "未知"
            width, height = (capture.get(field) for field in (cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT))
            self.format = f"{fourcc} {width:g}×{height:g}，驱动报告 {capture.get(cv2.CAP_PROP_FPS):g} FPS"
            device = Path(self.path)
            last_frame = time.monotonic()
            while not self.stop.is_set():
                ok, frame = capture.read()
                now = time.monotonic()
                if not ok:
                    self.failed_reads += 1
                    # 拔插后旧句柄可能一直读不到画面。退出后由中继重新打开设备。
                    if not device.exists():
                        raise RuntimeError("相机设备已断开")
                    if now - last_frame >= CAPTURE_FAILURE_TIMEOUT:
                        raise RuntimeError("连续 2 秒未读到相机画面")
                    self.stop.wait(0.015)
                    continue
                if frame.shape != IMAGE_SHAPE or frame.dtype != np.uint8:
                    raise RuntimeError(f"实际帧形状 {frame.shape}、类型 {frame.dtype}")
                last_frame = now
                with self.lock:
                    self.frames.append((now, frame))
        except Exception as error:
            if not self.stop.is_set():
                self.error = str(error)
                logger.warning("相机 %s：%s", self.path, self.error)
        finally:
            if capture is not None:
                capture.release()

    def recent(self):
        with self.lock:
            return list(self.frames)

    def latest(self):
        with self.lock:
            return self.frames[-1] if self.frames else None


class LocalCameraReader(CameraReader):
    """从中继读取同机原始帧，保留相机采集的单调时钟时间戳。"""

    def __init__(self, name, socket_path):
        super().__init__(CAMERAS[name])
        self.name = name
        self.socket_path = socket_path
        self.connection = None

    def __exit__(self, *_):
        self.stop.set()
        if self.connection is not None:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        super().__exit__()

    def _read(self):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                self.connection = connection
                connection.settimeout(7)
                connection.connect(str(self.socket_path))
                connection.sendall(self.name.encode("ascii") + b"\n")
                with connection.makefile("rb") as stream:
                    status = json.loads(stream.readline(1024))
                    self.format = status["format"]
                    if status["error"]:
                        raise RuntimeError(status["error"])
                    connection.settimeout(1)
                    while not self.stop.is_set():
                        header = stream.read(FRAME_HEADER.size)
                        raw = stream.read(FRAME_BYTES) if len(header) == FRAME_HEADER.size else b""
                        if len(raw) != FRAME_BYTES:
                            raise RuntimeError("中继相机流已断开")
                        stamp, self.failed_reads = FRAME_HEADER.unpack(header)
                        frame = np.frombuffer(raw, dtype=np.uint8).reshape(IMAGE_SHAPE)
                        with self.lock:
                            self.frames.append((stamp, frame))
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            if not self.stop.is_set():
                self.error = f"{self.name}：{error}"

