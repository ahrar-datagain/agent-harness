"""Harden a freshly generated Syncthing config and add the agent-memory mesh. Run before first start.

usage: st_config.py <config.xml> <devices.json> <self-name> <folder-path>

devices.json lives outside the repository (for example ~/.config/agent-memory/devices.json):
  {"laptop": {"id": "<syncthing device id>", "address": "<tailnet IP>"}, "server-a": {...}}
Each address is that machine's tailnet IP; Syncthing listens only there, on port 22000.
"""

import argparse
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from memory_files import component, directory, regular, revision, write

FOLDER = "agent-memory"
TAILNETS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)


def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate device or field name")
    return data


def devices(path: Path):
    result = {}
    ids = set()
    addresses = set()
    for name, item in json.loads(path.read_bytes(), object_pairs_hook=unique).items():
        component(name)
        device_id = item["id"]
        address = ipaddress.ip_address(item["address"])
        if not any(address in network for network in TAILNETS):
            raise ValueError("use a Tailscale IP for each machine")
        if not re.fullmatch(r"[A-Z2-7]{7}(?:-[A-Z2-7]{7}){7}", device_id):
            raise ValueError("use the full Syncthing device ID")
        if device_id in ids or address in addresses:
            raise ValueError("machine IDs and addresses must be unique")
        ids.add(device_id)
        addresses.add(address)
        result[name] = (
            device_id,
            str(address) if address.version == 4 else f"[{address}]",
        )
    return result


def local_id(config: Path) -> str:
    # Ask the very same Syncthing installation which identity its home uses.
    binary = Path.home() / ".local/bin/syncthing"
    with subprocess.Popen(
        [
            str(binary) if binary.is_file() else "syncthing",
            "device-id",
            f"--home={config.parent}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        try:
            output, _ = child.communicate(timeout=10)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
    if child.returncode:
        raise ValueError("could not read the generated Syncthing identity")
    return output.decode().strip()


def setopt(opts: ET.Element, tag: str, value: str) -> None:
    el = opts.find(tag)
    if el is None:
        el = ET.SubElement(opts, tag)
    el.text = value


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Configure a dedicated, stopped Syncthing instance"
    )
    parser.add_argument("config", type=Path)
    parser.add_argument("devices", type=Path)
    parser.add_argument("machine")
    parser.add_argument("folder", type=Path)
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Check the target before setting GUI credentials.",
    )
    args = parser.parse_args()
    path = args.config.absolute()
    directory(path.parent)
    if path.name != "config.xml" or not regular(path):
        raise ValueError("expected the generated config.xml")
    me = args.machine
    machines = devices(args.devices)
    if me not in machines:
        raise ValueError("unknown machine name")
    my_id, my_ip = machines[me]
    if my_id != local_id(path):
        raise ValueError("selected machine does not match this Syncthing identity")
    folder_path = str(directory(args.folder))
    initial = revision(path)
    root = ET.parse(path).getroot()
    gui, opts = root.find("gui"), root.find("options")
    if root.tag != "configuration" or gui is None or opts is None:
        raise ValueError("expected a Syncthing configuration")
    folders = root.findall("folder")
    existing = {d.get("id"): d for d in root.findall("device")}
    ids = {value[0] for value in machines.values()}
    if (
        len(folders) > 1
        or any(f.get("id") != FOLDER or f.get("path") != folder_path for f in folders)
        or not set(existing) <= ids
        or any(d.get("id") not in ids for f in folders for d in f.findall("device"))
    ):
        raise ValueError(
            "existing folders, paths or peers differ, use a dedicated instance"
        )
    if args.preflight:
        return
    if not gui.findtext("user") or not gui.findtext("password"):
        raise ValueError("set the GUI user and password with syncthing generate first")
    for el in opts.findall("listenAddress"):
        opts.remove(el)
    ET.SubElement(opts, "listenAddress").text = f"tcp://{my_ip}:22000"
    for tag, val in {
        "globalAnnounceEnabled": "false",
        "localAnnounceEnabled": "false",
        "relaysEnabled": "false",
        "natEnabled": "false",
        "urAccepted": "-1",
        "urSeen": "3",
        "crashReportingEnabled": "false",
        "autoUpgradeIntervalH": "0",
        "startBrowser": "false",
        "announceLANAddresses": "false",
    }.items():
        setopt(opts, tag, val)
    for el in opts.findall("globalAnnounceServer"):
        opts.remove(el)
    ET.SubElement(opts, "globalAnnounceServer").text = ""

    setopt(gui, "address", "127.0.0.1:8384")

    for name, (dev_id, ip) in machines.items():
        d = existing.get(dev_id)
        if d is None:
            d = ET.SubElement(root, "device", {"id": dev_id})
        d.set("name", name)
        d.set("compression", "metadata")
        d.set("introducer", "false")
        for a in d.findall("address"):
            d.remove(a)
        ET.SubElement(d, "address").text = (
            "dynamic" if dev_id == my_id else f"tcp://{ip}:22000"
        )
        for tag, val in {"paused": "false", "autoAcceptFolders": "false"}.items():
            el = d.find(tag) if d.find(tag) is not None else ET.SubElement(d, tag)
            el.text = val
    f = root.find(f"folder[@id='{FOLDER}']")
    if f is None:
        f = ET.SubElement(root, "folder")
    f.attrib.update(
        {
            "id": FOLDER,
            "label": FOLDER,
            "path": folder_path,
            "type": "sendreceive",
            "rescanIntervalS": "3600",
            "fsWatcherEnabled": "true",
            "fsWatcherDelayS": "5",
            "autoNormalize": "true",
        }
    )
    for el in list(f):
        if el.tag in ("device", "versioning"):
            f.remove(el)
    for dev_id, _ in machines.values():
        ET.SubElement(f, "device", {"id": dev_id, "introducedBy": ""})
    v = ET.SubElement(f, "versioning", {"type": "staggered"})
    ET.SubElement(v, "param", {"key": "maxAge", "val": "2592000"})
    ET.SubElement(v, "cleanupIntervalS").text = "3600"
    write(path, ET.tostring(root, encoding="utf-8"), expected=initial)
    print(
        f"{me}: listen tcp://{my_ip}:22000, devices={len(machines)}, folder={folder_path}"
    )


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        ET.ParseError,
        subprocess.SubprocessError,
    ) as error:
        sys.exit(
            str(error)
            if isinstance(error, ValueError)
            else "Cannot read the Syncthing configuration or device list."
        )
