"""Moves the mail data of Suite Cloud to Mailroom, on a copy of the Suite Cloud site (docs/move.md).

Installing Mailroom on a site that has Suite Cloud runs the move. It is a hook and not a patch,
because an install marks every patch as done without running it. MariaDB commits each renamed table
at once, so a move that fails cannot be undone: restore the copy again.
"""

import json
from pathlib import Path

import frappe
from frappe import _

from mailroom.move import preflight, snapshot, steps
from mailroom.move.names import OLD_APP, OLD_TENANT, TENANT, get_doctypes

SNAPSHOT_FILE = "mailroom_move.json"


class MoveError(frappe.ValidationError):
    pass


def before_install() -> None:
    """The steps that need Suite Cloud's schema. A site without Suite Cloud has nothing to move."""

    if not is_move():
        return
    if problems := preflight.get_problems():
        frappe.throw("\n".join([_("The data was not moved, and nothing was changed:"), *problems]), MoveError)
    save_snapshot(snapshot.take())
    steps.before_schema()


def after_install() -> None:
    """The steps that need Mailroom's schema, then the check against the snapshot."""

    if not is_move():
        return
    steps.after_schema()
    frappe.clear_cache()
    verify()


def before_app_uninstall(app: str) -> None:
    """Uninstalling Suite Cloud drops every table in its modules. Frappe lists Mailroom as installed
    even when the check after the move failed, so the check runs again first. It is skipped without
    a snapshot, but the tables must have moved in any case."""

    if app != OLD_APP:
        return
    if unmoved := get_unmoved_doctypes():
        frappe.throw(
            _("Uninstalling Suite Cloud would delete Mailroom's data: {0}").format(", ".join(unmoved)),
            MoveError,
        )
    if get_snapshot_path().exists():
        verify()


def get_unmoved_doctypes() -> list[str]:
    modules = frappe.get_all("Module Def", {"app_name": OLD_APP, "custom": 0}, pluck="name")
    mailrooms = [TENANT, OLD_TENANT, *get_doctypes()]
    return frappe.get_all(
        "DocType", {"module": ["in", modules], "name": ["in", mailrooms]}, pluck="name", order_by="name asc"
    )


def verify() -> dict:
    """Compares the site with the snapshot from before the move, and changes nothing. Run it again
    after Suite Cloud is uninstalled, and before anything else changes the data."""

    before = json.loads(get_snapshot_path().read_text())
    after = snapshot.take()
    if problems := snapshot.compare(before, after):
        frappe.throw("\n".join([_("The moved data does not match:"), *problems]), MoveError)
    print(f"Mailroom: the moved data matches. {snapshot.summarize(after)}")
    return after["tables"]


def is_move() -> bool:
    return OLD_APP in frappe.get_installed_apps()


def save_snapshot(state: dict) -> None:
    """Counts and digests only, outside the files that the site serves."""

    path = get_snapshot_path()
    path.write_text(json.dumps(state, indent=1, sort_keys=True))
    path.chmod(0o600)


def get_snapshot_path() -> Path:
    return Path(frappe.get_site_path(SNAPSHOT_FILE))
