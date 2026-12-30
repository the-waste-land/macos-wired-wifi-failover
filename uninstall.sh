#!/bin/zsh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "请使用 sudo 运行卸载脚本："
  echo "  sudo \"$0\""
  exit 1
fi

LABEL="com.local.wired-wifi-failover"
TARGET_BIN="/usr/local/libexec/wired-wifi-failover.py"
TARGET_PLIST="/Library/LaunchDaemons/${LABEL}.plist"
LINK_CMD="/usr/local/bin/wired-wifi-failover"

/bin/launchctl bootout "system/${LABEL}" 2>/dev/null || true

# 卸载前恢复为有线优先
if [[ -f "${TARGET_BIN}" ]]; then
  /usr/bin/python3 "${TARGET_BIN}" --prefer-wired || true
fi

rm -f "${TARGET_PLIST}" "${TARGET_BIN}" "${LINK_CMD}" /var/run/wired-wifi-failover.state.json

echo "已停用并卸载 ${LABEL}（已恢复有线优先顺序）。"
