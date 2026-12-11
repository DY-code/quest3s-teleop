#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

fail() { printf '错误：%s\n' "$*" >&2; exit 1; }

if [[ ${1:-} == --help ]]; then
    printf '用法：sudo %s [Quest_IP]\n默认 Quest_IP：192.168.31.128\n' "$0"
    exit 0
fi
(( EUID == 0 )) || fail "请在 Ubuntu 宿主机终端使用 sudo 运行。"
(( $# <= 1 )) || fail "用法：sudo $0 [Quest_IP]"
quest_ip=${1:-192.168.31.128}
[[ $quest_ip =~ ^192\.168\.31\.([1-9][0-9]{0,2})$ ]] && (( BASH_REMATCH[1] < 255 )) ||
    fail "Quest IP 必须是 192.168.31.0/24 内的有效主机地址。"

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
bundle="$script_dir/../Mihomo-Ubuntu20.04-迁移包"
config_dir=/etc/mihomo
binary=/usr/local/bin/mihomo
unit=/etc/systemd/system/mihomo.service
sysctl_file=/etc/sysctl.d/99-mihomo-gateway.conf
tun_name=mihomo-quest
socks_port=17891

[[ $(uname -m) == x86_64 ]] || fail "迁移包仅适用于 x86_64。"
for cmd in ip ss sysctl systemctl sha256sum dig timeout flock; do
    command -v "$cmd" >/dev/null || fail "缺少命令：$cmd。dig 由 dnsutils 提供。"
done
exec 9>/run/lock/vr-mihomo-gateway.lock
flock -n 9 || fail "另一个安装进程正在运行。"
(cd "$bundle" && sha256sum --quiet -c SHA256SUMS) || fail "迁移包校验失败。"

for path in "$config_dir" "$binary" "$unit" "$sysctl_file"; do
    [[ ! -e $path && ! -L $path ]] || fail "已存在 $path，请先核对现有安装。"
done
load_state=$(systemctl show -p LoadState --value mihomo.service)
[[ $load_state == not-found ]] || fail "宿主机已有 Mihomo 服务或无法确认服务状态。"
if [[ ! -c /dev/net/tun ]] && command -v modprobe >/dev/null; then
    modprobe tun || true
fi
[[ -c /dev/net/tun && -r /dev/net/tun && -w /dev/net/tun ]] ||
    fail "宿主机的 /dev/net/tun 不可用。"
if ip link show dev "$tun_name" >/dev/null 2>&1; then
    fail "网卡 $tun_name 已存在。"
fi

route=$(ip -4 -o route get "$quest_ip") || fail "无法查询到 Quest 的路由。"
[[ " $route " != *" via "* && $route != local\ * && $route != broadcast\ * ]] ||
    fail "Quest 必须可从宿主机网卡直接到达。"
lan_dev=$(awk '{for (i=1; i<NF; i++) if ($i=="dev") {print $(i+1); exit}}' <<< "$route")
lan_ip=$(awk '{for (i=1; i<NF; i++) if ($i=="src") {print $(i+1); exit}}' <<< "$route")
[[ $lan_dev =~ ^[a-zA-Z0-9_.-]+$ && $lan_ip =~ ^192\.168\.31\.[0-9]+$ && $lan_ip != 192.168.31.36 ]] ||
    fail "未找到与 Quest 同网段、且不同于旧网关的服务器地址。"
addresses=$(ip -o -4 addr show dev "$lan_dev" scope global)
awk -v addr="$lan_ip/24" '$4 == addr {found=1} END {exit !found}' <<< "$addresses" ||
    fail "服务器网卡 $lan_dev 缺少 $lan_ip/24。"
default_route=$(ip -4 route show default)
[[ -n $default_route ]] || fail "宿主机没有 IPv4 默认路由。"
listeners=$(ss -H -ltnp "( sport = :7890 or sport = :$socks_port or sport = :7892 or sport = :9090 )") ||
    fail "无法查询宿主机的端口占用。"
if [[ -n $listeners ]]; then
    printf '以下 TCP 监听端口与 Mihomo 配置冲突（本地地址、进程及 PID）：\n%s\n' "$listeners" >&2
    fail "安装已在系统配置写入前停止。"
fi
if command -v iptables >/dev/null; then
    forward_rules=$(iptables -S FORWARD) || fail "无法读取宿主机 IPv4 防火墙规则。"
    printf 'IPv4 FORWARD 策略：%s\n' "${forward_rules%%$'\n'*}"
elif command -v nft >/dev/null; then
    nft list ruleset >/dev/null || fail "无法读取宿主机 nftables 规则。"
else
    fail "未找到 iptables 或 nft，无法检查防火墙。"
fi
printf 'Quest 路由已确认：%s（%s），服务器候选网关 %s\n' "$quest_ip" "$lan_dev" "$lan_ip"

stage=$(mktemp -d)
install_started=0
settings_applied=0
start_attempted=0
sysctl_keys=(net.ipv4.ip_forward net.ipv4.conf.all.send_redirects
    net.ipv4.conf.default.send_redirects "net/ipv4/conf/$lan_dev/send_redirects")
old_settings=()

cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if (( status != 0 && install_started )); then
        local rollback_failed=0
        if (( start_attempted )); then
            systemctl stop mihomo.service || rollback_failed=1
        fi
        if (( settings_applied )); then
            for i in "${!sysctl_keys[@]}"; do
                sysctl -qw "${sysctl_keys[i]}=${old_settings[i]}" || rollback_failed=1
            done
        fi
        rm -f -- "$unit" "$sysctl_file" "$binary" || rollback_failed=1
        rm -rf -- "$config_dir" || rollback_failed=1
        systemctl daemon-reload || rollback_failed=1
        if (( rollback_failed )); then
            printf '回退有失败项，请检查 mihomo.service 和 sysctl。\n' >&2
        else
            printf '已回退本次安装和 sysctl 修改。\n' >&2
        fi
    fi
    rm -rf -- "$stage"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

install -m 0700 "$bundle/mihomo" "$stage/mihomo"
install -m 0600 "$bundle/Country.mmdb" "$stage/Country.mmdb"
cp -R -- "$bundle/dashboard" "$stage/dashboard"

# 适配 Quest 规则、代理访问范围、SOCKS 端口和 TUN 名称。
awk -v quest="$quest_ip" -v tun="$tun_name" -v socks_port="$socks_port" '
    /^lan-allowed-ips:|^  device:/ {conflict=1}
    /^socks-port: 7891[[:space:]]*$/ {$0 = "socks-port: " socks_port; socks++}
    /SRC-IP-CIDR,192\.168\.31\.128\/32[)]/ {
        rules += gsub(/SRC-IP-CIDR,192\.168\.31\.128\/32[)]/, "SRC-IP-CIDR," quest "/32)")
    }
    {print}
    /^allow-lan: true[[:space:]]*$/ {
        print "lan-allowed-ips:\n  - 127.0.0.1/32\n  - 192.168.31.0/24"
        lan++
    }
    /^tun:[[:space:]]*$/ {print "  device: " tun; devices++}
    END {if (conflict || rules != 2 || lan != 1 || devices != 1 || socks != 1) exit 1}
' "$bundle/config.yaml" > "$stage/config.yaml" || fail "配置结构与迁移包预期不符。"
sed "s/LAN_INTERFACE/$lan_dev/g" "$bundle/templates/99-mihomo-gateway.conf" > "$stage/sysctl.conf"
timeout 20s "$stage/mihomo" -t -d "$stage" -f "$stage/config.yaml" > "$stage/config-test.log" 2>&1 ||
    fail "Mihomo 配置自检失败。配置包含凭据，校验日志未输出。"

for key in "${sysctl_keys[@]}"; do
    old_settings+=("$(sysctl -n "$key")")
done
install_started=1
install -d -m 0700 "$config_dir"
install -m 0600 "$stage/config.yaml" "$stage/Country.mmdb" "$config_dir/"
cp -R -- "$stage/dashboard" "$config_dir/dashboard"
install -m 0755 "$stage/mihomo" "$binary"
install -m 0644 "$stage/sysctl.conf" "$sysctl_file"
install -m 0644 "$bundle/templates/mihomo.service" "$unit"
systemctl daemon-reload
settings_applied=1
sysctl -qp "$sysctl_file"
start_attempted=1
systemctl start mihomo.service

tun_ready=0
for (( attempt=1; attempt<=8; attempt++ )); do
    if systemctl is-active --quiet mihomo.service && ip link show dev "$tun_name" >/dev/null 2>&1; then
        tun_ready=1
        break
    fi
    sleep 1
done
(( tun_ready )) || fail "Mihomo 服务或 TUN 网卡未就绪。"
[[ $(sysctl -n net.ipv4.ip_forward) == 1 ]] || fail "IPv4 转发未启用。"

# 使用文档保留地址，测试应由本机 DNS 劫持应答。
for type in A AAAA HTTPS; do
    query_type=$type
    if [[ $type == HTTPS ]]; then
        query_type=TYPE65
    fi
    dns_response=$(dig -r @192.0.2.53 www.meta.com "$query_type" +time=3 +tries=1 +noall +comments +answer) ||
        fail "DNS $type 查询失败。"
    grep -q 'status: NOERROR,' <<< "$dns_response" || fail "DNS $type 未返回 NOERROR。"
    answers=$(awk '!/^;/ && NF { print $NF }' <<< "$dns_response")
    if [[ $type == A ]]; then
        [[ $answers == 0.0.0.0 ]] || fail "DNS A 记录未返回 0.0.0.0。"
    else
        [[ -z $answers ]] || fail "DNS $type 记录应为空。"
    fi
done
systemctl is-active --quiet mihomo.service || fail "Mihomo 在验收时退出。"

printf '服务器侧验收通过。确认 %s 为固定地址后，再将 Quest 网关改为该地址。\n' "$lan_ip"
printf 'Mihomo SOCKS 端口：%s\n' "$socks_port"
printf 'Quest Wi-Fi 代理选“无”，在头显上验证 www.meta.com 被拦截。\n'
printf '头显验收通过后运行 sudo systemctl enable mihomo。Quest 可回退到旧网关 192.168.31.36 或 DHCP。\n'
