"""Generate a private, per-device NVS image. No serial-port access."""

import csv
import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit


def env(path):
    return dict(
        line.split("=", 1)
        for line in Path(path).read_text().splitlines()
        if "=" in line and not line.startswith("#")
    )


def generate(role):
    config = env(".env")
    token = config.get("DEVICE_TOKEN") or env("../server/.env")[role.upper() + "_TOKEN"]
    if not (
        24 <= len(token) <= 128
        and token.isascii()
        and token.isprintable()
        and " " not in token
    ):
        raise ValueError("Invalid device token")
    dev = config.get("DEV_LAN") == "1"
    out = Path("build-" + role)
    header = out / "local.h"
    content = f'#define ROLE_NAME "{role}"\n#define STORY_ENABLED {int(role == "client1")}\n'
    if dev:
        endpoint = config["ENDPOINT"]
        url = urlsplit(endpoint)
        if (
            url.scheme not in ("ws", "wss")
            or not url.hostname
            or url.username is not None
            or url.path != "/device"
            or url.query
            or url.fragment
            or len(endpoint) > 255
        ):
            raise ValueError("Invalid LAN endpoint")
        content += f"#define LAN_ENDPOINT {json.dumps(endpoint)}\n"
    if not header.exists() or header.read_text() != content:
        header.write_text(content)
    rows = io.StringIO()
    writer = csv.writer(rows, lineterminator="\n")
    writer.writerow(["key", "type", "encoding", "value"])
    writer.writerow(["identity", "namespace", "", ""])
    values = {
        "role": role,
        "token": token,
        "setup": hashlib.sha256(("ap:" + token).encode()).hexdigest()[:12],
    }
    if dev:
        for key, n in [
            ("WIFI_SSID", 32),
            ("WIFI_PASSWORD", 63),
            ("WIFI2", 32),
            ("PASS2", 63),
        ]:
            value = config.get(key, "")
            if len(value.encode()) > n:
                raise ValueError("Wi-Fi field too long")
            if value:
                values[key] = value
    for k, v in values.items():
        writer.writerow([k, "data", "string", v])
    source = out / "identity.csv"
    source.write_text(rows.getvalue())
    script = (
        Path(os.environ["IDF_PATH"])
        / "components/nvs_flash/nvs_partition_generator/nvs_partition_gen.py"
    )
    subprocess.run(
        [
            sys.executable,
            str(script),
            "generate",
            str(source),
            str(out / "identity.bin"),
            "0x5000",
        ],
        check=True,
    )


if __name__ == "__main__":
    generate(sys.argv[1])
