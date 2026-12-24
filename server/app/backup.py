"""Export a self-contained database at the source schema revision without altering the source."""

import argparse
import fcntl
import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def export(source: Path, destination: Path):
    source = source.resolve(strict=True)
    with open(str(source) + ".lock", "a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        destination.touch(mode=0o600, exist_ok=False)
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(destination)) as dst,
        ):
            src.backup(dst)
            with dst:
                for table in ("parts", "messages"):
                    for n, ref in dst.execute(
                        f"select id,audio from {table} where typeof(audio)='text'"
                    ):
                        if len(ref) != 64 or not all(
                            x in "abcdef0123456789" for x in ref
                        ):
                            raise ValueError("Invalid audio reference")
                        data = (source.parent / "audio" / ref).read_bytes()
                        if not data or hashlib.sha256(data).hexdigest() != ref:
                            raise ValueError("Audio integrity error")
                        dst.execute(f"update {table} set audio=? where id=?", (data, n))
            if dst.execute("pragma integrity_check").fetchone() != ("ok",):
                raise ValueError("Database integrity error")
            for table in (
                "devices",
                "pairs",
                "calls",
                "stories",
                "turns",
                "messages",
                "parts",
            ):
                check = f"select count(*) from {table}"
                if src.execute(check).fetchone() != dst.execute(check).fetchone():
                    raise ValueError("Row count mismatch")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    export(args.source, args.destination)
    print("Verified offline export")
