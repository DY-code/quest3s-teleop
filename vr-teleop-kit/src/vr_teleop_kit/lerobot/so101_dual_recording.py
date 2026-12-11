"""在双臂控制进程内采样，由后台线程写入 LeRobot 并预览。"""

from __future__ import annotations

from contextlib import ExitStack
import logging
import os
from queue import Queue
import sys
import threading
import time

import cv2
from huggingface_hub.utils import validate_repo_id
from lerobot.configs.video import RGBEncoderConfig
from lerobot.datasets.lerobot_dataset import LeRobotDataset
from lerobot.utils.constants import DEFAULT_FEATURES, HF_LEROBOT_HOME
from lerobot.utils.rerun_visualization import init_rerun, log_rerun_data, shutdown_rerun
import numpy as np

from ..dual_camera import CAMERAS, CAMERA_TIMEOUT, IMAGE_SHAPE, CameraReader, LocalCameraReader
from .so101_dual_stream import HANDS
from .so101_record_control import RecordKeyServer
from .so101_utils import MOTOR_NAMES

FPS = 15
PERIOD = 1 / FPS
FEATURE_NAMES = tuple(f"{hand}.{name}.pos" for hand in HANDS for name in MOTOR_NAMES)
logger = logging.getLogger(__name__)


def features():
    joints = {"dtype": "float32", "shape": (len(FEATURE_NAMES),), "names": list(FEATURE_NAMES)}
    return {
        "observation.state": dict(joints),
        "action": dict(joints),
        **{
            f"observation.images.{name}": {
                "dtype": "video", "shape": IMAGE_SHAPE, "names": ["height", "width", "channels"],
            }
            for name in CAMERAS
        },
    }


def normalize_repo_id(name):
    name = name if "/" in name else f"local/{name}"
    validate_repo_id(name)
    return name


def open_dataset(repo_id, task, root):
    schema = features()
    options = {"root": root, "video_backend": "pyav",
               "rgb_encoder": RGBEncoderConfig(vcodec="h264", preset="veryfast"), "encoder_threads": 2}
    if not root.exists():
        return LeRobotDataset.create(repo_id, FPS, schema, robot_type="so101_dual",
                                     metadata_buffer_size=1, **options)
    if not (root / "meta/info.json").is_file():
        raise ValueError(f"已有路径不是本地 LeRobot 数据集：{root}")
    dataset = LeRobotDataset.resume(repo_id, **options)
    try:
        compatible = dataset.fps == FPS and set(dataset.features) == set(schema) | set(DEFAULT_FEATURES)
        for key, expected in schema.items():
            actual = dataset.features.get(key, {})
            compatible &= (actual.get("dtype") == expected["dtype"]
                           and tuple(actual.get("shape", ())) == expected["shape"]
                           and actual.get("names") == expected["names"])
        if not compatible or dataset.meta.robot_type != "so101_dual":
            raise ValueError(f"已有数据集的特征、帧率或机器人类型不匹配：{root}")
        if dataset.meta.tasks is not None and set(dataset.meta.tasks.index) != {task}:
            raise ValueError("已有数据集的任务描述不同，请使用新名称或原任务描述。")
        return dataset
    except Exception:
        dataset.finalize()
        raise


def camera_problem(cameras, now):
    for name, camera in cameras.items():
        frames = camera.recent()
        if camera.error or not frames or now - frames[-1][0] > CAMERA_TIMEOUT:
            return camera.error or f"{name} 断流"
    return None


def paired_images(cameras, stamp):
    """逐路选最近帧，同时限制关节与图像、以及两路图像之间的时间差。"""
    deadline = stamp + 2 * PERIOD
    while True:
        frames = {name: camera.recent() for name, camera in cameras.items()}
        if all(history and history[-1][0] >= stamp for history in frames.values()) or time.monotonic() >= deadline:
            break
        time.sleep(0.002)
    candidates = [
        (name, [(ts, image) for ts, image in history if abs(ts - stamp) <= PERIOD])
        for name, history in frames.items()
    ]
    (first_name, first), (second_name, second) = candidates
    result = min(
        ((abs(a - stamp) + abs(b - stamp), i, j)
         for i, (a, _) in enumerate(first) for j, (b, _) in enumerate(second) if abs(a - b) <= PERIOD),
        default=None,
    )
    if result is None:
        return None
    _, i, j = result
    return {first_name: cv2.cvtColor(first[i][1], cv2.COLOR_BGR2RGB),
            second_name: cv2.cvtColor(second[j][1], cv2.COLOR_BGR2RGB)}


def frame_rate(history):
    if len(history) < 2 or history[0][0] == history[-1][0]:
        return 0.0
    return (len(history) - 1) / (history[-1][0] - history[0][0])


def camera_summary(cameras):
    lines = []
    for name, camera in cameras.items():
        history = camera.recent()
        stale = f"，最后一帧距今 {time.monotonic() - history[-1][0]:.2f} 秒" if history else "，未收到帧"
        error = f"，错误：{camera.error}" if camera.error else ""
        lines.append(f"{name} ({camera.path})：{camera.format}，实测 {frame_rate(history):.1f} FPS"
                     f"，读帧失败 {camera.failed_reads} 次{stale}{error}")
    return "\n".join(lines)


def verify_cameras(cameras, timeout=7.0):
    deadline = time.monotonic() + timeout
    pair_attempts = 0
    required_rate = FPS * 0.9
    while time.monotonic() < deadline:
        if any(camera.error for camera in cameras.values()):
            break
        histories = [camera.recent() for camera in cameras.values()]
        if all(len(history) >= 12 and frame_rate(history) >= required_rate for history in histories):
            pair_attempts += 1
            if paired_images(cameras, time.monotonic()) is not None:
                return camera_summary(cameras)
        time.sleep(0.04)
    reason = f"两路达到速率条件，但 {pair_attempts} 次检查都无法在一帧内配对。" if pair_attempts else (
        f"相机打开失败、未稳定取帧或实测速率低于 {required_rate:g} FPS。"
    )
    raise RuntimeError(f"{reason}\n{camera_summary(cameras)}")


def open_cameras(stack):
    socket_path = os.getenv("SO101_DUAL_CAMERA_SOCKET")
    return {
        name: stack.enter_context(LocalCameraReader(name, socket_path) if socket_path else CameraReader(path))
        for name, path in CAMERAS.items()
    }


class DualRecorder:
    """管理一条 episode 的状态与后台队列，硬件读写仍由双臂主循环独占。"""

    def __init__(self, name, task, socket_path):
        self.repo_id = normalize_repo_id(name)
        self.task = task.strip()
        if not self.task:
            raise ValueError("任务描述不能为空。")
        self.root = HF_LEROBOT_HOME / self.repo_id
        self.socket_path = socket_path
        self.lock = threading.Lock()
        self.jobs = Queue()
        self.pending_samples = 0
        self.mode = "ready"
        self.enabled = False
        self.message = "等待双臂就绪"
        self.episode = self.frames = self.generation = 0
        self.next_sample = self.next_preview = 0.0

    def __enter__(self):
        if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
            raise RuntimeError("请从服务器桌面的终端启动采集，以打开 Rerun。")
        with ExitStack() as stack:
            self.cameras = open_cameras(stack)
            summary = verify_cameras(self.cameras)
            logger.info("两路相机已通过 %d×%d / %d FPS 采集预检。\n%s",
                        IMAGE_SHAPE[1], IMAGE_SHAPE[0], FPS, summary)
            stack.enter_context(RecordKeyServer(self.socket_path, self.request))
            init_rerun("so101_dual_record")
            stack.callback(shutdown_rerun)
            self.dataset = open_dataset(self.repo_id, self.task, self.root)
            self.episode = self.dataset.meta.total_episodes
            self.worker = threading.Thread(target=self._worker, name="so101-record-writer")
            self.worker.start()
            self.resources = stack.pop_all()
        logger.info("本地数据集：%s", self.root)
        return self

    def __exit__(self, *_):
        self.abort("采集已退出")
        self.jobs.put(("exit", None))
        self.worker.join()
        self.resources.close()

    def activate(self):
        with self.lock:
            self.enabled = True
            if self.mode == "ready":
                self.message = "待录制"

    def status(self):
        with self.lock:
            return self._status()

    def _status(self):
        return {"state": self.mode, "message": self.message, "episode": self.episode, "frames": self.frames}

    def _discard(self, reason):
        self.mode, self.message = "discarding", reason
        self.jobs.put(("discard", self.generation))

    def abort(self, reason):
        with self.lock:
            self.enabled = False
            if self.mode == "recording":
                self._discard(reason)
            elif self.mode == "ready":
                self.message = reason

    def request(self, command):
        with self.lock:
            if not self.enabled:
                return self._status()
            if command == "toggle":
                command = "start" if self.mode == "ready" else "save"
            if command == "start" and self.mode == "ready":
                problem = camera_problem(self.cameras, time.monotonic())
                if problem:
                    self.message = problem
                else:
                    self.generation += 1
                    self.frames = 0
                    self.next_sample = 0.0
                    self.mode, self.message = "recording", "录制中"
            elif command == "save" and self.mode == "recording":
                self.mode, self.message = "saving", "保存中"
                self.jobs.put(("save", self.generation))
            elif command == "discard" and self.mode == "recording":
                self._discard("手动废弃")
            return self._status()

    def due(self, now):
        """只安排采样，不在控制线程中等待相机或写盘。"""
        with self.lock:
            if not self.enabled or self.mode not in ("ready", "recording"):
                return None
            if self.mode == "recording":
                problem = camera_problem(self.cameras, now)
                if problem:
                    self._discard(problem)
                    return None
            if now + 0.002 < self.next_sample:
                return None
            period = PERIOD if self.mode == "recording" else 0.1
            if self.mode == "recording" and self.next_sample and now - self.next_sample >= PERIOD:
                self._discard(f"关节采样未能维持 {FPS} FPS")
                return None
            self.next_sample = self.next_sample + period if self.next_sample else now + period
            return self.generation if self.mode == "recording" else 0

    def submit(self, generation, started, ended, observation, action):
        with self.lock:
            if generation and (self.generation != generation or self.mode != "recording"):
                return
            if self.pending_samples >= 20 or ended - started > PERIOD:
                if generation:
                    self._discard("采集积压或双臂回读超过一帧")
                return
            self.pending_samples += 1
            self.jobs.put(("sample", (generation, (started + ended) / 2, observation, action)))

    def _worker(self):
        try:
            while True:
                kind, item = self.jobs.get()
                if kind == "exit":
                    return
                if kind == "sample":
                    self._sample(*item)
                elif kind == "save":
                    self._save(item)
                else:
                    self._clear(item, self.status()["message"])
        except Exception as error:
            logger.exception("录制后台停止")
            with self.lock:
                self.mode, self.message = "error", f"录制失败：{error}"
        finally:
            if self.dataset is not None:
                self.dataset.finalize()

    def _sample(self, generation, stamp, observation, action):
        with self.lock:
            self.pending_samples -= 1
            if generation and (generation != self.generation or self.mode not in ("recording", "saving")):
                return
        images = paired_images(self.cameras, stamp)
        if images is None:
            if generation:
                self._clear(generation, "双路图像未能在一帧内配对")
            return
        if generation:
            if self.dataset is None:
                self.dataset = open_dataset(self.repo_id, self.task, self.root)
            fields = {f"observation.images.{name}": image for name, image in images.items()}
            self.dataset.add_frame({"observation.state": observation, "action": action, **fields, "task": self.task})
            with self.lock:
                self.frames += 1
        if stamp >= self.next_preview:
            try:
                log_rerun_data(
                    observation={**images, **dict(zip(FEATURE_NAMES, observation, strict=True))},
                    action=dict(zip(FEATURE_NAMES, action, strict=True)), compress_images=True,
                )
            except Exception:
                logger.exception("Rerun 预览失败")
                self.next_preview = float("inf")
            else:
                self.next_preview = stamp + 0.1

    def _clear(self, generation, reason):
        with self.lock:
            if generation != self.generation or self.mode not in ("recording", "saving", "discarding"):
                return
            self.mode, self.message = "discarding", reason
        if self.dataset is not None:
            self.dataset.clear_episode_buffer()
        with self.lock:
            self.mode, self.message, self.frames, self.next_sample = "ready", f"已废弃：{reason}", 0, 0.0

    def _save(self, generation):
        with self.lock:
            if generation != self.generation or self.mode != "saving":
                return
            frames = self.frames
        if not frames:
            self._clear(generation, "没有有效采样帧")
            return
        self.dataset.save_episode(parallel_encoding=False)
        self.dataset.finalize()
        self.dataset = None
        with self.lock:
            self.episode += 1
            self.mode, self.message, self.frames, self.next_sample = "ready", f"上一条已保存 {frames} 帧", 0, 0.0


if __name__ == "__main__":
    try:
        with ExitStack() as stack:
            cameras = open_cameras(stack)
            print(verify_cameras(cameras))
            print(f"两路相机预检通过，采集目标 {IMAGE_SHAPE[1]}×{IMAGE_SHAPE[0]} / {FPS} FPS。")
    except KeyboardInterrupt:
        sys.exit(130)
    except RuntimeError as error:
        sys.exit(f"相机预检失败：{error}")
