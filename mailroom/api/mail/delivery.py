import time
from datetime import UTC, datetime

import frappe
from frappe import _
from frappe.utils import cint

from mailroom.api.tenant import current_tenant, tenant_api, throttle
from mailroom.mail_service.tenancy.addresses import validate_domain_name, validate_email_address
from mailroom.mail_service.tenancy.delivery_test import get_delivery_test
from mailroom.utils import get_config

LIMIT_WINDOW = 3600  # seconds: the delivery test limits count per clock hour


@frappe.whitelist(methods=["GET"])
@tenant_api
def check_delivery(address: str) -> dict:
    """Whether the tenant's cluster can deliver to ``address``, or reach the mail servers of a
    domain: Stalwart's Delivery Test, run from the cluster, within the hourly limits per tenant and
    per client address in Mailroom Settings."""

    target = validate_email_address(address) if "@" in address else validate_domain_name(address)
    tenant = current_tenant()
    request_ip = getattr(frappe.local, "request_ip", None)
    throttle_delivery_tests(tenant.name, request_ip)
    return get_delivery_test(tenant, target, request_ip)


def throttle_delivery_tests(tenant: str, request_ip: str | None) -> None:
    """Counts the test against the tenant's and the client address's limits for this hour."""

    per_tenant, per_ip = (
        cint(get_config(field))
        for field in ("delivery_tests_per_tenant_per_hour", "delivery_tests_per_ip_per_hour")
    )
    next_window = (int(time.time()) // LIMIT_WINDOW + 1) * LIMIT_WINDOW
    resets_at = datetime.fromtimestamp(next_window, UTC).strftime("%H:%M")
    throttle(
        f"delivery-test:tenant:{tenant}",
        per_tenant,
        LIMIT_WINDOW,
        _("Tenant {0} has run its {1} delivery tests for this hour. Try again after {2} UTC.").format(
            tenant, per_tenant, resets_at
        ),
    )
    throttle(
        f"delivery-test:address:{request_ip or 'unknown'}",
        per_ip,
        LIMIT_WINDOW,
        _(
            "Requests from {0} have run their {1} delivery tests for this hour. Try again after {2} UTC."
        ).format(request_ip or _("this address"), per_ip, resets_at),
    )
