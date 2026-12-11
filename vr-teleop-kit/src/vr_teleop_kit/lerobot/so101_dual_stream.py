"""从同一条 WebSocket 为两侧提供手柄帧、设置和网页状态。"""

from __future__ import annotations

import json
import math
import threading
import time

HANDS = ("right", "left")
POSE_TIMEOUT_S = 1.0
A_X_BUTTON_INDEX = 4
B_Y_BUTTON_INDEX = 5
MOTION_SCALE_LEVELS = (25, 50, 75, 100, 125)
DEFAULT_MOTION_SCALE_PCT = 100
SOURCE_FAULTS = {
    "browser_disconnected": "Quest 网页已断开",
    "session_ended": "Quest 已退出 WebXR",
}


class SharedFault(ConnectionError):
    """必须由操作者手动重启的共享故障。"""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _finite(value) -> bool:
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


def _vector(value, size: int) -> bool:
    return isinstance(value, list) and len(value) == size and all(map(_finite, value))


def _orientation(value) -> bool:
    return _vector(value, 4) and 0.9 <= math.hypot(*value) <= 1.1


def _controller(value) -> bool:
    if not isinstance(value, dict):
        return False
    buttons = value.get("buttons")
    return (
        _vector(value.get("position"), 3)
        and _orientation(value.get("orientation"))
        and isinstance(buttons, list)
        and len(buttons) >= 2
        and all(
            isinstance(button, dict)
            and isinstance(button.get("p"), bool)
            and _finite(button.get("v"))
            and 0 <= button["v"] <= 1
            for button in buttons
        )
    )


class QuestInputDisplay:
    """只在服务器终端显示原始输入，每秒最多刷新一次。"""

    def __init__(self, output):
        self._output = output
        self._viewer = self._stick = None
        self._next = 0.0
        self._last_line = None

    def update(self, viewer, right, received):
        if isinstance(viewer, dict):
            position, orientation = viewer.get("position"), viewer.get("orientation")
            if _vector(position, 3) and _orientation(orientation):
                self._viewer = received, (*position, *orientation)
        if isinstance(right, dict):
            axes = right.get("axes")
            # WebXR xr-standard 保留轴 0、1 给触摸板，轴 2、3 给主摇杆。
            if isinstance(axes, list) and _vector(axes[2:4], 2) and all(-1 <= v <= 1 for v in axes[2:4]):
                self._stick = received, tuple(axes[2:4])

    def refresh(self, now, disconnected=False):
        if self._output is None or (not disconnected and now < self._next):
            return
        if self._viewer is None and self._stick is None:
            return
        self._next = now + 1.0

        def values(sample):
            if disconnected or sample is None or now - sample[0] >= POSE_TIMEOUT_S:
                return None
            return tuple(f"{v:+.3f}" for v in sample[1])

        viewer, stick = values(self._viewer), values(self._stick)
        head = f"位置(m)=({', '.join(viewer[:3])}) 四元数=({', '.join(viewer[3:])})" if viewer else "信号中断"
        axes = f"X={stick[0]} Y={stick[1]}" if stick else "信号中断"
        line = f"[Quest] 头显 {head} | 右摇杆 {axes}"
        if line != self._last_line or viewer or stick:
            self._last_line = line
            try:
                print(line, file=self._output, flush=True)
            except OSError:
                self._output = None


class DualQuestStream:
    """绑定一个 XR 来源，并独立记录左右手最新有效帧的接收时间。"""

    def __init__(self, socket, on_pose=None, input_display=None):
        self._socket = socket
        self._on_pose = on_pose
        self._input_display = input_display
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._receive, name="quest-dual-ws", daemon=True)
        self._source: str | None = None
        self._last_stamp = -1.0
        self._poses: dict[str, tuple[float, dict]] = {}
        self._used: dict[str, float] = {}
        self._gaps: set[str] = set()
        self._settings: dict = {}
        self._outgoing: dict | None = None
        self._fault: SharedFault | None = None
        self._old_relay = False
        self._operator_paused = False
        self._scale_index = MOTION_SCALE_LEVELS.index(DEFAULT_MOTION_SCALE_PCT)
        self._scale_buttons = (None, None)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join(timeout=1)

    def _update_motion_scale(self, right, received):
        last = self._poses.get("right")
        buttons = right.get("buttons", ()) if right is not None else ()
        if len(buttons) <= B_Y_BUTTON_INDEX:
            self._scale_buttons = (None, None)
            return
        if last is None or received - last[0] >= POSE_TIMEOUT_S:
            self._scale_buttons = (None, None)
        old_a, old_b = self._scale_buttons
        a, b = buttons[A_X_BUTTON_INDEX]["p"], buttons[B_Y_BUTTON_INDEX]["p"]
        step = int(b and old_b is False) - int(a and old_a is False)
        self._scale_index = max(0, min(len(MOTION_SCALE_LEVELS) - 1, self._scale_index + step))
        self._scale_buttons = (a, b)

    def _track_frame(self, message):
        raw_hands = message.get("controllers")
        stamp = message.get("t_client")
        if not isinstance(raw_hands, dict) or not _finite(stamp):
            return
        hands = {hand: raw_hands[hand] for hand in HANDS if _controller(raw_hands.get(hand))}
        source = message.get("xr_source")
        if not isinstance(source, str) or not source:
            self._old_relay |= bool(hands)
            return
        if self._source is None and len(hands) == len(HANDS):
            self._source = source
        if source != self._source or stamp <= self._last_stamp:
            return
        self._last_stamp = stamp
        # 新会话必须由原网页送来同一帧内的双手位姿，才允许控制循环恢复。
        if self._operator_paused and len(hands) != len(HANDS):
            return
        viewer = message.get("viewer")
        if not isinstance(viewer, dict) or not _orientation(viewer.get("orientation")):
            viewer = None
        received = time.monotonic()
        if not self._operator_paused:
            self._update_motion_scale(hands.get("right"), received)
        for hand, controller in hands.items():
            previous = self._poses.get(hand)
            if previous and received - previous[0] >= POSE_TIMEOUT_S:
                self._gaps.add(hand)
            self._poses[hand] = received, {"controllers": {hand: controller}, "viewer": viewer}
        if self._on_pose is not None and not self._operator_paused:
            self._on_pose(hands, received)
        if self._input_display is not None:
            self._input_display.update(viewer, hands.get("right"), received)

    def _ingest(self, raw):
        try:
            message = json.loads(raw)
            if not isinstance(message, dict):
                return
            kind = message.get("type")
            with self._lock:
                if self._fault is not None:
                    return
                if kind == "xr_frame":
                    self._track_frame(message)
                elif kind == "xr_source_end" and self._source is not None and message.get("xr_source") == self._source:
                    reason = message.get("reason")
                    if reason == "operator_stopped":
                        self._operator_paused = True
                        self._scale_buttons = (None, None)
                        self._poses.clear()
                        self._used.clear()
                        self._gaps.clear()
                        if self._on_pose is not None:
                            self._on_pose({}, time.monotonic())
                    elif isinstance(reason, str) and reason in SOURCE_FAULTS:
                        self._fault = SharedFault(reason, SOURCE_FAULTS[reason])
                elif kind == "config_update" and isinstance(message.get("config"), dict):
                    self._settings.update(
                        (key, value) for key, value in message["config"].items()
                        if isinstance(value, bool) or _finite(value)
                    )
        except (ValueError, TypeError, OverflowError):
            return

    def _receive(self):
        try:
            self._socket.send(json.dumps({"type": "request_settings"}))
            while not self._stop.is_set():
                with self._lock:
                    outgoing, self._outgoing = self._outgoing, None
                if outgoing is not None:
                    self._socket.send(json.dumps(outgoing, allow_nan=False))
                try:
                    message = self._socket.recv(timeout=0.025)
                except TimeoutError:
                    pass
                else:
                    self._ingest(message)
                if self._input_display is not None:
                    self._input_display.refresh(time.monotonic(), disconnected=self._fault is not None)
        except Exception as error:
            with self._lock:
                if self._fault is None:
                    self._fault = SharedFault("relay_disconnected", f"中继连接已断开：{error}")
            if self._input_display is not None:
                self._input_display.refresh(time.monotonic(), disconnected=True)

    def _check_connection(self):
        if self._fault is not None:
            raise self._fault

    def _expired(self, now):
        return {
            hand for hand in HANDS
            if hand not in self._poses or now - self._poses[hand][0] >= POSE_TIMEOUT_S
        }

    def wait_for_both(self, timeout_s=10.0):
        deadline = time.monotonic() + timeout_s
        while True:
            with self._lock:
                self._check_connection()
                now = time.monotonic()
                if not self._expired(now):
                    self._gaps.clear()
                    return
                if now >= deadline and not self._operator_paused:
                    break
            time.sleep(0.02)
        if self._old_relay:
            raise RuntimeError("中继未提供 XR 来源信息，请停止旧中继后重新启动。")
        raise TimeoutError("未收到左右手柄的实时位姿，请进入 Start Teleop 并唤醒双手柄。")

    def timed_out(self):
        with self._lock:
            self._check_connection()
            if self._operator_paused:
                return set(HANDS)
            return self._expired(time.monotonic()) | self._gaps

    def ensure_connected(self):
        with self._lock:
            self._check_connection()

    def can_command(self, hand):
        return hand not in self.timed_out()

    def take_frames(self):
        with self._lock:
            self._check_connection()
            expired = self._expired(time.monotonic())
            settings, self._settings = self._settings, {}
            motion_scale_pct = MOTION_SCALE_LEVELS[self._scale_index]
            session = None
            if self._operator_paused:
                if expired:
                    return {}, set(HANDS), settings, "paused", motion_scale_pct
                self._operator_paused = False
                self._gaps.clear()
                session = "resumed"
            expired |= self._gaps
            frames = {}
            for hand, (stamp, frame) in self._poses.items():
                if hand not in expired and stamp != self._used.get(hand):
                    frames[hand] = frame
                    self._used[hand] = stamp
            self._gaps.clear()
        return frames, expired, settings, session, motion_scale_pct

    def publish(self, payload: dict):
        with self._lock:
            self._outgoing = payload
