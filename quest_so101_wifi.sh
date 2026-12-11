#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
mode=${QUEST_SO101_MODE:-single}

usage() {
    if [[ $mode == dual ]]; then
        cat <<'HELP'
用法：quest_so101_dual.sh {start|check|preflight [配置.json]|arm [配置.json]|run [配置.json]|stop|probe 串口}
      quest_so101_dual.sh record 数据集名 "任务描述"
      quest_so101_dual.sh record-keys
      quest_so101_dual.sh record-preflight
  start  启动 Wi-Fi HTTPS 中继
  check  验证双手柄的位姿和移动
  preflight  只读检查双臂串口、标定、扭矩和当前姿态
  arm    验收后启动双臂
  run    启动中继并验收，通过后自动启动双臂
  stop   停止双臂操控和网页中继
  probe  在扭矩关闭时只读显示指定机械臂的关节位置
  record 验收通过后自动启动双臂录制和服务器桌面上的 Rerun
  record-keys 在独立终端用 S / E / D 开始、保存或废弃 episode
  record-preflight 只检查两台相机的取帧速率和配对
默认配置：config/quest_so101_dual.json（相对于项目根目录）
HELP
        return
    fi
    cat <<'HELP'
用法：quest_so101_wifi.sh {start|check|arm|stop}
  start  启动 Wi-Fi HTTPS 中继，显示 Mihomo 状态
  check  验证当前中继收到 Quest 右手柄位姿和移动
  arm    在验收通过后启动 SO-101，连接操控终端
  stop   依次停止此脚本管理的 SO-101 和网页中继
HELP
}
fail() { printf '错误：%s\n' "$*" >&2; exit 1; }

local_x11_available() {
    [[ ${DISPLAY:-} =~ ^:([0-9]+)(\.[0-9]+)?$ ]] || return 1
    [[ -S /tmp/.X11-unix/X${BASH_REMATCH[1]} ]] || return 1
    if command -v xdpyinfo >/dev/null; then
        timeout 3 xdpyinfo >/dev/null 2>&1 || return 1
    fi
}

find_record_desktop() {
    if [[ -n ${DISPLAY:-} || -n ${WAYLAND_DISPLAY:-} ]]; then
        return 0
    fi
    # 从同一账号的桌面会话继承白名单变量，供 SSH 终端启动本机预览。
    local runtime="/run/user/$UID" env_dump name value socket
    local bus="unix:path=$runtime/bus"
    [[ -S $runtime/bus ]] || return 1
    env_dump=$(XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="$bus" \
        systemctl --user show-environment 2>/dev/null) || env_dump=""
    while IFS='=' read -r name value; do
        case $name in
            DISPLAY|WAYLAND_DISPLAY|XAUTHORITY) export "$name=$value" ;;
        esac
    done <<< "$env_dump"
    export XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="$bus"
    if [[ -n ${WAYLAND_DISPLAY:-} ]]; then
        if [[ $WAYLAND_DISPLAY == /* ]]; then
            [[ -S $WAYLAND_DISPLAY ]] && return 0
        elif [[ -S $runtime/$WAYLAND_DISPLAY ]]; then
            return 0
        fi
        unset WAYLAND_DISPLAY
    fi
    local_x11_available && return 0

    # 某些 GDM 桌面没有将 DISPLAY 导入用户服务。用该账号的授权文件核对本机显示。
    [[ -r $runtime/gdm/Xauthority ]] && command -v xdpyinfo >/dev/null || return 1
    export XAUTHORITY="$runtime/gdm/Xauthority"
    for socket in /tmp/.X11-unix/X*; do
        [[ -S $socket ]] || continue
        export DISPLAY=":${socket##*/X}"
        local_x11_available && return 0
    done
    return 1
}

[[ $mode == single || $mode == dual ]] || fail "未知操控模式。"
(( $# >= 1 && $# <= 3 )) || { usage >&2; exit 2; }
case $1 in
    start|check|arm|stop) action=$1 ;;
    run|probe|preflight|record|record-keys|record-preflight) [[ $mode == dual ]] || { usage >&2; exit 2; }; action=$1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac
case $action in
    record) (( $# == 3 )) || { usage >&2; exit 2; } ;;
    arm|run|preflight|probe) (( $# <= 2 )) && [[ $mode == dual || $# == 1 ]] || { usage >&2; exit 2; } ;;
    *) (( $# == 1 )) || { usage >&2; exit 2; } ;;
esac

repo_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
env_bin=/home/vkrobot/anaconda3/envs/lerobot_vk/bin
host=192.168.31.200
port=8443
url="https://$host:$port"
page_url="$url/"
ws_url="wss://$host:$port/ws"
state="${XDG_STATE_HOME:-$HOME/.local/state}/quest-so101-wifi"
cert="$state/tls/cert.pem"
key="$state/tls/key.pem"
relay_log="$state/relay.log"
dual_arm_log="$state/dual-arm.log"
quest_check_log="$state/quest-check.log"
record_socket="$state/record.sock"
camera_socket="$state/camera.sock"
checked="$state/checked"
relay_session=relay
arm_session=arm
check_options=()
if [[ $mode == dual ]]; then
    page_url="$url/?mode=dual"
    arm_session=arm-dual
    checked="$state/checked-dual"
    check_options=(--both-hands --log-file "$quest_check_log")
    if [[ ${QUEST_SO101_SHOW_INPUTS:-} == 1 ]]; then
        check_options+=(--show-quest-inputs)
    fi
    dual_controller="$repo_dir/vr-teleop-kit/examples/teleop_so101_dual.py"
    dual_config=${2:-$repo_dir/config/quest_so101_dual.json}
    if [[ $action == record ]]; then
        dual_config="$repo_dir/config/quest_so101_dual.json"
    fi
fi

if [[ $action == record-keys ]]; then
    exec "$env_bin/python" -B -m vr_teleop_kit.lerobot.so101_record_control "$record_socket"
fi

if [[ $action == run || $action == record ]]; then
    [[ -t 0 && -t 1 ]] || fail "请在服务器交互式终端执行 $action。"
    if [[ $action == record ]]; then
        [[ -x $env_bin/rerun ]] || fail "找不到 lerobot_vk 环境里的 Rerun Viewer：$env_bin/rerun"
        find_record_desktop || fail "无法连接此账号的服务器桌面。请先在服务器上用当前账号登录桌面，或从桌面终端运行 record。"
    fi
    [[ -r $dual_config ]] || fail "找不到双臂配置 $dual_config，请参考 archive/quest_so101_dual.example.json。"
    "$env_bin/python" -B "$dual_controller" --validate-config "$dual_config"
    printf 'Quest 验收通过后，两臂会自动移到各自的初始位。\n'
    export QUEST_SO101_SHOW_INPUTS=1
    "$repo_dir/quest_so101_wifi.sh" start
    "$repo_dir/quest_so101_wifi.sh" check
    if [[ $action == record ]]; then
        export QUEST_SO101_RECORD_NAME=$2 QUEST_SO101_RECORD_TASK=$3
    fi
    exec "$repo_dir/quest_so101_wifi.sh" arm "$dual_config"
fi

command -v tmux >/dev/null || fail "找不到 tmux。"
command -v flock >/dev/null || fail "找不到 flock。"
mkdir -p -- "$state"
exec 9>"$state/lock"
flock -w 5 9 || fail "另一条启动或停止命令正在执行。"

mux() { tmux -S "$state/tmux.sock" "$@" 9>&-; }
running() { mux has-session -t "=$1" 2>/dev/null; }
arm_running() { running arm || running arm-dual; }
relay_id() { mux display-message -p -t "$relay_session:0.0" '#{session_created}:#{pane_pid}'; }

check_mihomo() {
    if systemctl is-active --quiet mihomo.service 2>/dev/null; then
        printf 'Mihomo 状态：旧服务仍在运行，请检查是否已完成 Quest DNS 专用切换。\n' >&2
    elif systemctl is-active --quiet mihomo-quest-dns.service 2>/dev/null; then
        printf 'Mihomo 状态：Quest 专用 DNS 运行中。\n'
    else
        printf 'Mihomo 状态：未确认运行。\n' >&2
    fi
}

ensure_cert() {
    if [[ ! -e $state/tls ]]; then
        local pending
        pending=$(mktemp -d "$state/tls.XXXXXXXX")
        if ! openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
                -nodes -days 365 -subj "/CN=$host" -addext "subjectAltName=IP:$host" \
                -keyout "$pending/key.pem" -out "$pending/cert.pem" >/dev/null 2>&1; then
            rm -rf -- "$pending"
            fail "无法创建 HTTPS 证书。"
        fi
        mv -- "$pending" "$state/tls"
    fi
    [[ -r $cert && -r $key ]] && openssl x509 -in "$cert" -noout -checkend 0 >/dev/null ||
        fail "HTTPS 证书不完整或已到期，请检查 $state/tls。"
}

https_ready() {
    curl --noproxy '*' --cacert "$cert" --connect-timeout 1 --max-time 2 \
        --fail --silent --output /dev/null "$url/"
}

stop_session() {
    local session=$1 attempt
    if ! running "$session"; then
        return
    fi
    mux send-keys -t "$session:0.0" C-c
    for (( attempt=0; attempt<40; attempt++ )); do
        if ! running "$session"; then
            return
        fi
        sleep 0.25
    done
    fail "$session 尚未退出，请在对应 tmux 终端确认进程状态。"
}

case $action in
    start)
        check_mihomo
        command -v openssl >/dev/null && command -v curl >/dev/null ||
            fail "启动 HTTPS 中继需要 openssl 和 curl。"
        [[ -x $env_bin/vr-teleop-relay ]] || fail "找不到 lerobot_vk 环境里的 vr-teleop-relay。"
        if [[ $mode == dual && ! -S $camera_socket ]] && running "$relay_session"; then
            if arm_running; then
                fail "现有操控会话仍在运行，请先安全退出，再启动支持相机预览的中继。"
            fi
            stop_session "$relay_session"
        fi
        if ! running "$relay_session"; then
            if arm_running; then
                fail "SO-101 会话仍在运行，请先安全停止。"
            fi
            ensure_cert
            rm -f -- "$state/checked" "$state/checked-dual"
            : >"$relay_log"
            mux new-session -d -s "$relay_session" -- bash -c \
                'log=$1; shift; exec "$@" >>"$log" 2>&1' bash "$relay_log" \
                env -u CAM_TOP -u CAM_LEFT -u CAM_RIGHT "SO101_DUAL_CAMERA_SOCKET=$camera_socket" \
                "$env_bin/vr-teleop-relay" \
                --host "$host" --port "$port" --ssl-keyfile "$key" --ssl-certfile "$cert"
        fi
        for (( attempt=0; attempt<20; attempt++ )); do
            running "$relay_session" || break
            if https_ready; then
                printf '网页中继已就绪：%s\n' "$page_url"
                exit 0
            fi
            sleep 0.25
        done
        printf '中继日志：%s\n' "$relay_log" >&2
        tail -n 12 -- "$relay_log" >&2
        fail "HTTPS 中继未通过本机检查。"
        ;;
    check)
        running "$relay_session" || fail "请先执行 start。"
        if arm_running; then
            fail "请先退出 SO-101 操控会话，再测试手柄移动。"
        fi
        current_relay=$(relay_id)
        rm -f -- "$checked"
        flock -u 9
        if [[ $mode == dual ]]; then
            printf 'Quest 验收日志：%s\n' "$quest_check_log"
        fi
        "$env_bin/python" -B "$repo_dir/test_quest_web.py" \
            --host "$host" --port "$port" --cert "$cert" "${check_options[@]}" 9>&-
        flock -w 5 9 || fail "暂时无法记录验收结果。"
        [[ $(relay_id 2>/dev/null) == "$current_relay" ]] ||
            fail "验收期间中继已变更，请重新执行 check。"
        printf '%s\n' "$current_relay" >"$checked"
        ;;
    arm)
        running "$relay_session" || fail "请先执行 start。"
        if [[ -n ${QUEST_SO101_RECORD_NAME:-} ]] && running "$arm_session"; then
            fail "已有操控会话，请先安全停止后再启动采集。"
        fi
        if ! running "$arm_session"; then
            if arm_running; then
                fail "另一种操控模式正在运行，请先安全退出。"
            fi
            [[ -r $checked && $(<"$checked") == "$(relay_id)" ]] ||
                fail "请先对当前中继执行 check 并通过验收。"
            [[ -t 0 && -t 1 ]] || fail "请在交互式终端启动机械臂。"
            https_ready || fail "HTTPS 中继不可用，请检查 start 或中继日志。"
            arm_env=()
            if [[ $mode == dual ]]; then
                [[ -r $dual_config ]] || fail "找不到双臂配置 $dual_config，请参考 archive/quest_so101_dual.example.json。"
                "$env_bin/python" -B "$dual_controller" --validate-config "$dual_config" 9>&-
                : >"$dual_arm_log"
                # 保留首个启动错误，Ctrl+C 时 tee 继续写完控制进程的退出日志。
                arm_command=(bash -o pipefail -c 'log=$1; shift; "$@" 2>&1 | tee -i "$log"' bash "$dual_arm_log"
                    "$env_bin/python" -Bu "$dual_controller" --config "$(realpath -- "$dual_config")"
                    --cert "$cert" --ws-url "$ws_url")
                if [[ ${QUEST_SO101_SHOW_INPUTS:-} == 1 ]]; then
                    arm_command+=(--show-quest-inputs)
                fi
                if [[ -n ${QUEST_SO101_RECORD_NAME:-} ]]; then
                    arm_command+=(--record-name "$QUEST_SO101_RECORD_NAME" --record-task "$QUEST_SO101_RECORD_TASK"
                        --record-socket "$record_socket")
                    # 中继可能已启动，显式覆盖 tmux 窗格继承的 PATH。
                    arm_env+=("PATH=$env_bin:$PATH" "SO101_DUAL_CAMERA_SOCKET=$camera_socket")
                    for var in DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS HF_LEROBOT_HOME; do
                        if [[ -v $var ]]; then arm_env+=("$var=${!var}"); fi
                    done
                fi
                printf '两臂启动后会同时移向各自的初始位，请确保运动范围空旷。\n'
                printf '双臂日志：%s\n' "$dual_arm_log"
            else
                single_script="$repo_dir/quest_so101.sh"
                if [[ ! -x $single_script ]]; then
                    single_script="$repo_dir/backup/quest_so101.sh"
                fi
                [[ -x $single_script ]] || fail "找不到原单臂启动脚本。"
                arm_command=("$single_script" --ws-url "$ws_url")
                printf '从臂启动后会移向初始位，请确保周围空旷。\n'
            fi
            mux new-session -d -s "$arm_session" -- env \
                SSL_CERT_FILE="$cert" "NO_PROXY=$host${NO_PROXY:+,$NO_PROXY}" \
                "no_proxy=$host${no_proxy:+,$no_proxy}" \
                "${arm_env[@]}" \
                "${arm_command[@]}"
        fi
        flock -u 9
        attach_status=0
        mux attach-session -t "=$arm_session" || attach_status=$?
        if [[ $mode == dual && -s $dual_arm_log ]] && ! running "$arm_session"; then
            printf '\n双臂退出时的日志（%s）：\n' "$dual_arm_log" >&2
            tail -n 20 -- "$dual_arm_log" >&2
        fi
        exit "$attach_status"
        ;;
    stop)
        if running "$arm_session"; then
            printf '正在向操控会话发送 Ctrl+C。请确认机械臂已处于可安全卸力的位置。\n'
        fi
        stop_session "$arm_session"
        rm -f -- "$checked"
        if arm_running; then
            printf '另一种操控模式仍在使用网页中继。\n'
            exit 0
        fi
        stop_session "$relay_session"
        rm -f -- "$state/checked" "$state/checked-dual"
        printf '网页中继和操控会话已停止。\n'
        ;;
    probe)
        [[ $# == 2 ]] || fail "请指定机械臂的 USB 串口。"
        if arm_running; then
            fail "请先安全退出操控会话。"
        fi
        "$env_bin/python" -Bu "$dual_controller" --probe "$2"
        ;;
    preflight)
        if arm_running; then
            fail "请先安全退出操控会话。"
        fi
        "$env_bin/python" -Bu "$dual_controller" --preflight "$dual_config"
        ;;
    record-preflight)
        if arm_running; then
            fail "请先安全退出操控会话，避免其他进程占用相机。"
        fi
        if running "$relay_session" && [[ -S $camera_socket ]]; then
            export SO101_DUAL_CAMERA_SOCKET="$camera_socket"
        fi
        "$env_bin/python" -Bu -m vr_teleop_kit.lerobot.so101_dual_recording
        ;;
esac
