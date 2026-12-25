"""Unit tests for files/homelab-overlay-check.py (role mac_tweaks, homelab#412).

Run from the repo root (Python 3 standard library only):
    python3 -m unittest discover -s infra/roles/mac_tweaks/tests -v

Commands, clocks and the TCP probe are injected: no test touches the real network or systemd.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "files", "homelab-overlay-check.py")

_loader = importlib.machinery.SourceFileLoader("homelab_overlay_check", SCRIPT)
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
mod = importlib.util.module_from_spec(_spec)
sys.modules[_loader.name] = mod  # dataclasses look the module up
_loader.exec_module(mod)

RESTART = ["systemctl", "restart", "k3s-agent.service"]
WALL = 1798000000


class FakeNode:
    """A MacBook node: answers the script's commands and records restarts."""

    def __init__(self, directory):
        # flannel.1 (vxlan) or flannel-wg (wireguard-native): what the script is told to check.
        self.check_device = "flannel.1"
        self.device_name = "flannel.1"
        self.pod_route = {"dst": "10.42.0.0/24", "gateway": "10.42.0.0"}  # vxlan: one per other node
        self.uptime = 10000.0
        self.device = True
        self.device_up = True
        self.pod_routes = True
        self.nic_up = True
        self.default_route = True
        self.agent = "active"
        self.agent_since = 0.0
        self.system = "running"
        self.api = True
        self.ip_fails = False
        self.show_fails = False
        self.restart_fails = False
        self.restarts = []
        self.probes = []
        self.state = os.path.join(directory, "state.json")
        self.output = os.path.join(directory, "homelab_overlay.prom")
        self.state_at_restart = None
        self.log = ""

    def addresses(self):
        links = [
            {"ifname": "lo", "flags": ["LOOPBACK", "UP"], "addr_info": [{"local": "127.0.0.1"}]},
            {
                "ifname": "enx0",
                "flags": ["BROADCAST", "UP"] if self.nic_up else ["BROADCAST"],
                "addr_info": [{"family": "inet", "local": "192.168.1.16", "prefixlen": 24}],
            },
        ]
        if self.device:
            links.append({"ifname": self.device_name, "flags": ["UP"] if self.device_up else [], "addr_info": []})
        return links

    def routes(self):
        routes = [{"dst": "192.168.1.0/24", "dev": "enx0"}, {"dst": "10.42.5.0/24", "dev": "cni0"}]
        if self.default_route:
            routes.append({"dst": "default", "gateway": "192.168.1.1", "dev": "enx0"})
        if self.device and self.pod_routes:
            routes.append({**self.pod_route, "dev": self.device_name})
        return routes

    def run(self, argv, timeout):
        if argv[0] == "ip":
            if self.ip_fails:
                raise mod.CommandError("ip: exit 2")
            return json.dumps(self.addresses() if "addr" in argv else self.routes())
        if argv == RESTART:
            with open(self.state, encoding="utf-8") as handle:
                self.state_at_restart = json.load(handle)
            self.restarts.append(self.uptime)
            if self.restart_fails:
                raise mod.CommandError("systemctl: timeout")
            return ""
        if argv[:2] == ["systemctl", "show"]:
            if self.show_fails:
                raise mod.CommandError("systemctl: exit 1")
            return "ActiveState={}\nActiveEnterTimestampMonotonic={}\n".format(
                self.agent, int(self.agent_since * 1e6)
            )
        if argv[:2] == ["systemctl", "is-system-running"]:
            return self.system + "\n"
        raise AssertionError("unexpected command {}".format(argv))

    def probe(self, host, port, timeout):
        self.probes.append((host, port))
        return self.api

    def check(self, at=None, heal=True):
        if at is not None:
            self.uptime = float(at)
        config = mod.Config(
            node="mba2",
            device=self.check_device,
            pod_cidr="10.42.0.0/16",
            node_ip="192.168.1.16",
            api_host="192.168.1.61",
            api_port=6443,
            heal=heal,
            down_seconds=180,
            agent_min_active_seconds=300,
            restart_min_interval_seconds=1800,
            restart_max_per_day=3,
            state=self.state,
            output=self.output,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mod.check(config, run=self.run, probe=self.probe, uptime=lambda: self.uptime, wall=lambda: WALL)
        self.log = out.getvalue()
        return code

    def metrics(self):
        with open(self.output, encoding="utf-8") as handle:
            lines = [line for line in handle.read().splitlines() if not line.startswith("#")]
        return {line.split("{")[0]: float(line.rsplit(" ", 1)[1]) for line in lines}

    def metric(self, name):
        return self.metrics()["homelab_overlay_" + name]


class OverlayCheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.node = FakeNode(tmp.name)

    def go_down(self, at=10000):
        self.node.device = False
        self.assertEqual(self.node.check(at), 0)

    def assert_blocked(self, reason, at=10180, heal=True):
        self.assertEqual(self.node.check(at, heal=heal), 0)
        self.assertEqual(self.node.restarts, [])
        with open(self.node.state, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["last_reason"], reason)
        self.assertEqual(self.node.metric("up"), 0)

    def test_01_healthy(self):
        self.assertEqual(self.node.check(), 0)
        self.assertEqual(self.node.metric("up"), 1)
        self.assertEqual(self.node.restarts, [])
        self.assertEqual(self.node.log, "")

    def test_02_restart_after_180_seconds_down(self):
        self.go_down(10000)
        self.node.check(10179)
        self.assertEqual(self.node.restarts, [])
        self.node.check(10180)
        self.assertEqual(self.node.restarts, [10180])
        self.assertIn("<4>overlay down for 180s, restarting k3s-agent (1/3 in 24h)", self.node.log)
        self.assertEqual(self.node.metric("heal_restarts_total"), 1)
        self.node.agent_since = 10181
        self.node.check(10240)
        self.assertEqual(self.node.restarts, [10180])

    def test_03_device_without_pod_routes_is_down(self):
        self.node.pod_routes = False
        self.node.check(10000)
        self.assertEqual(self.node.metric("up"), 0)
        self.node.check(10180)
        self.assertEqual(self.node.restarts, [10180])

    def test_03b_device_not_up_is_down(self):
        self.node.device_up = False
        self.node.check()
        self.assertEqual(self.node.metric("up"), 0)

    def test_04_recovery_resets_the_timer(self):
        self.go_down(10000)
        self.node.device = True
        self.node.check(10120)
        self.assertEqual(self.node.metric("up"), 1)
        self.assertIn("overlay up again", self.node.log)
        self.go_down(10180)
        self.node.check(10359)
        self.assertEqual(self.node.restarts, [])
        self.node.check(10360)
        self.assertEqual(self.node.restarts, [10360])

    def test_05_heal_disabled(self):
        self.node.device = False
        self.node.check(10000, heal=False)
        self.assert_blocked("heal_disabled", heal=False)

    def test_06_agent_inactive_is_never_started(self):
        self.go_down()
        self.node.agent = "inactive"
        self.assert_blocked("agent_inactive")
        # The clock starts again once the agent is back.
        self.node.agent = "active"
        self.node.check(10200)
        self.node.check(10379)
        self.assertEqual(self.node.restarts, [])
        self.node.check(10380)
        self.assertEqual(self.node.restarts, [10380])

    def test_07_system_stopping(self):
        self.go_down()
        self.node.system = "stopping"
        self.assert_blocked("stopping")

    def test_07b_degraded_system_is_healed(self):
        self.go_down()
        self.node.system = "degraded"
        self.node.check(10180)
        self.assertEqual(self.node.restarts, [10180])

    def test_08_agent_young(self):
        self.go_down()
        self.node.agent_since = 9881
        self.assert_blocked("agent_young")
        self.node.check(10181)
        self.assertEqual(self.node.restarts, [10181])

    def test_09_down_short(self):
        self.go_down()
        self.assert_blocked("down_short", at=10060)

    def test_10_underlay_down(self):
        self.go_down()
        for attribute in ("nic_up", "default_route"):
            with self.subTest(attribute=attribute):
                setattr(self.node, attribute, False)
                os.remove(self.node.state)
                self.node.probes.clear()
                self.node.check(10000)
                self.assert_blocked("underlay_down")
                self.assertEqual(self.node.probes, [])
                setattr(self.node, attribute, True)

    def test_11_api_unreachable(self):
        self.go_down()
        self.node.api = False
        self.assert_blocked("api_unreachable")
        self.assertEqual(set(self.node.probes), {("192.168.1.61", 6443)})

    def boot_with_slow_control_plane(self, api_at):
        """All nodes boot at once; the check runs every minute, the API answers from api_at on."""
        self.node.device = False
        self.node.agent_since = 20
        self.node.api = False
        for at in range(120, api_at, 60):
            self.node.check(at)
        self.assertEqual(self.node.restarts, [])
        self.node.api = True

    def test_11b_full_grace_period_after_the_api_is_back(self):
        # 900 = control plane needs 15 minutes; the others come back while the agent is young or
        # shortly before 3 minutes have passed since an earlier check.
        for api_at in (180, 300, 420, 900, 960):
            with self.subTest(api_at=api_at):
                self.node.restarts.clear()
                if os.path.exists(self.node.state):
                    os.remove(self.node.state)
                self.boot_with_slow_control_plane(api_at)
                first_allowed = max(api_at + 180, 20 + 300)
                for at in range(api_at, first_allowed, 60):
                    self.node.check(at)
                self.assertEqual(self.node.restarts, [])
                self.node.check(first_allowed)
                self.assertEqual(self.node.restarts, [first_allowed])

    def test_11c_no_restart_when_the_overlay_follows_the_api(self):
        self.boot_with_slow_control_plane(900)
        self.node.check(900)
        self.node.device = True
        self.node.check(960)
        self.assertIn("overlay up again", self.node.log)
        self.assertEqual(self.node.restarts, [])
        self.assertEqual(self.node.metric("up"), 1)

    def test_11d_full_grace_period_after_the_lan_is_back(self):
        self.go_down(10000)
        self.node.nic_up = False
        self.node.check(10120)
        self.node.nic_up = True
        self.node.check(10180)
        self.node.check(10359)
        self.assertEqual(self.node.restarts, [])
        self.node.check(10360)
        self.assertEqual(self.node.restarts, [10360])

    def test_12_minimum_interval(self):
        self.go_down(10000)
        self.node.check(10180)
        self.node.check(11979)
        self.assertEqual(self.node.restarts, [10180])
        self.assertIn("no restart: min_interval", self.node.log)
        self.node.check(11980)
        self.assertEqual(self.node.restarts, [10180, 11980])

    def test_13_daily_maximum(self):
        self.go_down(10000)
        for at in (10180, 11980, 13780):
            self.node.check(at)
        self.assertEqual(self.node.metric("heal_exhausted"), 0)
        self.node.check(15580)
        self.assertEqual(len(self.node.restarts), 3)
        self.assertIn("no restart: max_per_day", self.node.log)
        self.assertEqual(self.node.metric("heal_exhausted"), 1)
        self.node.check(10180 + 86399)
        self.assertEqual(len(self.node.restarts), 3)
        self.node.check(10180 + 86400)
        self.assertEqual(len(self.node.restarts), 4)
        self.assertEqual(self.node.metric("heal_exhausted"), 0)
        self.assertEqual(self.node.metric("heal_restarts_total"), 4)

    def test_14_restart_is_recorded_before_it_runs(self):
        self.go_down()
        self.node.restart_fails = True
        self.assertEqual(self.node.check(10180), 1)
        self.assertEqual(self.node.state_at_restart["restarts"], [10180])
        self.assertEqual(self.node.metric("heal_restarts_total"), 1)
        self.assertEqual(self.node.metric("up"), 0)
        self.assertIn("restart failed", self.node.log)

    def test_14b_no_restart_when_it_cannot_be_recorded(self):
        self.go_down()
        self.node.state = os.path.join(self.node.state, "not-a-directory")
        self.assertEqual(self.node.check(10000), 1)
        self.assertEqual(self.node.restarts, [])
        self.assertEqual(self.node.metric("up"), 0)

    def test_15_corrupt_state_counts_as_empty(self):
        for text in ("{", "[]", '{"down_since": "x", "restarts": 1}'):
            with self.subTest(text=text):
                self.node.restarts.clear()
                self.node.device = False
                with open(self.node.state, "w", encoding="utf-8") as handle:
                    handle.write(text)
                self.assertEqual(self.node.check(10000), 0)
                self.assertIn("unreadable state", self.node.log)
                self.node.check(10180)
                self.assertEqual(self.node.restarts, [10180])

    def test_16_ip_error_keeps_the_old_file(self):
        self.node.check(10000)
        with open(self.node.output, encoding="utf-8") as handle:
            before = handle.read()
        self.node.ip_fails = True
        self.assertEqual(self.node.check(20000), 1)
        self.assertEqual(self.node.restarts, [])
        with open(self.node.output, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), before)

    def test_16b_systemctl_error_still_writes_metrics(self):
        self.go_down()
        self.node.show_fails = True
        self.assertEqual(self.node.check(10180), 1)
        self.assertEqual(self.node.restarts, [])
        self.assertEqual(self.node.metric("up"), 0)

    def test_17_exact_output(self):
        self.node.check()
        with open(self.node.output, encoding="utf-8") as handle:
            self.assertEqual(
                handle.read(),
                "# HELP homelab_overlay_up 1 = the flannel device is up and has a route to other pods.\n"
                "# TYPE homelab_overlay_up gauge\n"
                'homelab_overlay_up{node="mba2"} 1\n'
                "# HELP homelab_overlay_heal_restarts_total k3s-agent restarts by the self-heal since boot.\n"
                "# TYPE homelab_overlay_heal_restarts_total counter\n"
                'homelab_overlay_heal_restarts_total{node="mba2"} 0\n'
                "# HELP homelab_overlay_heal_exhausted 1 = down, and the daily restart limit is reached.\n"
                "# TYPE homelab_overlay_heal_exhausted gauge\n"
                'homelab_overlay_heal_exhausted{node="mba2"} 0\n'
                "# HELP homelab_overlay_last_run_timestamp_seconds Unix time of the last completed check.\n"
                "# TYPE homelab_overlay_last_run_timestamp_seconds gauge\n"
                'homelab_overlay_last_run_timestamp_seconds{node="mba2"} 1798000000\n',
            )
        self.assertEqual(os.stat(self.node.output).st_mode & 0o777, 0o644)
        self.assertEqual([n for n in os.listdir(os.path.dirname(self.node.output)) if n.endswith(".prom")], ["homelab_overlay.prom"])

    def test_18_skip_reason_is_logged_only_when_it_changes(self):
        self.go_down(10000)
        self.assertIn("no restart: down_short", self.node.log)
        self.node.check(10060)
        self.assertEqual(self.node.log, "")
        self.node.api = False
        self.node.check(10180)
        self.assertIn("no restart: api_unreachable", self.node.log)

    def use_wireguard(self):
        self.node.check_device = self.node.device_name = "flannel-wg"
        self.node.pod_route = {"dst": "10.42.0.0/16", "scope": "link"}  # one route for the whole pod CIDR

    def test_19_wireguard_device_is_up(self):
        self.use_wireguard()
        self.assertEqual(self.node.check(), 0)
        self.assertEqual(self.node.metric("up"), 1)
        self.assertEqual(self.node.restarts, [])

    def test_19b_missing_wireguard_device_is_healed(self):
        self.use_wireguard()
        self.go_down(10000)
        self.node.check(10180)
        self.assertEqual(self.node.metric("up"), 0)
        self.assertEqual(self.node.restarts, [10180])

    def test_19c_device_of_the_other_backend_is_down(self):
        self.node.check_device = "flannel-wg"  # the node still has flannel.1 with its routes
        self.assertEqual(self.node.check(), 0)
        self.assertEqual(self.node.metric("up"), 0)

    def test_19d_unreachable_route_without_the_device_is_down(self):
        self.use_wireguard()
        self.node.device = False
        real = self.node.routes
        # What the k3s units leave in place while flannel-wg is missing: no "dev" in the output.
        self.node.routes = lambda: real() + [{"type": "unreachable", "dst": "10.42.0.0/16", "metric": 9999}]
        self.assertEqual(self.node.check(), 0)
        self.assertEqual(self.node.metric("up"), 0)


if __name__ == "__main__":
    unittest.main()
