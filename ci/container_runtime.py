# Copyright (C) 2023 - 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: MIT

"""Private CI runtime, using the same loopback transport as API TurboGrid tests."""

import ctypes
import json
import math
import os
from pathlib import Path, PurePosixPath
import platform
import shlex
import subprocess
import tempfile
import time
import uuid


def available_memory_bytes() -> int:
    if platform.system() == "Windows":

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_uint32),
                ("load", ctypes.c_uint32),
                ("total_physical", ctypes.c_uint64),
                ("available_physical", ctypes.c_uint64),
                ("total_pagefile", ctypes.c_uint64),
                ("available_pagefile", ctypes.c_uint64),
                ("total_virtual", ctypes.c_uint64),
                ("available_virtual", ctypes.c_uint64),
                ("available_extended_virtual", ctypes.c_uint64),
            ]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        query = ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx
        query.argtypes = [ctypes.POINTER(MemoryStatus)]
        query.restype = ctypes.c_int32
        if not query(ctypes.byref(status)):
            raise ctypes.WinError(ctypes.get_last_error())
        return status.available_physical
    if platform.system() == "Linux":
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
        raise RuntimeError("MemAvailable is missing from /proc/meminfo")
    raise RuntimeError("Automatic workers support Windows and Linux; use an explicit -n value")


def auto_worker_count(memory_budget_gib: float) -> int:
    if not math.isfinite(memory_budget_gib) or memory_budget_gib <= 0:
        raise ValueError("Container memory budget must be positive and finite")
    cpus = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else getattr(os, "process_cpu_count", os.cpu_count)()
    )
    if cpus is None or cpus < 1:
        raise RuntimeError("Cannot determine available CPUs; use an explicit -n value")
    available = available_memory_bytes()
    reserve = max(2 * 1024**3, available // 4)
    workers = (available - reserve) // math.ceil(memory_budget_gib * 1024**3)
    if workers < 1:
        raise ValueError("Insufficient available memory for one test container")
    return min(20, cpus, workers)


class TurboGridContainer:
    def __init__(
        self,
        image: str,
        license_server: str,
        runtime: str = "docker",
        logs_dir: Path = Path("container-logs"),
        timeout: float = 120,
    ):
        if runtime not in ("docker", "wslc"):
            raise ValueError(f"Unsupported container runtime: {runtime}")
        if not image or not license_server:
            raise ValueError("Container runs require an image and ANSYSLMD_LICENSE_FILE")
        if any(c in license_server for c in "\r\n"):
            raise ValueError("ANSYSLMD_LICENSE_FILE must be a single line")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Container timeout must be positive and finite")
        self.image = image
        self.license_server = license_server
        self.runtime = runtime
        self.timeout = timeout
        self.name = f"pytg-{uuid.uuid4().hex}"
        self.logs_dir = Path(logs_dir).resolve() / self.name
        self.workdir = PurePosixPath("/tmp/turbogrid-tests")
        self.socket_port = 0
        self.started = False
        self.finished = False

    def _run(self, *args: str) -> str:
        try:
            result = subprocess.run(
                [self.runtime, *args],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.timeout,
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                f"{self.runtime} {args[0]} failed: {error.stderr or error.stdout}"
            ) from error
        if result.stderr:
            print(result.stderr.strip())
        return result.stdout.strip()

    def start(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as env_file:
            env_path = Path(env_file.name)
            env_file.write(f"ANSYSLMD_LICENSE_FILE={self.license_server}\nOMP_NUM_THREADS=1\n")
        try:
            self._run(
                "run",
                "--detach",
                "--name",
                self.name,
                "--label",
                f"pytg-ci-run={os.environ.get('PYTURBOGRID_CI_RUN_ID', self.name)}",
                "--user",
                "1000:1000",
                "--workdir",
                "/tmp",
                "--cpus",
                "1",
                "--publish",
                "127.0.0.1::5000",
                "--env-file",
                str(env_path),
                self.image,
                "/bin/sleep",
                "infinity",
            )
            self.started = True
        finally:
            env_path.unlink()
        info = json.loads(self._run("inspect", self.name))[0]
        ports = info["Ports"] if self.runtime == "wslc" else info["NetworkSettings"]["Ports"]
        binding = ports["5000/tcp"][0]
        if binding["HostIp"] != "127.0.0.1":
            raise RuntimeError("Container control port must be bound to host loopback")
        self.socket_port = int(binding["HostPort"])
        if not 0 < self.socket_port < 65536:
            raise ValueError("Container runtime did not assign a valid host control port")
        self._run("exec", self.name, "/bin/mkdir", "-p", str(self.workdir / "incoming"))
        self._run(
            "exec",
            self.name,
            "/bin/sh",
            "-c",
            f"echo 'Preparing TurboGrid' > {self.workdir}/engine-console.log",
        )
        relay = Path(__file__).with_name("container_tcp_relay.py")
        self._run("cp", str(relay), f"{self.name}:{self.workdir}")
        command = shlex.join(
            [
                "/opt/ansys/v272/commonfiles/CPython/3_13/linx64/Release/python/bin/python3.13",
                "-u",
                str(self.workdir / relay.name),
                "--timeout",
                str(self.timeout),
                "/opt/ansys/v272/TurboGrid/bin/cfxtg",
            ]
        )
        self._run(
            "exec",
            "--workdir",
            str(self.workdir),
            self.name,
            "/bin/sh",
            "-c",
            f'( {command}; code=$?; echo "$code" > engine-exit-code ) '
            "< /dev/null > engine-console.log 2>&1 &",
        )
        self._wait("ready")

    def _wait(self, target: str) -> None:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            state = self._run(
                "exec",
                self.name,
                "/bin/sh",
                "-c",
                f"if [ -f {self.workdir}/engine-exit-code ]; then "
                f"cat {self.workdir}/engine-exit-code; "
                f"elif [ -f {self.workdir}/ready ]; then echo ready; fi",
            )
            if state and state != "ready":
                code = int(state)
                if code != 0 or target == "ready":
                    raise RuntimeError(f"TurboGrid exited with code {code}; see {self.logs_dir}")
                self.finished = True
                return
            if state == "ready" and target == "ready":
                return
            time.sleep(0.2)
        raise TimeoutError(f"Timed out waiting for TurboGrid {target}; see {self.logs_dir}")

    def copy_to(self, local_path: Path, relative_path: PurePosixPath) -> None:
        if relative_path.is_absolute() or ".." in relative_path.parts:
            raise ValueError(f"Input path must be relative to the test workspace: {relative_path}")
        if not local_path.is_file():
            raise FileNotFoundError(local_path)
        destination = self.workdir / relative_path
        incoming = self.workdir / "incoming" / local_path.name
        self._run("exec", self.name, "/bin/mkdir", "-p", str(destination.parent))
        self._run("cp", str(local_path), f"{self.name}:{incoming.parent}")
        self._run("exec", self.name, "/bin/cp", str(incoming), str(destination))

    def wait_for_exit(self) -> None:
        if not self.finished:
            self._wait("finished")

    def close(self) -> None:
        if not self.started:
            return
        try:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            self._run("cp", f"{self.name}:{self.workdir}/engine-console.log", str(self.logs_dir))
        finally:
            try:
                self._run("rm", "--force", self.name)
            finally:
                self.started = False
