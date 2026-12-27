#!/usr/bin/python3
"""PiData bench hotspot. With no arguments, validate the plan offline."""
import argparse
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import subprocess
import sys
import time
import uuid

NETWORK = ipaddress.IPv4Network("192.168.50.0/24")
ADDRESS = "192.168.50.1/24"
POOL = "192.168.50.20,192.168.50.99"
NAME = "PiData-Jeep"
NM = "org.freedesktop.NetworkManager"
DNSMASQ = ["/usr/sbin/dnsmasq", "--conf-file=", "--pid-file=", "--port=0", "--bind-interfaces",
           "--interface=wlan0", "--except-interface=lo", "--leasefile-ro",
           f"--dhcp-range={POOL},255.255.255.0,1h", "--dhcp-option=3", "--dhcp-option=6"]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, stdin=None):
    result = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=40)
    require(result.returncode == 0, result.stderr.strip() or f"{args[0]} failed")
    return result.stdout.strip()


def profile(channel, uid):
    return ["type", "wifi", "ifname", "wlan0", "con-name", NAME, "connection.uuid", uid,
            "ssid", "PiData", "autoconnect", "no", "wifi.mode", "ap", "wifi.band", "bg",
            "wifi.channel", str(channel), "wifi.channel-width", "20mhz",
            "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn",
            "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp", "wifi-sec.psk-flags", "2",
            "ipv4.method", "manual", "ipv4.addresses", ADDRESS, "ipv4.never-default", "yes",
            "ipv4.may-fail", "no", "ipv6.method", "disabled"]


def validate(settings):
    keyfile = run("nmcli", "--offline", "connection", "add", *settings)
    run(*DNSMASQ, "--test")
    return keyfile


def check_subnet(routes):
    for route in routes:
        dst = route.get("dst", "default")
        if dst != "default":
            net = ipaddress.ip_network(dst, strict=False)
            require(not net.prefixlen or not net.overlaps(NETWORK),
                    f"Route {dst} conflicts with {NETWORK}. Choose another Jeep subnet.")


def endpoint(field):
    host, port = field.rsplit(":", 1)
    addr = ipaddress.ip_address(host.strip("[]").split("%")[0])
    return str(getattr(addr, "ipv4_mapped", None) or addr), port


def check_sessions(lines, ssh, wired):
    """Require the exact current SSH socket on eth0 or a physical local console."""
    expected = None
    if ssh:
        peer, peer_port, local, port = ssh.split()
        require(local in wired, "Open a new SSH session to the numeric eth0 IPv4 address first.")
        expected = ((local, port), (peer, peer_port))
    found = False
    for line in lines.splitlines():
        fields = line.split()
        if fields[0] == "ESTAB":
            fields = fields[1:]
        local, remote = endpoint(fields[2]), endpoint(fields[3])
        if local[1] == "22" or "sshd" in line or (expected and local[1] == expected[0][1]):
            require(local[0] in wired, "An SSH session still uses a non-Ethernet address. "
                    "Confirm wired SSH works, then exit the Wi-Fi SSH session before starting.")
            found |= (local, remote) == expected
    require(not expected or found, "Could not confirm the active Ethernet SSH socket.")


def check_access(ssh):
    devices = json.loads(run("ip", "-j", "addr", "show", "dev", "eth0"))
    wired = {entry["local"] for entry in devices[0]["addr_info"]}
    if ssh:
        require(Path("/sys/class/net/eth0/carrier").read_text().strip() == "1",
                "Ethernet has no carrier.")
        peer, _, local, _ = ssh.split()
        require(local in wired and ipaddress.ip_address(local).version == 4,
                f"Use SSH to the wired IPv4 address. Ethernet addresses: {sorted(wired)}")
        require(peer not in wired, "This SSH connection originates on PiData. "
                "Connect from a separate computer directly to the Ethernet IP.")
        require(ipaddress.ip_address(peer) not in NETWORK, "SSH peer overlaps the Jeep LAN.")
        route = json.loads(run("ip", "-j", "-4", "route", "get", peer, "from", local))
        require(route and route[0].get("dev") == "eth0", "SSH return route does not use eth0.")
        print(f"SSH return route to {peer} from {local} uses eth0.", flush=True)
    else:
        require(re.fullmatch(r"/dev/tty[0-9]+", os.environ.get("SUDO_TTY") or os.ttyname(0)),
                'Use a local text console or supply "$SSH_CONNECTION" from wired SSH.')
    check_sessions(run("ss", "-Htnp", "state", "established"), ssh, wired)


def forwarding_off():
    for name in ("all", "wlan0"):
        require(Path(f"/proc/sys/net/ipv4/conf/{name}/forwarding").read_text().strip() == "0",
                "IPv4 forwarding enabled. Refusing to route Jeep traffic.")


def preflight(ssh):
    check_access(ssh)
    forwarding_off()
    check_subnet(json.loads(run("ip", "-j", "-4", "route", "show", "table", "all")))
    require(run("nmcli", "-g", "WIFI-PROPERTIES.AP", "device", "show", "wlan0") == "yes",
            "NetworkManager does not report AP support on wlan0.")
    require(NAME not in run("nmcli", "-g", "NAME", "connection", "show").splitlines(),
            f"Profile {NAME} already exists. Inspect it first.")
    require(not run("ss", "-Huln", "sport", "=", ":67"), "UDP 67 is already occupied.")
    require("type managed" in run("iw", "dev", "wlan0", "info"),
            "wlan0 is not in station mode.")
    print("Wired SSH or local console verified. No subnet or DHCP conflict detected.", flush=True)


def check_ap(uid):
    require(run("nmcli", "-g", "GENERAL.CON-UUID", "device", "show", "wlan0") == uid,
            "Jeep profile is no longer active.")
    require(ADDRESS in run("nmcli", "-g", "IP4.ADDRESS", "device", "show", "wlan0").splitlines(),
            "Missing Jeep LAN address.")
    forwarding_off()


def trial_password():
    directory = Path("/run/pidata-lan")
    require(os.environ.get("RUNTIME_DIRECTORY") == str(directory) and
            directory.stat().st_uid == 0 and directory.stat().st_mode & 0o077 == 0,
            "A private systemd runtime directory is required.")
    password = secrets.token_hex(10)
    with (directory / "passphrase").open("x") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(password + "\n")
    return password


def verify_trial(radio):
    require("type AP" in radio and "ssid PiData" in radio, "PiData AP mode was not confirmed.")
    require(run("ss", "-Huln", "sport", "=", ":67"), "DHCP is not listening.")
    routes = json.loads(run("ip", "-j", "-4", "route", "show", "default"))
    require(routes and routes[0].get("dev") == "eth0", "Ethernet default route lost.")


def start(ssh, settings, uid, transient=False):
    import dbus
    preflight(ssh)
    if transient:
        password = trial_password()
    else:
        password = getpass.getpass("New PiData Wi-Fi passphrase (12–63 printable ASCII characters): ")
        require(re.fullmatch(r"[!-~][ -~]{10,61}[!-~]", password), "Invalid length, characters or outer spaces.")
        require(password == getpass.getpass("Repeat passphrase: "), "Passphrases differ.")
    manager = dbus.Interface(dbus.SystemBus().get_object(NM, "/org/freedesktop/NetworkManager"), NM)
    device = manager.GetDeviceByIpIface("wlan0")
    preflight(ssh)
    prior = run("nmcli", "-g", "GENERAL.CON-UUID", "device", "show", "wlan0")
    checkpoint = manager.CheckpointCreate([device], 180, 0)
    dhcp = None
    try:
        run("nmcli", "connection", "add", "save", "no", *settings)
        run("nmcli", "--wait", "30", "connection", "up", "uuid", uid, "ifname", "wlan0",
            "passwd-file", "/dev/stdin", stdin=f"802-11-wireless-security.psk:{password}\n")
        del password
        check_ap(uid)
        dhcp = subprocess.Popen([*DNSMASQ, "--keep-in-foreground", "--log-dhcp"])
        time.sleep(1)
        require(dhcp.poll() is None, "DHCP server failed to start.")
        check_access(ssh)
        radio = run("iw", "dev", "wlan0", "info")
        print(radio, flush=True)
        if transient:
            verify_trial(radio)
            time.sleep(5)
            verify_trial(run("iw", "dev", "wlan0", "info"))
        else:
            print("Join PiData from a second device. Verify a .20–.99 lease and ping 192.168.50.1.")
            print("Type KEEP within 90 seconds to continue this bench session. Otherwise Wi-Fi rolls back.",
                  flush=True)
            require(select.select([sys.stdin], [], [], 90)[0] and input().strip() == "KEEP",
                    "Test cancelled or timed out.")
        check_access(ssh)
        check_ap(uid)
        require(dhcp.poll() is None, "DHCP stopped.")
        manager.CheckpointDestroy(checkpoint)
        checkpoint = None
        if transient:
            print("PiData running. Stop pidata-lan.service to restore Wi-Fi.", flush=True)
        else:
            print("PiData running. Leave this terminal open. Ctrl+C restores the previous Wi-Fi profile.",
              flush=True)
        while dhcp.poll() is None:
            time.sleep(3)
            check_ap(uid)
        raise RuntimeError("DHCP stopped.")
    finally:
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)
        if dhcp is not None and dhcp.poll() is None:
            dhcp.terminate()
            try:
                dhcp.wait(timeout=4)
            except subprocess.TimeoutExpired:
                dhcp.kill()
                dhcp.wait()
        if checkpoint is not None:
            try:
                print("Checkpoint rollback", dict(manager.CheckpointRollback(checkpoint)))
            except dbus.DBusException as exc:
                print("Check Wi-Fi state. Checkpoint may have expired.", exc, file=sys.stderr)
        if uid in run("nmcli", "-g", "UUID", "connection", "show").splitlines():
            run("nmcli", "connection", "delete", "uuid", uid)
        if prior and prior != "--" and prior != run("nmcli", "-g", "GENERAL.CON-UUID", "dev", "show", "wlan0"):
            run("nmcli", "--wait", "30", "connection", "up", "uuid", prior, "ifname", "wlan0")


def interrupt(*_):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "check", "start"), nargs="?", default="plan")
    parser.add_argument("ssh", nargs="?", default="")
    parser.add_argument("--channel", choices=(1, 6, 11), default=1, type=int)
    parser.add_argument("--transient", action="store_true",
                        help="Run a temporary systemd trial with automatic host checks and a generated key")
    args = parser.parse_args()
    os.environ["LC_ALL"] = "C"
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    uid = str(uuid.uuid4())
    settings = profile(args.channel, uid)
    keyfile = validate(settings)
    if args.action == "plan":
        print(keyfile)
        print("DHCP validated:", *DNSMASQ)
        return
    require(os.geteuid() == 0, "Run with sudo.")
    if args.transient:
        require(args.action == "start" and args.ssh, "Transient trial requires a wired SSH session.")
    else:
        require(sys.stdin.isatty(), "Run from a Pi terminal.")
    if args.action == "check":
        preflight(args.ssh)
        return
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, interrupt)
    start(args.ssh, settings, uid, args.transient)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired, EOFError) as err:
        sys.exit(f"Stopped: {err}")
