"""双臂录制的 Quest 按键与本机终端控制。"""

from __future__ import annotations

import argparse
import json
import os
import select
import socket
import socketserver
import sys
import termios
import threading
import tty

from .so101_dual_stream import A_X_BUTTON_INDEX, B_Y_BUTTON_INDEX, POSE_TIMEOUT_S


class QuestRecordButtons:
    """左 Y 开始或保存，左 X 连续按住一秒废弃。"""

    def __init__(self, request):
        self.request = request
        self.last_frame = None
        self.y = self.x = None
        self.since = None

    def update(self, hands, now):
        buttons = hands.get("left", {}).get("buttons", ())
        if len(buttons) <= B_Y_BUTTON_INDEX:
            self.last_frame = self.y = self.x = self.since = None
            return
        if self.last_frame is None or now - self.last_frame >= POSE_TIMEOUT_S:
            self.y = self.x = self.since = None
        self.last_frame = now
        y, x = buttons[B_Y_BUTTON_INDEX]["p"], buttons[A_X_BUTTON_INDEX]["p"]
        if y and self.y is False:
            self.request("toggle")
        if x and self.x is False:
            self.since = now
        if not x:
            self.since = None
        if self.since is not None and now - self.since >= 1.0:
            self.since = None
            self.request("discard")
        self.y, self.x = y, x


def control_request(path, command):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        sock.connect(str(path))
        sock.sendall((command + "\n").encode())
        with sock.makefile("rb") as replies:
            return json.loads(replies.readline(4096))


class RecordKeyServer:
    """把独立终端的操作交给同一个录制会话。"""

    def __init__(self, path, request):
        self.path = path
        self.request = request
        self.server = None

    def __enter__(self):
        if self.path.is_socket():
            try:
                control_request(self.path, "status")
            except ConnectionRefusedError:
                self.path.unlink()
            else:
                raise RuntimeError("该终端入口已有录制会话。")

        request = self.request

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(0.5)
                raw = self.rfile.readline(32)
                if raw.endswith(b"\n"):
                    reply = request(raw.decode("ascii", errors="ignore").strip())
                    self.wfile.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")

        self.server = socketserver.UnixStreamServer(str(self.path), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.path.unlink(missing_ok=True)


def keyboard(path):
    if not sys.stdin.isatty():
        raise RuntimeError("请在独立的交互式终端运行 record-keys。")
    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)
    commands = {"s": "start", "e": "save", "d": "discard"}
    print("S 开始录制 · E 保存 · D 废弃 · Q 退出本面板")
    command = "status"
    last = None
    try:
        tty.setcbreak(fd)
        while True:
            status = control_request(path, command)
            line = f"Episode {status['episode'] + 1}  {status['message']}"
            if line != last:
                print("\r\x1b[K" + line, end="", flush=True)
                last = line
            command = "status"
            if select.select([sys.stdin], [], [], 0.25)[0]:
                key = os.read(fd, 1).lower()
                if key in (b"q", b""):
                    return
                command = commands.get(key.decode("ascii", errors="ignore"), "status")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)
        print()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="双臂录制的终端按键面板")
    parser.add_argument("socket")
    try:
        keyboard(parser.parse_args().socket)
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"无法连接录制会话：{error}")
