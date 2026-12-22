"""Runs Ansible playbooks for Server Jobs through ansible-runner, tracking progress per task."""

import codecs
import json
import os
import shutil
import signal
import subprocess
import sysconfig
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import frappe
import yaml
from ansible_runner.interface import init_runner
from ansible_runner.runner import Runner
from ansible_runner.utils import OutputEventFilter
from frappe import _
from frappe.utils import now, time_diff_in_seconds

from mailroom.provisioning.ssh import (
    SSHTarget,
    inventory_line,
    known_hosts_file,
    private_key_file,
    scratch_dir,
)
from mailroom.utils import mask_secrets, reconnect_on_failure, secret_spellings

if TYPE_CHECKING:
    from mailroom.mailroom.doctype.server_job.server_job import ServerJob

PLAYBOOKS_DIR = os.path.join(os.path.dirname(__file__), "playbooks")
FINAL_TASK_STATUSES = ("Success", "Failed", "Unreachable", "Skipped")
# ansible-runner finds `ansible` on PATH. The bench's own, pinned in pyproject.toml, goes first: the
# host's can be years older (Ubuntu 22.04 ships 2.10, which crashes under ansible-runner's callback).
RUNNER_ENV = {
    "ANSIBLE_HOST_KEY_CHECKING": "True",
    "ANSIBLE_RETRY_FILES_ENABLED": "False",
    "PATH": os.pathsep.join([sysconfig.get_path("scripts"), os.environ.get("PATH", os.defpath)]),
}


def playbook_path(playbook: str) -> str:
    path = os.path.join(PLAYBOOKS_DIR, playbook)
    if not os.path.isfile(path) or os.path.dirname(os.path.abspath(path)) != os.path.abspath(PLAYBOOKS_DIR):
        frappe.throw(_("Playbook {0} does not exist.").format(playbook))
    return path


def playbook_task_names(playbook: str) -> list[str]:
    """Task names in play order, following import_playbook and flattening blocks."""

    with open(playbook_path(playbook)) as f:
        plays = yaml.safe_load(f) or []

    names: list[str] = []
    for play in plays:
        if "import_playbook" in play:
            names.extend(playbook_task_names(play["import_playbook"]))
            continue
        names.extend(_task_names(play.get("tasks") or []))
    return names


def _task_names(tasks: list[dict]) -> list[str]:
    names = []
    for task in tasks:
        if "block" in task:
            names.extend(_task_names(task["block"]))
            names.extend(_task_names(task.get("rescue") or []))
            names.extend(_task_names(task.get("always") or []))
        elif task.get("name"):
            names.append(task["name"])
    return names


@dataclass
class RunOutcome:
    status: str
    stats: dict = field(default_factory=dict)
    error_log: str | None = None


@contextmanager
def private_data_dir() -> Iterator[str]:
    """ansible-runner writes extravars (our secrets) into its data dir; it must not outlive the run."""

    path = tempfile.mkdtemp(prefix="mailroom-run-", dir=scratch_dir())
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def run_ansible(private_data_dir: str, **settings: Any) -> Runner:
    """ansible_runner.run for a sandboxed service (Pilot's), with events delivered as they happen.

    Such a service has a read-only home and, under systemd's PrivateDevices, no pseudo-terminals, which
    ansible-runner starts Ansible on. Its own subprocess mode delivers the events only after the run.
    """

    # Not in the data dir: a site's path is too long for ssh's control sockets (108 bytes).
    with tempfile.TemporaryDirectory(prefix="mailroom-") as control_path_dir:
        runner = init_runner(
            private_data_dir=private_data_dir,
            envvars={
                **RUNNER_ENV,
                "ANSIBLE_HOME": os.path.join(private_data_dir, "home"),
                "ANSIBLE_SSH_CONTROL_PATH_DIR": control_path_dir,
            },
            quiet=True,
            # Without one, init_runner replaces this process's SIGTERM and SIGINT handlers.
            cancel_callback=lambda: False,
            **settings,
        )
        _run_over_pipes(runner)
    return runner


def _run_over_pipes(runner: Runner) -> None:
    config = runner.config
    os.makedirs(os.path.join(config.artifact_dir, "job_events"), mode=0o700, exist_ok=True)
    with (
        open(os.path.join(config.artifact_dir, "stdout"), "w", encoding="utf-8") as stdout,
        open(os.path.join(config.artifact_dir, "stderr"), "wb") as stderr,
        subprocess.Popen(
            config.command,
            cwd=config.cwd,
            env=config.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            start_new_session=True,  # no terminal for ssh to prompt on, and one group to kill
        ) as process,
    ):
        output = OutputEventFilter(stdout, runner.event_callback, suppress_ansible_output=True)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while chunk := process.stdout.read1():
                output.write(decoder.decode(chunk))
            output.close()
            runner.rc = process.wait()
        except BaseException:  # a job timeout, say: Ansible must not carry on unattended
            os.killpg(process.pid, signal.SIGKILL)
            raise
    runner.status = "successful" if runner.rc == 0 else "failed"


def ping(target: SSHTarget) -> tuple[bool, str]:
    """Checks SSH access with Ansible's ping module (no playbook needed)."""

    with (
        private_key_file(target.private_key) as key_path,
        known_hosts_file(target) as known_hosts,
        private_data_dir() as data_dir,
    ):
        runner = run_ansible(
            private_data_dir=data_dir,
            module="ping",
            host_pattern="all",
            inventory=inventory_line("target", target, key_path, known_hosts),
        )
        ok = runner.rc == 0 and runner.status == "successful"
        detail = "" if ok else _runner_detail(runner)  # the artifacts vanish with the directory
    return ok, detail


class PlaybookRun:
    """One execution of a Server Job's playbook; events update the job's task rows."""

    def __init__(self, job: ServerJob, variables: dict[str, Any]) -> None:
        self.job = job
        # Literal secrets the playbook may echo (a CLI error quoting the plan, say); masked
        # before anything is stored.
        self.secrets = secret_spellings(variables.pop("__secret_values__", []))
        self.variables = variables
        self.tasks = {row.task: row.name for row in job.tasks}
        self.total = len(job.tasks)
        self.done = 0

    def run(self) -> RunOutcome:
        server = self.job.get_server()
        target = server.ssh_target()
        alias = server.name
        stats: dict = {}
        with (
            private_key_file(target.private_key) as key_path,
            known_hosts_file(target) as known_hosts,
            private_data_dir() as data_dir,
        ):
            runner = run_ansible(
                private_data_dir=data_dir,
                playbook=playbook_path(self.job.playbook),
                inventory=inventory_line(alias, target, key_path, known_hosts),
                extravars=self.variables,
                event_handler=self.handle_event,
            )
            for event in getattr(runner, "events", []) or []:
                if event.get("event") == "playbook_on_stats":
                    stats = _host_stats(event.get("event_data") or {}, alias)
            succeeded = runner.rc == 0 and not stats.get("failures") and not stats.get("unreachable")
            detail = None if succeeded else self.mask(_runner_detail(runner))

        if not succeeded:
            self._fail_pending_tasks()
        return RunOutcome(status="Success" if succeeded else "Failed", stats=stats, error_log=detail)

    def mask(self, text: str | None) -> str | None:
        return mask_secrets(text, self.secrets) if text else text

    # --- events -----------------------------------------------------------------

    def handle_event(self, event: dict) -> bool:
        kind = event.get("event")
        data = event.get("event_data") or {}
        if kind == "playbook_on_task_start":
            self.update_task(data.get("task"), "Running")
        elif kind == "runner_on_ok":
            self.update_task(data.get("task"), "Success", data)
        elif kind == "runner_on_failed":
            self.update_task(data.get("task"), "Skipped" if data.get("ignore_errors") else "Failed", data)
        elif kind == "runner_on_unreachable":
            self.update_task(data.get("task"), "Unreachable", data)
        elif kind == "runner_on_skipped":
            self.update_task(data.get("task"), "Skipped", data)
        return True

    @reconnect_on_failure()
    def update_task(self, task: str | None, status: str, data: dict | None = None) -> None:
        row_name = self.tasks.get(task or "")
        if not row_name:
            return

        values: dict[str, Any] = {"status": status}
        if status == "Running":
            values["started_at"] = now()
        else:
            result = dict((data or {}).get("res") or {})
            values.update(
                {
                    "stdout": self.mask(_text(result.pop("stdout", None))),
                    "stderr": self.mask(_text(result.pop("stderr", None))),
                    "exception": self.mask(_text(result.pop("msg", None))),
                }
            )
            for noisy in ("stdout_lines", "stderr_lines", "invocation"):
                result.pop(noisy, None)
            values["result"] = self.mask(_result_json(result))
            started_at = frappe.db.get_value("Server Job Task", row_name, "started_at")
            ended_at = now()
            values["ended_at"] = ended_at
            values["duration"] = time_diff_in_seconds(ended_at, started_at or ended_at)
            self.done += 1

        frappe.db.set_value("Server Job Task", row_name, values, update_modified=False)
        if not frappe.in_test:
            frappe.db.commit()
        frappe.publish_realtime(
            "server_job_progress",
            {"job": self.job.name, "task": task, "progress": self.done, "total": self.total},
            doctype="Server Job",
            docname=self.job.name,
        )

    def _fail_pending_tasks(self) -> None:
        frappe.db.set_value(
            "Server Job Task",
            {"parent": self.job.name, "status": ["in", ["Pending", "Running"]]},
            "status",
            "Failed",
            update_modified=False,
        )


def _host_stats(event_data: dict, alias: str) -> dict:
    stats = {}
    for key in ("ok", "changed", "failures", "skipped", "processed", "rescued", "ignored"):
        stats[key] = (event_data.get(key) or {}).get(alias, 0)
    stats["unreachable"] = (event_data.get("dark") or {}).get(alias, 0)
    return stats


def _runner_detail(runner: Any) -> str:
    parts = [f"status: {getattr(runner, 'status', None)}", f"rc: {getattr(runner, 'rc', None)}"]
    for attr in ("stdout", "stderr"):
        try:
            stream = getattr(runner, attr, None)
            text = stream.read() if hasattr(stream, "read") else stream
        except Exception as e:  # ansible-runner raises when the artifact file is gone
            text = f"({attr} unavailable: {e})"
        if text:
            parts.append(f"{attr}:\n{_text(text)[-4000:]}")
    return "\n".join(parts)


def _result_json(result: dict, limit: int = 20000) -> str:
    """The task result as JSON that fits the column; cutting the string would corrupt it."""

    text = json.dumps(result, indent=2, default=str)
    if len(text) <= limit:
        return text
    # Loops are the usual culprit: keep the summary, drop the per-item detail.
    slim = {k: v for k, v in result.items() if k != "results"}
    slim["truncated"] = True
    text = json.dumps(slim, indent=2, default=str)
    if len(text) <= limit:
        return text
    return json.dumps({"truncated": True, "msg": str(result.get("msg", ""))[:2000]}, indent=2)


def _text(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    if isinstance(value, list | tuple):
        return "\n".join(str(v) for v in value)
    return str(value)
