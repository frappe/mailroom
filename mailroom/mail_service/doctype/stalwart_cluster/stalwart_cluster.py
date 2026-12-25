# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import re
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, now
from redis.exceptions import LockNotOwnedError

from mailroom.mail_service.cluster import (
    bootstrap,
    dns,
    egress,
    external,
    naming,
    old_names,
    outbound_scan,
    plan,
    push,
    quota,
    reconcile,
    rspamd,
    server_token,
    suppression,
)
from mailroom.mail_service.doctype.mail_send_limit.mail_send_limit import create_default_limits
from mailroom.mail_service.stalwart import forget_sessions, get_admin_client, get_client
from mailroom.mail_service.stalwart.credentials import Credential
from mailroom.mail_service.stalwart.dialect import Dialect, assert_same_store_layout
from mailroom.mail_telemetry.warehouse import is_insights_installed
from mailroom.mailroom.doctype.dns_zone.dns_zone import get_default_zone
from mailroom.provisioning.ssh import generate_keypair, validate_ssh_user_field
from mailroom.utils import (
    dkim_algorithms,
    get_config,
    is_older_version,
    log_error,
    log_exception,
    validate_version,
)

PUSH_TIMEOUT = 300  # seconds a config push may hold its cluster's lock, and wait for it by default
SYNC_CONFIG_WAIT = 20  # seconds Sync Config waits for the lock, well inside a web worker's timeout
HOSTNAME = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")
# An external cluster is named by what its operator calls it, which may be one label (localhost).
EXTERNAL_HOSTNAME = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*$")
STORE_KINDS = {
    "data_store": "Data",
    "blob_store": "Blob",
    "search_store": "Search",
    "in_memory_store": "In-Memory",
}


class StalwartCluster(Document):
    # begin: auto-generated types
    # This code is auto-generated. Do not modify anything in this block.

    from typing import TYPE_CHECKING

    if TYPE_CHECKING:
        from frappe.types import DF

        acme_contact_email: DF.Data | None
        acme_directory_url: DF.Data | None
        additional_hostnames: DF.SmallText | None
        admin_password: DF.Password | None
        admin_username: DF.Data | None
        api_key: DF.Password | None
        base_url: DF.Data | None
        blob_store: DF.Link | None
        bootstrap_node: DF.Link | None
        cluster_type: DF.Literal["Deployed", "External"]
        config_plan: DF.Code | None
        config_version: DF.Int
        coordinator: DF.Literal["Disabled", "Default"]
        data_store: DF.Link | None
        default_domain: DF.Data | None
        default_egress_pool: DF.Link | None
        dns_zone: DF.Link | None
        drift_report: DF.JSON | None
        enabled: DF.Check
        hostname: DF.Data
        in_memory_store: DF.Link | None
        is_default: DF.Check
        label: DF.Data | None
        last_config_sync_at: DF.Datetime | None
        last_config_sync_error: DF.SmallText | None
        outbound_scan_store: DF.Link | None
        region: DF.Link | None
        relay_password: DF.Password | None
        relay_username: DF.Data | None
        remove_existing_certificates: DF.Check
        search_store: DF.Link | None
        single_node: DF.Check
        ssh_port: DF.Int
        submission_rate: DF.Int
        ssh_private_key: DF.Password | None
        ssh_public_key: DF.Code | None
        ssh_user: DF.Data | None
        stalwart_version: DF.Data | None
        title: DF.Data | None
        status: DF.Literal["Pending", "Bootstrapping", "Active", "Failed", "Disabled"]
    # end: auto-generated types

    # --- lifecycle ------------------------------------------------------------

    @property
    def is_external(self) -> bool:
        """A server Mailroom did not deploy and only manages (``cluster.external``)."""

        return self.cluster_type == external.EXTERNAL

    def before_insert(self) -> None:
        self.status = "Pending"
        if not self.is_external:
            # The credentials and the key of servers Mailroom installs. An external cluster's are
            # its operator's, and it has no servers to reach over SSH.
            self.admin_username = self.admin_username or "admin"
            if not self.admin_password:
                self.admin_password = frappe.generate_hash(length=32)
            self.relay_username = self.relay_username or "relay"
            if not self.relay_password:
                self.relay_password = frappe.generate_hash(length=32)
            if not self.ssh_public_key:
                self.ssh_private_key, self.ssh_public_key = generate_keypair(f"mailroom-{self.hostname}")
        if not frappe.db.exists("Stalwart Cluster", {"is_default": 1}):
            self.is_default = 1  # the first cluster: there is always a default

    def validate(self) -> None:
        if not self.is_new() and self.has_value_changed("cluster_type"):
            # Before the rest: validating the record as the other type would name a missing field.
            frappe.throw(
                _("The Cluster Type cannot be changed once the cluster exists."),
                frappe.CannotChangeConstantError,
            )
        self.validate_names()
        if self.is_external:
            external.validate(self)
            # Read here: once the save has stored a password, the document holds only its mask.
            self.flags.connection_changed = not self.is_new() and external.has_connection_changed(self)
        else:
            self.validate_deployed()
        self.validate_default()
        if cint(self.submission_rate) < 1:
            frappe.throw(_("{0} must be at least 1.").format(_(self.meta.get_label("submission_rate"))))

    def validate_deployed(self) -> None:
        if self.is_new() and not is_insights_installed():
            frappe.throw(
                _("Install the Insights app before adding a deployed cluster: it holds its telemetry.")
            )
        for field in ("data_store", "ssh_user", "ssh_port"):
            if not self.get(field):  # mandatory only on a deployed cluster, so checked here
                frappe.throw(
                    _("{0} is required.").format(_(self.meta.get_label(field))), frappe.MandatoryError
                )
        validate_ssh_user_field(self)
        self.validate_additional_hostnames()
        self.apply_defaults()
        assert_same_store_layout(self)
        self.validate_stores()
        self.validate_egress_pool()

    def validate_egress_pool(self) -> None:
        if (
            self.default_egress_pool
            and frappe.db.get_value("Egress IP Pool", self.default_egress_pool, "cluster") != self.name
        ):
            frappe.throw(_("Egress pool {0} belongs to another cluster.").format(self.default_egress_pool))

    def after_insert(self) -> None:
        if not self.is_external:
            dns.sync_spf_record(self)
        create_default_limits(self)

    def onload(self) -> None:
        if self.is_external:
            return
        self.set_onload("outdated_scanner_nodes", rspamd.get_outdated_nodes(self))
        if self.is_version_behind:
            self.set_onload("default_stalwart_version", get_config("stalwart_version"))

    def on_update(self) -> None:
        before = self.get_doc_before_save()
        if not before:
            return
        if before.enabled and not self.enabled and self.status == "Active":
            self.db_set("status", "Disabled")
        elif not before.enabled and self.enabled and self.status == "Disabled":
            self.db_set("status", "Active")
        if self.flags.connection_changed and self.status == "Active":
            # Every tenant of the cluster is managed through these: a save that cannot sign in
            # with them is refused, and rolls back.
            external.check_connection(self)
        if (before.default_egress_pool, before.additional_hostnames, before.submission_rate) != (
            self.default_egress_pool,
            self.additional_hostnames,
            self.submission_rate,
        ):
            push.resync_cluster_after_commit(self.name)

    def on_trash(self) -> None:
        if self.is_default and frappe.db.exists("Stalwart Cluster", {"name": ["!=", self.name]}):
            frappe.throw(_("Mark another cluster as default before deleting this one."))
        dependants = (
            ("Stalwart Node", "cluster"),
            ("Mail Tenant", "stalwart_cluster"),
            ("Egress Gateway", "cluster"),
            ("Egress IP Pool", "cluster"),
        )
        for doctype, field in dependants:
            if frappe.db.exists("DocType", doctype) and frappe.db.exists(doctype, {field: self.name}):
                frappe.throw(_("Remove every {0} of this cluster first.").format(_(doctype)))
        for name in frappe.get_all("Mail Send Limit", {"cluster": self.name}, pluck="name"):
            limit = frappe.get_doc("Mail Send Limit", name)
            limit.flags.deleting_cluster = True
            limit.delete(ignore_permissions=True)
        if not self.is_external:
            dns.delete_cluster_records(self)

    # --- validation -----------------------------------------------------------

    def autoname(self) -> None:
        # Naming runs before validate: the region and zone settle here so the hostname can be derived.
        self.resolve_names()
        self.name = self.hostname

    def resolve_names(self) -> None:
        if self.is_external:
            self.resolve_external_names()
        else:
            self.resolve_label()

    def resolve_external_names(self) -> None:
        """An external cluster is named by its operator: the URL Mailroom reaches it at, and the
        hostname its users know it by, which names the record. No DNS zone, so no label."""

        self.base_url = external.normalize_base_url(self.base_url)
        hostname = (self.hostname or "").strip().lower().rstrip(".") or urlsplit(self.base_url).hostname
        if not EXTERNAL_HOSTNAME.match(hostname):
            frappe.throw(_("Enter the Hostname of the server: {0} is not one.").format(hostname))
        self.hostname = hostname

    def resolve_label(self) -> None:
        """Region + zone give the label, hostname and default domain; all are fixed once the cluster
        exists. The default domain is the hostname itself, so its wildcard certificate covers the
        nodes, gateways and pools named under it."""

        self.dns_zone = self.dns_zone or get_default_zone()
        if not self.dns_zone:
            frappe.throw(_("Create a DNS Zone before creating clusters."))
        if not self.region:
            frappe.throw(_("Select the Mail Region of the cluster."))
        self.label = self.label or naming.next_cluster_label(self.dns_zone, self.region)
        self.hostname = f"mail.{self.label}.{self.dns_zone}"
        self.default_domain = self.hostname
        self.base_url = f"https://{self.hostname}"

    def validate_names(self) -> None:
        self.resolve_names()
        self.title = (self.title or "").strip() or self.region_title

    @property
    def region_title(self) -> str:
        """The region's title, numbered like the label: Mumbai, Mumbai 2, Mumbai 3. An external
        cluster has no label to number by, so its hostname."""

        if self.is_external:
            return self.hostname
        title = frappe.get_cached_value("Mail Region", self.region, "title")
        sequence = self.label.removeprefix(self.region).replace("-", " ")
        return f"{title}{sequence}"

    def validate_additional_hostnames(self) -> None:
        """The certificate is issued through the zone's DNS provider, so every name must be in the
        zone; one the default domain's names cover already would be refused as redundant."""

        hostnames = list(dict.fromkeys(h.lower().rstrip(".") for h in self.additional_hostname_list))
        for hostname in hostnames:
            if not HOSTNAME.match(hostname) or not hostname.endswith(f".{self.dns_zone}"):
                frappe.throw(_("{0} is not a hostname in the zone {1}.").format(hostname, self.dns_zone))
            parent = hostname.split(".", 1)[1]
            if self.default_domain in (hostname, parent):
                frappe.throw(_("The certificate already covers {0}.").format(hostname))
        self.additional_hostnames = "\n".join(hostnames) or None

    @property
    def additional_hostname_list(self) -> list[str]:
        return (self.additional_hostnames or "").split()

    @property
    def is_version_behind(self) -> bool:
        """Older than the default release in Mailroom Settings or the app, on the same release
        line: across 1.0 its nodes cannot simply be upgraded."""

        default = get_config("stalwart_version")
        return (
            bool(self.stalwart_version)
            and Dialect(self.stalwart_version).is_v0 == Dialect(default).is_v0
            and is_older_version(self.stalwart_version, default)
        )

    def apply_defaults(self) -> None:
        self.stalwart_version = validate_version(
            self.stalwart_version or get_config("stalwart_version"), _("Stalwart Version")
        )
        self.acme_directory_url = self.acme_directory_url or get_config("acme_directory_url")
        self.acme_contact_email = self.acme_contact_email or get_config("acme_contact_email")

    def validate_stores(self) -> None:
        for field, kind in STORE_KINDS.items():
            if store_name := self.get(field):
                store = frappe.get_cached_doc("Mail Store", store_name)
                if store.kind != kind:
                    frappe.throw(_("{0} must be a {1} store.").format(self.meta.get_label(field), kind))

        # Embedded stores keep their data on one VPS, so such a cluster can never grow.
        self.single_node = int(any(store.is_embedded for store in self.stores()))
        if self.single_node and self.node_count() > 1:
            frappe.throw(
                _("An embedded store cannot be shared by the cluster's {0} nodes.").format(self.node_count())
            )

        in_memory = self.get_store("in_memory_store")
        has_redis = bool(in_memory and in_memory.type.startswith("Redis"))
        self.coordinator = "Default" if has_redis and not self.single_node else "Disabled"
        self.validate_node_count(self.node_count())
        if outbound_scan_store := self.get_store("outbound_scan_store"):
            rspamd.get_redis_options(outbound_scan_store)

    def validate_node_count(self, count: int) -> None:
        """Nodes share coordination and sending counters through Redis, so only one may run without."""

        if count > 1 and self.coordinator == "Disabled":
            frappe.throw(_("A multi-node cluster needs a Redis in-memory store to coordinate nodes."))

    def validate_default(self) -> None:
        """Exactly one cluster is the default: it moves by marking another, never by clearing it."""

        before = None if self.is_new() else self.get_doc_before_save()
        if before and before.is_default and not self.is_default:
            frappe.throw(_("Mark another cluster as default instead; there must always be one."))
        if not self.is_default:
            return
        if not self.enabled:
            frappe.throw(_("The default cluster cannot be disabled; mark another cluster as default first."))
        frappe.db.set_value("Stalwart Cluster", {"is_default": 1, "name": ["!=", self.name]}, "is_default", 0)

    # --- helpers --------------------------------------------------------------

    def node_count(self, enabled_only: bool = True) -> int:
        if self.is_new():
            return 0
        filters = {"cluster": self.name}
        if enabled_only:
            filters["enabled"] = 1
        return frappe.db.count("Stalwart Node", filters)

    def get_nodes(self, statuses: tuple[str, ...] | None = None) -> list[Document]:
        filters = {"cluster": self.name}
        if statuses:
            filters["status"] = ["in", list(statuses)]
        return [
            frappe.get_doc("Stalwart Node", n) for n in frappe.get_all("Stalwart Node", filters, pluck="name")
        ]

    def get_store(self, field: str) -> Document | None:
        return frappe.get_cached_doc("Mail Store", self.get(field)) if self.get(field) else None

    def stores(self) -> list[Document]:
        return [store for field in STORE_KINDS if (store := self.get_store(field))]

    def get_client(self):
        return get_client(self)

    def get_admin_client(self):
        return get_admin_client(self)

    def bump_config_version(self, rendered_plan: list[dict]) -> None:
        self.db_set(
            {
                "config_version": (self.config_version or 0) + 1,
                "config_plan": plan.redacted(rendered_plan),
            },
            update_modified=False,
        )

    # --- actions --------------------------------------------------------------

    @frappe.whitelist()
    def preview_plan(self) -> str:
        frappe.only_for("System Manager")
        return plan.redacted(plan.cluster_plan(self))

    @frappe.whitelist()
    def sync_config(self) -> dict:
        """Pushes the generated configuration to the running cluster and reloads it."""

        frappe.only_for("System Manager")
        if self.status != "Active" and self.is_external:
            frappe.throw(_("Only an active cluster can be synced; verify the connection instead."))
        if self.status != "Active":
            frappe.throw(_("Only an active cluster can be synced; provision the first node instead."))
        return self.push_config(wait=SYNC_CONFIG_WAIT)

    @frappe.whitelist()
    def sync_stores(self) -> None:
        """Writes the blob, search and in-memory stores of the cluster's Mail Stores to the running
        cluster. Stalwart opens a store only when it starts, so Restart Nodes applies them. The
        data store is in each node's config.json, which provisioning writes."""

        frappe.only_for("System Manager")
        external.assert_deployed(self, _("sync its stores"))
        self.reload()  # the form sends its unsaved edits too; the saved stores are what is written
        if self.status != "Active":
            frappe.throw(
                _("Only an active cluster's stores can be synced; provision the first node instead.")
            )
        self.get_client().apply(plan.store_operations(self))

    @frappe.whitelist()
    def connect(self) -> dict:
        """An external cluster's way to Active: signs in to the server with the saved URL and
        credentials and pushes the plan. Repeatable, to check a cluster that is Active already."""

        frappe.only_for("System Manager")
        if not self.is_external:
            frappe.throw(_("Only an external cluster is connected; provision the first node instead."))
        self.reload()  # the form sends its unsaved edits too; the saved ones are what is checked
        return external.connect(self)

    def push_config(self, wait: float = PUSH_TIMEOUT) -> dict:
        """The sync itself, under the cluster's push lock; a desk change reaches it through
        ``push.resync_cluster_after_commit``."""

        with push_lock(self.name, wait):
            return self.apply_config()

    def apply_config(self) -> dict:
        """Pushes the plan, then repairs the sending-limit objects and the keys of the trusted
        accounts and the suppressions a failed save or a hand edit left wrong; the caller holds the
        push lock. The keys are in place before the reload, so the rules it loads find them.

        An external cluster has no scanner to read the trusted accounts' keys and does not enforce
        suppressions. Of what it holds under an old name only the disabled role is Mailroom's; the
        rest is its operator's to keep."""

        rendered = plan.cluster_plan(self)
        client = self.get_client()
        old_names.rename_disabled_role(client)
        result = client.apply(rendered)
        quota.sync_send_limits(self)
        if not self.is_external:
            outbound_scan.sync_exempt_accounts(self)
            suppression.sync_keys(self)
            old_names.delete_hooks(client)
        client.reload_settings()
        self.bump_config_version(rendered)
        self.db_set(
            {"last_config_sync_at": now(), "last_config_sync_error": None, "drift_report": None},
            update_modified=False,
        )
        if not self.is_external:
            old_names.delete_unused(client)  # last: a refused delete leaves the new objects live
        return {"created": result.created, "updated": result.updated, "unchanged": result.unchanged}

    @frappe.whitelist()
    def check_drift(self) -> dict:
        frappe.only_for("System Manager")
        report = plan.drift_report(self)
        self.db_set("drift_report", frappe.as_json(report), update_modified=False)
        return report

    @frappe.whitelist()
    def reconcile_directory(self) -> dict:
        """Reports domains/accounts/lists that differ between Mailroom and the cluster; never mutates."""

        frappe.only_for("System Manager")
        return reconcile.directory_report(self)

    @frappe.whitelist()
    def finish_bootstrap(self) -> bool:
        frappe.only_for("System Manager")
        external.assert_deployed(self, _("bootstrap it"))
        return bootstrap.finish_bootstrap(self)

    @frappe.whitelist()
    def rotate_api_key(self) -> None:
        """Mints a fresh management key with the admin credentials and forgets the old one."""

        frappe.only_for("System Manager")
        external.assert_mints_key(self)
        self.reload()  # the form sends its unsaved edits too; only the key is saved
        client = self.get_admin_client()
        old = [
            key["id"]
            for description in (plan.API_KEY_DESCRIPTION, old_names.API_KEY_DESCRIPTION)
            if (key := client.api_keys.find_local(description=description))
        ]
        _, secret = client.api_keys.create_secret(
            Credential(description=plan.API_KEY_DESCRIPTION, permissions=plan.api_key_permissions())
        )
        self.api_key = secret
        self.save(ignore_permissions=True)
        forget_sessions(self)
        if old:
            client.api_keys.delete(old)

    @frappe.whitelist()
    def replace_dkim_keys(self) -> None:
        """Emergency replacement of the default domain's keys after a leak, same selectors.

        Reports and notifications leave from that domain. With a DNS provider on the zone
        Stalwart publishes the new records itself; without one they must be published by hand.
        """

        frappe.only_for("System Manager")
        external.assert_deployed(self, _("replace the keys of its default domain"))
        client = self.get_client()
        domain = client.domains.find_by_name(self.default_domain)
        if not domain:
            frappe.throw(
                _("The cluster does not hold its default domain {0} yet.").format(self.default_domain)
            )
        client.domains.replace_dkim_keys(domain["id"], dkim_algorithms())

    @frappe.whitelist()
    def show_admin_password(self) -> str:
        frappe.only_for("Administrator")
        return self.get_password("admin_password")

    @frappe.whitelist()
    def upgrade_nodes(self) -> list[str]:
        """Upgrades every active node one after the other to the cluster's Stalwart version."""

        frappe.only_for("System Manager")
        external.assert_deployed(self, _("upgrade its nodes"))
        return [bootstrap.upgrade_node(node).name for node in self.get_nodes(("Active",))]

    @frappe.whitelist()
    def upgrade_to_default_version(self) -> list[str]:
        """Sets the cluster to the default Stalwart release and upgrades its nodes."""

        frappe.only_for("System Manager")
        external.assert_deployed(self, _("upgrade its nodes"))
        if not self.is_version_behind:
            frappe.throw(_("This cluster is not behind the default Stalwart version."))
        self.stalwart_version = get_config("stalwart_version")
        self.save()
        return self.upgrade_nodes()

    @frappe.whitelist()
    def restart_nodes(self) -> list[str]:
        """Restarts Stalwart on every running node, in a job each. Gateways keep running."""

        frappe.only_for("System Manager")
        external.assert_deployed(self, _("restart its nodes"))
        nodes = self.get_nodes(server_token.RUNNING_STATUSES)
        return [bootstrap.restart_node(node).name for node in nodes]

    @frappe.whitelist()
    def install_mailroom_tokens(self) -> list[str]:
        """Installs the Mailroom token on every active or draining node and every active
        gateway, and switches on what sends it once all have it."""

        frappe.only_for("System Manager")
        external.assert_deployed(self, _("install Mailroom tokens on them"))
        from mailroom.mail_telemetry.install import install_tokens

        return install_tokens(self)

    @frappe.whitelist()
    def install_outbound_scanners(self) -> list[str]:
        """Installs Rspamd with the current settings on every running node. The milter is switched
        on once all of them have it."""

        frappe.only_for("System Manager")
        external.assert_deployed(self, _("install outbound scanners on them"))
        return rspamd.install_scanners(self)


def on_doctype_update() -> None:
    """A label names the cluster's hosts under its DNS zone."""

    frappe.db.add_unique("Stalwart Cluster", ["dns_zone", "label"])


@contextmanager
def push_lock(cluster: str, wait: float = PUSH_TIMEOUT) -> Iterator[None]:
    """One config push per cluster at a time, so a push that started later never loses to an older
    plan finishing after it. Refuses after ``wait`` seconds."""

    lock = frappe.cache.lock(f"{frappe.local.site}:mailroom:push-config:{cluster}", timeout=PUSH_TIMEOUT)
    if not lock.acquire(blocking_timeout=wait):
        frappe.throw(
            _("Another configuration push to {0} is running; try again in a minute.").format(cluster)
        )
    try:
        yield
    finally:
        release_push_lock(lock, cluster)


def release_push_lock(lock, cluster: str) -> None:
    """A push that outlived the lock lost its turn; that is logged, and an error the push raised
    is left to surface instead."""

    try:
        lock.release()
    except LockNotOwnedError:
        log_error("Config push outlived its lock", f"The push to {cluster} took over {PUSH_TIMEOUT} seconds.")


def check_all_clusters() -> None:
    """Daily: drift reports for active clusters."""

    for name in frappe.get_all("Stalwart Cluster", {"status": "Active", "enabled": 1}, pluck="name"):
        cluster = frappe.get_doc("Stalwart Cluster", name)
        try:
            cluster.check_drift()
        except Exception:
            log_exception(f"Drift check failed for {name}", cluster)
