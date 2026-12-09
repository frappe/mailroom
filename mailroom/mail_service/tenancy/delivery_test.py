import time

from frappe.model.document import Document

from mailroom.mail_service.stalwart import get_client

STEP_TIMEOUT = 10  # seconds Stalwart gives each lookup, connection and SMTP reply
TOTAL_TIMEOUT = 60  # seconds before Mailroom stops reading, so one test cannot hold a worker longer
CLIENT_TIMEOUT = (15.0, STEP_TIMEOUT + 20.0)  # connect, and the longest wait for the next stage


def get_delivery_test(cluster: Document, target: str) -> dict:
    """Stalwart's Delivery Test from the cluster to ``target``, an address or a domain.

    An address is deliverable once a mail server of its domain accepts it as a recipient; a domain
    once one of its mail servers takes a connection, STARTTLS and EHLO.
    """

    client = get_client(cluster, timeout=CLIENT_TIMEOUT)
    stages = client.get_delivery_stages(target, STEP_TIMEOUT, time.monotonic() + TOTAL_TIMEOUT)
    types = {stage.get("type") for stage in stages}
    success = "rcptToSuccess" if "@" in target else "quitCompleted"
    return {
        "target": target,
        "deliverable": success in types,
        "completed": "completed" in types,
        "stages": [stage for stage in stages if stage.get("type") != "completed"],
    }
