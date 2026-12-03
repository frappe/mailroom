"""Tenant-facing API: what a tenant may do with its own slice of the directory.

The tenant sends ``Authorization: Tenant <id>:<secret>``; the ``authenticate`` auth hook checks
the secret and runs the request as the tenant's owner. Every endpoint then resolves the calling
tenant from the id in the header and only ever touches documents owned by that tenant. Objects
of other tenants are reported as missing, never as forbidden.
"""

import functools
import inspect
import json
import secrets
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import frappe
from frappe import _
from frappe.query_builder.functions import Count
from frappe.utils import cint, get_datetime, sbool
from frappe.utils.password import get_decrypted_password

from mailroom.mail_service.doctype.mail_send_limit.mail_send_limit import find_send_limit
from mailroom.mail_service.doctype.mail_send_usage.mail_send_usage import tenant_usage_by_month
from mailroom.mail_service.stalwart.errors import (
    StalwartError,
    StalwartRejectedError,
    StalwartUnauthorizedError,
    StalwartUnavailableError,
)
from mailroom.mail_service.tenancy.addresses import NOUNS
from mailroom.mail_telemetry.activity import get_tenant_activity

API_PATHS = ("/api/v2/method/mailroom.api.", "/api/method/mailroom.api.")
ERROR_KEYS = ("type", "message", "exception")

OWNED_DOCTYPES = {"Mail Domain", "Mail Account", "Mail Group", "Mailing List"}
MANAGER_ROLES = ("System Manager",)
RATE_LIMIT = 300  # requests per tenant per minute
ALIAS_CAP = 100  # aliases on one object; more than that is a list, not an account
MEMBERSHIP_CAP = 500  # groups or members named in one request
RECIPIENT_BATCH = 5000  # recipients added or removed in one request
SEND_USAGE_MONTHS_CAP = 24
MAIL_ACTIVITY_DAYS_CAP = 90


class TenantAuthError(frappe.AuthenticationError):
    pass


class TenantSuspendedError(frappe.PermissionError):
    pass


class TenantAddressError(frappe.PermissionError):
    """The secret is valid but the request did not come from one of the tenant's allowed addresses."""


class SendLimitsNotAllowedError(frappe.PermissionError):
    """The call carries a send limit, which an operator has not allowed this tenant to set."""


class InvalidInputError(frappe.ValidationError):
    """The request itself is malformed: a value the API could not even parse."""

    http_status_code = 400


class ClusterRejectedError(frappe.ValidationError):
    """Stalwart refused the change; its description is safe to show the caller."""

    http_status_code = 422


class ClusterUnavailableError(frappe.ValidationError):
    """The mail server could not be reached; the same request can be tried again."""

    http_status_code = 503


class ClusterFailedError(frappe.ValidationError):
    """The mail server failed in a way the caller cannot fix; the detail goes to the Error Log."""

    http_status_code = 502


class ClusterMisconfiguredError(frappe.ValidationError):
    """Mailroom's own credentials for the cluster are wrong: an operator problem."""

    http_status_code = 502


def current_tenant():
    """The Mail Tenant behind this request (cached for the request)."""

    if tenant := getattr(frappe.local, "mail_tenant", None):
        return tenant

    tenant = _resolve_tenant()
    frappe.local.mail_tenant = tenant
    return tenant


def authenticate() -> None:
    """Frappe auth hook: ``Authorization: Tenant <id>:<secret>`` signs in the tenant's owner.

    Only for the tenant API: every endpoint there resolves the tenant and checks its state and
    address first. Anywhere else the owner's roles would be reachable with the secret alone.
    """

    name, secret = _credentials_from_header()
    if not name:
        return
    if not frappe.request.path.startswith(API_PATHS):
        raise frappe.AuthenticationError(_("Tenant credentials are accepted only by the tenant API."))

    stored = None
    tenant = frappe.db.get_value("Mail Tenant", name, ["enabled", "user"], as_dict=True)
    if tenant and tenant.enabled:
        stored = get_decrypted_password("Mail Tenant", name, "secret", raise_exception=False)
    if not stored or not secrets.compare_digest(stored, secret):
        request_ip = getattr(frappe.local, "request_ip", None)
        throttle(f"address:{request_ip or 'unknown'}")  # guessing secrets is paced like everything else
        raise frappe.AuthenticationError(_("Tenant authentication failed."))

    form_dict = frappe.local.form_dict
    frappe.set_user(tenant.user)
    frappe.local.form_dict = form_dict  # set_user clears the request body Frappe already parsed


def _tenant_from_secret() -> str | None:
    """The tenant whose secret signed this request in: the auth hook ran it as the tenant's owner."""

    name = _credentials_from_header()[0]
    if name and frappe.session.user == frappe.db.get_value("Mail Tenant", name, "user"):
        return name
    return None


def _tenant_from_operator() -> str | None:
    """Operators may act on behalf of a tenant from the desk or a script."""

    if frappe.session.user == "Guest" or not set(frappe.get_roles()) & set(MANAGER_ROLES):
        return None
    return frappe.form_dict.get("tenant") or frappe.get_request_header("X-Mail-Tenant")


def _resolve_tenant():
    via_secret = _tenant_from_secret()
    name = via_secret or _tenant_from_operator()

    request_ip = getattr(frappe.local, "request_ip", None)
    if not name or not frappe.db.exists("Mail Tenant", name):
        throttle(f"address:{request_ip or 'unknown'}")  # guessing keys is paced like everything else
        frappe.throw(_("Tenant authentication failed."), TenantAuthError)

    tenant = frappe.get_cached_doc("Mail Tenant", name)
    throttle(f"tenant:{tenant.name}")  # counted before any refusal, so refusals cannot be free
    if not tenant.enabled or tenant.status != "Active":
        frappe.throw(
            _("Tenant {0} is {1} and cannot use the API.").format(tenant.name, tenant.status.lower()),
            TenantSuspendedError,
        )
    if via_secret and not tenant.allows_ip(request_ip):
        # A secret copied out of a tenant's config is worthless from anywhere but the tenant's own servers.
        # Either the secret has leaked or the tenant moved servers; operators need to know which.
        log_refusal_once(tenant.name, request_ip, ", ".join((tenant.allowed_ips or "").split("\n")))
        frappe.throw(
            _("Tenant {0} does not accept requests from this address.").format(tenant.name),
            TenantAddressError,
        )
    return tenant


def _credentials_from_header() -> tuple[str, str]:
    scheme, _, credential = frappe.get_request_header("Authorization", "").partition(" ")
    if scheme.lower() != "tenant":
        return "", ""
    name, _, secret = credential.strip().partition(":")
    return name, secret


def has_tenant_credentials() -> bool:
    return bool(_credentials_from_header()[0])


def throttle(subject: str, limit: int = RATE_LIMIT) -> None:
    """A fixed one-minute window per subject (a tenant, a node, or an address that failed to
    authenticate)."""

    if not getattr(frappe.local, "request", None):
        return

    window = frappe.utils.now_datetime().strftime("%Y%m%d%H%M")
    key = frappe.cache.make_key(f"mailroom:ratelimit:{subject}:{window}")
    count = frappe.cache.incr(key)
    if count == 1:
        frappe.cache.expire(key, 90)
    if count > limit:
        frappe.throw(
            _("More than {0} requests in a minute. Wait a moment and try again.").format(limit),
            frappe.TooManyRequestsError,
        )


def log_refusal_once(tenant_name: str, request_ip: str | None, allowed: str) -> None:
    """One Error Log per tenant and address per ten minutes: a flood must not drown the signal,
    and the row is inserted on the side so the refusal's rollback cannot discard it."""

    key = f"mailroom:refused:{tenant_name}:{request_ip or 'unknown'}"
    if frappe.cache.get_value(key):
        return
    frappe.cache.set_value(key, 1, expires_in_sec=600)
    frappe.log_error(
        title=f"[Mailroom] {tenant_name}: request from an address outside its allowed list",
        message=_("Request from {0} to {1}; allowed: {2}").format(
            request_ip or _("an unknown address"),
            getattr(getattr(frappe.local, "request", None), "path", None) or "?",
            allowed,
        ),
        defer_insert=True,
    )


def tenant_api(fn: Callable) -> Callable:
    """Resolves the tenant, throttles, and turns refusals into REST-shaped errors."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        current_tenant()  # resolves and throttles once per request
        assert_arguments(fn, args, kwargs)
        with api_errors():
            return fn(*args, **kwargs)

    wrapper.is_tenant_api = True  # the contract test checks every endpoint carries this
    return wrapper


def mail_api(fn: Callable) -> Callable:
    """A ``tenant_api`` for the mail endpoints: a tenant without a Stalwart cluster has no mail to act on."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        current_tenant().assert_mail_configured()
        return fn(*args, **kwargs)

    return tenant_api(wrapper)


def get_send_limit(tenant, cluster: str, daily: int | None) -> str | None:
    """The cluster's Mail Send Limit of ``daily`` recipients. A limit the tenant may not set is
    refused rather than ignored, so the tenant learns of the setting."""

    if daily is None:
        return None
    if not tenant.allow_custom_send_limits:
        raise SendLimitsNotAllowedError(_("This tenant may not set send limits."))
    return find_send_limit(cluster, daily, _("Daily Send Limit"))


def assert_arguments(fn: Callable, args: tuple, kwargs: dict) -> None:
    """A required parameter the request left out is a 400 that names it, not Python's TypeError."""

    parameters = list(inspect.signature(fn).parameters.values())[len(args) :]
    for parameter in parameters:
        if parameter.default is parameter.empty and parameter.name not in kwargs:
            frappe.throw(_("The {0} field is required.").format(parameter.name), InvalidInputError)


@contextmanager
def api_errors():
    """The mail server's refusals become 422, its outages 503 and its other failures 502. A refusal
    of Mailroom's own leaves as 422 too: Frappe's 417 for a validation error means nothing to a
    REST client."""

    try:
        yield
    except StalwartRejectedError as e:
        reason = e.description or e.error_type or _("no reason was given")
        frappe.throw(_("The mail server did not accept the change: {0}").format(reason), ClusterRejectedError)
    except StalwartUnavailableError:
        frappe.throw(
            _("The mail server is not reachable right now. Try again in a few minutes."),
            ClusterUnavailableError,
        )
    except StalwartUnauthorizedError as e:
        frappe.log_error(title="[Mailroom] Cluster credentials rejected", message=str(e))
        frappe.throw(
            _("The mail server did not accept Mailroom's credentials. Contact the Mailroom operators."),
            ClusterMisconfiguredError,
        )
    except StalwartError as e:
        frappe.log_error(title="[Mailroom] Cluster call failed", message=str(e))
        frappe.throw(
            _("The mail server could not complete the change. Contact the Mailroom operators."),
            ClusterFailedError,
        )
    except frappe.ValidationError as e:
        if e.http_status_code == 417:
            e.http_status_code = 422
        raise


def trim_errors(response, request) -> None:
    """Only the documented keys of an error leave the API: Frappe's desk hints (title, indicator,
    as_table) mean nothing to a REST client."""

    if not request.path.startswith(API_PATHS) or response.status_code < 400 or not response.is_json:
        return
    body = response.get_json(silent=True)
    if not body or "errors" not in body:
        return
    body["errors"] = [{k: v for k, v in error.items() if k in ERROR_KEYS} for error in body["errors"]]
    response.set_data(json.dumps(body))


def normalize_name(name: str | None) -> str:
    """A domain or address the way it is stored: lowercase, the domain part IDNA-encoded."""

    name = (name or "").strip().lower()
    local, at, domain = name.rpartition("@")
    try:
        domain = domain.encode("idna").decode()
    except UnicodeError:
        pass  # a bad domain simply does not match anything
    return f"{local}@{domain}" if at else domain


def owned(doctype: str, name: str, for_update: bool = False):
    """Loads one of the tenant's documents; anything else is a 404.

    ``for_update`` locks the row until the request commits, for read-modify-write changes such
    as adding one alias, so two concurrent edits cannot drop each other's rows.
    """

    tenant = current_tenant()
    if doctype not in OWNED_DOCTYPES:
        raise ValueError(doctype)

    name = normalize_name(name)
    doc = None
    if name and frappe.db.exists(doctype, name):
        doc = frappe.get_doc(doctype, name, for_update=for_update)
    if doc is None or doc.tenant != tenant.name:
        frappe.throw(
            _("{0} {1} was not found.").format(_(NOUNS[doctype]).capitalize(), name), frappe.DoesNotExistError
        )
    return doc


def visible(doctype: str, filters: dict | None = None) -> dict:
    """The tenant's own rows."""

    return {"tenant": current_tenant().name, **(filters or {})}


def owned_names(doctype: str, filters: dict | None = None, **kwargs) -> list[str]:
    filters = visible(doctype, filters)
    return frappe.get_all(doctype, filters=filters, pluck="name", order_by="name asc", **kwargs)


def owned_page(
    doctype: str,
    search: str | None,
    start: Any,
    limit: Any,
    cap: int,
    search_fields: tuple[str, ...] = ("name", "description"),
    filters: dict | None = None,
    order_by: str = "name asc",
) -> tuple[list[str], int]:
    """One page of the tenant's document names by name, plus how many match in all."""

    filters = visible(doctype, filters)
    or_filters = None
    if search and search.strip():
        like = f"%{search.strip()}%"
        or_filters = [[field, "like", like] for field in search_fields]
    total = frappe.qb.get_query(
        doctype, filters=filters, or_filters=or_filters, fields=Count("*"), distinct=True
    ).run()[0][0]
    names = frappe.get_all(
        doctype,
        filters=filters,
        or_filters=or_filters,
        pluck="name",
        order_by=order_by,
        limit_start=max(cint(start), 0),
        limit_page_length=page_size(limit, cap),
    )
    return names, cint(total)


def as_alias_rows(value: Any) -> list[dict]:
    """Aliases arrive as addresses or as ``{email, enabled, description}`` objects; rows come out."""

    rows = []
    for item in as_items(value, ALIAS_CAP):
        if isinstance(item, dict):
            email = str(item.get("email") or item.get("alias_email") or "").strip()
            if not email:
                continue
            rows.append(
                {
                    "alias_email": email,
                    "enabled": int(bool(item.get("enabled", True))),
                    "description": item.get("description") or None,
                }
            )
        elif str(item).strip():
            rows.append({"alias_email": str(item).strip(), "enabled": 1, "description": None})
    return rows


def page_size(limit: Any, cap: int) -> int:
    """A page length between 1 and ``cap``; Frappe reads 0 as no limit, which would return every row."""

    try:
        wanted = int(limit)
    except TypeError, ValueError:
        wanted = cap
    return max(1, min(wanted, cap))


def as_list(value: Any, cap: int | None = None) -> list[str]:
    """The non-blank entries of a JSON array as text; ``cap`` bounds one request."""

    return [str(v).strip() for v in as_items(value, cap) if str(v).strip()]


def as_items(value: Any, cap: int | None = None) -> list:
    """A JSON array as a body carries it, or as its text in a query string; None is empty."""

    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, list):
        frappe.throw(_('Send a JSON array, for example ["a@example.com"].'), InvalidInputError)
    if cap is not None and len(value) > cap:
        frappe.throw(_("Send at most {0} entries in one request.").format(cap), InvalidInputError)
    return value


def as_datetime(value: Any) -> datetime | None:
    """A moment as ``get_datetime`` reads it, or None for nothing; anything else is a 400."""

    if not value:
        return None
    try:
        return get_datetime(value)
    except TypeError, ValueError:
        frappe.throw(
            _("{0} is not a date. Use ISO 8601, for example 2026-03-04T05:06:07.").format(value),
            InvalidInputError,
        )


@frappe.whitelist(methods=["GET"])
@tenant_api
def ping() -> dict:
    """Confirms the credentials and returns where the tenant's mail lives."""

    return current_tenant().to_api()


@frappe.whitelist(methods=["GET"])
@tenant_api
def get_disk_usage(fresh: bool = False) -> dict:
    """The disk the tenant's accounts and groups use together, served from a short-lived cache;
    ``fresh`` asks the mail server now."""

    return current_tenant().get_disk_usage(sbool(fresh))


@frappe.whitelist(methods=["GET"])
@mail_api
def get_send_usage(months: int = 12) -> dict:
    """The recipients the tenant's accounts sent per UTC month, newest first, for the last
    ``months`` (at most 24), this month included; only as far back as the Sending Usage Retention
    keeps."""

    return {"months": tenant_usage_by_month(current_tenant().name, page_size(months, SEND_USAGE_MONTHS_CAP))}


@frappe.whitelist(methods=["GET"])
@tenant_api
def get_mail_activity(days: int = 30) -> dict:
    """The messages the tenant's domains sent, failed to send and received per day, newest first,
    for the last ``days`` (at most 90), today included; only as far back as the telemetry
    retention keeps."""

    return get_tenant_activity(current_tenant().name, page_size(days, MAIL_ACTIVITY_DAYS_CAP))


@frappe.whitelist(methods=["PATCH"])
@tenant_api
def update_tenant_profile(
    title: str | None = None,
    contact_email: str | None = None,
    default_daily_send_limit: int | None = None,
    default_disk_quota_gb: float | None = None,
) -> dict:
    """What the tenant says about itself: its workspace name as the title, and where to reach it.

    Only the fields passed change; an empty string puts the contact back to the owner's email. The
    title cannot be empty. ``default_daily_send_limit`` is the limit a new account starts at, one
    of the tenant's ``send_limits``; the accounts that exist keep theirs. ``default_disk_quota_gb``
    is the disk quota of a new account or group that names none, and 0 gives it none.
    """

    tenant = current_tenant()
    if default_daily_send_limit is not None:
        tenant.assert_mail_configured()
        tenant.default_send_limit = get_send_limit(tenant, tenant.stalwart_cluster, default_daily_send_limit)
    if title is not None:
        tenant.title = title.strip()
    if contact_email is not None:
        tenant.contact_email = contact_email.strip() or None
    if default_disk_quota_gb is not None:
        tenant.default_disk_quota_gb = default_disk_quota_gb
    # The default is an operator's field, which the tenant may write once it may set send limits.
    tenant.save(ignore_permissions=default_daily_send_limit is not None)
    return tenant.to_api()
