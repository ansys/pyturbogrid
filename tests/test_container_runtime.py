# Copyright (C) 2023 - 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: MIT

from pathlib import Path, PurePosixPath
import socket
import threading

from ci import container_runtime
from ci.container_runtime import TurboGridContainer
from ci.container_tcp_relay import relay
import pytest


def test_auto_workers_respect_cpu_memory_and_headroom(monkeypatch):
    monkeypatch.setattr(
        container_runtime.os, "sched_getaffinity", lambda _: set(range(248)), raising=False
    )
    monkeypatch.setattr(container_runtime, "available_memory_bytes", lambda: 1024**4)
    assert container_runtime.auto_worker_count(2) == 248
    assert container_runtime.auto_worker_count(4) == 192
    monkeypatch.setattr(container_runtime, "available_memory_bytes", lambda: 16 * 1024**3)
    assert container_runtime.auto_worker_count(4) == 3
    monkeypatch.setattr(container_runtime, "available_memory_bytes", lambda: 2 * 1024**3)
    with pytest.raises(ValueError, match="Insufficient"):
        container_runtime.auto_worker_count(4)


def test_upload_uses_existing_directory_and_non_root_working_copy(monkeypatch, tmp_path):
    container = TurboGridContainer("test-image", "test-license", runtime="wslc")
    source = tmp_path / "input.inf"
    source.write_text("input")
    commands = []
    monkeypatch.setattr(container, "_run", lambda *args: commands.append(args))
    container.copy_to(source, PurePosixPath("rotor37/input.inf"))
    assert commands == [
        ("exec", container.name, "/bin/mkdir", "-p", "/tmp/turbogrid-tests/rotor37"),
        ("cp", str(source), f"{container.name}:/tmp/turbogrid-tests/incoming"),
        (
            "exec",
            container.name,
            "/bin/cp",
            "/tmp/turbogrid-tests/incoming/input.inf",
            "/tmp/turbogrid-tests/rotor37/input.inf",
        ),
    ]
    with pytest.raises(ValueError, match="relative"):
        container.copy_to(source, PurePosixPath("../input.inf"))


def test_runtime_license_file_is_removed_when_start_fails(monkeypatch):
    container = TurboGridContainer("test-image", "test-license")
    env_paths = []

    def fail(*args):
        path = Path(args[args.index("--env-file") + 1])
        env_paths.append(path)
        assert path.read_text().startswith("ANSYSLMD_LICENSE_FILE=test-license\n")
        raise RuntimeError("runtime unavailable")

    monkeypatch.setattr(container, "_run", fail)
    with pytest.raises(RuntimeError, match="runtime unavailable"):
        container.start()
    assert env_paths and not env_paths[0].exists()


def test_relay_preserves_response_after_client_half_close():
    client, relay_client = socket.socketpair()
    relay_engine, engine = socket.socketpair()
    for sock in (client, relay_client, relay_engine, engine):
        sock.settimeout(5)
    worker = threading.Thread(target=relay, args=(relay_client, relay_engine), daemon=True)
    worker.start()
    try:
        client.sendall(b"request")
        client.shutdown(socket.SHUT_WR)
        assert engine.recv(7) == b"request"
        assert engine.recv(1) == b""
        engine.sendall(b"response")
        engine.shutdown(socket.SHUT_WR)
        assert client.recv(8) == b"response"
        assert client.recv(1) == b""
        worker.join(timeout=5)
        assert not worker.is_alive()
    finally:
        for sock in (client, relay_client, relay_engine, engine):
            sock.close()
