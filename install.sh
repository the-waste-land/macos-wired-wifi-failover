#!/bin/zsh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "请使用 sudo 运行安装脚本："
  echo "  sudo \"$0\""
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.local.wired-wifi-failover"
TARGET_BIN="/usr/local/libexec/wired-wifi-failover.py"
TARGET_PLIST="/Library/LaunchDaemons/${LABEL}.plist"
LINK_CMD="/usr/local/bin/wired-wifi-failover"

mkdir -p /usr/local/libexec /usr/local/bin

install -o root -g wheel -m 755 "${SCRIPT_DIR}/wired-wifi-failover.py" "${TARGET_BIN}"
install -o root -g wheel -m 644 "${SCRIPT_DIR}/com.local.wired-wifi-failover.plist" "${TARGET_PLIST}"
ln -sf "${TARGET_BIN}" "${LINK_CMD}"

# 确保先按「有线优先」初始化服务顺序
/usr/bin/python3 "${TARGET_BIN}" --prefer-wired || true

# 重载 LaunchDaemon
/bin/launchctl bootout "system/${LABEL}" 2>/dev/null || true
/bin/launchctl bootstrap system "${TARGET_PLIST}"
/bin/launchctl kickstart -k "system/${LABEL}"

echo ""
echo "安装完成并已启动 ${LABEL}。"
echo "常用命令："
echo "  wired-wifi-failover --status            # 查看双网卡探测与守护状态"
echo "  sudo wired-wifi-failover --prefer-wired # 手动切回有线优先并解除熔断"
echo "  sudo wired-wifi-failover --prefer-wifi  # 手动切到 Wi-Fi 优先"
echo "  tail -f /var/log/wired-wifi-failover.log"
