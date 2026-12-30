import importlib.util
import pathlib
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "wired-wifi-failover.py"


def load_module():
    spec = importlib.util.spec_from_file_location("wired_wifi_failover", str(SCRIPT_PATH))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


wwf = load_module()


class TestWiredWifiFailover(unittest.TestCase):
    def setUp(self):
        self.services_wired_first = [
            {"name": "AX88179A", "enabled": True, "hardware_port": "AX88179A", "device": "en7"},
            {"name": "USB 10/100/1000 LAN", "enabled": True, "hardware_port": "USB 10/100/1000 LAN", "device": "en10"},
            {"name": "Thunderbolt Bridge", "enabled": True, "hardware_port": "Thunderbolt Bridge", "device": "bridge0"},
            {"name": "Wi-Fi", "enabled": True, "hardware_port": "Wi-Fi", "device": "en0"},
            {"name": "Tailscale", "enabled": True, "hardware_port": "io.tailscale.ipn.macsys", "device": ""},
        ]
        self.services_wifi_first = [
            {"name": "Wi-Fi", "enabled": True, "hardware_port": "Wi-Fi", "device": "en0"},
            {"name": "AX88179A", "enabled": True, "hardware_port": "AX88179A", "device": "en7"},
            {"name": "USB 10/100/1000 LAN", "enabled": True, "hardware_port": "USB 10/100/1000 LAN", "device": "en10"},
            {"name": "Thunderbolt Bridge", "enabled": True, "hardware_port": "Thunderbolt Bridge", "device": "bridge0"},
            {"name": "Tailscale", "enabled": True, "hardware_port": "io.tailscale.ipn.macsys", "device": ""},
        ]
        self.active_both = {
            "en10": {"interface": "en10", "ip": "192.0.2.10", "router": "192.0.2.1", "dns_servers": ["192.0.2.53"]},
            "en0": {"interface": "en0", "ip": "198.51.100.10", "router": "198.51.100.1", "dns_servers": ["198.51.100.53"]},
        }

    def test_parse_service_order(self):
        sample = """An asterisk (*) denotes that a network service is disabled.
(1) USB 10/100/1000 LAN
(Hardware Port: USB 10/100/1000 LAN, Device: en10)

(*) Disabled LAN
(Hardware Port: Disabled LAN, Device: en11)

(2) Wi-Fi
(Hardware Port: Wi-Fi, Device: en0)
"""
        parsed = wwf.parse_service_order(sample)
        self.assertEqual(len(parsed), 3)
        self.assertTrue(parsed[0]["enabled"])
        self.assertEqual(parsed[0]["device"], "en10")
        self.assertFalse(parsed[1]["enabled"])
        self.assertEqual(parsed[2]["name"], "Wi-Fi")

    def test_parse_scutil_dict_skips_nested_routes(self):
        sample = """<dictionary> {
  AdditionalRoutes : <array> {
    0 : <dictionary> {
      DestinationAddress : 198.51.100.10
      SubnetMask : 255.255.255.255
    }
  }
  Addresses : <array> {
    0 : 198.51.100.10
  }
  InterfaceName : en0
  Router : 198.51.100.1
}
"""
        parsed = wwf.parse_scutil_dict(sample)
        self.assertEqual(parsed["InterfaceName"], "en0")
        self.assertEqual(parsed["Router"], "198.51.100.1")
        self.assertEqual(parsed["Addresses"], ["198.51.100.10"])

    def test_compute_reordered_services(self):
        self.assertEqual(wwf.current_order_mode(self.services_wired_first), "wired")
        self.assertEqual(
            wwf.compute_reordered_services(self.services_wired_first, "wifi"),
            ["Wi-Fi", "AX88179A", "USB 10/100/1000 LAN", "Thunderbolt Bridge", "Tailscale"],
        )
        self.assertIsNone(wwf.compute_reordered_services(self.services_wired_first, "wired"))

        self.assertEqual(wwf.current_order_mode(self.services_wifi_first), "wifi")
        self.assertEqual(
            wwf.compute_reordered_services(self.services_wifi_first, "wired"),
            ["AX88179A", "USB 10/100/1000 LAN", "Wi-Fi", "Thunderbolt Bridge", "Tailscale"],
        )

    def test_failover_and_circuit_breaker(self):
        def fake_probe(info, strict_zero_loss=False):
            if info["interface"] == "en10":
                return (False, "网关异常 (0/4)")
            return (True, "健康")

        state = wwf.load_state()
        state["last_primary_interface"] = "en10"
        applied = []
        with mock.patch.object(wwf, "get_service_order", return_value=self.services_wired_first), \
             mock.patch.object(wwf, "get_active_ipv4_by_device", return_value=self.active_both), \
             mock.patch.object(wwf, "get_global_ipv4", return_value={"primary_interface": "en10", "primary_service": "s", "router": "192.0.2.1"}), \
             mock.patch.object(wwf, "probe_interface", side_effect=fake_probe), \
             mock.patch.object(wwf, "apply_service_order", side_effect=lambda o, dry_run=False: (applied.append(o) or True)), \
             mock.patch.object(wwf, "notify_user"), \
             mock.patch.object(wwf, "verify_and_heal_tun_proxy"), \
             mock.patch.object(wwf, "save_state"):
            wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 0)
            self.assertEqual(state["wired_fail_streak"], 1)

            wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0][0], "Wi-Fi")
            self.assertFalse(state["circuit_open"])

            for _ in range(4):
                wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 3)
            self.assertTrue(state["circuit_open"])

    def test_no_switch_when_both_interfaces_down(self):
        state = wwf.load_state()
        state["last_primary_interface"] = "en10"
        applied = []
        with mock.patch.object(wwf, "get_service_order", return_value=self.services_wired_first), \
             mock.patch.object(wwf, "get_active_ipv4_by_device", return_value=self.active_both), \
             mock.patch.object(wwf, "get_global_ipv4", return_value={"primary_interface": "en10", "primary_service": "s", "router": "192.0.2.1"}), \
             mock.patch.object(wwf, "probe_interface", return_value=(False, "全断")), \
             mock.patch.object(wwf, "apply_service_order", side_effect=lambda o, dry_run=False: (applied.append(o) or True)), \
             mock.patch.object(wwf, "notify_user"), \
             mock.patch.object(wwf, "save_state"):
            wwf.step_once(state, dry_run=True)
            wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 0)

    def test_cooldown_and_failback_to_wired(self):
        state = wwf.load_state()
        state["last_primary_interface"] = "en0"
        state["last_failover_ts"] = 1000.0
        applied = []
        with mock.patch.object(wwf, "get_service_order", return_value=self.services_wifi_first), \
             mock.patch.object(wwf, "get_active_ipv4_by_device", return_value=self.active_both), \
             mock.patch.object(wwf, "get_global_ipv4", return_value={"primary_interface": "en0", "primary_service": "s", "router": "198.51.100.1"}), \
             mock.patch.object(wwf, "probe_interface", return_value=(True, "健康")), \
             mock.patch.object(wwf, "apply_service_order", side_effect=lambda o, dry_run=False: (applied.append(o) or True)), \
             mock.patch.object(wwf, "notify_user"), \
             mock.patch.object(wwf, "verify_and_heal_tun_proxy"), \
             mock.patch.object(wwf, "save_state"), \
             mock.patch.object(wwf.time, "time", return_value=1100.0):
            wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 0)

        with mock.patch.object(wwf, "get_service_order", return_value=self.services_wifi_first), \
             mock.patch.object(wwf, "get_active_ipv4_by_device", return_value=self.active_both), \
             mock.patch.object(wwf, "get_global_ipv4", return_value={"primary_interface": "en0", "primary_service": "s", "router": "198.51.100.1"}), \
             mock.patch.object(wwf, "probe_interface", return_value=(True, "健康")), \
             mock.patch.object(wwf, "apply_service_order", side_effect=lambda o, dry_run=False: (applied.append(o) or True)), \
             mock.patch.object(wwf, "notify_user"), \
             mock.patch.object(wwf, "verify_and_heal_tun_proxy"), \
             mock.patch.object(wwf, "save_state"), \
             mock.patch.object(wwf.time, "time", return_value=1300.0):
            for _ in range(11):
                wwf.step_once(state, dry_run=True)
                self.assertEqual(len(applied), 0)
            wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0][0], "AX88179A")

    def test_emergency_switch_back_when_wifi_fails(self):
        def fake_probe(info, strict_zero_loss=False):
            if info["interface"] == "en0":
                return (False, "Wi-Fi 异常")
            return (True, "有线健康")

        state = wwf.load_state()
        state["last_primary_interface"] = "en0"
        state["circuit_open"] = True
        applied = []
        with mock.patch.object(wwf, "get_service_order", return_value=self.services_wifi_first), \
             mock.patch.object(wwf, "get_active_ipv4_by_device", return_value=self.active_both), \
             mock.patch.object(wwf, "get_global_ipv4", return_value={"primary_interface": "en0", "primary_service": "s", "router": "198.51.100.1"}), \
             mock.patch.object(wwf, "probe_interface", side_effect=fake_probe), \
             mock.patch.object(wwf, "apply_service_order", side_effect=lambda o, dry_run=False: (applied.append(o) or True)), \
             mock.patch.object(wwf, "notify_user"), \
             mock.patch.object(wwf, "verify_and_heal_tun_proxy"), \
             mock.patch.object(wwf, "save_state"):
            wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 0)
            wwf.step_once(state, dry_run=True)
            self.assertEqual(len(applied), 1)
            self.assertEqual(applied[0][0], "AX88179A")
            self.assertFalse(state["circuit_open"])

    def test_unplug_clears_circuit_breaker_and_cooldown(self):
        state = wwf.load_state()
        state["circuit_open"] = True
        state["last_failover_ts"] = 900.0
        state["wired_absent_since"] = 1000.0
        with mock.patch.object(wwf, "get_service_order", return_value=self.services_wifi_first), \
             mock.patch.object(wwf, "get_active_ipv4_by_device", return_value={"en0": self.active_both["en0"]}), \
             mock.patch.object(wwf, "get_global_ipv4", return_value={"primary_interface": "en0", "primary_service": "s", "router": "198.51.100.1"}), \
             mock.patch.object(wwf, "save_state"), \
             mock.patch.object(wwf.time, "time", return_value=1035.0):
            wwf.step_once(state, dry_run=True)
            self.assertFalse(state["circuit_open"])
            self.assertEqual(state["last_failover_ts"], 0.0)

    def test_tun_proxy_heal_triggers_only_when_e2e_fails_and_phys_ok(self):
        restarted = []
        state = wwf.load_state()
        with mock.patch.object(wwf, "is_tun_proxy_active", return_value=True), \
             mock.patch.object(wwf, "probe_e2e_via_default_route", return_value=(False, "timeout")), \
             mock.patch.object(wwf, "probe_interface", return_value=(True, "健康")), \
             mock.patch.object(wwf, "restart_tun_app", side_effect=lambda dry_run=False: (restarted.append(True) or True)), \
             mock.patch.object(wwf, "notify_user"), \
             mock.patch.object(wwf.time, "sleep"):
            wwf.verify_and_heal_tun_proxy("en0", self.active_both, state, dry_run=True)
            self.assertEqual(len(restarted), 1)


if __name__ == "__main__":
    unittest.main()
