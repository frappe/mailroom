import frappe

from mailroom.mail_service.tenancy import limit_steps


def execute() -> None:
    """The site gets the default Mail Tenant Limit Steps, so a tenant created from now on starts
    at the first of them. The tenants that exist keep their limits: Raise Limits With Age is
    turned off for them."""

    limit_steps.add_default_steps()
    frappe.db.set_value(
        "Mail Tenant", {"raise_limits_with_age": 1}, "raise_limits_with_age", 0, update_modified=False
    )
