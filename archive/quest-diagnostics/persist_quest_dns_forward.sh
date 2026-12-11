#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

fail() { printf '错误：%s\n' "$*" >&2; exit 1; }
(( EUID == 0 )) || fail "请在宿主机用 sudo 运行。"

helper=/etc/mihomo/quest-dns-forward.sh
dropin_dir=/etc/systemd/system/mihomo.service.d
dropin="$dropin_dir/20-quest-dns-forward.conf"

systemctl is-active --quiet mihomo.service || fail "Mihomo 尚未运行。"
route=$(ip -4 route get 1.1.1.1 from 192.168.31.128 iif wlp0s20f3)
[[ " $route " == *" dev mihomo-quest "* ]] || fail "Quest 的 DNS 路由未指向 mihomo-quest。"
for path in "$helper" "$dropin"; do
    [[ ! -e $path && ! -L $path ]] || fail "已存在 $path，请先检查现有配置。"
done

stage=$(mktemp -d)
helper_created=0
dropin_created=0
cleanup() {
    local status=$?
    trap - EXIT
    set +e
    if (( status != 0 )); then
        local rollback_failed=0
        if (( helper_created )); then
            "$helper" remove || rollback_failed=1
            rm -f -- "$helper" || rollback_failed=1
        fi
        if (( dropin_created )); then
            rm -f -- "$dropin" || rollback_failed=1
            systemctl daemon-reload || rollback_failed=1
        fi
        if (( rollback_failed )); then
            printf '回退有失败项，请检查 Mihomo 的 systemd 配置和 FORWARD 规则。\n' >&2
        fi
    fi
    rm -rf -- "$stage"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cat > "$stage/quest-dns-forward.sh" <<'HELPER'
#!/usr/bin/env bash
set -Eeuo pipefail

action=${1:-}
case $action in
    apply|remove) ;;
    *) exit 2 ;;
esac

for protocol in udp tcp; do
    for direction in reply query; do
        if [[ $direction == query ]]; then
            rule=(-i wlp0s20f3 -o mihomo-quest -s 192.168.31.128/32 -p "$protocol" --dport 53)
        else
            rule=(-i mihomo-quest -o wlp0s20f3 -d 192.168.31.128/32 -p "$protocol" --sport 53
                -m conntrack --ctstate ESTABLISHED)
        fi
        rule+=(-m comment --comment vr-quest-dns -j ACCEPT)
        if iptables -w 5 -C FORWARD "${rule[@]}" 2>/dev/null; then
            if [[ $action == remove ]]; then
                iptables -w 5 -D FORWARD "${rule[@]}"
            fi
        else
            status=$?
            (( status == 1 )) || exit "$status"
            if [[ $action == apply ]]; then
                iptables -w 5 -I FORWARD 1 "${rule[@]}"
            fi
        fi
    done
done
HELPER

cat > "$stage/20-quest-dns-forward.conf" <<'UNIT'
[Unit]
After=docker.service tailscaled.service

[Service]
ExecStartPre=/etc/mihomo/quest-dns-forward.sh apply
ExecStopPost=/etc/mihomo/quest-dns-forward.sh remove
UNIT

install -d -m 0755 "$dropin_dir"
helper_created=1
install -m 0700 "$stage/quest-dns-forward.sh" "$helper"
dropin_created=1
install -m 0644 "$stage/20-quest-dns-forward.conf" "$dropin"
systemctl daemon-reload
"$helper" apply
systemctl enable mihomo.service

printf '已安装 Quest DNS 转发规则并启用 Mihomo 开机自启。\n'
iptables -w 5 -nvL FORWARD --line-numbers
