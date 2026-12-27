"""Copy the trial key into the root-only NetworkManager profile without printing it."""
import os
from pathlib import Path
import re
import subprocess
import tempfile

folder = Path("/etc/NetworkManager/system-connections")
profile = folder / "PiData-LAN.nmconnection"
template = Path(__file__).with_name("PiData-LAN.template").read_text()
if os.geteuid() != 0 or profile.exists():
    raise SystemExit("Must run as root with no prior PiData-LAN profile.")
password = Path("/run/pidata-lan/passphrase").read_text().strip()
if not re.fullmatch("[a-f0-9]{20}", password) or template.count("psk-flags=0") != 1:
    raise SystemExit("Check the trial password format or profile template.")
settings = template.replace("psk-flags=0", "psk-flags=0\npsk=" + password)
with tempfile.NamedTemporaryFile(mode="w", dir=folder, prefix=".pidata-") as out:
    out.write(settings)
    out.flush()
    os.fsync(out.fileno())
    os.link(out.name, profile)
subprocess.run(["/usr/bin/nmcli", "connection", "load", str(profile)], check=True)
print("Loaded PiData-LAN without changing the active connection.")
