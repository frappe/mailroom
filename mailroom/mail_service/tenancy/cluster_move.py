"""Moves a tenant's domains and accounts to another cluster. Mailbox contents stay behind.

The domains get new DKIM keys. Each account keeps its password, copied as the hash the source
cluster holds, which Stalwart shows only while it runs with ``STALWART_INCLUDE_SECRETS=1``. App
passwords and API keys cannot be copied: Stalwart only generates them. The source objects are
deleted once the move commits.
"""

from collections.abc import Callable

import frappe
from frappe import _

from mailroom.mail_service.cluster import outbound_scan, push, quota
from mailroom.mail_service.doctype.mail_send_limit.mail_send_limit import get_default_limit
from mailroom.mail_service.tenancy.account_credentials import SITE_LOGIN
from mailroom.utils import dkim_algorithms, log_exception

# Stalwart stores a secret that starts with one of these as a hash; anything else it hashes again.
HASH_PREFIXES = ("$", "{")


def move_cluster_tenants(source: str, target: str) -> list[dict]:
    """Moves every tenant of ``source`` to ``target``, each in its own transaction."""

    reports = []
    tenants = frappe.get_all("Mail Tenant", {"stalwart_cluster": source}, pluck="name", order_by="creation")
    for name in tenants:
        reports.append(move_tenant(name, target))
        frappe.db.commit()
    return reports


def move_tenant(tenant: str, cluster: str) -> dict:
    """Returns the moved domains and accounts, and the accounts whose Suite Cloud login must be rotated."""

    return TenantMove(frappe.get_doc("Mail Tenant", tenant, for_update=True), cluster).run()


class TenantMove:
    def __init__(self, tenant, cluster: str) -> None:
        self.tenant = tenant
        self.source = tenant.get_cluster()
        self.target = frappe.get_doc("Stalwart Cluster", cluster)
        self.domains = self.get_docs("Mail Domain")
        self.accounts = self.get_docs("Mail Account")
        self.created: list[tuple[str, str]] = []  # (service, id) on the target, for an undo
        self.needs_new_login: list[str] = []

    def get_docs(self, doctype: str) -> list:
        names = frappe.get_all(doctype, {"tenant": self.tenant.name}, pluck="name", order_by="creation")
        return [frappe.get_doc(doctype, name) for name in names]

    def run(self) -> dict:
        self.assert_movable()
        send_limits = {a.name: self.get_target_send_limit(a.send_limit) for a in self.accounts}
        passwords = {a.name: self.get_password(a) for a in self.accounts}
        cleanup = self.get_source_cleanup()
        try:
            self.tenant.db_set(
                {
                    "stalwart_cluster": self.target.name,
                    "default_send_limit": self.get_target_send_limit(self.tenant.default_send_limit),
                }
            )
            for domain in self.domains:
                self.move_domain(domain)
            for account in self.accounts:
                self.move_account(account, passwords[account.name], send_limits[account.name])
        except Exception:
            self.undo()
            raise
        if any(domain.allow_relaying for domain in self.domains):
            push.resync_cluster_after_commit(self.source.name)
            push.resync_cluster_after_commit(self.target.name)
        frappe.db.after_commit.add(lambda: self.clean_source(cleanup))
        return {
            "tenant": self.tenant.name,
            "domains": [domain.name for domain in self.domains],
            "accounts": [account.name for account in self.accounts],
            "needs_new_login": self.needs_new_login,
        }

    def assert_movable(self) -> None:
        if self.source.name == self.target.name:
            frappe.throw(_("Tenant {0} is already on {1}.").format(self.tenant.name, self.target.name))
        if not self.target.enabled or self.target.status != "Active":
            frappe.throw(_("Cluster {0} is not active.").format(self.target.name))
        for doctype in ("Mail Group", "Mailing List"):
            if frappe.db.exists(doctype, {"tenant": self.tenant.name}):
                frappe.throw(
                    _("Tenant {0} has a {1}; only accounts can move.").format(self.tenant.name, _(doctype))
                )
        for doc in (self.tenant, *self.domains):
            if doc.egress_pool:
                frappe.throw(
                    _("Clear the Egress Pool of {0} first: it belongs to {1}.").format(
                        doc.name, self.source.name
                    )
                )
        for doc in (*self.domains, *self.accounts):
            if not doc.stalwart_id:
                frappe.throw(_("{0} is not on {1}.").format(doc.name, self.source.name))

    def get_target_send_limit(self, limit: str | None) -> str | None:
        """The target's limit with the same daily figure; the default stays the default."""

        if not limit:
            return None
        is_default, daily_limit = frappe.db.get_value("Mail Send Limit", limit, ["is_default", "daily_limit"])
        if is_default:
            return get_default_limit(self.target.name)
        found = frappe.db.get_value(
            "Mail Send Limit", {"cluster": self.target.name, "daily_limit": daily_limit}
        )
        if not found:
            frappe.throw(
                _("Cluster {0} has no Send Limit of {1} a day.").format(self.target.name, daily_limit)
            )
        return found

    def get_password(self, account) -> dict:
        """The account's Password credential on the source, its secret a hash Stalwart keeps as is."""

        live = self.source.get_client().accounts.get(account.stalwart_id, properties=["credentials"]) or {}
        credentials = (live.get("credentials") or {}).values()
        credential = next((c for c in credentials if c.get("@type") == "Password"), None)
        if not credential or not str(credential.get("secret") or "").startswith(HASH_PREFIXES):
            frappe.throw(
                _("Cluster {0} did not return the password hash of {1}. Run it with {2}.").format(
                    self.source.name, account.name, "STALWART_INCLUDE_SECRETS=1"
                )
            )
        return credential

    def move_domain(self, domain) -> None:
        stalwart_id = self.create("domains", domain.stalwart_payload())
        domain.db_set({"cluster": self.target.name, "stalwart_id": stalwart_id}, update_modified=False)
        domain.refresh_dns_records(expected_dkim_keys=len(dkim_algorithms()))

    def move_account(self, account, password: dict, send_limit: str) -> None:
        account.db_set(
            {
                "cluster": self.target.name,
                "send_limit": send_limit,
                "send_limit_key": None,
                "outbound_scan_key": None,
            },
            update_modified=False,
        )
        payload = account.stalwart_payload(None).to_dict()
        payload["credentials"] = {"0": password}
        account.db_set("stalwart_id", self.create("accounts", payload), update_modified=False)
        if any(row.description == SITE_LOGIN for row in account.app_passwords):
            self.needs_new_login.append(account.name)
        frappe.db.delete("Mail Credential", {"parenttype": "Mail Account", "parent": account.name})
        if not account.enabled:
            account.push_enabled()
        if account.skip_outbound_scan:
            account.push_scan_exemption()
        account.push_send_limit(is_created=True)

    def create(self, service: str, payload) -> str:
        stalwart_id = getattr(self.target.get_client(), service).create_id(payload)
        self.created.append((service, stalwart_id))
        return stalwart_id

    def undo(self) -> None:
        """Deletes what the target got; the transaction's rollback restores the records."""

        client = self.target.get_client()
        for service, stalwart_id in reversed(self.created):
            self.try_to(
                f"remove {service} {stalwart_id} from {self.target.name}",
                getattr(client, service).delete,
                stalwart_id,
            )

    def get_source_cleanup(self) -> list[tuple[str, Callable, tuple]]:
        """What the source holds for the tenant, read before the move changes the records."""

        source, client = self.source, self.source.get_client()
        steps = []
        for account in self.accounts:
            if account.send_limit_key:
                steps.append(
                    (
                        account.name,
                        quota.set_send_limit,
                        (source, account.email, None, account.send_limit_key),
                    )
                )
            if account.outbound_scan_key:
                steps.append(
                    (
                        account.name,
                        outbound_scan.set_exempt,
                        (source, account.email, False, account.outbound_scan_key),
                    )
                )
            steps.append((account.name, client.accounts.delete_if_exists, (account.stalwart_id,)))
        for domain in self.domains:
            steps.append((domain.name, client.domains.delete, (domain.stalwart_id,)))
        return steps

    def clean_source(self, steps: list[tuple[str, Callable, tuple]]) -> None:
        """After commit: a failure only leaves an object on the source, so the rest still go."""

        for name, step, args in steps:
            self.try_to(f"remove {name} from {self.source.name}", step, *args)

    def try_to(self, action: str, step: Callable, *args) -> None:
        try:
            step(*args)
        except Exception:
            log_exception(f"Moving {self.tenant.name}: could not {action}", self.tenant)
