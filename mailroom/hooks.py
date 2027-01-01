app_name = "mailroom"
app_title = "Mailroom"
app_publisher = "Frappe"
app_description = "Deploys and manages Stalwart mail clusters"
app_email = "developers@frappe.io"
app_license = "agpl-3.0"

# Send non-GET requests for this app's endpoints as native `application/json`
# bodies instead of form-encoded, per-key JSON-stringified values.
use_json_request_body = True

# ============================================================================
# Lifecycle
# ============================================================================
before_install = "mailroom.install.before_install"
after_install = "mailroom.install.after_install"
after_migrate = "mailroom.install.after_migrate"
after_app_install = "mailroom.install.after_app_install"
before_app_uninstall = "mailroom.install.before_app_uninstall"
after_request = ["mailroom.api.tenant.trim_errors"]
auth_hooks = ["mailroom.api.tenant.authenticate", "mailroom.api.telemetry.authenticate"]

# ============================================================================
# Permissions: a tenant's requests reach only the rows of that tenant
# ============================================================================
PERMISSIONS = "mailroom.mail_service.tenancy.permissions"
TENANT_OWNED_DOCTYPES = (
    "Mail Domain",
    "Mail Account",
    "Mail Group",
    "Mailing List",
    "Mailing List Recipient",
    "DMARC Report",
    "TLS Report",
)
permission_query_conditions = {
    "Mail Tenant": f"{PERMISSIONS}.tenant_query_conditions",
    **{doctype: f"{PERMISSIONS}.tenant_document_query_conditions" for doctype in TENANT_OWNED_DOCTYPES},
}
has_permission = {
    "Mail Tenant": f"{PERMISSIONS}.has_tenant_permission",
    **{doctype: f"{PERMISSIONS}.has_tenant_document_permission" for doctype in TENANT_OWNED_DOCTYPES},
}
doc_events = {"User": {"validate": f"{PERMISSIONS}.keep_tenant_role"}}

# ============================================================================
# Scheduled tasks
# ============================================================================
scheduler_events = {
    "cron": {
        "*/5 * * * *": [
            "mailroom.mailroom.doctype.server_job.server_job.retry_failed_jobs",
            "mailroom.mail_service.doctype.stalwart_node.stalwart_node.poll_pending_nodes",
            "mailroom.mail_service.doctype.egress_gateway.egress_gateway.poll_pending_gateways",
            "mailroom.mail_telemetry.warehouse.load_staged_batches",
            "mailroom.mail_telemetry.alerts.check_server_alerts",
            "mailroom.mail_telemetry.alerts.check_ip_blocklists",
            "mailroom.mail_service.tenancy.status_sync.sync_pending_tenants",
            "mailroom.mail_service.doctype.egress_ip_warmup.egress_ip_warmup.update_warmups",
        ],
    },
    "hourly": [
        "mailroom.mail_service.doctype.mail_domain.mail_domain.refresh_rotating_domains",
        "mailroom.mail_service.doctype.mail_domain.mail_domain.verify_unverified_domains",
        "mailroom.mail_service.doctype.dmarc_report.dmarc_report.fetch_all_clusters",
        "mailroom.mail_service.doctype.tls_report.tls_report.fetch_all_clusters",
        "mailroom.mail_service.doctype.arf_report.arf_report.fetch_all_clusters",
        "mailroom.mail_service.doctype.blocklist_check.blocklist_check.check_sending_addresses",
    ],
    "daily": [
        "mailroom.mailroom.doctype.dns_record.dns_record.verify_all_dns_records",
        "mailroom.mail_service.doctype.stalwart_cluster.stalwart_cluster.check_all_clusters",
        "mailroom.mail_service.doctype.stalwart_node.stalwart_node.verify_all_ptr_records",
        "mailroom.mail_service.doctype.egress_ip_pool.egress_ip_pool.verify_all_ptr_records",
        "mailroom.mail_service.doctype.dmarc_report.dmarc_report.prune_expired_reports",
        "mailroom.mail_service.doctype.tls_report.tls_report.prune_expired_reports",
        "mailroom.mail_service.doctype.arf_report.arf_report.prune_expired_reports",
        "mailroom.mail_service.doctype.mail_delivery_test.mail_delivery_test.prune_expired_tests",
        "mailroom.mail_service.doctype.blocklist_check.blocklist_check.check_dns_zones",
        "mailroom.mail_service.doctype.blocklist_check.blocklist_check.prune_expired_checks",
        "mailroom.mail_telemetry.warehouse.prune_expired_rows",
        "mailroom.mail_service.doctype.mail_usage.mail_usage.prune_usage_job",
        "mailroom.mail_service.tenancy.limit_steps.raise_aged_tenants",
        "mailroom.mail_service.tenancy.sending_review.review_tenants",
    ],
}

# Execution history points back at its server, billing history and complaints at their account and
# tenant, delivery tests at their tenant, and blocklist checks at their server and blocklists; none may
# block deleting what it points at, nor go with it. A cluster's send limits do go with it, but its
# on_trash deletes them: the desk's delete-with-linked dialog would delete the default limit first.
ignore_links_on_delete = [
    "Server Job",
    "Mail Send Limit",
    "Mail Usage",
    "ARF Report",
    "Mail Delivery Test",
    "Blocklist Check",
    "Blocklist Check Result",
]

# Frappe v17 gives a new user a random ID. The tests still create users by email and use it as the ID.
email_as_user_id_in_tests = True

export_python_type_annotations = True
require_type_annotated_api_methods = True
