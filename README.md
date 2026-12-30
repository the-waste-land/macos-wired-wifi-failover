# macos-wired-wifi-failover

面向 macOS 的「有线优先、故障自动回落 Wi-Fi、恢复稳定后自动切回」轻量守护程序，零第三方依赖（仅使用 macOS 自带 Python 3 与系统网络工具），并支持在开启 TUN 代理（如 FlClash / Clash Meta）环境下绕开代理路由直测物理网卡、并在切网后自动修复卡死的代理出口。

## 解决什么问题

1. **有线“软假死”时 macOS 不会自动切 Wi-Fi**  
   当 USB/扩展坞有线网卡（例如 Realtek RTL8153 + `AppleUserECM`）或交换机网口出现高丢包、网关 ARP 失败但物理链路仍上报 `active` 时，由于有线服务优先级高于 Wi-Fi，macOS 会持续把默认流量发往假死的有线接口，导致整机断网。
2. **开着 TUN 代理时切网容易二次卡死**  
   部分 TUN 代理客户端在主网卡切换后不会自动刷新出站接口或清理旧连接，即使物理网络已切到 Wi-Fi，应用仍会持续连接失败，必须手动开关 TUN 才能恢复。

## 工作机制

- **自动识别任意有线网卡**：动态解析 `networksetup -listnetworkserviceorder` 与 `scutil`，自动纳管所有已启用的有线以太网服务（不写死 `en10`），自动排除 `Wi-Fi`、`Thunderbolt Bridge`、`Tailscale` 等。
- **绕开 TUN 直测物理网卡**：利用 macOS 原生 `ping -b <iface>`（`IP_BOUND_IF`）绑定物理接口，先探测该接口 DHCP 网关，再探测该接口 DHCP 下发的 DNS 或公网备选 IP（`223.5.5.5`、`119.29.29.29`）。
- **调顺序而不禁用网卡**：通过 `networksetup -ordernetworkservices` 调整 `Wi-Fi` 与有线的优先级。切到 Wi-Fi 后有线仍保留 IP，后台可继续绑定探测，等有线恢复后平滑回切。
- **防抖、慢回切与熔断**：
  - **快切出**：每 5 秒探测一次，有线连续失败 2 次（约 10 秒）且确认 Wi-Fi 健康，立即切至 Wi-Fi。
  - **慢回切**：切到 Wi-Fi 后冷却 3 分钟，之后需连续 60 秒（12 次）0 丢包才切回有线。
  - **高频熔断**：30 分钟内触发 3 次故障转移则锁定 Wi-Fi 并发送桌面通知；拔掉网线超过 30 秒再重插（或执行 `--reset`）自动解除熔断。
  - **反向应急**：处于 Wi-Fi 兜底模式时，若 Wi-Fi 故障而有线健康，立即打破冷却与熔断切回有线。
- **TUN 代理切网自愈**：监测到系统 `PrimaryInterface` 变化后，通过系统默认路由探测端到端 HTTP 204；仅当新主网卡物理直连已通、但经由 TUN 连续两次失败时，自动后台静默重启配置的代理应用（默认 `FlClash`，可在 plist 中关闭或改为其他应用）。

## 安装与使用

### 安装并开机自启

```zsh
git clone git@github.com:the-waste-land/macos-wired-wifi-failover.git
cd macos-wired-wifi-failover
sudo ./install.sh
```

安装脚本会将程序安装至 `/usr/local/libexec/wired-wifi-failover.py`，创建 `/usr/local/bin/wired-wifi-failover` 命令，并注册启动 `/Library/LaunchDaemons/com.local.wired-wifi-failover.plist`。

### 常用命令

```zsh
wired-wifi-failover --status             # 查看主网卡、双网实时丢包探测、TUN 状态与熔断状态
wired-wifi-failover --dry-run --once     # 干跑一轮检测，不修改任何系统设置
sudo wired-wifi-failover --prefer-wired  # 手动切回有线优先并解除熔断
sudo wired-wifi-failover --prefer-wifi   # 手动切到 Wi-Fi 优先
sudo wired-wifi-failover --reset         # 清除熔断锁定与故障历史
tail -f /var/log/wired-wifi-failover.log # 查看运行与切换日志
```

### 卸载

```zsh
sudo ./uninstall.sh
```

卸载时会自动停用守护进程、清理已安装文件，并将服务顺序恢复为「有线优先」。

## 可调环境变量

可在 `com.local.wired-wifi-failover.plist` 的 `EnvironmentVariables` 中调整（改完后重新运行 `sudo ./install.sh` 生效）：

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `WWF_CHECK_INTERVAL` | `5` | 巡检间隔（秒） |
| `WWF_FAIL_THRESHOLD` | `2` | 连续探测失败多少次切到 Wi-Fi |
| `WWF_FAILBACK_COOLDOWN` | `180` | 切到 Wi-Fi 后的回切冷却时间（秒） |
| `WWF_RECOVER_THRESHOLD` | `12` | 冷却后连续 0 丢包多少次切回有线 |
| `WWF_CIRCUIT_WINDOW` | `1800` | 熔断统计窗口（秒） |
| `WWF_CIRCUIT_BREAKER_COUNT` | `3` | 窗口内达到该切换次数触发熔断锁定 |
| `WWF_UNPLUG_RESET_SECONDS` | `30` | 有线拔掉超过该秒数后自动清冷却与熔断 |
| `WWF_UPSTREAM_IPS` | `223.5.5.5,119.29.29.29` | 上游连通性备选探测 IP（逗号分隔） |
| `WWF_EXCLUDED_SERVICES` | `Thunderbolt Bridge,Tailscale` | 不参与有线候选的服务名（逗号分隔） |
| `WWF_TUN_APP` | `FlClash` | 需要联动检查的 TUN 代理应用名（置空则禁用联动） |
| `WWF_TUN_CORE_PATTERN` | `FlClashCore` | TUN 代理核心进程匹配名 |
| `WWF_AUTO_RESTART_TUN_APP` | `1` | `1` 确认卡死时自动静默重启；`0` 仅弹桌面通知 |
| `WWF_TUN_RESTART_COOLDOWN` | `60` | 代理重启最小冷却间隔（秒） |

## 测试

```zsh
/usr/bin/python3 -m unittest discover -s tests -v
```

## License

MIT
