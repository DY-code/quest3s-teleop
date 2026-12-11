#!/usr/bin/env bash
set -euo pipefail

# 双臂和单臂沿用同一个 HTTPS 中继与证书。
repo_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
export QUEST_SO101_MODE=dual
exec "$repo_dir/quest_so101_wifi.sh" "$@"
