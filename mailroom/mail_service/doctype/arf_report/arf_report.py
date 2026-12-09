# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""ARF feedback reports (RFC 5965), copied from the clusters (see ``mailroom.mail_service.reports``).

A mailbox provider mails one when its user marks a message as spam (``abuse``), and some send the
other kinds: a message that failed authentication (``auth-failure``, RFC 6591), fraud, a virus, or
a message wrongly filed as spam (``not-spam``). It goes to the address the operator registered with
the provider's feedback loop, or to ``abuse@`` or ``postmaster@`` of the domain it is about.

A DMARC or TLS report is about a domain and belongs to whoever holds it. This one is about a
message somebody sent, so it is attributed to the sender, and it stays with that tenant after the
account or the domain is deleted: deleting what was complained about must not clear the record.
Only operators read it. It names the recipient who complained, and the tenant may be the party
complained about.

Stalwart 0.16.27 parses the report's machine-readable part alone, so the reported message is never
in the object: ``message`` and ``headers`` are always null. Mailroom keeps it that way, see
``without_message``.
"""

from uuid import uuid7

import frappe
from frappe.model.document import Document
from frappe.utils import cint

from mailroom.mail_service.mail_usage import get_senders_by_address
from mailroom.mail_service.reports import (
    ReceivedReports,
    as_list,
    message_fields,
    normalize_domain,
    rfc_name,
    sender_address,
)
from mailroom.utils import local_datetime

AUTH_FAILURE = "auth-failure"
FEEDBACK_TYPES = {
    "abuse": "abuse",
    "authFailure": AUTH_FAILURE,
    "fraud": "fraud",
    "notSpam": "not-spam",
    "virus": "virus",
    "other": "other",
}
# Stalwart answers ``unspecified`` where the report left a field out.
AUTH_FAILURES = {"bodyHash": "bodyhash", "unspecified": None}
DELIVERY_RESULTS = {"unspecified": None}
IDENTITY_ALIGNMENTS = {"dkimSpf": "dkim, spf", "unspecified": None}
# The reported message, whole or in part. Stalwart fills the last two for auth-failure reports.
MESSAGE_FIELDS = ("message", "headers", "dkimCanonicalizedHeader", "dkimCanonicalizedBody")
DATA_LENGTH = 140


class ARFReport(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        account: DF.DynamicLink | None
        account_type: DF.Literal["", "Mail Account", "Mail Group"]
        arrival_date: DF.Datetime | None
        auth_failure: DF.Data | None
        authentication_results: DF.SmallText | None
        cluster: DF.Link
        delivery_result: DF.Data | None
        dkim_domain: DF.Data | None
        dkim_identity: DF.Data | None
        dkim_selector: DF.Data | None
        expires_at: DF.Datetime | None
        feedback_type: DF.Data
        identity_alignment: DF.Data | None
        incidents: DF.Int
        original_recipient: DF.Data | None
        received_at: DF.Datetime | None
        report: DF.JSON | None
        reported_domains: DF.SmallText | None
        reported_uris: DF.SmallText | None
        reporter: DF.Data | None
        reporting_mta: DF.Data | None
        sender: DF.Data | None
        sender_domain: DF.Data | None
        sent_to: DF.SmallText | None
        source_ip: DF.Data | None
        stalwart_id: DF.Data
        subject: DF.SmallText | None
        tenant: DF.Link | None
        user_agent: DF.Data | None
    # end: auto-generated types

    def autoname(self) -> None:
        self.name = str(uuid7())

    @classmethod
    def from_stalwart(cls, cluster_name: str, obj: dict) -> ARFReport:
        """Builds the document for one ``ArfExternalReport`` object (nothing is saved)."""

        report = obj.get("report") or {}
        feedback_type = rfc_name(FEEDBACK_TYPES, report.get("feedbackType"))
        sender = address(report.get("originalMailFrom"))
        doc = frappe.new_doc("ARF Report")
        doc.update(
            {
                **message_fields(cluster_name, without_message(obj)),
                **attribution(cluster_name, report, sender, feedback_type),
                "feedback_type": clip(feedback_type),
                "sender": clip(sender),
                "original_recipient": clip(address(report.get("originalRcptTo"))),
                "arrival_date": local_datetime(report.get("arrivalDate")),
                "incidents": cint(report.get("incidents")),
                "source_ip": clip(report.get("sourceIp")),
                "reported_domains": lines(report.get("reportedDomains")),
                "reported_uris": lines(report.get("reportedUris")),
                "authentication_results": lines(report.get("authenticationResults")),
                "auth_failure": clip(rfc_name(AUTH_FAILURES, report.get("authFailure"))),
                "delivery_result": clip(rfc_name(DELIVERY_RESULTS, report.get("deliveryResult"))),
                "identity_alignment": clip(rfc_name(IDENTITY_ALIGNMENTS, report.get("identityAlignment"))),
                "dkim_domain": clip(normalize_domain(report.get("dkimDomain"))),
                "dkim_selector": clip(report.get("dkimSelector")),
                "dkim_identity": clip(report.get("dkimIdentity")),
                "reporter": clip(address(sender_address(obj.get("from")))),
                "reporting_mta": clip(report.get("reportingMta")),
                "user_agent": clip(report.get("userAgent")),
            }
        )
        return doc


def on_doctype_update() -> None:
    # A report is one object on one cluster; the pair is what the fetch dedups on, and two runs
    # racing each other must not store it twice.
    frappe.db.add_unique("ARF Report", ["cluster", "stalwart_id"])
    # An operator reads a tenant's reports newest first.
    frappe.db.add_index("ARF Report", ["tenant", "received_at"])


ARF_REPORTS = ReceivedReports(
    doctype="ARF Report",
    child_doctypes=(),
    service="arf_reports",
    retention_key="arf_report_retention_days",
    date_field="received_at",
)


def fetch_all_clusters() -> None:
    """Hourly: copies the reports each active cluster holds that are not stored yet."""

    ARF_REPORTS.fetch_all_clusters()


def prune_expired_reports() -> None:
    """Daily: drops reports older than the retention, once the cluster has dropped them too."""

    ARF_REPORTS.prune_expired()


# --- attribution ------------------------------------------------------------------------


def attribution(cluster_name: str, report: dict, sender: str | None, feedback_type: str | None) -> dict:
    """Who the report is about: the account or group whose address sent the message and its
    tenant, else the tenant of the domain the report names, else nobody.

    Decided once, when the report is fetched. The report is the reporter's word and nothing
    authenticates it: anyone can mail one that names any sender, so it is a claim for an operator
    to weigh, not proof.

    An auth-failure report never names an account. It says a message that claimed a domain failed
    its checks, and the mail that fails is as a rule not the domain's own: a forger's, or a
    forwarder's that changed it on the way.
    """

    mailbox = None
    if sender and feedback_type != AUTH_FAILURE:
        mailbox = get_senders_by_address(cluster_name, {sender}).get(sender)
    if mailbox:
        return {
            "account_type": mailbox.doctype,
            "account": mailbox.name,
            "tenant": frappe.db.get_value(mailbox.doctype, mailbox.name, "tenant"),
            "sender_domain": domain_of(sender),
        }
    domain, tenant = reported_domain(cluster_name, report, sender)
    return {"sender_domain": clip(domain), "tenant": tenant}


def reported_domain(cluster_name: str, report: dict, sender: str | None) -> tuple[str | None, str | None]:
    """``(domain, tenant)`` of the first domain the cluster holds among those the report names:
    the envelope sender's, then the DKIM signature's, then the reported ones. Without one, the
    first domain named and no tenant.

    A forwarder rewrites the envelope sender to an address of its own and leaves the signature,
    so the later ones find the tenant when the first is a stranger's. Reported domains that
    belong to different tenants name nobody.
    """

    reported = [normalize_domain(domain) for domain in as_list(report.get("reportedDomains"))]
    named = [[domain_of(sender)], [normalize_domain(report.get("dkimDomain"))], reported]
    named = [[domain for domain in domains if domain] for domains in named]
    for domains in filter(None, named):
        held = dict(
            frappe.get_all(
                "Mail Domain",
                filters={"cluster": cluster_name, "name": ["in", domains]},
                fields=["name", "tenant"],
                as_list=True,
            )
        )
        if len(set(held.values())) == 1:
            return next(d for d in domains if d in held), next(iter(held.values()))
        if held:
            break
    return next((d for domains in named for d in domains), None), None


# --- parsing ----------------------------------------------------------------------------


def without_message(obj: dict) -> dict:
    """The object without the reported message's headers and body.

    They are somebody else's mail, with the address of the recipient who complained, and as large
    as the message was. Mailroom keeps what the report says about the message and not the message:
    the report itself is still delivered to the mailbox it was addressed to, where an operator who
    needs the evidence finds it whole.
    """

    report = {k: v for k, v in (obj.get("report") or {}).items() if k not in MESSAGE_FIELDS}
    return {**obj, "report": report}


def address(value) -> str | None:
    """An address as Mailroom names a mailbox. Stalwart keeps the reporter's spelling, which is
    often ``<Alice@Example.com>``; a bounce's empty sender ``<>`` is nobody."""

    return str(value or "").strip().strip("<>").strip().lower() or None


def domain_of(email: str | None) -> str:
    return normalize_domain((email or "").partition("@")[2])


def lines(value) -> str | None:
    return "\n".join(str(item) for item in as_list(value)) or None


def clip(value) -> str | None:
    """A reporter writes these values, and one longer than the column would lose the whole report.
    No address of a mailbox here is that long."""

    return str(value)[:DATA_LENGTH] if value not in (None, "") else None
