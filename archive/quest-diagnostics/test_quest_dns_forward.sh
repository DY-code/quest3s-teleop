#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

(( EUID == 0 )) || { printf '请在宿主机用 sudo 运行。\n' >&2; exit 1; }

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
route=$(ip -4 route get 1.1.1.1 from 192.168.31.128 iif wlp0s20f3)
if [[ " $route " != *" dev mihomo-quest "* ]]; then
    printf 'Quest 的 DNS 路由当前未指向 mihomo-quest。\n' >&2
    exit 1
fi

added_rules=()
forward_dns() {
    local action=$1 direction=$2 protocol=$3
    local -a chain=(FORWARD)
    if [[ $action == -I ]]; then
        chain+=(1)
    fi
    if [[ $direction == query ]]; then
        chain+=(-i wlp0s20f3 -o mihomo-quest -s 192.168.31.128/32 -p "$protocol" --dport 53)
    else
        chain+=(-i mihomo-quest -o wlp0s20f3 -d 192.168.31.128/32 -p "$protocol" --sport 53
            -m conntrack --ctstate ESTABLISHED)
    fi
    iptables -w 5 "$action" "${chain[@]}" -m comment --comment vr-quest-dns-test -j ACCEPT
}

cleanup() {
    local status=$? rule direction protocol
    trap - EXIT
    for rule in "${added_rules[@]}"; do
        read -r direction protocol <<< "$rule"
        if ! forward_dns -D "$direction" "$protocol"; then
            printf '临时 DNS 规则撤销失败：%s %s\n' "$direction" "$protocol" >&2
            status=1
        fi
    done
    printf '\n=== 临时规则撤销后的 FORWARD 链 ===\n'
    iptables -w 5 -nvL FORWARD --line-numbers || status=1
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for protocol in udp tcp; do
    for direction in reply query; do
        if forward_dns -C "$direction" "$protocol" 2>/dev/null; then
            printf '发现同名临时 DNS 规则，请先检查 FORWARD 链。\n' >&2
            exit 1
        fi
        forward_dns -I "$direction" "$protocol"
        added_rules+=("$direction $protocol")
    done
done

bash "$script_dir/check_quest_dns.sh"
