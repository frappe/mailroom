"""A tenant's Max Daily Send Limit: the highest daily limit its accounts may have, 0 for none.

Stalwart enforces it through the accounts' own limits, so the tenant as a whole sends at most its
Max Accounts times this in a day. The Tenant Limit Steps give a new tenant a low one and raise it
with age (``limit_steps``).
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from mailroom.mail_service.cluster import push


def get_highest_limit(cluster: str, ceiling: int) -> frappe._dict:
    """The cluster's highest Mail Send Limit within the ceiling: what an account at the ceiling
    has."""

    rows = frappe.get_all(
        "Mail Send Limit",
        {"cluster": cluster, "daily_limit": ("<=", ceiling)},
        ["name", "daily_limit"],
        order_by="daily_limit desc",
        limit=1,
    )
    if not rows:
        frappe.throw(
            _("Cluster {0} has no Mail Send Limit of {1} recipients a day or less.").format(cluster, ceiling)
        )
    return rows[0]


def get_default_send_limit(tenant: Document) -> str | None:
    """The cluster's default, or the highest limit within the tenant's ceiling when that is lower."""

    default = frappe.db.get_value(
        "Mail Send Limit",
        {"cluster": tenant.stalwart_cluster, "is_default": 1},
        ["name", "daily_limit"],
        as_dict=True,
    )
    ceiling = cint(tenant.max_daily_send_limit)
    if not default or not ceiling or default.daily_limit <= ceiling:
        return default and default.name
    return get_highest_limit(tenant.stalwart_cluster, ceiling).name


def get_raised_from(tenant: Document) -> str | None:
    """The Mail Send Limit the tenant's ceiling stood at before this save raised it."""

    before = tenant.get_doc_before_save()
    if not before or before.stalwart_cluster != tenant.stalwart_cluster:
        return None
    old = cint(before.max_daily_send_limit)
    if not 0 < old < cint(tenant.max_daily_send_limit):
        return None
    return get_highest_limit(tenant.stalwart_cluster, old).name


def validate_ceiling(tenant: Document) -> None:
    """With a ceiling, the default and every account are within it. A raise takes the default
    along when it was at the old ceiling. The daily job (``lower_send_limits``) sets a ceiling
    whatever the tenant has, so there a default above it comes down."""

    ceiling = cint(tenant.max_daily_send_limit)
    if not ceiling:
        return
    highest = get_highest_limit(tenant.stalwart_cluster, ceiling)
    raised_from = get_raised_from(tenant)
    lowers = bool(tenant.flags.lower_send_limits)
    default = cint(frappe.db.get_value("Mail Send Limit", tenant.default_send_limit, "daily_limit"))
    if (raised_from and tenant.default_send_limit == raised_from) or (lowers and default > ceiling):
        tenant.default_send_limit, default = highest.name, highest.daily_limit
    if default > ceiling:
        frappe.throw(_("Default Send Limit cannot be above the Max Daily Send Limit of {0}.").format(ceiling))
    if lowers or tenant.is_new() or raised_from or not tenant.has_value_changed("max_daily_send_limit"):
        return
    assert_accounts_within(tenant, ceiling)


def assert_accounts_within(tenant: Document, ceiling: int) -> None:
    """A new or lowered ceiling is refused while an account has more."""

    above = frappe.db.count("Mail Account", {"tenant": tenant.name, "daily_send_limit": (">", ceiling)})
    if above:
        frappe.throw(
            _(
                "{0} accounts of tenant {1} have a send limit above {2}. Lower them before the Max Daily Send Limit."
            ).format(above, tenant.name, ceiling)
        )


def assert_account_within(tenant: Document, account: Document) -> None:
    ceiling = cint(tenant.max_daily_send_limit)
    if ceiling and cint(account.daily_send_limit) > ceiling:
        frappe.throw(
            _("{0} cannot have a send limit of {1}: the Max Daily Send Limit of its tenant is {2}.").format(
                account.email, account.daily_send_limit, ceiling
            )
        )


def move_accounts(tenant: Document) -> None:
    """After a raise, the accounts that were at the old ceiling take the new one. The cluster is
    pushed, which writes their keys; until then Stalwart holds them to the old limit."""

    raised_from = get_raised_from(tenant)
    if not raised_from:
        return
    highest = get_highest_limit(tenant.stalwart_cluster, cint(tenant.max_daily_send_limit))
    accounts = {"tenant": tenant.name, "send_limit": raised_from}
    if highest.name == raised_from or not frappe.db.exists("Mail Account", accounts):
        return
    frappe.db.set_value(
        "Mail Account", accounts, {"send_limit": highest.name, "daily_send_limit": highest.daily_limit}
    )
    push.resync_cluster_after_commit(tenant.stalwart_cluster)


def lower_accounts(tenant: Document) -> None:
    """After the daily job set a ceiling, the accounts above it take the highest limit within it.
    The cluster is pushed, which writes their keys; until then Stalwart holds them to the old limit."""

    ceiling = cint(tenant.max_daily_send_limit)
    accounts = {"tenant": tenant.name, "daily_send_limit": (">", ceiling)}
    if not (ceiling and tenant.flags.lower_send_limits and frappe.db.exists("Mail Account", accounts)):
        return
    highest = get_highest_limit(tenant.stalwart_cluster, ceiling)
    frappe.db.set_value(
        "Mail Account", accounts, {"send_limit": highest.name, "daily_send_limit": highest.daily_limit}
    )
    push.resync_cluster_after_commit(tenant.stalwart_cluster)
