"""Mail Tenant Limit Steps: a tenant's limits by its age.

A new tenant starts at the step for 0 days. A daily job moves it up as it ages, and holds it to the
steps while its Raise Limits With Age is on. A limit that a step leaves at 0 is not set by that step.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, date_diff, flt, today

from mailroom.utils import log_exception

STEP = "Mail Tenant Limit Step"
DISK = "max_disk_gb"
LIMITS = ("max_daily_send_limit", "max_domains", "max_accounts", "max_groups", "max_mailing_lists", DISK)
# The steps a new site starts with: the tenant's age in days, then the LIMITS. The send limits
# are those a new cluster starts with, up to the highest; the disk is 1 GB for each account and group.
DEFAULT_STEPS = (
    (0, 50, 1, 10, 5, 5, 15),
    (7, 250, 3, 50, 10, 10, 60),
    (14, 500, 5, 100, 25, 25, 125),
    (30, 1000, 10, 200, 50, 50, 250),
    (60, 2500, 25, 500, 100, 100, 600),
    (120, 5000, 50, 1000, 250, 250, 1250),
    (180, 10000, 100, 2000, 500, 500, 2500),
    (240, 25000, 250, 5000, 1000, 1000, 6000),
    (300, 50000, 500, 10000, 2500, 2500, 12500),
    (365, 100000, 1000, 20000, 5000, 5000, 25000),
)


def get_steps() -> list[dict]:
    """Each step as ``{tenant_age_days, <limit>: value}``, youngest first."""

    return frappe.get_all(STEP, fields=["tenant_age_days", *LIMITS], order_by="tenant_age_days asc")


def get_step_limits(age_days: int, steps: list[dict] | None = None) -> dict:
    """The limits a tenant of this age has reached: of each, the last one that a step sets."""

    limits = {}
    for step in get_steps() if steps is None else steps:
        if step["tenant_age_days"] <= age_days:
            limits.update({field: step[field] for field in LIMITS if step[field]})
    return limits


def validate_step(step: Document) -> None:
    """With this step saved, the steps start at a new tenant, and none lowers a limit."""

    days = cint(step.tenant_age_days)
    saved = {
        "tenant_age_days": days,
        **{field: (flt if field == DISK else cint)(step.get(field)) for field in LIMITS},
    }
    others = [other for other in get_steps() if other["tenant_age_days"] != days]
    steps = sorted([*others, saved], key=lambda each: each["tenant_age_days"])
    if steps[0]["tenant_age_days"] != 0:
        frappe.throw(_("The first Tenant Limit Step must be for a tenant age of 0 days."))
    assert_no_limit_is_lowered(steps)


def assert_no_limit_is_lowered(steps: list[dict]) -> None:
    reached = dict.fromkeys(LIMITS, 0)
    for step in steps:
        for field in LIMITS:
            if 0 < step[field] < reached[field]:
                frappe.throw(
                    _(
                        "The {0} of the Tenant Limit Step at {1} days is below that of a step before it."
                    ).format(frappe.get_meta(STEP).get_label(field), step["tenant_age_days"])
                )
            reached[field] = step[field] or reached[field]


def add_default_steps() -> None:
    """Adds the default steps where there are none."""

    if frappe.db.count(STEP):
        return
    for days, *limits in DEFAULT_STEPS:
        step = {"doctype": STEP, "tenant_age_days": days, **dict(zip(LIMITS, limits, strict=True))}
        frappe.get_doc(step).insert(ignore_permissions=True)


def set_new_tenant_limits(tenant: Document) -> None:
    """A limit that the tenant's creator left at 0 takes that of the step for 0 days. A client
    names its limits, so a 0 that it named stays: the tenant has no such limit."""

    named = tenant.flags.named_limits or ()
    for field, limit in get_step_limits(0).items():
        if field not in named and not tenant.get(field):
            tenant.set(field, limit)


def raise_aged_tenants() -> None:
    """Daily: sets the limits of each active tenant that has Raise Limits With Age on to those of
    the steps its age has reached, whatever they were. A limit that no step sets stays. Each
    tenant is its own transaction, so one that fails holds no other back."""

    steps = get_steps()
    if not steps:
        return
    filters = {"status": "Active", "raise_limits_with_age": 1}
    for row in frappe.get_all("Mail Tenant", filters, ["name", "creation", *LIMITS]):
        reached = get_step_limits(date_diff(today(), row.creation), steps)
        changed = {field: limit for field, limit in reached.items() if limit != row[field]}
        if not changed:
            continue
        try:
            set_tenant_limits(row.name, changed)
        except Exception:
            if not frappe.in_test:
                frappe.db.rollback()
            log_exception(f"Limits of tenant {row.name} were not set to {changed}")
        if not frappe.in_test:
            frappe.db.commit()


def set_tenant_limits(name: str, limits: dict) -> None:
    """The steps' limits hold whatever the tenant has: a send limit above a lowered one comes down."""

    tenant = frappe.get_doc("Mail Tenant", name, for_update=True)
    tenant.update(limits)
    tenant.flags.lower_send_limits = True
    tenant.save(ignore_permissions=True)
