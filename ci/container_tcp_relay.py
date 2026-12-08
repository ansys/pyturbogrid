# Copyright (C) 2023 - 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: MIT

"""Forward one host API connection to TurboGrid's internal loopback socket."""

import argparse
from pathlib import Path
import select
import socket
import subprocess
import time


def relay(client: socket.socket, engine: socket.socket) -> None:
    peers = {client: engine, engine: client}
    while peers:
        readable, _, _ = select.select(list(peers), [], [])
        for source in readable:
            data = source.recv(65536)
            if data:
                peers[source].sendall(data)
            else:
                peers[source].shutdown(socket.SHUT_WR)
                del peers[source]


def run(cfxtg: str, timeout: float) -> int:
    process = subprocess.Popen([cfxtg, "-py", "-control-port", "5001"])
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"TurboGrid exited during startup: {process.returncode}")
            # A probe would consume the engine's single client connection.
            rows = Path("/proc/net/tcp").read_text().splitlines()[1:]
            if any(row.split()[1].endswith(":1389") and row.split()[3] == "0A" for row in rows):
                break
            time.sleep(0.1)
        else:
            raise TimeoutError("TurboGrid did not open its internal control socket")
        with socket.socket() as listener:
            listener.bind(("0.0.0.0", 5000))
            listener.listen(1)
            listener.settimeout(timeout)
            Path("ready").write_text("ready")
            client, _ = listener.accept()
            with client, socket.create_connection(("127.0.0.1", 5001), timeout=timeout) as engine:
                engine.settimeout(None)
                relay(client, engine)
        return process.wait(timeout=timeout)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=timeout)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("cfxtg")
    args = parser.parse_args()
    raise SystemExit(run(args.cfxtg, args.timeout))
