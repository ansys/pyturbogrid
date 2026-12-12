# Copyright (C) 2023 - 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: MIT

"""Build documentation with non-CAD examples connected to private CI containers."""

import atexit
from contextlib import ExitStack
from functools import wraps
import os
from pathlib import Path, PurePosixPath
import shutil
import tempfile
from unittest.mock import patch

from ansys.turbogrid.api.pyturbogrid_core import PyTurboGrid
from ci.container_runtime import TurboGridContainer

from ansys.turbogrid.core.launcher import launcher


def setup_container_examples(app) -> None:
    root = Path(__file__).resolve().parents[1]
    license_server = os.environ.get("ANSYSLMD_LICENSE_FILE", "")
    if not license_server:
        raise RuntimeError("ANSYSLMD_LICENSE_FILE is required for container documentation")
    stack = ExitStack()
    atexit.register(stack.close)
    app.connect("build-finished", lambda app, error: stack.close())
    try:
        install = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "TurboGrid"
        examples = install / "examples" / "rotor37"
        shutil.copytree(root / "tests" / "rotor37", examples)

        @wraps(launcher.launch_turbogrid)
        def launch():
            container = TurboGridContainer(
                image=os.environ["PYTURBOGRID_DOC_IMAGE"],
                license_server=license_server,
                runtime=os.environ.get("PYTURBOGRID_DOC_RUNTIME", "docker"),
                logs_dir=Path(os.environ.get("PYTURBOGRID_DOC_LOGS", root / "container-logs")),
            )
            stack.callback(container.close)
            container.start()
            for path in examples.iterdir():
                if path.is_file():
                    container.copy_to(path, PurePosixPath("rotor37") / path.name)
            client = launcher_original(
                turbogrid_path="",
                port=container.socket_port,
                turbogrid_location_type=PyTurboGrid.TurboGridLocationType.TURBOGRID_RUNNING_CONTAINER,
            )
            stack.callback(client.quit)
            client.block_each_message = True
            original_read_inf = client.read_inf

            def read_inf(filename):
                if Path(filename).resolve() != (examples / "BladeGen.inf").resolve():
                    raise ValueError(f"Unexpected documentation input: {filename}")
                return original_read_inf(str(container.workdir / "rotor37" / "BladeGen.inf"))

            client.read_inf = read_inf
            return client

        launcher_original = launcher.launch_turbogrid
        stack.enter_context(patch.object(launcher, "launch_turbogrid", launch))

        @wraps(launcher.get_turbogrid_exe_path)
        def executable():
            return install / "bin" / "cfxtg"

        stack.enter_context(patch.object(launcher, "get_turbogrid_exe_path", executable))
    except BaseException:
        stack.close()
        raise
