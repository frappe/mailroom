"""What must be true before the move changes anything."""

import frappe
from frappe.modules.patch_handler import get_patches_from_app
from frappe.utils import get_files_path
from frappe.utils.scheduler import is_scheduler_inactive

from mailroom.mail_telemetry.warehouse import DATA_SOURCE
from mailroom.move import snapshot
from mailroom.move.names import (
    CORE_MODULE,
    INSTALLED,
    MODULES,
    NO_VALUE,
    OLD_APP,
    OLD_DATA_SOURCE,
    OLD_INSTALLED,
    OLD_SETTINGS,
    OLD_TENANT,
    SET_ASIDE_TENANT,
    SETTINGS,
    SHARED_MODULE,
    TENANT,
    TOKEN_FIELDS,
    get_current_field,
    get_current_name,
    get_doctypes,
    get_fields,
    has_table,
    is_other_tenant_table,
)

SITE_KEY = "mailroom_move_site"  # in the copy's site_config.json: the copy's own name
REMOVED_FIELDS = {"tenant_type", OLD_INSTALLED, *TOKEN_FIELDS}  # gone or renamed on purpose
ADDED_FIELDS = {"client", "client_reference", INSTALLED}


def get_problems() -> list[str]:
    """Every problem at once. The site's state comes first: without it the others mean nothing."""

    return get_site_problems() or [
        *get_patch_problems(),
        *get_schema_problems(),
        *get_name_problems(),
        *get_job_problems(),
        *get_secret_problems(),
        *get_telemetry_problems(),
    ]


def get_site_problems() -> list[str]:
    problems = []
    if frappe.conf.get(SITE_KEY) != frappe.local.site:
        problems.append(
            f"- This site has Suite Cloud. Run the move only on a copy of it, never on the live site. "
            f"On the copy, set {SITE_KEY} in site_config.json to {frappe.local.site}."
        )
    if not is_scheduler_inactive(verbose=False):
        problems.append("- The scheduler is on. Set pause_scheduler to 1 in site_config.json.")
    if frappe.conf.developer_mode:
        problems.append("- Developer mode is on. It lets the move and the uninstall change the apps' files.")
    return problems + get_tenant_problems()


def get_tenant_problems() -> list[str]:
    """The move sets the Mail Tenant table of another app aside. Anything else with that name can
    have the tenants themselves."""

    if not exists("DocType", OLD_TENANT) or not has_table(OLD_TENANT):
        return ["- An earlier move did not finish. Restore the copy again."]
    if exists("DocType", TENANT):
        return [f"- The site already has the DocType {TENANT}."]
    if not has_table(TENANT):
        return []
    if not is_other_tenant_table():
        return [
            f"- The {TENANT} table can have Suite Cloud's tenants, from a move that did not finish. Do not "
            "change it. Restore the copy again. If this message comes back, the table is in the backup."
        ]
    if has_table(SET_ASIDE_TENANT):
        return [f"- The site has both a {TENANT} and a {SET_ASIDE_TENANT} table from another app. Keep both."]
    return []


def get_patch_problems() -> list[str]:
    done = set(frappe.get_all("Patch Log", {"skipped": 0}, pluck="patch"))
    missing = [patch for patch in get_patches_from_app(OLD_APP) if patch not in done]
    return [f"- The Suite Cloud patch {patch} did not run." for patch in missing]


def get_schema_problems() -> list[str]:
    """A field that only one of the apps has would lose its data, or be empty after the move."""

    problems = []
    doctypes = get_doctypes()
    for doctype, doc in doctypes.items():
        old_doctype = OLD_SETTINGS if doctype == SETTINGS else get_current_name(doctype)
        if not frappe.db.exists("DocType", old_doctype):
            problems.append(f"- Suite Cloud has no {old_doctype}.")
            continue
        old = {f.fieldname for f in frappe.get_meta(old_doctype, cached=False).fields if is_standard(f)}
        new = {f["fieldname"] for f in get_fields(doc)}
        missing = {f for f in new - ADDED_FIELDS if get_current_field(doctype, f) not in old}
        # Suite Cloud keeps the rest of its settings.
        extra = set() if doctype == SETTINGS else old - new - REMOVED_FIELDS
        problems += [f"- Suite Cloud's {old_doctype} has no field {f}." for f in sorted(missing)]
        problems += [f"- Mailroom's {doctype} has no field {f}." for f in sorted(extra)]

    moved = frappe.get_all("DocType", {"module": ["in", list(MODULES)], "custom": 0}, pluck="name")
    problems += [f"- Mailroom has no DocType {d}." for d in sorted(set(moved) - set(doctypes))]
    return problems


def is_standard(field) -> bool:
    return field.fieldtype not in NO_VALUE and not field.is_virtual and not field.get("is_custom_field")


def get_name_problems() -> list[str]:
    taken = [
        ("DocType", SETTINGS),
        ("Role", TENANT),
        ("Insights Data Source v3", DATA_SOURCE),
        *(("Module Def", module) for module in (*MODULES.values(), CORE_MODULE)),
    ]
    missing = [("Role", OLD_TENANT), *(("Module Def", module) for module in (*MODULES, SHARED_MODULE))]
    return [
        *(
            f"- The site already has the {doctype} {name}."
            for doctype, name in taken
            if exists(doctype, name)
        ),
        *(f"- The site has no {doctype} {name}." for doctype, name in missing if not exists(doctype, name)),
    ]


def exists(doctype: str, name: str) -> bool:
    return bool(frappe.db.exists(doctype, name))


def get_job_problems() -> list[str]:
    jobs = frappe.get_all("Server Job", {"status": ["in", ["Pending", "Running"]]}, pluck="name")
    return [f"- The Server Job {job} did not finish." for job in jobs]


def get_secret_problems() -> list[str]:
    unreadable = snapshot.get_secrets()["unreadable"]
    if not unreadable:
        return []
    return [
        f"- {len(unreadable)} secrets cannot be decrypted, for example that of {unreadable[0]}. Copy "
        "encryption_key from the live site's site_config.json."
    ]


def get_telemetry_problems() -> list[str]:
    if not exists("Insights Data Source v3", OLD_DATA_SOURCE):
        return [f"- Insights has no data source {OLD_DATA_SOURCE}."]
    if not snapshot.get_telemetry_path().exists():
        return [
            f"- {get_files_path(is_private=1)} has no {OLD_DATA_SOURCE}.duckdb. Restore the private files too."
        ]
    return []
