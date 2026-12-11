#!/usr/bin/env python3
"""Verify Quest Browser and controller streaming through the project relay."""

import argparse
import asyncio
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from vr_teleop_kit.lerobot.so101_dual_stream import QuestInputDisplay

logger = logging.getLogger(__name__)
MIN_HAND_FRAMES = 5
MIN_MOVEMENT_M = 0.01
PROGRESS_INTERVAL_S = 10


def hand_position(frame, hand):
    try:
        if frame["type"] != "xr_frame":
            return None
        controller = frame["controllers"][hand]
        position = controller["position"]
        orientation = controller["orientation"]
        if len(position) == 3 and len(orientation) == 4 and all(
            type(value) in (float, int) and math.isfinite(value)
            for value in (*position, *orientation)
        ):
            return position
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return None


def wait_for_web(origin, tls, relay=None):
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=tls)
    )
    deadline = time.monotonic() + 12
    last_error = None
    while time.monotonic() < deadline:
        if relay is not None and relay.poll() is not None:
            raise RuntimeError("中继提前退出，请检查上方的监听错误。")
        try:
            for path in ("/", "/static/client.js"):
                with opener.open(origin + path, timeout=1) as response:
                    if response.status != 200 or not response.read(1):
                        raise RuntimeError(f"网页资源不可用：{path}")
            return
        except (urllib.error.URLError, TimeoutError) as error:
            if isinstance(getattr(error, "reason", None), PermissionError):
                raise RuntimeError("当前会话禁止建立网络连接，请在服务器终端运行。") from error
            last_error = error
            time.sleep(0.25)
    raise RuntimeError(f"中继启动后，HTTPS 网页或资源未能通过本机检查：{last_error}")


async def verify_stream(host, port, tls, seconds, hands=("right",), show_quest_inputs=False):
    labels = {"right": "右手柄", "left": "左手柄"}
    check_label = "左右手柄" if len(hands) == 2 else "右手柄"
    logger.info("正在连接验收 WebSocket %s:%d", host, port)
    async with connect(f"wss://{host}:{port}/ws", ssl=tls, proxy=None, open_timeout=5) as socket:
        started = time.monotonic()
        next_progress = started + PROGRESS_INTERVAL_S
        logger.info("验收 WebSocket 已连接，等待 Quest 位姿。每侧至少 %d 帧，位移至少 %.1f cm，限时 %d 秒。",
                    MIN_HAND_FRAMES, MIN_MOVEMENT_M * 100, seconds)
        mode = "?mode=dual" if len(hands) == 2 else ""
        print(f"请在 Quest 浏览器打开 https://{host}:{port}/{mode}", flush=True)
        print(f"点 Start Teleop，移动{check_label}各约 10 cm。", flush=True)
        first, last = {}, {}
        count = dict.fromkeys(hands, 0)
        max_distance = dict.fromkeys(hands, 0.0)
        xr_frames = together = 0
        display = QuestInputDisplay(sys.stdout) if show_quest_inputs else None

        def report(event):
            now = time.monotonic()
            details = []
            for hand in hands:
                age = f"{now - last[hand]:.2f} 秒前" if hand in last else "无"
                details.append(f"{labels[hand]} {count[hand]} 帧，最大位移 {max_distance[hand] * 100:.1f} cm，最近有效帧 {age}")
            logger.info("%s +%.2f 秒，XR 帧 %d，同时有效 %d 帧 | %s",
                        event, now - started, xr_frames, together, " | ".join(details))

        try:
            async with asyncio.timeout(seconds):
                while True:
                    now = time.monotonic()
                    if now >= next_progress:
                        report("验收进度")
                        next_progress = now + PROGRESS_INTERVAL_S
                    try:
                        message = await asyncio.wait_for(socket.recv(), timeout=0.25)
                    except TimeoutError:
                        if display is not None:
                            display.refresh(time.monotonic())
                        continue
                    try:
                        frame = json.loads(message)
                    except ValueError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    if frame.get("type") == "xr_source_end":
                        logger.info("收到 XR 会话结束通知，原因 %r", frame.get("reason"))
                    if frame.get("type") != "xr_frame":
                        if display is not None:
                            display.refresh(time.monotonic())
                        continue
                    xr_frames += 1
                    now = time.monotonic()
                    if xr_frames == 1:
                        logger.info("+%.2f 秒收到第一条 XR 帧。", now - started)
                    positions = {hand: hand_position(frame, hand) for hand in hands}
                    if display is not None:
                        right = frame["controllers"]["right"] if positions.get("right") is not None else None
                        display.update(frame.get("viewer"), right, now)
                        display.refresh(now)
                    if all(position is not None for position in positions.values()):
                        together += 1
                        if together == 1:
                            logger.info("+%.2f 秒首次同帧收到全部所需手柄的有效位姿。", now - started)
                    for hand, position in positions.items():
                        if position is None:
                            continue
                        count[hand] += 1
                        last[hand] = now
                        if hand not in first:
                            first[hand] = position
                            print(f"已收到第一帧{labels[hand]}位姿。", flush=True)
                            logger.info("+%.2f 秒收到%s首帧有效位姿。", now - started, labels[hand])
                        distance = math.dist(first[hand], position)
                        if max_distance[hand] < MIN_MOVEMENT_M <= distance:
                            logger.info("+%.2f 秒%s位移达标（%.1f cm）。", now - started, labels[hand], distance * 100)
                        max_distance[hand] = max(max_distance[hand], distance)
                    if together and all(
                        count[hand] >= MIN_HAND_FRAMES and max_distance[hand] >= MIN_MOVEMENT_M for hand in hands
                    ):
                        details = "，".join(f"{labels[hand]} {count[hand]} 帧" for hand in hands)
                        print(f"验收通过：{details}，检测到位移。", flush=True)
                        report("验收通过")
                        return
        except TimeoutError:
            report("验收超时")
            details = "，".join(f"{labels[hand]} {count[hand]} 帧" for hand in hands)
            raise RuntimeError(
                f"等待手柄验收超时（{details}）。请核对 Start Teleop 和手柄追踪状态。"
            ) from None
        except ConnectionClosed as error:
            report("中继 WebSocket 提前关闭")
            raise RuntimeError(f"中继 WebSocket 提前关闭：{error}") from None
        except asyncio.CancelledError:
            report("验收已取消")
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=ipaddress.IPv4Address, default="192.168.31.200")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--seconds", type=int, default=180)
    parser.add_argument("--cert", type=Path, help="检查已有 HTTPS 中继，并使用此证书验证连接")
    parser.add_argument("--both-hands", action="store_true", help="验收左右手柄的位姿和移动")
    parser.add_argument("--show-quest-inputs", action="store_true", help="显示头显位姿和右摇杆轴值")
    parser.add_argument("--log-file", type=Path, help="将验收进度追加到指定日志文件")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or args.seconds <= 0:
        parser.error("port 必须介于 1024 和 65535，seconds 必须为正整数")
    host = str(args.host)
    hands = ("right", "left") if args.both_hands else ("right",)
    if args.log_file is not None:
        logging.basicConfig(filename=args.log_file, encoding="utf-8", level=logging.INFO,
                            format="%(asctime)s %(levelname)s [%(process)d] %(message)s", force=True)
    logger.info("开始 Quest 网页验收，地址 %s:%d，手柄 %s", host, args.port, ",".join(hands))
    if args.cert is not None:
        tls = ssl.create_default_context(cafile=str(args.cert))
        wait_for_web(f"https://{host}:{args.port}", tls)
        logger.info("服务器本机 HTTPS 网页和脚本检查通过。")
        print("服务器本机 HTTPS 网页和脚本检查通过。", flush=True)
        asyncio.run(verify_stream(host, args.port, tls, args.seconds, hands, args.show_quest_inputs))
        return
    relay_command = Path(sys.executable).with_name("vr-teleop-relay")
    if not relay_command.is_file():
        parser.error("请使用安装了 vr-teleop-relay 的 lerobot_vk Python 环境")

    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="quest-web-test-") as directory:
        cert = Path(directory) / "cert.pem"
        key = Path(directory) / "key.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec",
             "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
             "-subj", f"/CN={host}", "-addext", f"subjectAltName=IP:{host}",
             "-keyout", key, "-out", cert],
            check=True,
        )
        tls = ssl.create_default_context(cafile=str(cert))
        env = {
            name: value
            for name, value in os.environ.items()
            if name not in {"CAM_TOP", "CAM_LEFT", "CAM_RIGHT"}
        }
        relay = subprocess.Popen(
            [relay_command, "--host", host, "--port", str(args.port),
             "--ssl-keyfile", key, "--ssl-certfile", cert],
            env=env,
        )
        try:
            wait_for_web(f"https://{host}:{args.port}", tls, relay)
            logger.info("服务器本机 HTTPS 网页和脚本检查通过。")
            print("服务器本机 HTTPS 网页和脚本检查通过。", flush=True)
            asyncio.run(verify_stream(host, args.port, tls, args.seconds, hands, args.show_quest_inputs))
        finally:
            if relay.poll() is None:
                relay.terminate()
                try:
                    relay.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    relay.kill()
                    relay.wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        if logger.isEnabledFor(logging.INFO):
            logger.error("测试失败：%s", error)
        sys.exit(f"测试失败：{error}")
