from mailroom.mail_service.doctype.blocklist.blocklist import add_default_blocklists


def execute() -> None:
    """The site gets the well-known blocklists, which the daily Blocklist Check asks."""

    add_default_blocklists()
