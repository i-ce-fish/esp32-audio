"""Describe a role build, refusing to publish per-device credentials."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from provision import env


def sha(data):
    return hashlib.sha256(data).hexdigest()


def manifest(role):
    out = Path("build-" + role)
    app = out / (role + ".bin")
    image = app.read_bytes()
    meta = json.loads((out / "project_description.json").read_text())
    cfg = env(".env")
    if meta["project_name"] != role or len(image) > 0x600000:
        raise ValueError("Unexpected role or partition overflow")
    token = cfg.get("DEVICE_TOKEN") or env("../server/.env")[role.upper() + "_TOKEN"]
    # The shared fallback Wi-Fi is intentionally built in; per-device values are not.
    for value in (token, cfg.get("WIFI_PASSWORD"), cfg.get("PASS2")):
        if value and len(value) >= 8 and value.encode() in image:
            raise ValueError("Credential detected in app image")
    doc = {
        "role": role,
        "version": meta["project_version"],
        "board": "waveshare/esp32-s3-audio-board",
        "upstream": subprocess.check_output(
            ["git", "-C", "upstream", "rev-parse", "HEAD"], text=True
        ).strip(),
        "sha256": sha(image),
        "partition_sha256": sha(
            (out / "partition_table/partition-table.bin").read_bytes()
        ),
        "size": len(image),
        "protocol": 2,
        "minimum_gateway": 2,
        "identity": "nvs-v2",
        "rollback": "previous healthy nvs-v2 slot",
        "dev": cfg.get("DEV_LAN") == "1",
    }
    flash = (out / "flash_args").read_text()
    if "0x9000 " in flash or (out / "identity.bin").stat().st_size != 0x5000:
        raise ValueError("Check NVS partition layout before provisioning")
    # Keep IDF flash_args intact: only the explicit factory variant overwrites NVS.
    (out / "factory_args").write_text(flash.rstrip() + "\n0x9000 identity.bin\n")
    (out / "manifest.json").write_text(json.dumps(doc, indent=2) + "\n")


if __name__ == "__main__":
    manifest(sys.argv[1])
