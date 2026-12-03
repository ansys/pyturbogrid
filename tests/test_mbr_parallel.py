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

"""Server-free tests for MBR dispatch barriers, row routing and worker failures."""

import subprocess
import sys
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ansys.turbogrid.core.multi_blade_row.multi_blade_row import multi_blade_row as MBR


@pytest.fixture
def machine():
    mbr = MBR(saas_server=False)
    mbr.tg_worker_instances = {row: SimpleNamespace(pytg=Mock()) for row in ("A", "B", "C")}
    yield mbr
    mbr.quit()


def test_quit_closes_workers_in_parallel_and_is_repeatable(machine):
    barrier = Barrier(3)
    completed = []
    workers = [worker.pytg for worker in machine.tg_worker_instances.values()]

    def quit_worker():
        barrier.wait(timeout=3)
        completed.append(True)

    for worker in workers:
        worker.quit.side_effect = quit_worker

    machine.quit()
    machine.quit()

    for worker in workers:
        worker.quit.assert_called_once_with()
    assert len(completed) == len(workers)


def test_at_exit_closes_workers_and_saas_without_a_thread_pool(tmp_path):
    closed_file = tmp_path / "closed.txt"
    script = """
import sys
from types import SimpleNamespace
from ansys.turbogrid.core.multi_blade_row.multi_blade_row import multi_blade_row

class Client:
    def __init__(self, name):
        self.name = name

    def quit(self):
        with open(sys.argv[1], "a", encoding="utf-8") as f:
            f.write(self.name + "\\n")

machine = multi_blade_row(saas_server=False)
machine.tg_worker_instances = {
    name: SimpleNamespace(pytg=Client(name)) for name in ("A", "B")
}
machine.pyturbogrid_saas = Client("saas")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(closed_file)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert result.stderr == ""
    assert closed_file.read_text(encoding="utf-8").splitlines() == ["A", "B", "saas"]


def test_actions_overlap_across_rows_but_preserve_each_rows_order(machine):
    barriers = {name: Barrier(3) for name in ("loadinlet", "loadoutlet")}
    completed = {row: [] for row in machine.tg_worker_instances}
    actions = {}
    for row, worker in machine.tg_worker_instances.items():

        def perform(action, arguments, row=row):
            barriers[action].wait(timeout=3)
            completed[row].append((action, arguments))

        worker.pytg.perform_action.side_effect = perform
        actions[row] = [("loadinlet", f"in-{row}"), ("loadoutlet", f"out-{row}")]
    machine.perform_br_actions(actions)
    assert completed == actions


def test_read_into_blank_is_parallel_and_preserves_caller_import_flags(machine, monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    barrier = Barrier(3)
    for worker in machine.tg_worker_instances.values():
        worker.pytg.read_tginit.side_effect = lambda **kwargs: barrier.wait(timeout=3)
    machine.read_tginit_into_blank("case.tginit", autoregions=False, secondary=[])
    for row, worker in machine.tg_worker_instances.items():
        worker.pytg.read_tginit.assert_called_once_with(
            path="case.tginit",
            bladerow=row,
            autoregions=False,
            includemesh=False,
            secondary=[],
        )


def test_legacy_read_defaults_are_unchanged(machine):
    machine.read_tginit_into_blank("case.tginit")
    for row, worker in machine.tg_worker_instances.items():
        worker.pytg.read_tginit.assert_called_once_with(
            path="case.tginit",
            bladerow=row,
            autoregions=True,
            includemesh=False,
        )


def test_primary_only_import_is_parallel_and_emits_explicit_empty_selection(machine, monkeypatch):
    monkeypatch.setattr("platform.system", lambda: "Windows")
    barrier = Barrier(3)
    for worker in machine.tg_worker_instances.values():
        worker.pytg.read_tginit.side_effect = lambda **kwargs: barrier.wait(timeout=3)
    machine.read_tginit_into_blank("case.tginit", autoregions=False, include_secondary=False)
    for row, worker in machine.tg_worker_instances.items():
        worker.pytg.read_tginit.assert_called_once_with(
            path="case.tginit",
            bladerow=row,
            autoregions=False,
            includemesh=False,
            secondary=[""],
        )


def test_conflicting_secondary_import_options_fail_before_dispatch(machine):
    with pytest.raises(ValueError, match="Cannot select secondary"):
        machine.read_tginit_into_blank("case.tginit", secondary=["cavity"], include_secondary=False)
    for worker in machine.tg_worker_instances.values():
        worker.pytg.read_tginit.assert_not_called()


def test_parameter_updates_overlap_across_rows_and_remain_ordered(machine):
    barriers = {name: Barrier(3) for name in ("first=1", "second=2")}
    completed = {row: [] for row in machine.tg_worker_instances}
    states = {}
    for row, worker in machine.tg_worker_instances.items():

        def update(object, param_val_pairs, row=row):
            barriers[param_val_pairs].wait(timeout=3)
            completed[row].append((object, param_val_pairs))

        worker.pytg.set_obj_param.side_effect = update
        states[row] = [("/GEOMETRY/INLET", "first=1"), ("/MESH DATA", "second=2")]
    machine.set_br_state(states)
    assert completed == states


@pytest.mark.parametrize(
    "operation", ["params", "actions", "read", "statistics", "boundaries", "disable_lma"]
)
def test_worker_failures_propagate_after_other_dispatched_workers_finish(machine, operation):
    done = Event()
    failing = machine.tg_worker_instances["A"].pytg
    other = machine.tg_worker_instances["B"].pytg
    methods = {
        "params": "set_obj_param",
        "actions": "perform_action",
        "read": "read_tginit",
        "statistics": "query_mesh_statistics",
        "boundaries": "getBoundaryGeometry",
        "disable_lma": "set_obj_param",
    }
    getattr(failing, methods[operation]).side_effect = RuntimeError("synthetic worker error")
    getattr(other, methods[operation]).side_effect = lambda *args, **kwargs: done.set()
    calls = {
        "params": lambda: machine.set_br_state(
            {row: [("/MESH DATA", "x=1")] for row in ("A", "B")}
        ),
        "actions": lambda: machine.perform_br_actions(
            {row: [("loadinlet", "x")] for row in ("A", "B")}
        ),
        "read": lambda: machine.read_tginit_into_blank("case.tginit"),
        "statistics": machine.get_mesh_statistics,
        "boundaries": machine.get_primary_boundary_surface_dict,
        "disable_lma": machine.disable_lma,
    }
    with pytest.raises(RuntimeError, match="synthetic worker error"):
        calls[operation]()
    assert done.is_set()


def test_block_structured_parameterization_is_dispatched_to_every_worker(machine):
    barrier = Barrier(3)
    for worker in machine.tg_worker_instances.values():
        worker.pytg.set_obj_param.side_effect = lambda *args: barrier.wait(timeout=3)
    machine.disable_lma()
    for worker in machine.tg_worker_instances.values():
        worker.pytg.set_obj_param.assert_called_once_with(
            "/GEOMETRY/MACHINE DATA", "Turbo Transform Mesh Type = Block-structured"
        )
        worker.pytg.wait_engine_ready.assert_called_once()


def test_parallel_statistics_and_boundary_queries_return_every_row(machine):
    for operation in ("query_mesh_statistics", "getBoundaryGeometry"):
        barrier = Barrier(3)
        for row, worker in machine.tg_worker_instances.items():

            def query(*args, row=row, **kwargs):
                barrier.wait(timeout=3)
                return {"row": row}

            getattr(worker.pytg, operation).side_effect = query
        result = (
            machine.get_mesh_statistics()
            if operation == "query_mesh_statistics"
            else machine.get_primary_boundary_surface_dict()
        )
        assert result == {row: {"row": row} for row in machine.tg_worker_instances}


def test_unknown_action_rows_fail_before_dispatch(machine):
    with pytest.raises(ValueError, match="Unknown blade rows"):
        machine.perform_br_actions({"missing": [("loadinlet", "x")]})
    for worker in machine.tg_worker_instances.values():
        worker.pytg.perform_action.assert_not_called()
