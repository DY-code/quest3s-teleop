#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

quest_ip=192.168.31.128
server_ip=192.168.31.200
lan_if=wlp0s20f3
dns_port=1053
legacy=mihomo.service
service=mihomo-quest-dns.service
binary=/usr/local/bin/mihomo
config_dir=/etc/mihomo-quest-dns
helper="$config_dir/firewall.sh"
unit="/etc/systemd/system/$service"

fail() { printf '错误：%s\n' "$*" >&2; exit 1; }
action=${1:-apply}
case $action in
    apply|status|rollback) (( $# <= 1 )) || fail "用法：$0 [apply|status|rollback]" ;;
    *) fail "用法：$0 [apply|status|rollback]" ;;
esac
(( EUID == 0 )) || fail "请在服务器终端使用 sudo。"
exec 9>/run/lock/vr-quest-dns-only.lock
flock -w 5 9 || fail "另一个 Quest DNS 切换正在运行。"

verify_dns() {
    local address=$1 port=$2 transport type result
    for transport in +notcp +tcp; do
        for type in A AAAA TYPE65; do
            result=$(dig -r @"$address" -p "$port" www.meta.com "$type" "$transport" \
                +time=2 +tries=1 +noall +comments +answer) || return 1
            [[ $result == *'status: NOERROR,'* ]] || return 1
            if [[ $type == A ]]; then
                printf '%s\n' "$result" | awk '$4=="A" && $5=="0.0.0.0" {matched=1} END {exit !matched}' || return 1
            elif [[ $result == *'ANSWER: 0,'* ]]; then
                continue
            else
                return 1
            fi
        done
    done
}

rollback() {
    local result=0
    if [[ -f $unit ]]; then
        systemctl disable --now "$service" || result=1
    fi
    if [[ -x $helper ]]; then
        "$helper" remove || result=1
    fi
    printf '已执行 Quest DNS 撤回。旧全局 Mihomo 不会被重新启用。\n'
    if systemctl is-active --quiet "$legacy"; then
        printf '旧全局服务仍在运行，请检查其状态。\n' >&2
        result=1
    fi
    return "$result"
}

case $action in
    status)
        systemctl show "$legacy" "$service" -p Id -p ActiveState -p UnitFileState
        ip -4 route show default table main
        if systemctl is-active --quiet "$service"; then
            verify_dns "$server_ip" "$dns_port" || fail "Quest DNS 本机验收失败。"
            "$helper" check
            iptables -w 5 -t nat -nvL PREROUTING | awk '/vr-quest-dns-only/'
            printf 'Quest DNS 本机验收通过。\n'
        fi
        exit 0
        ;;
    rollback) rollback; exit ;;
esac

for command in dig ip iptables ss systemctl timeout; do
    command -v "$command" >/dev/null || fail "缺少 $command。"
done
[[ -x $binary ]] || fail "找不到已安装的 Mihomo。"
[[ -t 0 && -t 1 ]] || fail "请在可交互的服务器终端运行。"
if systemctl is-active --quiet "$service"; then
    fail "Quest 专用服务已运行，请用 status 检查。"
fi
ip -4 -o addr show dev "$lan_if" | awk -v target="$server_ip" '
    {split($4, a, "/"); if (a[1] == target) found=1} END {exit !found}
' || fail "$lan_if 未配置服务器地址 $server_ip。"
listeners=$(ss -H -lntu "sport = :$dns_port") || fail "无法检查 DNS 端口。"
[[ -z $listeners ]] || fail "DNS 端口 $dns_port 已被占用。"
route_before=$(ip -4 route show default table main)
stage=$(mktemp -d)
probe_pid=
cutover=0
cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if [[ -n $probe_pid ]]; then
        kill "$probe_pid" 2>/dev/null
        wait "$probe_pid" 2>/dev/null
    fi
    if (( status != 0 && cutover )); then
        rollback || printf '撤回有失败项，请执行 sudo %s rollback 检查。\n' "$0" >&2
    fi
    rm -r -- "$stage"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cat >"$stage/config.yaml" <<EOF
port: 0
socks-port: 0
mixed-port: 0
redir-port: 0
tproxy-port: 0
allow-lan: false
external-controller: ""
tun:
  enable: false
  auto-route: false
  auto-redirect: false
hosts:
  '+.meta.com': '0.0.0.0'
dns:
  enable: true
  listen: '$server_ip:$dns_port'
  use-hosts: true
  use-system-hosts: false
  ipv6: true
  enhanced-mode: redir-host
  nameserver-policy:
    '+.meta.com': 'rcode://success'
  nameserver:
    - 223.5.5.5
    - 1.1.1.1
EOF
cat >"$stage/firewall.sh" <<EOF
#!/usr/bin/env bash
set -Eeuo pipefail
quest_ip=$quest_ip
server_ip=$server_ip
lan_if=$lan_if
dns_port=$dns_port
EOF
cat >>"$stage/firewall.sh" <<'EOF'
action=${1:?}
case $action in apply|remove|check) ;; *) exit 2 ;; esac
rule() {
    local table=$1 chain=$2
    shift 2
    local -a ipt=(iptables -w 5 -t "$table")
    local status
    if "${ipt[@]}" -C "$chain" "$@" 2>/dev/null; then
        if [[ $action == remove ]]; then
            "${ipt[@]}" -D "$chain" "$@"
        fi
    else
        status=$?
        (( status == 1 )) || return "$status"
        case $action in
            apply) "${ipt[@]}" -I "$chain" 1 "$@" ;;
            check) return 1 ;;
        esac
    fi
}
for protocol in udp tcp; do
    address=(-d "$server_ip/32" -p "$protocol" --dport "$dns_port")
    tag=(-m comment --comment vr-quest-dns-only)
    redirect=(-i "$lan_if" -s "$quest_ip/32" -p "$protocol" --dport 53
              "${tag[@]}" -j DNAT --to-destination "$server_ip:$dns_port")
    if [[ $action == remove ]]; then
        rule nat PREROUTING "${redirect[@]}"
    fi
    rule filter INPUT "${address[@]}" "${tag[@]}" -j DROP
    rule filter INPUT -i lo "${address[@]}" "${tag[@]}" -j ACCEPT
    rule filter INPUT -i "$lan_if" -s "$quest_ip/32" "${address[@]}" \
        -m conntrack --ctdir ORIGINAL --ctorigdstport 53 "${tag[@]}" -j ACCEPT
    if [[ $action != remove ]]; then
        rule nat PREROUTING "${redirect[@]}"
    fi
done
EOF
cat >"$stage/$service" <<EOF
[Unit]
Description=Mihomo DNS for Quest only
Wants=network-online.target
After=network-online.target mihomo.service

[Service]
UMask=0077
ExecStartPre=$binary -t -d $config_dir -f $config_dir/config.yaml
ExecStartPre=$helper apply
ExecStart=$binary -d $config_dir -f $config_dir/config.yaml
ExecStopPost=$helper remove
Restart=on-failure
RestartSec=3s

[Install]
WantedBy=multi-user.target
EOF

# 在回环上验证新版 DNS，不改变宿主机的路由和防火墙。
sed "s/$server_ip:$dns_port/127.0.0.1:$dns_port/" "$stage/config.yaml" >"$stage/probe.yaml"
timeout 15 "$binary" -t -d "$stage" -f "$stage/config.yaml" >"$stage/test.log" 2>&1 ||
    { cat "$stage/test.log" >&2; fail "Mihomo 配置校验失败。"; }
"$binary" -d "$stage" -f "$stage/probe.yaml" >"$stage/probe.log" 2>&1 9>&- &
probe_pid=$!
probe_ready=0
for attempt in {1..10}; do
    kill -0 "$probe_pid" 2>/dev/null || break
    if ss -H -lnu "sport = :$dns_port" | awk -v endpoint="127.0.0.1:$dns_port" '
        $4==endpoint {found=1} END {exit !found}'; then
        probe_ready=1
        break
    fi
    sleep 0.2
done
if (( ! probe_ready )) || ! verify_dns 127.0.0.1 "$dns_port"; then
    tail -n 15 "$stage/probe.log" >&2
    fail "临时 DNS 验收失败，尚未切换。"
fi
kill "$probe_pid"
wait "$probe_pid" || true
probe_pid=

printf '请先从管理平台客户端记录请求和回包的当前状态。准备好后输入 yes 开始切换：'
read -r answer
[[ $answer == yes ]] || fail "已取消切换。"

install -d -m 0700 "$config_dir"
install_managed() {
    local source=$1 destination=$2 permissions=$3
    if [[ -e $destination || -L $destination ]]; then
        [[ -f $destination && ! -L $destination ]] && cmp -s "$source" "$destination" ||
            fail "已存在不同内容的文件 $destination。"
    else
        install -m "$permissions" "$source" "$destination"
    fi
}
install_managed "$stage/config.yaml" "$config_dir/config.yaml" 0600
install_managed "$stage/firewall.sh" "$helper" 0700
install_managed "$stage/$service" "$unit" 0644
systemctl daemon-reload
cutover=1
systemctl disable --now "$legacy"
if systemctl is-active --quiet "$legacy"; then fail "旧全局服务仍在运行。"; fi
if ip link show dev mihomo-quest >/dev/null 2>&1; then fail "旧 TUN 仍然存在，请检查旧服务退出情况。"; fi
systemctl start "$service"
ready=0
for attempt in {1..10}; do
    if verify_dns "$server_ip" "$dns_port"; then
        ready=1
        break
    fi
    sleep 0.2
done
(( ready )) || fail "切换后的 Quest DNS 本机验收失败。"
systemctl is-active --quiet "$service" || fail "Quest DNS 服务已退出。"
"$helper" check
[[ $(ip -4 route show default table main) == "$route_before" ]] || fail "IPv4 主表默认路由发生变化。"

printf '请先从管理平台客户端实际请求并确认收到回包，再用 Quest 验证 DNS 和 8443 网页。两项通过后输入 yes：'
read -r answer
[[ $answer == yes ]] || fail "未确认验收通过，撤回 Quest DNS 变更。"
systemctl enable "$service"
printf '切换通过。当前仅为 Quest 转发普通 DNS，旧全局 Mihomo 已停用。\n'
