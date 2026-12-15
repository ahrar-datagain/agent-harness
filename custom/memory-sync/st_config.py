"""Harden a freshly generated Syncthing config and add the agent-memory mesh. Run before first start.

usage: st_config.py <config.xml> <devices.json> <self-name> <folder-path>

devices.json lives outside the repository (for example ~/.config/agent-memory/devices.json):
  {"laptop": {"id": "<syncthing device id>", "address": "100.64.0.1"}, "server-a": {...}}
Each address is that machine's tailnet IP; Syncthing listens only there, on port 22000.
"""

import json
import sys
import xml.etree.ElementTree as ET

FOLDER = "agent-memory"


def setopt(opts: ET.Element, tag: str, value: str) -> None:
    el = opts.find(tag)
    if el is None:
        el = ET.SubElement(opts, tag)
    el.text = value


def main() -> None:
    path, devices_json, me, folder_path = sys.argv[1:5]
    with open(devices_json) as fh:
        DEVICES = {n: (d["id"], d["address"]) for n, d in json.load(fh).items()}
    tree = ET.parse(path)
    root = tree.getroot()
    my_id, my_ip = DEVICES[me]

    opts = root.find("options")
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

    gui = root.find("gui")
    gui.find("address").text = "127.0.0.1:8384"

    for f in root.findall("folder"):
        if f.get("id") != FOLDER:
            root.remove(f)
    for d in root.findall("device"):
        if d.get("id") not in {i for i, _ in DEVICES.values()}:
            root.remove(d)
    existing = {d.get("id"): d for d in root.findall("device")}
    for name, (dev_id, ip) in DEVICES.items():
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
    for dev_id, _ in DEVICES.values():
        ET.SubElement(f, "device", {"id": dev_id, "introducedBy": ""})
    v = ET.SubElement(f, "versioning", {"type": "staggered"})
    ET.SubElement(v, "param", {"key": "maxAge", "val": "2592000"})
    ET.SubElement(v, "cleanupIntervalS").text = "3600"
    tree.write(path, encoding="utf-8", xml_declaration=False)
    print(
        f"{me}: listen tcp://{my_ip}:22000, devices={len(DEVICES)}, folder={folder_path}"
    )


if __name__ == "__main__":
    main()
