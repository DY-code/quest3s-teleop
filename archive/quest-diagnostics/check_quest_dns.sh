#!/usr/bin/env bash
set -u
umask 077

(( EUID == 0 )) || { printf '请在宿主机用 sudo 运行。\n' >&2; exit 1; }
test_label=${1:-q1}
[[ $test_label =~ ^[a-z0-9]{1,16}$ ]] || { printf '测试域名前缀应为 1 到 16 位小写字母或数字。\n' >&2; exit 1; }

work=$(mktemp -d) || exit 1
trap 'rm -rf -- "$work"' EXIT
filter='host 192.168.31.128 and port 53'
printf '抓包期间请在 Quest 浏览器打开 https://%s.meta.com/（30 秒）\n' "$test_label" >&2
timeout 30 tcpdump -lni wlp0s20f3 -vv "$filter" >"$work/wifi" 2>"$work/wifi.errors" &
wifi_pid=$!
timeout 30 tcpdump -lni mihomo-quest -vv 'port 53' >"$work/tun" 2>"$work/tun.errors" &
tun_pid=$!

printf '=== Quest 入站路由查询 ===\n'
printf '测试域名：%s.meta.com\n' "$test_label"
ip -4 route get 1.1.1.1 from 192.168.31.128 iif wlp0s20f3 2>&1
printf '\n=== FORWARD 计数：抓包开始 ===\n'
iptables -nvL FORWARD --line-numbers 2>&1
wait "$wifi_pid"
wifi_status=$?
wait "$tun_pid"
tun_status=$?
printf '\n=== FORWARD 计数：抓包结束 ===\n'
iptables -nvL FORWARD --line-numbers 2>&1
for capture in wifi tun; do
    printf '\n=== %s DNS 抓包摘要 ===\n' "$capture"
    grep -iE "$test_label[.]meta[.]com| A 0[.]0[.]0[.]0" "$work/$capture" | head -n 25
    cat "$work/$capture.errors"
done
for status in "$wifi_status" "$tun_status"; do
    if (( status != 0 && status != 124 )); then
        exit 1
    fi
done
