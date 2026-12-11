"""由一个 Quest WebSocket 同时控制两台独立标定的 SO‑101。"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import replace
import json
import logging
import math
from pathlib import Path
import ssl
import time

import numpy as np
from websockets.sync.client import connect

from lerobot.motors.feetech import FeetechMotorsBus
from lerobot.robots.so_follower import SO101Follower, SO101FollowerConfig
from vr_teleop_kit.ik.so101_model import DEFAULT_Q_REST
from vr_teleop_kit.lerobot.so101_dual_stream import DEFAULT_MOTION_SCALE_PCT, DualQuestStream, HANDS, QuestInputDisplay, SharedFault
from vr_teleop_kit.lerobot.so101_quest_teleop import SO101QuestTeleoperator, SO101QuestTeleoperatorConfig
from vr_teleop_kit.lerobot.so101_utils import (
    JOINT_NAMES,
    MOTOR_NAMES,
    build_rest_action,
    check_calibration_plausible,
    get_observation_median,
    parse_rest_pose_env,
)

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
MODELS = ROOT / "SO-ARM100/Simulation/SO101"
CALIBRATIONS = Path.home() / ".cache/huggingface/lerobot/calibration"
FOLLOWER_CAL = CALIBRATIONS / "robots/so_follower/my_awesome_follower_arm.json"
LEADER_CAL = CALIBRATIONS / "teleoperators/so_leader/my_awesome_leader_arm.json"
DEFAULT_SETUP = ROOT / "config/quest_so101_dual.json"
RIGHT_PORT = Path("/dev/serial/by-id/usb-1a86_USB_Single_Serial_5AB0180732-if00")
MAX_OPENING = 60.0
REST_OPENING = 10.0
ACTION_KEYS = {f"{name}.pos" for name in MOTOR_NAMES}


def load_setup_data(path: Path):
    setup = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(setup, dict):
        raise ValueError("双臂配置应为 JSON 对象。")
    return setup


def calibration_path(path: Path, setup: dict, hand: str) -> Path:
    field = f"{hand}_calibration"
    calibration = setup.get(field)
    if calibration is None:
        return FOLLOWER_CAL if hand == "right" else LEADER_CAL
    if not isinstance(calibration, str) or not calibration.strip():
        raise ValueError(f"{field} 必须是标定文件路径。")
    return path.parent / Path(calibration).expanduser()


def rest_pose(setup: dict, hand: str, signs: list[float]) -> list[float]:
    field = f"{hand}_rest_degrees"
    angles = setup.get(field)
    if angles is None:
        env = "SO101_REST_POSE" if hand == "right" else "SO101_LEFT_REST_POSE"
        return parse_rest_pose_env(env, DEFAULT_Q_REST.tolist())
    if not isinstance(angles, list) or len(angles) != len(JOINT_NAMES) or any(
        type(angle) not in (int, float) or not math.isfinite(angle) for angle in angles
    ):
        raise ValueError(f"{field} 必须按关节顺序填写五个有限角度（度）。")
    # JSON 与 probe 采用电机读数方向，逆运动学使用模型方向。
    return np.radians(np.asarray(angles) * signs).tolist()


def load_left_setup(path: Path):
    """读取左臂端口、方向、实体扳机行程与所用标定。"""
    setup = load_setup_data(path)
    port = setup.get("left_port")
    signs = setup.get("left_joint_signs")
    pressed = setup.get("left_trigger_pressed")
    released = setup.get("left_trigger_released")
    if not isinstance(port, str) or not port.strip():
        raise ValueError("请填写 left_port，使用原主臂的 USB 串口。")
    if not isinstance(signs, list) or len(signs) != len(JOINT_NAMES) or any(
        type(sign) not in (int, float) or sign not in (-1, 1) for sign in signs
    ):
        raise ValueError("left_joint_signs 必须按五个关节的顺序填写实测的 -1 或 1。")
    if any(type(value) not in (int, float) or not 0 <= value <= 100 for value in (pressed, released)):
        raise ValueError("请填写实测的 left_trigger_pressed 和 left_trigger_released（0–100）。")
    if pressed == released:
        raise ValueError("原主臂的扳机按下和松开位置必须不同。")
    calibrations = {hand: calibration_path(path, setup, hand) for hand in HANDS}
    rests = {"right": rest_pose(setup, "right", [1] * 5), "left": rest_pose(setup, "left", signs)}
    return Path(port).expanduser(), signs, (pressed, released), calibrations, rests


def make_robot(port: Path, calibration: Path, first_id: int) -> SO101Follower:
    if not calibration.is_file():
        raise FileNotFoundError(f"找不到标定：{calibration}")
    robot = SO101Follower(SO101FollowerConfig(
        port=str(port), id=calibration.stem, calibration_dir=calibration.parent,
        use_degrees=True, position_p_coefficient=32,
    ))
    if set(robot.calibration) != set(MOTOR_NAMES):
        raise ValueError(f"标定缺少或包含额外电机：{calibration}")
    for expected_id, name in enumerate(MOTOR_NAMES, first_id):
        cal = robot.calibration[name]
        if cal.id != expected_id or not 0 <= cal.range_min < cal.range_max <= 4095:
            raise ValueError(f"{name} 的标定 ID 或行程不匹配：{calibration}")
    if first_id != 1:
        # 原主臂的 ID 为 11–16；复用从臂的读写与参数配置，保持自身标定。
        motors = {name: replace(motor, id=robot.calibration[name].id) for name, motor in robot.bus.motors.items()}
        robot.bus = FeetechMotorsBus(str(port), motors, calibration=robot.calibration)
    return robot


def calibration_differences(saved, actual, protocol_version):
    """按 Feetech 标定检查的字段比较文件与本次硬件读数。"""
    differences = []
    fields = ("range_min", "range_max")
    if protocol_version == 0:
        fields += ("homing_offset",)
    for name in sorted(saved.keys() | actual.keys()):
        if name not in actual:
            differences.append(f"{name}：电机标定缺少该关节")
        elif name not in saved:
            differences.append(f"{name}：标定文件缺少该关节")
        else:
            for field in fields:
                file_value = getattr(saved[name], field)
                motor_value = getattr(actual[name], field)
                if file_value != motor_value:
                    differences.append(f"{name} (ID {saved[name].id}) {field}：文件 {file_value}，电机 {motor_value}")
    return differences


def connect_for_reading(robot):
    """建立串口并核对六个电机的机型、固件、标定与扭矩状态。"""
    robot.bus.connect()
    differences = calibration_differences(robot.calibration, robot.bus.read_calibration(), robot.bus.protocol_version)
    if differences:
        details = "\n  ".join(differences)
        raise RuntimeError(f"{robot.id} 的电机标定与 {robot.calibration_fpath} 不一致：\n  {details}")
    torque = robot.bus.sync_read("Torque_Enable", normalize=False)
    if set(torque) != set(MOTOR_NAMES) or any(torque.values()):
        raise RuntimeError(f"{robot.id} 的扭矩未确认关闭，请在安全支撑下退出其他操控程序。")


class ExecutionArm:
    """管理一侧的模型、标定、串口与扳机行程换算。"""

    def __init__(self, hand, robot, model, signs, rest, trigger_range=None):
        self.hand = hand
        self.robot = robot
        self.signs = signs
        self.trigger_range = trigger_range
        self.torque_requested = False
        self.last_target = None
        self.teleop = SO101QuestTeleoperator(SO101QuestTeleoperatorConfig(
            hand=hand, urdf_path=str(model), rest_qpos=rest, joint_signs=signs,
            follow_on_release=True, gripper_soft_takeover=True, gripper_max_opening=MAX_OPENING,
            motion_scale=DEFAULT_MOTION_SCALE_PCT / 100,
        ))
        self.limits = np.degrees(self.teleop.joint_limits_rad)
        self.rest = build_rest_action(rest, signs)
        self.rest["gripper.pos"] = REST_OPENING
        self._check_observation(self.rest, slack=0.0)
        angles = np.degrees(rest)
        margin = np.min([angles - self.limits[:, 0], self.limits[:, 1] - angles], axis=0)
        closest = int(np.argmin(margin))
        logger.info("%s 臂初始角度（度）：%s，最近限位 %s，余量 %.2f°。",
                    hand, np.round(angles, 2).tolist(), JOINT_NAMES[closest], margin[closest])

    def _check_observation(self, obs, slack):
        if set(obs) != ACTION_KEYS or not all(math.isfinite(value) for value in obs.values()):
            raise ValueError(f"{self.hand} 臂关节读数或目标不完整。")
        for name, sign, (lo, hi) in zip(JOINT_NAMES, self.signs, self.limits, strict=True):
            value = obs[f"{name}.pos"] * sign
            if not lo - slack <= value <= hi + slack:
                raise ValueError(f"{self.hand} 臂 {name} 位置 {value:.1f}° 超出模型范围。")

    def _check_trigger_position(self, observation):
        if self.trigger_range is not None:
            lo, hi = sorted(self.trigger_range)
            calibration = self.robot.calibration["gripper"]
            step = 100.0 / (calibration.range_max - calibration.range_min)
            if not lo - step <= observation["gripper.pos"] <= hi + step:
                raise ValueError(f"原主臂实体扳机不在已设定的行程 {lo:g}–{hi:g} 内。")

    def preflight(self):
        if check_calibration_plausible(self.robot, logger):
            raise RuntimeError(f"{self.hand} 臂标定行程检查失败。")
        connect_for_reading(self.robot)
        observation = get_observation_median(self.robot)
        self._check_observation(observation, slack=15.0)
        self._check_trigger_position(observation)
        logger.info("%s 臂通过串口、标定和姿态检查（%s）", self.hand, self.robot.bus.port)

    def lock_at_current_pose(self):
        # 上扭矩前清除伺服器保留的旧目标，初始目标采用三次原始读数的中位数。
        bus = self.robot.bus
        reads = [bus.sync_read("Present_Position", normalize=False) for _ in range(3)]
        bus.sync_write("Goal_Position", {name: sorted(row[name] for row in reads)[1] for name in MOTOR_NAMES},
                       normalize=False)
        self.torque_requested = True
        self.robot.configure()
        observation = get_observation_median(self.robot)
        self._check_observation(observation, slack=15.0)
        self._check_trigger_position(observation)
        self.last_target = observation.copy()
        return observation

    def physical_target(self, target):
        if self.trigger_range is None:
            return target
        pressed, released = self.trigger_range
        opening = min(MAX_OPENING, max(0.0, target["gripper.pos"]))
        return {**target, "gripper.pos": pressed + (released - pressed) * opening / MAX_OPENING}

    def seed_from_target(self, target):
        if self.trigger_range is not None:
            pressed, released = self.trigger_range
            opening = MAX_OPENING * (target["gripper.pos"] - pressed) / (released - pressed)
            target = {**target, "gripper.pos": min(MAX_OPENING, max(0.0, opening))}
        self.teleop.seed_qpos_from_obs(target)

    def send(self, target):
        if set(target) != ACTION_KEYS or not all(math.isfinite(value) for value in target.values()):
            raise ValueError(f"{self.hand} 臂目标无效。")
        self.last_target = self.robot.send_action(target)

    def verify_serial(self):
        # Goal_Position 同步写入没有电机应答；定期读回确认串口和六个电机仍在线。
        positions = self.robot.bus.sync_read("Present_Position", normalize=False, num_retry=1)
        if set(positions) != set(MOTOR_NAMES):
            raise ConnectionError(f"{self.hand} 臂未返回全部电机位置。")

    def close(self):
        bus = self.robot.bus
        if not bus.is_connected:
            return
        try:
            if self.torque_requested:
                bus.disable_torque(num_retry=2)
        except Exception:
            logger.exception("%s 臂卸力指令失败，请检查实体机械臂。", self.hand)
        finally:
            bus.disconnect(disable_torque=False)


def write_target(stream, arm, target):
    if not stream.can_command(arm.hand):
        return False
    try:
        arm.send(target)
    except Exception as error:
        raise SharedFault("serial_error", f"{arm.hand} 臂串口写入失败：{error}") from error
    return True


def poll_pair(arms):
    for arm in arms:
        try:
            arm.verify_serial()
        except Exception as error:
            raise SharedFault("serial_error", f"{arm.hand} 臂串口回读失败：{error}") from error


def ramp_together(stream, arms, observations):
    """两侧采用同一个插值进度，在同一控制周期写入两个独立串口。"""
    goals = [arm.physical_target(arm.rest) for arm in arms]
    worst_delta = max(
        abs(goal[key] - obs[key])
        for goal, obs in zip(goals, observations, strict=True) for key in goal
    )
    duration = max(6.0, worst_delta / 25.0)
    steps = math.ceil(duration * 30.0)
    interval = duration / steps
    paused = set()
    last_targets = dict(zip(HANDS, observations, strict=True))
    logger.info("双臂同时回初始位，预计 %.1f 秒。", duration)
    for step in range(1, steps + 1):
        if step % 3 == 1:
            poll_pair(arms)
            publish_state(stream, arms, {hand: "pose_timeout" if hand in paused else "returning" for hand in HANDS})
        progress = step / steps
        for arm, goal, obs in zip(arms, goals, observations, strict=True):
            if arm.hand in paused:
                continue
            target = {key: obs[key] + progress * (goal[key] - obs[key]) for key in goal}
            if write_target(stream, arm, target):
                last_targets[arm.hand] = target
            else:
                paused.add(arm.hand)
                logger.warning("%s 臂的 Quest 输入已暂停，停止该侧自动回位。", arm.hand)
        if len(paused) == len(HANDS):
            break
        time.sleep(interval)
    for arm in arms:
        arm.seed_from_target(last_targets[arm.hand])
    return paused


def publish_state(stream, arms, statuses, reason=None, recorder=None):
    state = {"type": "ik_state", "server_time": time.time(), "teleop_id": "vr-teleop-so101-dual",
             "arm_status": dict(statuses), "fault_reason": reason,
             "motion_scale_pct": round(arms[0].teleop.config.motion_scale * 100)}
    for arm in arms:
        state.update(arm.teleop.hand_state())
        if statuses[arm.hand] != "following":
            state[f"{arm.hand}_haptic"] = 0.0
            state[f"{arm.hand}_force_haptic"] = 0.0
    state["engaged"] = any(state[f"{hand}_engaged"] for hand in HANDS)
    if recorder is not None:
        state["recording"] = recorder.status()
    stream.publish(state)


def sample_recording(recorder, arms):
    started = time.monotonic()
    generation = recorder.due(started)
    if generation is None:
        return False
    observed, targets = [], []
    for arm in arms:
        try:
            positions = arm.robot.get_observation()
            if arm.last_target is None:
                raise ValueError("尚无已发送目标")
            observed.extend(positions[f"{name}.pos"] for name in MOTOR_NAMES)
            targets.extend(arm.last_target[f"{name}.pos"] for name in MOTOR_NAMES)
        except (OSError, RuntimeError, KeyError, ValueError) as error:
            raise SharedFault("serial_error", f"{arm.hand} 臂采集回读失败：{error}") from error
    if not all(math.isfinite(value) for value in (*observed, *targets)):
        raise SharedFault("serial_error", "采集回读或目标出现无效数值。")
    recorder.submit(generation, started, time.monotonic(), np.asarray(observed, dtype=np.float32),
                    np.asarray(targets, dtype=np.float32))
    return True


def follow(stream, arms, paused, recorder=None):
    """维持各侧独立的离合状态，并在共享故障后停止发送新目标。"""
    logger.info("自动回位阶段结束。各侧先松开侧握键，再按下并松开以开始跟随。")
    statuses = {hand: "pose_timeout" if hand in paused else "waiting_grip" for hand in HANDS}
    next_poll = next_status = 0.0
    period = 1 / 60
    if recorder is not None:
        recorder.activate()
    while True:
        started = time.monotonic()
        frames, expired, settings, session, motion_scale_pct = stream.take_frames()
        scale = motion_scale_pct / 100
        if arms[0].teleop.config.motion_scale != scale:
            for arm in arms:
                arm.teleop.config.motion_scale = scale
            logger.info("双臂操作比例 %d%%。", motion_scale_pct)
        if session is not None and statuses[HANDS[0]] != "operator_paused":
            for arm in arms:
                arm.teleop.action_from_frame({"controllers": {}}, 0.0)
            statuses = dict.fromkeys(HANDS, "operator_paused")
            if recorder is not None:
                recorder.abort("Quest 主动停止遥操作")
            logger.info("Quest 主动停止。双臂保持当前位置，等待同一网页重新进入。")
        if session == "resumed":
            for arm in arms:
                arm.seed_from_target(arm.last_target)
            statuses = dict.fromkeys(HANDS, "waiting_grip")
            if recorder is not None:
                recorder.activate()
            logger.info("Quest 已重新进入。请各侧先松开侧握键，再按下并松开以恢复跟随。")
        if started >= next_poll:
            poll_pair(arms)
            next_poll = started + 0.1
        for arm in arms:
            hand = arm.hand
            if settings:
                arm.teleop._apply_config_update(settings)
            if session == "paused":
                continue
            if hand in expired:
                if statuses[hand] != "pose_timeout":
                    arm.teleop.action_from_frame({"controllers": {}}, 0.0)
                    logger.warning("%s 臂位姿已满 1 秒未更新，暂停。", hand)
                statuses[hand] = "pose_timeout"
            elif hand in frames:
                frame = frames[hand]
                target = arm.teleop.action_from_frame(frame, 0.0)
                if arm.teleop.hand_state()[f"{hand}_engaged"]:
                    if write_target(stream, arm, arm.physical_target(target)):
                        statuses[hand] = "following"
                else:
                    grip = frame["controllers"][hand]["buttons"][1]["p"]
                    statuses[hand] = "grip_paused" if grip else "waiting_grip"
        if started >= next_status:
            publish_state(stream, arms, statuses, recorder=recorder)
            next_status = started + 0.1
        if recorder is not None and session != "paused" and sample_recording(recorder, arms):
            next_poll = time.monotonic() + 0.1
        time.sleep(max(0.0, period - (time.monotonic() - started)))


def validate_setup(config_path):
    left_port, signs, trigger_range, calibrations, rests = load_left_setup(config_path)
    for port in (RIGHT_PORT, left_port):
        if not port.is_char_device():
            raise FileNotFoundError(f"找不到机械臂串口：{port}")
    if RIGHT_PORT.samefile(left_port):
        raise ValueError("左右臂需要使用两个不同的串口。")
    for calibration in calibrations.values():
        if not calibration.is_file():
            raise FileNotFoundError(f"找不到标定：{calibration}")
    return left_port, signs, trigger_range, calibrations, rests


def setup_arms(config, stack):
    left_port, left_signs, trigger_range, calibrations, rests = validate_setup(config)
    arms = (
        ExecutionArm("right", make_robot(RIGHT_PORT, calibrations["right"], 1),
                     MODELS / "so101_new_calib.urdf", [1] * 5, rests["right"]),
        ExecutionArm("left", make_robot(left_port, calibrations["left"], 11),
                     MODELS / "so101_leader_new_calib.urdf", left_signs, rests["left"], trigger_range),
    )
    for arm in arms:
        stack.callback(arm.close)
    return arms


def check_arms(arms):
    for arm in arms:
        logger.info("正在检查 %s 臂的串口、标定与当前姿态。", arm.hand)
        try:
            arm.preflight()
        except Exception as error:
            raise RuntimeError(f"{arm.hand} 臂启动检查失败：{error}") from error


def drive(args):
    with ExitStack() as stack:
        display = None
        if args.show_quest_inputs:
            # 控制日志由 tee 保存，原始 Quest 输入直接写到终端。
            terminal = stack.enter_context(open("/dev/tty", "w", encoding="utf-8"))
            display = QuestInputDisplay(terminal)
        recorder = buttons = None
        if args.record_name is not None:
            from vr_teleop_kit.lerobot.so101_dual_recording import DualRecorder
            from vr_teleop_kit.lerobot.so101_record_control import QuestRecordButtons

            recorder = stack.enter_context(DualRecorder(args.record_name, args.record_task, args.record_socket))
            buttons = QuestRecordButtons(recorder.request).update
        arms = setup_arms(args.config, stack)
        tls = ssl.create_default_context(cafile=str(args.cert))
        socket = stack.enter_context(connect(args.ws_url, ssl=tls, proxy=None, open_timeout=5, close_timeout=1))
        stream = stack.enter_context(DualQuestStream(socket, on_pose=buttons, input_display=display))
        logger.info("等待 Quest 左右手柄的实时位姿。")
        try:
            publish_state(stream, arms, dict.fromkeys(HANDS, "waiting_frames"))
            stream.wait_for_both()
            check_arms(arms)
            stream.wait_for_both()
            observations = []
            for arm in arms:
                stream.ensure_connected()
                observations.append(arm.lock_at_current_pose())
            paused = ramp_together(stream, arms, observations)
            follow(stream, arms, paused, recorder)
        except Exception as error:
            if not isinstance(error, SharedFault) and not any(arm.torque_requested for arm in arms):
                raise
            logger.error("双臂已停止发送新目标：%s", error)
            for arm in arms:
                arm.teleop.action_from_frame({"controllers": {}}, 0.0)
            reason = error.reason if isinstance(error, SharedFault) else "control_error"
            if recorder is not None:
                recorder.abort("双臂故障锁定")
            logger.error("请先支撑两臂，再按 Ctrl+C 结束。排除故障后手动重新启动。")
            while True:
                publish_state(stream, arms, dict.fromkeys(HANDS, "locked"), reason, recorder)
                time.sleep(1)
        finally:
            if recorder is not None:
                recorder.abort("操控已结束")


def probe(port: Path):
    """在该臂扭矩关闭时显示实测关节和末端位置。"""
    if not port.is_char_device():
        raise FileNotFoundError(f"找不到机械臂串口：{port}")
    setup = load_setup_data(DEFAULT_SETUP) if DEFAULT_SETUP.is_file() else {}
    hand = "right" if RIGHT_PORT.is_char_device() and port.samefile(RIGHT_PORT) else "left"
    calibration = calibration_path(DEFAULT_SETUP, setup, hand)
    robot = make_robot(port, calibration, 1 if hand == "right" else 11)
    try:
        connect_for_reading(robot)
        print(f"标定已与电机核对：{calibration}")
        print("扭矩已确认关闭。扶住机械臂手动读取姿态。Ctrl+C 结束。")
        end_motor = "gripper" if hand == "right" else "trigger"
        print(f"顺序：shoulder_pan shoulder_lift elbow_flex wrist_flex wrist_roll | {end_motor}")
        while True:
            positions = robot.get_observation()
            print(" ".join(f"{positions[f'{name}.pos']:8.2f}" for name in MOTOR_NAMES), end="\r", flush=True)
            time.sleep(0.15)
    finally:
        if robot.bus.is_connected:
            robot.bus.disconnect(disable_torque=False)
        print()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--config", type=Path)
    mode.add_argument("--probe", type=Path)
    mode.add_argument("--preflight", type=Path)
    mode.add_argument("--validate-config", type=Path)
    parser.add_argument("--ws-url", default="wss://192.168.31.200:8443/ws")
    parser.add_argument("--cert", type=Path)
    parser.add_argument("--record-name")
    parser.add_argument("--record-task")
    parser.add_argument("--record-socket", type=Path)
    parser.add_argument("--show-quest-inputs", action="store_true", help="在终端显示头显位姿和右摇杆轴值")
    args = parser.parse_args()
    if args.config is not None and args.cert is None:
        parser.error("双臂控制需要 --cert。")
    recording = (args.record_name, args.record_task, args.record_socket)
    if any(value is not None for value in recording) and (args.config is None or not all(recording)):
        parser.error("录制需要 --config、--record-name、--record-task 和 --record-socket。")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", force=True)
    try:
        if args.probe is not None:
            probe(args.probe.expanduser())
        elif args.preflight is not None:
            with ExitStack() as stack:
                check_arms(setup_arms(args.preflight, stack))
            print("双臂只读预检通过。", flush=True)
        elif args.validate_config is not None:
            validate_setup(args.validate_config)
        else:
            drive(args)
    except KeyboardInterrupt:
        logger.info("操控已结束。")
    except (OSError, RuntimeError, ValueError) as error:
        raise SystemExit(f"双臂启动失败：{error}") from error


if __name__ == "__main__":
    main()
