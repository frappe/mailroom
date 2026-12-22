"""Runs the pinned Ansible for real, against this machine, through the code Server Jobs use."""

import os
import shutil
import sys
import tempfile
import time
from unittest.mock import Mock, patch

import frappe
from frappe.tests import IntegrationTestCase

from mailroom.mail_service.tests.fixtures import configure_settings, make_cluster, make_node
from mailroom.mailroom.doctype.server_job.server_job import create_server_job
from mailroom.provisioning.ansible import ping, run_ansible

INVENTORY_LINE = "mailroom.provisioning.ansible.inventory_line"
PLAYBOOK = """\
- name: Smoke
  hosts: all
  gather_facts: false
  tasks:
    - name: Say pong
      command: echo pong
"""
SLOW_PLAYBOOK = """\
- hosts: all
  gather_facts: false
  tasks:
    - name: Wait
      command: sleep 2
    - name: After
      command: echo done
"""


class TestPinnedAnsible(IntegrationTestCase):
    # The other tests fake ansible-runner. The pinned ansible-core does not list this Python for the
    # machine it runs on, so these run it: a break on the bench's side must not wait for production.

    def setUp(self) -> None:
        frappe.flags.do_not_enqueue = True
        configure_settings()
        self.node = make_node(make_cluster())
        self.enterContext(patch(INVENTORY_LINE, local_inventory_line(sys.executable)))

    def tearDown(self) -> None:
        frappe.flags.do_not_enqueue = False

    def test_ad_hoc_ping_runs(self) -> None:
        self.assertEqual(ping(self.node.ssh_target()), (True, ""))

    def test_runs_without_a_pseudo_terminal_or_a_writable_home(self) -> None:
        # Pilot's sandbox: PrivateDevices leaves no pty to open, and the home is read-only.
        with (
            tempfile.TemporaryDirectory() as remote_tmp,
            patch(INVENTORY_LINE, local_inventory_line(sys.executable, f"ansible_remote_tmp={remote_tmp}")),
            patch("pty.fork", side_effect=OSError("out of pty devices")),
            patch.dict(os.environ, {"HOME": "/proc/no-home"}),
        ):
            self.assertEqual(ping(self.node.ssh_target()), (True, ""))

    def test_events_arrive_while_ansible_runs(self) -> None:
        started = {}

        def handle_event(event: dict) -> bool:
            if event["event"] == "playbook_on_task_start":
                started[event["event_data"]["task"]] = time.monotonic()
            return True

        with tempfile.TemporaryDirectory() as directory:
            playbook = os.path.join(directory, "slow.yml")
            with open(playbook, "w") as f:
                f.write(SLOW_PLAYBOOK)
            runner = run_ansible(
                private_data_dir=directory,
                playbook=playbook,
                inventory=local_inventory_line(sys.executable)("target"),
                event_handler=handle_event,
            )
        self.assertEqual(runner.rc, 0)
        self.assertGreater(started["After"] - started["Wait"], 1.5)

    def test_a_failing_event_handler_stops_ansible(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            playbook = os.path.join(directory, "slow.yml")
            with open(playbook, "w") as f:
                f.write(SLOW_PLAYBOOK.replace("sleep 2", "sleep 60"))
            begun = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "stop"):
                run_ansible(
                    private_data_dir=directory,
                    playbook=playbook,
                    inventory=local_inventory_line(sys.executable)("target"),
                    event_handler=Mock(side_effect=RuntimeError("stop")),
                )
        self.assertLess(time.monotonic() - begun, 30)

    def test_a_python_3_8_node_is_still_managed(self) -> None:
        # Ubuntu 20.04's Python, and the reason Ansible is held back: ansible-core 2.20+ refuses it.
        python = shutil.which("python3.8")
        if not python:
            if os.environ.get("CI"):
                self.fail("CI must provide a python3.8 for this check")
            self.skipTest("needs a python3.8 on PATH")

        with patch(INVENTORY_LINE, local_inventory_line(python)):
            self.assertEqual(ping(self.node.ssh_target()), (True, ""))

    def test_playbook_runs_and_reports_its_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as playbooks:
            with open(os.path.join(playbooks, "smoke.yml"), "w") as f:
                f.write(PLAYBOOK)
            with patch("mailroom.provisioning.ansible.PLAYBOOKS_DIR", playbooks):
                job = create_server_job(self.node, "smoke.yml", title="Smoke")

        job.reload()
        self.assertEqual((job.status, job.ok, job.failures, job.unreachable), ("Success", 1, 0, 0))
        self.assertEqual(
            [(task.task, task.status, task.stdout) for task in job.tasks], [("Say pong", "Success", "pong")]
        )


def local_inventory_line(python: str, variables: str = ""):
    """An inventory_line that swaps SSH for a local connection run by `python`: no server is needed."""

    def inventory_line(alias: str, *args) -> str:
        return f"{alias} ansible_connection=local ansible_python_interpreter={python} {variables}"

    return inventory_line
