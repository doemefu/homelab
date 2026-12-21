#!/usr/bin/env python3
# Managed by Ansible (role mac_tweaks) — do not edit manually.
#
# homelab-overlay-check — pod network check and self-heal for the MacBook nodes (homelab#412).
#
# When the USB Ethernet adapter drops off the bus for a moment, the kernel removes flannel's VXLAN
# device and its routes. flannel (inside k3s-agent, v1.32.13+k3s1) does not recover by itself: the
# node stays Ready, but its pods cannot reach pods on other nodes. Restarting k3s-agent fixes it;
# running containers keep running.
#
# Every run (systemd timer, once a minute):
#   1. up = the device exists, is UP and carries at least one route into the pod CIDR. The routes
#      matter: flannel 0.28.10 recreates the device without them.
#   2. Down long enough and every guard passes -> restart k3s-agent, rate-limited. The restart is
#      recorded before it runs, so a crash cannot turn into a restart loop.
#   3. Write the metrics file. If `ip` fails, nothing is known: exit 1, keep the old file
#      (NodeOverlayCheckStale fires).
#
# It never starts a stopped agent (maintenance), never reboots and never touches pods.
# All durations use the uptime, not the wall clock (the RTC of these nodes is minutes off). The
# state lives in /run, so a reboot resets it on purpose.
#
# Python 3 standard library only.
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

UNIT = "k3s-agent.service"
DAY = 86400
# 4 short commands + the probe + the restart must fit into TimeoutStartSec=150.
COMMAND_TIMEOUT = 3
PROBE_TIMEOUT = 3
RESTART_TIMEOUT = 120

METRICS = (
    ("homelab_overlay_up", "gauge", "1 = the flannel device is up and has a route to other pods."),
    ("homelab_overlay_heal_restarts_total", "counter", "k3s-agent restarts by the self-heal since boot."),
    ("homelab_overlay_heal_exhausted", "gauge", "1 = down, and the daily restart limit is reached."),
    ("homelab_overlay_last_run_timestamp_seconds", "gauge", "Unix time of the last completed check."),
)


class CommandError(Exception):
    """A command failed, timed out or returned something unreadable."""


@dataclass(frozen=True)
class Config:
    node: str
    device: str
    pod_cidr: str
    node_ip: str
    api_host: str
    api_port: int
    heal: bool
    down_seconds: float
    agent_min_active_seconds: float
    restart_min_interval_seconds: float
    restart_max_per_day: int
    state: str
    output: str


Runner = Callable[[Sequence[str], float], str]
Probe = Callable[[str, int, float], bool]


def log(level: int, message: str) -> None:
    """journald reads the <n> prefix as the priority (4 = warning, 6 = info)."""
    print("<{}>{}".format(level, message), flush=True)


# --- network state ---------------------------------------------------------------------------


def ip_json(run: Runner, *arguments: str) -> List[Dict[str, Any]]:
    text = run(["ip", "-j", *arguments], COMMAND_TIMEOUT)
    try:
        items = json.loads(text) if text.strip() else []
    except ValueError as exc:
        raise CommandError("ip {}: no JSON".format(" ".join(arguments))) from exc
    if not isinstance(items, list):
        raise CommandError("ip {}: unexpected JSON".format(" ".join(arguments)))
    return [item for item in items if isinstance(item, dict)]


def in_cidr(destination: str, cidr: ipaddress.IPv4Network) -> bool:
    try:
        return ipaddress.IPv4Network(destination, strict=False).subnet_of(cidr)
    except ValueError:  # "default"
        return False


def overlay_up(config: Config, links: List[Dict[str, Any]], routes: List[Dict[str, Any]]) -> bool:
    cidr = ipaddress.IPv4Network(config.pod_cidr)
    device_up = any(link.get("ifname") == config.device and "UP" in link.get("flags", []) for link in links)
    return device_up and any(
        route.get("dev") == config.device and in_cidr(str(route.get("dst")), cidr) for route in routes
    )


def underlay_up(config: Config, links: List[Dict[str, Any]], routes: List[Dict[str, Any]]) -> bool:
    """The node IP is on an UP interface and there is a default route (k3s picks flannel's NIC from it)."""
    has_address = any(
        "UP" in link.get("flags", [])
        and any(address.get("local") == config.node_ip for address in link.get("addr_info", []))
        for link in links
    )
    return has_address and any(route.get("dst") == "default" for route in routes)


# --- state -----------------------------------------------------------------------------------


def load_state(path: str) -> Dict[str, Any]:
    empty: Dict[str, Any] = {"down_since": None, "restarts": [], "last_reason": None}
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        since = raw["down_since"]
        return {
            "down_since": None if since is None else float(since),
            "restarts": [float(at) for at in raw["restarts"]],
            "last_reason": raw.get("last_reason"),
        }
    except FileNotFoundError:
        return empty
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        log(4, "unreadable state ({}), starting with an empty one".format(type(exc).__name__))
        return empty


def write_atomic(path: str, content: str) -> None:
    """Write a hidden temp file (not *.prom, so node-exporter ignores a leftover), then rename."""
    directory, name = os.path.split(path)
    tmp = os.path.join(directory, "." + name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def save_state(path: str, state: Dict[str, Any]) -> None:
    write_atomic(path, json.dumps(state) + "\n")


# --- decision --------------------------------------------------------------------------------


def agent_status(run: Runner) -> Tuple[bool, float]:
    """Return (active, uptime at which it became active)."""
    text = run(
        ["systemctl", "show", "--property=ActiveState,ActiveEnterTimestampMonotonic", UNIT], COMMAND_TIMEOUT
    )
    values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    try:
        return values["ActiveState"] == "active", int(values["ActiveEnterTimestampMonotonic"]) / 1e6
    except (KeyError, ValueError) as exc:
        raise CommandError("systemctl show {}: unexpected output".format(UNIT)) from exc


def blocking_reason(
    config: Config, state: Dict[str, Any], now: float, underlay: bool, run: Runner, probe: Probe
) -> Optional[str]:
    """Return why the agent must not be restarted now, or None.

    While the agent is stopped, the LAN is down or the API server does not answer, the overlay cannot come
    up, so that time does not count: down_since is cleared, and the agent gets the full down_seconds
    afterwards. These checks come first, so that no other reason hides them (after a power cut the
    control plane can need longer than the MacBooks).
    """
    if not config.heal:
        return "heal_disabled"
    active, active_since = agent_status(run)
    if not active:
        state["down_since"] = None
        return "agent_inactive"
    if run(["systemctl", "is-system-running"], COMMAND_TIMEOUT).strip() == "stopping":
        return "stopping"
    if not underlay:
        state["down_since"] = None
        return "underlay_down"
    if not probe(config.api_host, config.api_port, PROBE_TIMEOUT):
        state["down_since"] = None
        return "api_unreachable"
    if now - active_since < config.agent_min_active_seconds:
        return "agent_young"
    if now - state["down_since"] < config.down_seconds:
        return "down_short"
    restarts = state["restarts"]
    if restarts and now - restarts[-1] < config.restart_min_interval_seconds:
        return "min_interval"
    if sum(now - at < DAY for at in restarts) >= config.restart_max_per_day:
        return "max_per_day"
    return None


def restart_agent(config: Config, state: Dict[str, Any], now: float, run: Runner) -> None:
    state["restarts"].append(now)
    state["last_reason"] = None
    save_state(config.state, state)  # raises before the restart if it cannot be recorded
    log(
        4,
        "overlay down for {:.0f}s, restarting k3s-agent ({}/{} in 24h)".format(
            now - state["down_since"], sum(now - at < DAY for at in state["restarts"]), config.restart_max_per_day
        ),
    )
    try:
        run(["systemctl", "restart", UNIT], RESTART_TIMEOUT)
    except CommandError as exc:
        raise CommandError("restart failed: {}".format(exc)) from exc


def check(config: Config, run: Runner, probe: Probe, uptime: Callable[[], float], wall: Callable[[], float]) -> int:
    try:
        links = ip_json(run, "addr", "show")
        routes = ip_json(run, "-4", "route", "show")
    except CommandError as exc:
        log(3, "cannot read the network state: {}".format(exc))
        return 1

    now = uptime()
    state = load_state(config.state)
    up = overlay_up(config, links, routes)
    reason = None
    code = 0
    try:
        if up:
            if state["down_since"] is not None or state["last_reason"] is not None:
                log(6, "overlay up again")
            state["down_since"] = state["last_reason"] = None
            save_state(config.state, state)
        else:
            if state["down_since"] is None:
                state["down_since"] = now
            down_for = now - state["down_since"]
            reason = blocking_reason(config, state, now, underlay_up(config, links, routes), run, probe)
            if reason is None:
                restart_agent(config, state, now, run)
            else:
                if reason != state["last_reason"]:
                    log(4, "overlay down for {:.0f}s, no restart: {}".format(down_for, reason))
                state["last_reason"] = reason
                save_state(config.state, state)
    except (CommandError, OSError) as exc:
        log(3, "{}: {}".format(type(exc).__name__, exc))
        code = 1

    values = (int(up), len(state["restarts"]), int(reason == "max_per_day"), int(wall()))
    write_atomic(
        config.output,
        "".join(
            '# HELP {0} {2}\n# TYPE {0} {1}\n{0}{{node="{3}"}} {4}\n'.format(name, kind, text, config.node, value)
            for (name, kind, text), value in zip(METRICS, values)
        ),
    )
    return code


# --- real environment ------------------------------------------------------------------------


def run_command(argv: Sequence[str], timeout: float) -> str:
    try:
        result = subprocess.run(
            list(argv), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CommandError("{}: {}".format(argv[0], type(exc).__name__)) from exc
    # is-system-running exits non-zero for every state but "running"; its answer is the output.
    if result.returncode != 0 and "is-system-running" not in argv:
        raise CommandError("{}: exit {}".format(" ".join(argv[:2]), result.returncode))
    return result.stdout


def tcp_probe(host: str, port: int, timeout: float) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def read_uptime() -> float:
    with open("/proc/uptime", encoding="ascii") as handle:
        return float(handle.read().split()[0])


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Pod network check and self-heal (homelab#412)")
    parser.add_argument("--node", required=True, help="value of the node label")
    parser.add_argument("--device", required=True)
    parser.add_argument("--pod-cidr", required=True)
    parser.add_argument("--node-ip", required=True)
    parser.add_argument("--api-host", required=True)
    parser.add_argument("--api-port", type=int, default=6443)
    parser.add_argument("--heal", action="store_true", help="restart k3s-agent (default: metrics only)")
    parser.add_argument("--down-seconds", type=int, required=True)
    parser.add_argument("--agent-min-active-seconds", type=int, required=True)
    parser.add_argument("--restart-min-interval-seconds", type=int, required=True)
    parser.add_argument("--restart-max-per-day", type=int, required=True)
    parser.add_argument("--state", required=True, help="path of the state file")
    parser.add_argument("--output", required=True, help="path of the .prom file")
    config = Config(**vars(parser.parse_args(argv)))
    return check(config, run=run_command, probe=tcp_probe, uptime=read_uptime, wall=time.time)


if __name__ == "__main__":
    sys.exit(main())
