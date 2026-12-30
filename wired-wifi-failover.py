#!/usr/bin/python3
"""macOS 有线优先 / 自动回落 Wi-Fi 守护进程（兼容 TUN 代理模式）。

核心能力：
1. 默认保持有线优先；当有线出现物理断链或假死（高丢包、网关 ARP 失败、上游不可达）时，
   自动通过调整系统网络服务顺序回落到 Wi-Fi。
2. 切回 Wi-Fi 后保留有线接口配置，冷却期后通过 `ping -b <iface>` 绑定物理接口静默探测有线；
   有线连续稳定后再自动切回有线优先。
3. 30 分钟内触发多次故障转移时启动熔断锁定在 Wi-Fi（拔线超 30 秒后重插或手动 `--reset` 解锁），
   避免劣质网线/USB 网卡导致反复震荡。
4. 监测主网卡变更后，自动校验经由 TUN 代理的端到端连通性；若物理网卡已通但 TUN 代理卡死在
   旧接口上，可选自动后台重启代理应用以恢复出站。
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ===================== 可调参数（均可通过环境变量覆盖） =====================
CHECK_INTERVAL = int(os.environ.get("WWF_CHECK_INTERVAL", "5"))
FAIL_THRESHOLD = int(os.environ.get("WWF_FAIL_THRESHOLD", "2"))                # 连续失败 2 次（约 10s）切 Wi-Fi
RECOVER_THRESHOLD = int(os.environ.get("WWF_RECOVER_THRESHOLD", "12"))         # 连续 12 次 0 丢包（约 60s）切回有线
FAILBACK_COOLDOWN = int(os.environ.get("WWF_FAILBACK_COOLDOWN", "180"))        # 切到 Wi-Fi 后冷却 3 分钟再尝试回切
CIRCUIT_WINDOW = int(os.environ.get("WWF_CIRCUIT_WINDOW", "1800"))             # 熔断统计窗口 30 分钟
CIRCUIT_BREAKER_COUNT = int(os.environ.get("WWF_CIRCUIT_BREAKER_COUNT", "3"))  # 窗口内 >=3 次故障转移则熔断
UNPLUG_RESET_SECONDS = int(os.environ.get("WWF_UNPLUG_RESET_SECONDS", "30"))   # 拔线超 30s 后重插解除熔断与冷却

PING_GW_COUNT = int(os.environ.get("WWF_PING_GW_COUNT", "4"))
PING_GW_MIN_RECV = int(os.environ.get("WWF_PING_GW_MIN_RECV", "3"))            # 网关 4 收 >=3（丢包 <=25%）
PING_UP_COUNT = int(os.environ.get("WWF_PING_UP_COUNT", "3"))
PING_UP_MIN_RECV = int(os.environ.get("WWF_PING_UP_MIN_RECV", "2"))            # 上游 3 收 >=2（丢包 <=33%）
PING_WAIT_MS = int(os.environ.get("WWF_PING_WAIT_MS", "1000"))

FALLBACK_UPSTREAM_IPS = [
    ip.strip()
    for ip in os.environ.get("WWF_UPSTREAM_IPS", "223.5.5.5,119.29.29.29").split(",")
    if ip.strip()
]

# TUN 代理联动配置（默认兼容 FlClash，可按需改为其他代理应用或置空关闭）
TUN_APP_NAME = os.environ.get("WWF_TUN_APP", "FlClash").strip()
TUN_CORE_PATTERN = os.environ.get("WWF_TUN_CORE_PATTERN", "FlClashCore").strip()
TUN_MARKER_IP = os.environ.get("WWF_TUN_MARKER_IP", "198.18.0.1").strip()
AUTO_RESTART_TUN_APP = os.environ.get("WWF_AUTO_RESTART_TUN_APP", os.environ.get("WWF_AUTO_RESTART_FLCLASH", "1")) == "1"
TUN_RESTART_COOLDOWN = int(os.environ.get("WWF_TUN_RESTART_COOLDOWN", os.environ.get("WWF_FLCLASH_RESTART_COOLDOWN", "60")))

E2E_PROBE_URLS = [
    u.strip()
    for u in os.environ.get(
        "WWF_E2E_URLS",
        "https://connect.rom.miui.com/generate_204,http://connectivitycheck.gstatic.com/generate_204",
    ).split(",")
    if u.strip()
]

LOG_PATH = Path(os.environ.get("WWF_LOG_PATH", "/var/log/wired-wifi-failover.log"))
STATE_PATH = Path(os.environ.get("WWF_STATE_PATH", "/var/run/wired-wifi-failover.state.json"))
MAX_LOG_BYTES = 2 * 1024 * 1024

EXCLUDED_SERVICE_NAMES = {
    name.strip()
    for name in os.environ.get("WWF_EXCLUDED_SERVICES", "Thunderbolt Bridge,Tailscale").split(",")
    if name.strip()
}
EXCLUDED_DEVICE_PREFIXES = ("bridge", "lo", "utun", "awdl", "llw", "anpi", "ap", "gif", "stf", "vmenet")

RUNNING = True


def _handle_signal(signum: int, _frame: object) -> None:
    global RUNNING
    RUNNING = False


def log_msg(level: str, message: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{level}] {message}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > MAX_LOG_BYTES:
            backup = LOG_PATH.with_suffix(".log.1")
            LOG_PATH.replace(backup)
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def run_cmd(cmd: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return 124, out, err or "timeout"
    except OSError as exc:
        return 127, "", str(exc)


def run_scutil(commands: str, timeout: float = 5.0) -> str:
    try:
        proc = subprocess.run(
            ["/usr/sbin/scutil"],
            input=commands,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.stdout
    except (subprocess.TimeoutExpired, OSError):
        return ""


def get_console_user() -> Optional[Tuple[str, int]]:
    rc, out, _ = run_cmd(["/usr/bin/stat", "-f%Su %u", "/dev/console"], timeout=3.0)
    if rc != 0:
        return None
    parts = out.strip().split()
    if len(parts) != 2:
        return None
    user, uid_str = parts
    if not user or user in ("root", "loginwindow", "_windowserver"):
        return None
    try:
        return user, int(uid_str)
    except ValueError:
        return None


def notify_user(title: str, message: str, dry_run: bool = False) -> None:
    if dry_run:
        log_msg("INFO", f"[dry-run 通知] {title}: {message}")
        return
    console = get_console_user()
    if not console:
        return
    user, uid = console
    esc_title = title.replace("\\", "\\\\").replace('"', '\\"')
    esc_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{esc_msg}" with title "{esc_title}"'
    if os.geteuid() == 0:
        run_cmd(
            ["/bin/launchctl", "asuser", str(uid), "/usr/bin/sudo", "-u", user, "/usr/bin/osascript", "-e", script],
            timeout=5.0,
        )
    else:
        run_cmd(["/usr/bin/osascript", "-e", script], timeout=5.0)


# ===================== 网络拓扑解析 =====================

def parse_service_order(output: str) -> List[Dict[str, object]]:
    """解析 `networksetup -listnetworkserviceorder` 的输出。"""
    services: List[Dict[str, object]] = []
    lines = output.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        m = re.match(r"^\((\*|\d+)\)\s+(.+)$", line)
        if m:
            enabled = m.group(1) != "*"
            name = m.group(2).strip()
            hw_port = ""
            device = ""
            if i + 1 < len(lines):
                m2 = re.match(r"^\(Hardware Port:\s*(.*?),\s*Device:\s*(.*?)\)$", lines[i + 1].strip())
                if m2:
                    hw_port = m2.group(1).strip()
                    device = m2.group(2).strip()
                    i += 1
            services.append(
                {
                    "name": name,
                    "enabled": enabled,
                    "hardware_port": hw_port,
                    "device": device,
                }
            )
        i += 1
    return services


def get_service_order() -> List[Dict[str, object]]:
    rc, out, err = run_cmd(["/usr/sbin/networksetup", "-listnetworkserviceorder"], timeout=5.0)
    if rc != 0:
        log_msg("WARN", f"读取网络服务顺序失败: {err.strip()}")
        return []
    return parse_service_order(out)


def is_wifi_service(svc: Dict[str, object]) -> bool:
    name = str(svc.get("name", ""))
    hw = str(svc.get("hardware_port", ""))
    dev = str(svc.get("device", ""))
    return name == "Wi-Fi" or hw == "Wi-Fi" or dev == "en0"


def is_wired_candidate(svc: Dict[str, object]) -> bool:
    if not svc.get("enabled", False):
        return False
    if is_wifi_service(svc):
        return False
    name = str(svc.get("name", ""))
    hw = str(svc.get("hardware_port", ""))
    dev = str(svc.get("device", ""))
    if not dev:
        return False
    if name in EXCLUDED_SERVICE_NAMES or hw in EXCLUDED_SERVICE_NAMES:
        return False
    if any(dev.startswith(prefix) for prefix in EXCLUDED_DEVICE_PREFIXES):
        return False
    return dev.startswith("en")


def parse_scutil_dict(text: str) -> Dict[str, object]:
    """解析 scutil 单个 `show` 命令输出的顶层键值与字符串数组（安全跳过嵌套字典）。"""
    result: Dict[str, object] = {}
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m_arr = re.match(r"^\s{2}(\S+)\s*:\s*<array>\s*\{\s*$", line)
        if m_arr:
            key = m_arr.group(1)
            arr: List[str] = []
            depth = 1
            i += 1
            while i < len(lines) and depth > 0:
                cur = lines[i]
                if depth == 1:
                    m_item = re.match(r"^\s{4}\d+\s*:\s*(.+)$", cur)
                    if m_item:
                        val = m_item.group(1).strip()
                        if not val.startswith("<"):
                            arr.append(val)
                depth += cur.count("{") - cur.count("}")
                i += 1
            result[key] = arr
            continue

        m_nested = re.match(r"^\s{2}\S+\s*:\s*<dictionary>\s*\{\s*$", line)
        if m_nested:
            depth = 1
            i += 1
            while i < len(lines) and depth > 0:
                depth += lines[i].count("{") - lines[i].count("}")
                i += 1
            continue

        m_kv = re.match(r"^\s{2}(\S+)\s*:\s*(.+)$", line)
        if m_kv and not m_kv.group(2).strip().startswith("<"):
            result[m_kv.group(1)] = m_kv.group(2).strip()
        i += 1
    return result


def get_global_ipv4() -> Dict[str, str]:
    out = run_scutil("show State:/Network/Global/IPv4\n")
    parsed = parse_scutil_dict(out)
    return {
        "primary_interface": str(parsed.get("PrimaryInterface", "")),
        "primary_service": str(parsed.get("PrimaryService", "")),
        "router": str(parsed.get("Router", "")),
    }


def get_active_ipv4_by_device() -> Dict[str, Dict[str, object]]:
    """通过 scutil 读取所有拥有活跃 IPv4 地址和网关的物理接口信息。"""
    listing = run_scutil("list State:/Network/Service/.*/IPv4\n")
    service_ids = re.findall(r"State:/Network/Service/([A-Za-z0-9-]+)/IPv4", listing)
    if not service_ids:
        return {}

    info_by_dev: Dict[str, Dict[str, object]] = {}
    for sid in service_ids:
        setup_d = parse_scutil_dict(run_scutil(f"show Setup:/Network/Service/{sid}\n"))
        ipv4_d = parse_scutil_dict(run_scutil(f"show State:/Network/Service/{sid}/IPv4\n"))
        dns_d = parse_scutil_dict(run_scutil(f"show State:/Network/Service/{sid}/DNS\n"))

        iface = str(ipv4_d.get("InterfaceName", "") or ipv4_d.get("ConfirmedInterfaceName", ""))
        router = str(ipv4_d.get("Router", ""))
        addrs = ipv4_d.get("Addresses", [])
        ip = addrs[0] if isinstance(addrs, list) and addrs else ""
        dns_servers = dns_d.get("ServerAddresses", [])
        if not isinstance(dns_servers, list):
            dns_servers = []

        if iface and ip and router:
            info_by_dev[iface] = {
                "service_id": sid,
                "service_name": str(setup_d.get("UserDefinedName", "")),
                "interface": iface,
                "ip": ip,
                "router": router,
                "dns_servers": [str(x) for x in dns_servers if x],
            }
    return info_by_dev


# ===================== 健康探测（绕开 TUN 代理） =====================

def parse_ping_received(output: str) -> Tuple[int, int, Optional[float]]:
    """返回 (sent, received, avg_ms)。"""
    m = re.search(r"(\d+)\s+packets transmitted,\s+(\d+)\s+packets received", output)
    if not m:
        return 0, 0, None
    sent, recv = int(m.group(1)), int(m.group(2))
    avg_ms: Optional[float] = None
    m_rtt = re.search(r"round-trip[^=]*=\s*[\d.]+/([\d.]+)/", output)
    if m_rtt:
        try:
            avg_ms = float(m_rtt.group(1))
        except ValueError:
            pass
    return sent, recv, avg_ms


def ping_bound(iface: str, target: str, count: int, wait_ms: int = PING_WAIT_MS) -> Tuple[int, int, Optional[float]]:
    timeout = max(3.0, count * (wait_ms / 1000.0) + 1.5)
    _, out, _ = run_cmd(
        ["/sbin/ping", "-n", "-b", iface, "-c", str(count), "-i", "0.2", "-W", str(wait_ms), target],
        timeout=timeout,
    )
    return parse_ping_received(out)


def probe_interface(iface_info: Dict[str, object], strict_zero_loss: bool = False) -> Tuple[bool, str]:
    """双层探测物理网卡：先测本地网关，再测 DHCP DNS 或公网备选 IP。"""
    iface = str(iface_info["interface"])
    router = str(iface_info["router"])
    dns_servers = list(iface_info.get("dns_servers", []))

    gw_sent, gw_recv, gw_ms = ping_bound(iface, router, PING_GW_COUNT)
    req_gw = PING_GW_COUNT if strict_zero_loss else PING_GW_MIN_RECV
    if gw_sent == 0 or gw_recv < req_gw:
        return False, f"网关 {router} 异常 ({gw_recv}/{gw_sent or PING_GW_COUNT})"

    # 构造上游探测目标：优先 DHCP 下发的内网/本地 DNS，再尝试公网备选 IP
    targets: List[str] = []
    for dns_ip in dns_servers:
        if dns_ip and dns_ip != router and ":" not in dns_ip and dns_ip not in targets:
            targets.append(dns_ip)
    for ip in FALLBACK_UPSTREAM_IPS:
        if ip != router and ip not in targets:
            targets.append(ip)

    req_up = PING_UP_COUNT if strict_zero_loss else PING_UP_MIN_RECV
    up_failures: List[str] = []
    for target in targets:
        sent, recv, avg_ms = ping_bound(iface, target, PING_UP_COUNT)
        if sent > 0 and recv >= req_up:
            gw_rtt = f"{gw_ms:.1f}ms" if gw_ms is not None else "-"
            up_rtt = f"{avg_ms:.1f}ms" if avg_ms is not None else "-"
            return True, f"健康 (网关 {router} {gw_recv}/{gw_sent} {gw_rtt}, 上游 {target} {recv}/{sent} {up_rtt})"
        up_failures.append(f"{target}:{recv}/{sent or PING_UP_COUNT}")

    return False, f"上游不可达 ({', '.join(up_failures)})"


# ===================== 服务顺序切换 =====================

def compute_reordered_services(
    services: List[Dict[str, object]],
    prefer: str,
) -> Optional[List[str]]:
    """计算目标服务顺序。prefer in ('wired', 'wifi')。若无需改动返回 None。"""
    names = [str(s["name"]) for s in services]
    wifi_names = [str(s["name"]) for s in services if is_wifi_service(s)]
    wired_names = [str(s["name"]) for s in services if is_wired_candidate(s)]
    if not wifi_names or not wired_names:
        return None

    wifi_idx = min(names.index(w) for w in wifi_names)
    wired_idx = min(names.index(w) for w in wired_names)

    if prefer == "wifi":
        if wifi_idx < wired_idx:
            return None  # Wi-Fi 已经在所有有线前面
        other = [n for n in names if n not in wifi_names]
        return wifi_names + other
    if prefer == "wired":
        if wired_idx < wifi_idx:
            return None  # 有线已经在 Wi-Fi 前面
        other = [n for n in names if n not in wired_names]
        return wired_names + other
    raise ValueError(f"unsupported prefer mode: {prefer}")


def apply_service_order(ordered_names: List[str], dry_run: bool = False) -> bool:
    cmd = ["/usr/sbin/networksetup", "-ordernetworkservices"] + ordered_names
    if dry_run:
        log_msg("INFO", f"[dry-run] 将执行: {' '.join(cmd)}")
        return True
    rc, out, err = run_cmd(cmd, timeout=10.0)
    if rc != 0:
        log_msg("ERROR", f"切换网络服务顺序失败 (rc={rc}): {(err or out).strip()}")
        return False
    return True


def current_order_mode(services: List[Dict[str, object]]) -> str:
    wifi_indices = [i for i, s in enumerate(services) if is_wifi_service(s)]
    wired_indices = [i for i, s in enumerate(services) if is_wired_candidate(s)]
    if not wifi_indices or not wired_indices:
        return "unknown"
    return "wifi" if min(wifi_indices) < min(wired_indices) else "wired"


# ===================== TUN 代理切网联动 =====================

def is_tun_proxy_active() -> bool:
    if not TUN_APP_NAME or not TUN_CORE_PATTERN:
        return False
    rc_core, _, _ = run_cmd(["/usr/bin/pgrep", "-f", TUN_CORE_PATTERN], timeout=3.0)
    if rc_core != 0:
        return False
    if not TUN_MARKER_IP:
        return True
    rc_if, out, _ = run_cmd(["/sbin/ifconfig"], timeout=3.0)
    return rc_if == 0 and TUN_MARKER_IP in out


def probe_e2e_via_default_route() -> Tuple[bool, str]:
    """不绑定物理接口，通过当前系统默认路由（含 TUN 代理）检测端到端 HTTP 204/200。"""
    errors: List[str] = []
    for url in E2E_PROBE_URLS:
        rc, out, err = run_cmd(
            ["/usr/bin/curl", "-sS", "--max-time", "4", "-o", "/dev/null", "-w", "%{http_code}", url],
            timeout=6.0,
        )
        code = out.strip()
        if rc == 0 and code in ("200", "204"):
            return True, f"{url} -> HTTP {code}"
        errors.append(f"{url}:rc={rc},code={code or err.strip()}")
    return False, "; ".join(errors)


def restart_tun_app(dry_run: bool = False) -> bool:
    if not TUN_APP_NAME:
        return False
    if dry_run:
        log_msg("INFO", f"[dry-run] 检测到 {TUN_APP_NAME} TUN 卡死，将静默重启 {TUN_APP_NAME}")
        return True
    console = get_console_user()
    if not console:
        log_msg("WARN", f"未检测到桌面登录用户，无法重启 {TUN_APP_NAME}")
        return False
    user, uid = console

    def run_as_user(args: List[str], timeout: float = 8.0) -> Tuple[int, str, str]:
        if os.geteuid() == 0:
            return run_cmd(["/bin/launchctl", "asuser", str(uid), "/usr/bin/sudo", "-u", user] + args, timeout=timeout)
        return run_cmd(args, timeout=timeout)

    esc_app = TUN_APP_NAME.replace("\\", "\\\\").replace('"', '\\"')
    log_msg("WARN", f"尝试优雅退出并后台重启 {TUN_APP_NAME} 以刷新 TUN 出站接口")
    run_as_user(["/usr/bin/osascript", "-e", f'tell application "{esc_app}" to quit'], timeout=5.0)
    for _ in range(10):
        rc, _, _ = run_cmd(["/usr/bin/pgrep", "-x", TUN_APP_NAME], timeout=2.0)
        if rc != 0:
            break
        time.sleep(0.5)
    else:
        run_cmd(["/usr/bin/pkill", "-x", TUN_APP_NAME], timeout=3.0)
        time.sleep(1.0)

    rc_open, _, err_open = run_as_user(["/usr/bin/open", "-g", "-a", TUN_APP_NAME], timeout=8.0)
    if rc_open != 0:
        log_msg("ERROR", f"重新拉起 {TUN_APP_NAME} 失败: {err_open.strip()}")
        return False
    log_msg("INFO", f"已静默拉起 {TUN_APP_NAME}")
    return True


def verify_and_heal_tun_proxy(
    new_primary: str,
    active_by_dev: Dict[str, Dict[str, object]],
    state: Dict[str, object],
    dry_run: bool = False,
) -> None:
    if not is_tun_proxy_active():
        return
    if not new_primary or new_primary not in active_by_dev:
        return

    # 给路由与代理内核 2 秒收敛时间
    time.sleep(2.0)
    ok, detail = probe_e2e_via_default_route()
    if ok:
        log_msg("INFO", f"{TUN_APP_NAME} TUN 切网校验通过 ({new_primary}): {detail}")
        return

    # 再次复核一次，排除单次瞬时超时
    time.sleep(2.0)
    ok2, detail2 = probe_e2e_via_default_route()
    if ok2:
        log_msg("INFO", f"{TUN_APP_NAME} TUN 切网复核通过 ({new_primary}): {detail2}")
        return

    # 确认新的物理主网卡本身是通的（避免整个断网时误重启代理）
    phys_ok, phys_detail = probe_interface(active_by_dev[new_primary], strict_zero_loss=False)
    if not phys_ok:
        log_msg("WARN", f"新主网卡 {new_primary} 物理探测亦异常 ({phys_detail})，跳过重启 {TUN_APP_NAME}")
        return

    now = time.time()
    last_restart = float(state.get("last_tun_restart", state.get("last_flclash_restart", 0.0)))
    if now - last_restart < TUN_RESTART_COOLDOWN:
        log_msg("WARN", f"{TUN_APP_NAME} TUN 卡死 ({detail2})，但仍在重启冷却期内，暂不重复重启")
        return

    log_msg("WARN", f"主网卡已切至 {new_primary} ({phys_detail})，但经 {TUN_APP_NAME} TUN 端到端失败 ({detail2})")
    if AUTO_RESTART_TUN_APP:
        if restart_tun_app(dry_run=dry_run):
            state["last_tun_restart"] = now
            notify_user("网络自动恢复", f"已切至 {new_primary} 并自动刷新 {TUN_APP_NAME} 代理出口", dry_run=dry_run)
    else:
        notify_user(
            f"{TUN_APP_NAME} 代理需要刷新",
            f"已切至 {new_primary}，但代理通道未跟随切换，请开关一次 TUN",
            dry_run=dry_run,
        )


# ===================== 状态持久化与主循环 =====================

def load_state() -> Dict[str, object]:
    default: Dict[str, object] = {
        "wired_fail_streak": 0,
        "wired_ok_streak": 0,
        "wifi_fail_streak": 0,
        "last_failover_ts": 0.0,
        "failover_history": [],
        "circuit_open": False,
        "circuit_reason": "",
        "wired_absent_since": 0.0,
        "last_primary_interface": "",
        "last_tun_restart": 0.0,
        "last_check_ts": 0.0,
        "last_summary": "",
    }
    try:
        if STATE_PATH.exists():
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                default.update(data)
    except (OSError, ValueError):
        pass
    return default


def save_state(state: Dict[str, object], dry_run: bool = False) -> None:
    if dry_run:
        return
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o644)
        tmp.replace(STATE_PATH)
    except OSError:
        pass


def select_active_wired(
    services: List[Dict[str, object]],
    active_by_dev: Dict[str, Dict[str, object]],
) -> Optional[Dict[str, object]]:
    for svc in services:
        if is_wired_candidate(svc):
            dev = str(svc["device"])
            if dev in active_by_dev:
                info = dict(active_by_dev[dev])
                info["service_name"] = svc["name"]
                return info
    return None


def select_active_wifi(
    services: List[Dict[str, object]],
    active_by_dev: Dict[str, Dict[str, object]],
) -> Optional[Dict[str, object]]:
    for svc in services:
        if is_wifi_service(svc) and svc.get("enabled", False):
            dev = str(svc["device"])
            if dev in active_by_dev:
                info = dict(active_by_dev[dev])
                info["service_name"] = svc["name"]
                return info
    return None


def step_once(state: Dict[str, object], dry_run: bool = False) -> None:
    now = time.time()
    services = get_service_order()
    if not services:
        return

    active_by_dev = get_active_ipv4_by_device()
    global_v4 = get_global_ipv4()
    primary_if = global_v4["primary_interface"]
    mode = current_order_mode(services)

    wired = select_active_wired(services, active_by_dev)
    wifi = select_active_wifi(services, active_by_dev)

    # 检测主网卡是否发生变化（包括拔插网线由 macOS 原生触发的切换）
    prev_primary = str(state.get("last_primary_interface", ""))
    primary_changed = bool(prev_primary and primary_if and prev_primary != primary_if)
    if primary_if:
        state["last_primary_interface"] = primary_if

    if primary_changed:
        log_msg("INFO", f"检测到系统主网卡切换: {prev_primary} -> {primary_if}")
        verify_and_heal_tun_proxy(primary_if, active_by_dev, state, dry_run=dry_run)

    # 场景 A：当前无活跃有线网卡
    if wired is None:
        state["wired_fail_streak"] = 0
        state["wired_ok_streak"] = 0
        if not state.get("wired_absent_since"):
            state["wired_absent_since"] = now
        absent_dur = now - float(state["wired_absent_since"])
        if (state.get("circuit_open") or float(state.get("last_failover_ts", 0.0)) > 0) and absent_dur >= UNPLUG_RESET_SECONDS:
            log_msg("INFO", f"有线已断开超过 {UNPLUG_RESET_SECONDS}s，自动清除冷却与熔断状态（重插后将重新评估）")
            state["circuit_open"] = False
            state["circuit_reason"] = ""
            state["failover_history"] = []
            state["last_failover_ts"] = 0.0
        state["last_check_ts"] = now
        state["last_summary"] = f"mode={mode}, primary={primary_if or 'none'}, wired=offline, wifi={wifi['interface'] if wifi else 'offline'}"
        save_state(state, dry_run=dry_run)
        return

    # 有线在线，重置离线计时
    state["wired_absent_since"] = 0.0
    wired_dev = str(wired["interface"])
    wired_name = str(wired["service_name"])

    # 场景 B：当前是「有线优先」模式 -> 监控有线健康，异常即快速切 Wi-Fi
    if mode == "wired":
        state["wired_ok_streak"] = 0
        wired_ok, wired_detail = probe_interface(wired, strict_zero_loss=False)
        if wired_ok:
            if int(state.get("wired_fail_streak", 0)) > 0:
                log_msg("INFO", f"有线 {wired_name}({wired_dev}) 恢复: {wired_detail}")
            state["wired_fail_streak"] = 0
        else:
            state["wired_fail_streak"] = int(state.get("wired_fail_streak", 0)) + 1
            log_msg(
                "WARN",
                f"有线 {wired_name}({wired_dev}) 探测异常 "
                f"[{state['wired_fail_streak']}/{FAIL_THRESHOLD}]: {wired_detail}",
            )
            if int(state["wired_fail_streak"]) >= FAIL_THRESHOLD:
                if wifi is None:
                    log_msg("WARN", "有线连续异常，但 Wi-Fi 未在线，保持现状等待恢复")
                else:
                    wifi_ok, wifi_detail = probe_interface(wifi, strict_zero_loss=False)
                    if not wifi_ok:
                        log_msg("WARN", f"有线与 Wi-Fi({wifi['interface']}) 同时异常 ({wifi_detail})，不执行切换")
                    else:
                        new_order = compute_reordered_services(services, prefer="wifi")
                        if new_order and apply_service_order(new_order, dry_run=dry_run):
                            state["wired_fail_streak"] = 0
                            state["wired_ok_streak"] = 0
                            state["last_failover_ts"] = now
                            hist = [
                                float(t) for t in state.get("failover_history", [])
                                if now - float(t) <= CIRCUIT_WINDOW
                            ]
                            hist.append(now)
                            state["failover_history"] = hist

                            if len(hist) >= CIRCUIT_BREAKER_COUNT:
                                state["circuit_open"] = True
                                state["circuit_reason"] = f"{CIRCUIT_WINDOW // 60}分钟内有线故障切换达 {len(hist)} 次"
                                log_msg("WARN", f"触发熔断锁定 Wi-Fi: {state['circuit_reason']}")
                                notify_user(
                                    "有线频繁异常，已锁定 Wi-Fi",
                                    f"{wired_name}({wired_dev}) {wired_detail}；30分钟内已切换 {len(hist)} 次，请检查网线或 USB 网卡",
                                    dry_run=dry_run,
                                )
                            else:
                                log_msg("WARN", f"已自动切回 Wi-Fi({wifi['interface']}): 有线 {wired_detail} | Wi-Fi {wifi_detail}")
                                notify_user(
                                    "已自动切换至 Wi-Fi",
                                    f"有线 {wired_name}({wired_dev}) 异常（{wired_detail}），已自动回落到 Wi-Fi",
                                    dry_run=dry_run,
                                )
                            if not dry_run:
                                time.sleep(1.0)
                                latest_global = get_global_ipv4()
                                new_pri = latest_global["primary_interface"] or str(wifi["interface"])
                                state["last_primary_interface"] = new_pri
                                verify_and_heal_tun_proxy(new_pri, get_active_ipv4_by_device(), state, dry_run=dry_run)

        state["last_check_ts"] = now
        state["last_summary"] = f"mode={mode}, primary={primary_if}, wired={wired_dev}({wired_detail})"
        save_state(state, dry_run=dry_run)
        return

    # 场景 C：当前是「Wi-Fi 兜底」模式
    if mode == "wifi":
        # C1: 反向应急保护——如果 Wi-Fi 自己出问题了，而有线此刻健康，立即破熔断切回有线
        wifi_bad = False
        if wifi is None:
            wifi_bad = True
        else:
            wifi_ok, wifi_detail = probe_interface(wifi, strict_zero_loss=False)
            if wifi_ok:
                state["wifi_fail_streak"] = 0
            else:
                state["wifi_fail_streak"] = int(state.get("wifi_fail_streak", 0)) + 1
                log_msg("WARN", f"Wi-Fi({wifi['interface']}) 异常 [{state['wifi_fail_streak']}/{FAIL_THRESHOLD}]: {wifi_detail}")
                if int(state["wifi_fail_streak"]) >= FAIL_THRESHOLD:
                    wifi_bad = True

        if wifi_bad:
            wired_ok, wired_detail = probe_interface(wired, strict_zero_loss=False)
            if wired_ok:
                new_order = compute_reordered_services(services, prefer="wired")
                if new_order and apply_service_order(new_order, dry_run=dry_run):
                    log_msg("WARN", f"Wi-Fi 不可用而有线 {wired_dev} 健康，紧急切回有线")
                    state["wifi_fail_streak"] = 0
                    state["wired_ok_streak"] = 0
                    state["circuit_open"] = False
                    notify_user("已紧急切回有线网络", f"Wi-Fi 异常，已切回 {wired_name}({wired_dev})", dry_run=dry_run)
                    if not dry_run:
                        time.sleep(1.0)
                        latest_global = get_global_ipv4()
                        new_pri = latest_global["primary_interface"] or wired_dev
                        state["last_primary_interface"] = new_pri
                        verify_and_heal_tun_proxy(new_pri, get_active_ipv4_by_device(), state, dry_run=dry_run)
            state["last_check_ts"] = now
            state["last_summary"] = f"mode={mode}, primary={primary_if}, emergency_check"
            save_state(state, dry_run=dry_run)
            return

        # C2: 正常回切检查（未熔断 + 已过冷却期 + 连续零丢包稳定）
        if state.get("circuit_open"):
            state["last_check_ts"] = now
            state["last_summary"] = f"mode=wifi(circuit_open), primary={primary_if}, reason={state.get('circuit_reason')}"
            save_state(state, dry_run=dry_run)
            return

        since_failover = now - float(state.get("last_failover_ts", 0.0))
        if since_failover < FAILBACK_COOLDOWN:
            rem = int(FAILBACK_COOLDOWN - since_failover)
            state["wired_ok_streak"] = 0
            state["last_check_ts"] = now
            state["last_summary"] = f"mode=wifi(cooldown {rem}s), primary={primary_if}, wired={wired_dev}"
            save_state(state, dry_run=dry_run)
            return

        wired_strict_ok, wired_detail = probe_interface(wired, strict_zero_loss=True)
        if wired_strict_ok:
            state["wired_ok_streak"] = int(state.get("wired_ok_streak", 0)) + 1
            if int(state["wired_ok_streak"]) >= RECOVER_THRESHOLD:
                new_order = compute_reordered_services(services, prefer="wired")
                if new_order and apply_service_order(new_order, dry_run=dry_run):
                    log_msg("INFO", f"有线 {wired_name}({wired_dev}) 已连续稳定，自动切回有线优先 ({wired_detail})")
                    state["wired_ok_streak"] = 0
                    state["wired_fail_streak"] = 0
                    notify_user("已自动切回有线网络", f"{wired_name}({wired_dev}) 已恢复稳定", dry_run=dry_run)
                    if not dry_run:
                        time.sleep(1.0)
                        latest_global = get_global_ipv4()
                        new_pri = latest_global["primary_interface"] or wired_dev
                        state["last_primary_interface"] = new_pri
                        verify_and_heal_tun_proxy(new_pri, get_active_ipv4_by_device(), state, dry_run=dry_run)
        else:
            if int(state.get("wired_ok_streak", 0)) > 0:
                log_msg("INFO", f"有线 {wired_dev} 回切观测中断，重置计数: {wired_detail}")
            state["wired_ok_streak"] = 0

        state["last_check_ts"] = now
        state["last_summary"] = (
            f"mode=wifi(probe wired {state['wired_ok_streak']}/{RECOVER_THRESHOLD}), "
            f"primary={primary_if}, wired={wired_dev}({wired_detail})"
        )
        save_state(state, dry_run=dry_run)


def print_status() -> int:
    services = get_service_order()
    active_by_dev = get_active_ipv4_by_device()
    global_v4 = get_global_ipv4()
    mode = current_order_mode(services)
    state = load_state()

    print("=== 当前网络状态 ===")
    print(f"主网卡 (PrimaryInterface): {global_v4['primary_interface'] or '(none)'}  网关: {global_v4['router'] or '(none)'}")
    print(f"当前优先级模式: {'有线优先' if mode == 'wired' else ('Wi-Fi 兜底' if mode == 'wifi' else mode)}")
    if TUN_APP_NAME:
        print(f"TUN 代理 ({TUN_APP_NAME}) 活跃: {'是' if is_tun_proxy_active() else '否'}")
    print("")
    print("=== 服务顺序与实时探测 ===")
    for idx, svc in enumerate(services, 1):
        tag = "启用" if svc["enabled"] else "停用"
        dev = str(svc["device"])
        role = "Wi-Fi" if is_wifi_service(svc) else ("有线候选" if is_wired_candidate(svc) else "其他")
        if dev and dev in active_by_dev:
            info = active_by_dev[dev]
            ok, detail = probe_interface(info, strict_zero_loss=False)
            status_str = f"IP={info['ip']} GW={info['router']} | {'OK' if ok else 'FAIL'}: {detail}"
        else:
            status_str = "未连接 / 无 IPv4"
        print(f"  {idx}. {svc['name']} ({dev or '-'}) [{role}/{tag}] -> {status_str}")

    if is_tun_proxy_active():
        e2e_ok, e2e_detail = probe_e2e_via_default_route()
        print("")
        print(f"=== {TUN_APP_NAME} TUN 端到端探测 ===\n  {'OK' if e2e_ok else 'FAIL'}: {e2e_detail}")

    print("")
    print("=== 守护进程状态 ===")
    print(f"  熔断锁定: {'是 (' + str(state.get('circuit_reason', '')) + ')' if state.get('circuit_open') else '否'}")
    print(f"  有线连续失败: {state.get('wired_fail_streak', 0)}/{FAIL_THRESHOLD} | 回切稳定计数: {state.get('wired_ok_streak', 0)}/{RECOVER_THRESHOLD}")
    last_ts = float(state.get("last_check_ts", 0.0))
    if last_ts > 0:
        print(f"  上次巡检: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last_ts))} | {state.get('last_summary', '')}")
    else:
        print("  守护进程尚未写入运行状态（可能尚未安装启动）")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="macOS 有线优先 / 自动回落 Wi-Fi 守护进程")
    parser.add_argument("--watch", action="store_true", help="常驻守护模式")
    parser.add_argument("--once", action="store_true", help="仅执行一轮检查")
    parser.add_argument("--dry-run", action="store_true", help="仅打印决策，不改动系统网络或重启代理")
    parser.add_argument("--status", action="store_true", help="查看当前双网卡与守护进程状态")
    parser.add_argument("--prefer-wired", action="store_true", help="立即切回有线优先并解除熔断")
    parser.add_argument("--prefer-wifi", action="store_true", help="立即切到 Wi-Fi 优先")
    parser.add_argument("--reset", action="store_true", help="清除熔断锁定与故障历史")
    args = parser.parse_args()

    if args.status:
        return print_status()

    if args.reset:
        state = load_state()
        state["circuit_open"] = False
        state["circuit_reason"] = ""
        state["failover_history"] = []
        state["wired_fail_streak"] = 0
        state["wired_ok_streak"] = 0
        state["last_failover_ts"] = 0.0
        save_state(state, dry_run=args.dry_run)
        log_msg("INFO", "已清除熔断状态与故障历史")
        return 0

    if args.prefer_wired or args.prefer_wifi:
        target = "wired" if args.prefer_wired else "wifi"
        services = get_service_order()
        new_order = compute_reordered_services(services, prefer=target)
        if new_order is None:
            log_msg("INFO", f"当前已是 {target} 优先，无需变更")
        else:
            if not apply_service_order(new_order, dry_run=args.dry_run):
                return 1
            log_msg("INFO", f"已切换服务顺序为 {target} 优先")
        if args.prefer_wired:
            state = load_state()
            state["circuit_open"] = False
            state["circuit_reason"] = ""
            state["failover_history"] = []
            state["wired_fail_streak"] = 0
            state["wired_ok_streak"] = 0
            state["last_failover_ts"] = 0.0
            save_state(state, dry_run=args.dry_run)
        return 0

    if args.once:
        state = load_state()
        step_once(state, dry_run=args.dry_run)
        log_msg("INFO", f"单轮完成: {state.get('last_summary', '')}")
        return 0

    if args.watch:
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        state = load_state()
        log_msg(
            "INFO",
            f"守护进程启动 (interval={CHECK_INTERVAL}s, fail={FAIL_THRESHOLD}, "
            f"cooldown={FAILBACK_COOLDOWN}s, recover={RECOVER_THRESHOLD}, "
            f"tun_app={TUN_APP_NAME or 'none'}, auto_restart_tun={AUTO_RESTART_TUN_APP})",
        )
        while RUNNING:
            try:
                step_once(state, dry_run=args.dry_run)
            except Exception as exc:
                log_msg("ERROR", f"巡检循环异常: {exc}")
            for _ in range(CHECK_INTERVAL):
                if not RUNNING:
                    break
                time.sleep(1.0)
        log_msg("INFO", "守护进程已退出")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
