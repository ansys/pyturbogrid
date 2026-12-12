# Copyright (C) 2023 - 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
#
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

import os
from pathlib import Path, PurePosixPath

from ansys.turbogrid.api import pyturbogrid_core
from ci.container_runtime import TurboGridContainer, auto_worker_count
import pytest

from ansys.turbogrid.core.launcher.launcher import launch_turbogrid


def pytest_addoption(parser):
    parser.addoption("--execution_mode", choices=("DIRECT", "CONTAINERIZED"), default="DIRECT")
    parser.addoption("--container_runtime", choices=("docker", "wslc"), default="docker")
    parser.addoption("--image_name")
    parser.addoption("--container_timeout", type=float, default=120)
    parser.addoption("--container_memory_budget", type=float, default=2)
    parser.addoption("--container_logs_dir", type=Path, default=Path("container-logs"))
    parser.addoption("--local_cfxtg_path")
    parser.addoption(
        "--client_log_level",
        default="INFO",
        choices=("CRITICAL", "ERROR", "WARNING", "INFO", "NETWORK_DEBUG", "DEBUG"),
    )
    parser.addoption("--tg_kw_args", default="{}")


def pytest_configure(config):
    if config.getoption("execution_mode") == "CONTAINERIZED":
        if not config.getoption("image_name") or not os.environ.get("ANSYSLMD_LICENSE_FILE"):
            raise pytest.UsageError(
                "Container tests require --image_name and ANSYSLMD_LICENSE_FILE"
            )
        config.option.container_logs_dir = config.getoption("container_logs_dir").resolve()


def pytest_collection_modifyitems(config, items):
    if config.getoption("execution_mode") == "CONTAINERIZED":
        for item in items:
            if item.get_closest_marker("cad"):
                item.add_marker(
                    pytest.mark.skip(
                        reason="CAD/multi-blade-row tests require a standalone installation"
                    )
                )


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config):
    if config.getoption("execution_mode") == "CONTAINERIZED":
        try:
            return auto_worker_count(config.getoption("container_memory_budget"))
        except (ValueError, RuntimeError, OSError) as error:
            raise pytest.UsageError(str(error)) from error
    return None


@pytest.fixture(scope="session", autouse=True)
def container_worker_workspace(pytestconfig, tmp_path_factory):
    if pytestconfig.getoption("execution_mode") != "CONTAINERIZED":
        yield
        return
    previous = Path.cwd()
    os.chdir(tmp_path_factory.mktemp("pyturbogrid-client"))
    try:
        yield
    finally:
        os.chdir(previous)


@pytest.fixture
def tg_container(pytestconfig):
    if pytestconfig.getoption("execution_mode") != "CONTAINERIZED":
        yield None
        return
    container = TurboGridContainer(
        image=pytestconfig.getoption("image_name"),
        license_server=os.environ["ANSYSLMD_LICENSE_FILE"],
        runtime=pytestconfig.getoption("container_runtime"),
        timeout=pytestconfig.getoption("container_timeout"),
        logs_dir=pytestconfig.getoption("container_logs_dir"),
    )
    try:
        container.start()
        yield container
    finally:
        container.close()


@pytest.fixture
def turbogrid_session(pytestconfig, request, tg_container):
    kwargs = {
        "log_level": pyturbogrid_core.PyTurboGrid.TurboGridLogLevel[
            pytestconfig.getoption("client_log_level")
        ],
        "log_filename_suffix": request.node.name,
    }
    if tg_container is not None:
        client = launch_turbogrid(
            turbogrid_path="",
            port=tg_container.socket_port,
            turbogrid_location_type=(
                pyturbogrid_core.PyTurboGrid.TurboGridLocationType.TURBOGRID_RUNNING_CONTAINER
            ),
            **kwargs,
        )
        client.block_each_message = True
    else:
        local_root = os.getenv("PYTURBOGRID_TURBOGRID_LOCAL_ROOT")
        client = launch_turbogrid(
            turbogrid_path=pytestconfig.getoption("local_cfxtg_path"),
            additional_args_str="-debug" if os.getenv("PYTURBOGRID_DEBUG") == "1" else None,
            additional_kw_args={"local-root": local_root} if local_root else None,
            **kwargs,
        )
    try:
        yield client
    finally:
        client.quit()
        if tg_container is not None:
            tg_container.wait_for_exit()


@pytest.fixture
def meshed_turbogrid(turbogrid_session, tg_container):
    source = Path(__file__).parent / "rotor37"
    if tg_container is not None:
        for name in (
            "Rotor37State.tst",
            "BladeGen.inf",
            "hub.curve",
            "shroud.curve",
            "profile.curve",
        ):
            tg_container.copy_to(source / name, PurePosixPath("rotor37") / name)
        source = tg_container.workdir / "rotor37"
    turbogrid_session.read_state(filename=str(source / "Rotor37State.tst"))
    turbogrid_session.unsuspend(object="/TOPOLOGY SET")
    return turbogrid_session
