"""A new tenant's limits: it starts at the first Tenant Limit Step, no account of it has more than
its Max Daily Send Limit, and an operator, its client or the daily job raises the limits."""

import frappe
from frappe.utils import add_days, now_datetime

from mailroom.api import tenant as tenant_api
from mailroom.api.client import tenants
from mailroom.api.mail import accounts, domains
from mailroom.api.tenant import InvalidInputError
from mailroom.mail_service.cluster import quota
from mailroom.mail_service.tenancy import limit_steps
from mailroom.mail_service.tests.fixtures import make_tenant
from mailroom.mail_service.tests.test_client_api import ClientFixtures
from mailroom.mail_service.tests.test_tenant_api import TenantApiTestCase
from mailroom.patches import add_default_tenant_limit_steps

STEPS = [(0, 50), (7, 250), (30, 500)]
# The tenant's age, then its limits in the order of ``limit_steps.LIMITS``.
ALL_LIMITS = [(0, 50, 1, 5, 2, 3, 10), (7, 250, 2, 25, 0, 6, 20)]
TITLE = "new.frappe.test"


def add_step(days: int, *limits: int) -> frappe.model.document.Document:
    """A step for a tenant's age, with as many of ``limit_steps.LIMITS`` as it sets."""

    step = {"doctype": limit_steps.STEP, "tenant_age_days": days}
    return frappe.get_doc({**step, **dict(zip(limit_steps.LIMITS, limits, strict=False))}).insert()


def set_steps(steps: list[tuple]) -> None:
    frappe.db.delete(limit_steps.STEP)
    for step in steps:
        add_step(*step)


def get_limits(tenant) -> tuple:
    return tuple(tenant.get(field) for field in limit_steps.LIMITS)


class NewTenantTestCase(TenantApiTestCase):
    """A tenant created under ``STEPS``, with a live domain and two accounts."""

    def setUp(self) -> None:
        super().setUp()
        frappe.set_user("Administrator")
        set_steps(STEPS)
        self.new = make_tenant(self.cluster, TITLE)
        self.act_as(self.new)
        domains.create_domain("newco.com")
        self.verify("newco.com")
        for name in ("alice", "bob"):
            accounts.create_account(f"{name}@newco.com", "secret-pw")
        frappe.set_user("Administrator")

    def reload(self) -> frappe.model.document.Document:
        return frappe.get_doc("Mail Tenant", self.new.name)

    def raise_to(self, limit: int) -> frappe.model.document.Document:
        tenant = self.reload()
        tenant.max_daily_send_limit = limit
        return tenant.save()

    def set_age(self, tenant, days: int) -> None:
        tenant.db_set("creation", add_days(now_datetime(), -days), update_modified=False)

    def limit(self, value: int) -> str:
        return f"{self.cluster.name}-{value}"

    def daily(self, email: str) -> int:
        return frappe.db.get_value("Mail Account", email, "daily_send_limit")

    def limit_keys(self) -> dict[str, str]:
        return {
            key["key"]: key["value"]
            for key in self.fake.all(quota.LOOKUP_KEY)
            if key["namespace"] == quota.LIMIT_NAMESPACE
        }


class TestNewTenantLimit(NewTenantTestCase):
    def test_a_new_tenant_starts_at_the_first_step(self) -> None:
        limits = self.reload().to_api()["limits"]
        self.assertEqual(
            (limits["max_daily_send_limit"], limits["default_daily_send_limit"], limits["send_limits"]),
            (50, 50, [50]),
        )
        self.assertEqual(self.daily("alice@newco.com"), 50)
        # One made with a limit of its own keeps it, and the tenants that exist are not touched.
        self.assertEqual(
            make_tenant(self.cluster, "big.frappe.test", max_daily_send_limit=500)
            .reload()
            .max_daily_send_limit,
            500,
        )
        self.assertEqual(self.tenant.reload().max_daily_send_limit, 0)

    def test_a_new_tenant_takes_every_limit_that_the_first_step_sets(self) -> None:
        set_steps(ALL_LIMITS)
        tenant = make_tenant(self.cluster, "small.frappe.test").reload()
        self.assertEqual(get_limits(tenant), (50, 1, 5, 2, 3, 10))
        # A limit that its creator names is kept, and one that the step leaves at 0 is unlimited.
        set_steps([(0, 50, 1, 0)])
        tenant = make_tenant(self.cluster, "big.frappe.test", max_domains=4, max_groups=7).reload()
        self.assertEqual(get_limits(tenant), (50, 4, 0, 7, 0, 0))

    def test_without_steps_a_new_tenant_has_no_limits(self) -> None:
        set_steps([])
        tenant = make_tenant(self.cluster, "free.frappe.test")
        self.assertEqual(get_limits(tenant.reload()), (0, 0, 0, 0, 0, 0))
        self.assertEqual(tenant.to_api()["limits"]["send_limits"][-1], 100000)

    def test_a_first_step_under_the_cluster_s_default_becomes_the_tenant_s_default(self) -> None:
        frappe.get_doc(
            {"doctype": "Mail Send Limit", "cluster": self.cluster.name, "daily_limit": 20}
        ).insert()
        set_steps([(0, 20), (7, 250)])
        tenant = make_tenant(self.cluster, "small.frappe.test")
        self.assertEqual((tenant.max_daily_send_limit, tenant.default_send_limit), (20, self.limit(20)))
        set_steps([(0, 5)])
        self.assertRaisesRegex(
            frappe.ValidationError,
            "has no Mail Send Limit of 5 recipients a day or less",
            make_tenant,
            self.cluster,
            "tiny.frappe.test",
        )

    def test_a_tenant_that_sets_its_limits_stays_within_the_ceiling(self) -> None:
        self.raise_to(250)
        self.act_as(self.new)
        created = accounts.create_account("carol@newco.com", "secret-pw", daily_send_limit=50)
        self.assertEqual(created["daily_send_limit"], 50)
        for call in (
            lambda: accounts.create_account("dave@newco.com", "secret-pw", daily_send_limit=500),
            lambda: accounts.update_account("carol@newco.com", daily_send_limit=500),
            lambda: tenant_api.update_tenant_profile(default_daily_send_limit=500),
        ):
            self.assertRaisesRegex(
                frappe.ValidationError, "Daily Send Limit must be one of 50, 250, not 500\\.", call
            )
        self.assertFalse(frappe.db.exists("Mail Account", "dave@newco.com"))
        self.assertEqual(
            accounts.update_account("carol@newco.com", daily_send_limit=250)["daily_send_limit"], 250
        )

    def test_an_operator_stays_within_the_ceiling_too(self) -> None:
        account = frappe.get_doc("Mail Account", "alice@newco.com")
        account.send_limit = self.limit(250)
        self.assertRaisesRegex(
            frappe.ValidationError,
            "cannot have a send limit of 250: the Max Daily Send Limit of its tenant is 50",
            account.save,
        )
        tenant = self.reload()
        tenant.default_send_limit = self.limit(250)
        self.assertRaisesRegex(
            frappe.ValidationError,
            "Default Send Limit cannot be above the Max Daily Send Limit of 50",
            tenant.save,
        )
        # An account that keeps its limit is saved whatever the ceiling.
        account.reload()
        account.display_name = "Alice"
        account.save()


class TestRaisedLimit(NewTenantTestCase):
    def test_a_raise_takes_the_default_and_the_accounts_at_the_old_ceiling(self) -> None:
        tenant = self.raise_to(250)
        self.assertEqual(tenant.default_send_limit, self.limit(250))
        self.assertEqual((self.daily("alice@newco.com"), self.daily("bob@newco.com")), (250, 250))
        self.assertEqual(self.limit_keys(), {"alice@newco.com": "250", "bob@newco.com": "250"})
        self.assertEqual(tenant.to_api()["limits"]["send_limits"], [50, 250])

        # An account and a default set lower stay where they were put.
        bob = frappe.get_doc("Mail Account", "bob@newco.com")
        bob.send_limit = self.limit(50)
        bob.save()
        tenant = self.reload()
        tenant.default_send_limit = self.limit(50)
        tenant.save()
        tenant = self.raise_to(500)
        self.assertEqual(tenant.default_send_limit, self.limit(50))
        self.assertEqual((self.daily("alice@newco.com"), self.daily("bob@newco.com")), (500, 50))
        self.assertEqual(self.limit_keys(), {"alice@newco.com": "500"})

    def test_a_ceiling_between_two_limits_holds_the_accounts_at_the_lower(self) -> None:
        tenant = self.raise_to(300)
        self.assertEqual(tenant.default_send_limit, self.limit(250))
        self.assertEqual(self.daily("alice@newco.com"), 250)
        self.assertEqual(tenant.to_api()["limits"]["send_limits"], [50, 250])

    def test_lifting_the_ceiling_moves_nothing(self) -> None:
        tenant = self.raise_to(0)
        self.assertEqual(tenant.default_send_limit, self.limit(50))
        self.assertEqual(self.daily("alice@newco.com"), 50)
        self.assertEqual(tenant.to_api()["limits"]["send_limits"][-1], 100000)

    def test_a_ceiling_is_not_lowered_under_what_the_tenant_has(self) -> None:
        self.raise_to(250)
        self.assertRaisesRegex(
            frappe.ValidationError,
            "Default Send Limit cannot be above the Max Daily Send Limit of 50",
            self.raise_to,
            50,
        )
        tenant = self.reload()
        tenant.default_send_limit = self.limit(50)
        tenant.max_daily_send_limit = 50
        self.assertRaisesRegex(
            frappe.ValidationError, "2 accounts of tenant .* have a send limit above 50", tenant.save
        )
        tenant.reload()
        for email in ("alice@newco.com", "bob@newco.com"):
            account = frappe.get_doc("Mail Account", email)
            account.send_limit = self.limit(50)
            account.save()
        tenant.default_send_limit = self.limit(50)
        tenant.max_daily_send_limit = 50
        tenant.save()
        self.assertEqual(self.reload().max_daily_send_limit, 50)
        # A tenant without a ceiling gets one only once its accounts fit.
        self.raise_to(0)
        account.send_limit = self.limit(1000)
        account.save()
        self.assertRaisesRegex(frappe.ValidationError, "1 accounts of tenant", self.raise_to, 500)
        self.assertRaisesRegex(frappe.ValidationError, "cannot be negative", self.raise_to, -1)


class TestRaiseJob(NewTenantTestCase):
    def test_the_job_moves_a_tenant_to_the_step_its_age_has_reached(self) -> None:
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 50)  # a new tenant stays
        self.set_age(self.new, 7)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 250)
        self.assertEqual(self.daily("alice@newco.com"), 250)
        self.assertEqual(self.limit_keys()["alice@newco.com"], "250")
        self.set_age(self.new, 400)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 500)  # the last step

    def test_the_job_sets_every_limit_that_a_step_sets(self) -> None:
        set_steps(ALL_LIMITS)
        tenant = make_tenant(self.cluster, "small.frappe.test", max_accounts=40)
        tenant.db_set("max_mailing_lists", 0)  # a new tenant cannot be made with one unlimited
        self.assertEqual(get_limits(tenant.reload()), (50, 1, 40, 2, 0, 10))
        self.set_age(tenant, 7)
        limit_steps.raise_aged_tenants()
        # Accounts above the step come down and unlimited lists get a limit; the step sets no groups.
        self.assertEqual(get_limits(tenant.reload()), (250, 2, 25, 2, 6, 20))

    def test_the_job_holds_a_tenant_to_the_steps_whatever_its_limits_were(self) -> None:
        self.raise_to(1000)
        self.assertEqual(self.daily("alice@newco.com"), 1000)
        self.set_age(self.new, 7)
        suspended = make_tenant(self.cluster, "held.frappe.test")
        self.set_age(suspended, 400)
        suspended.db_set("status", "Suspended")
        limit_steps.raise_aged_tenants()
        tenant = self.reload()
        self.assertEqual((tenant.max_daily_send_limit, tenant.default_send_limit), (250, self.limit(250)))
        self.assertEqual(self.daily("alice@newco.com"), 250)  # the accounts come down with it
        self.assertEqual(self.limit_keys()["alice@newco.com"], "250")
        self.assertEqual(suspended.reload().max_daily_send_limit, 50)

        self.raise_to(0)  # a lifted limit is set back as well
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 250)

    def test_the_job_leaves_a_tenant_alone_while_its_raise_is_off(self) -> None:
        self.assertEqual(self.reload().raise_limits_with_age, 1)  # on for a new tenant
        self.set_age(self.new, 7)
        self.new.db_set("raise_limits_with_age", 0)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 50)
        self.assertEqual(self.raise_to(250).max_daily_send_limit, 250)  # an operator still raises it
        self.set_age(self.new, 400)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 250)
        self.new.db_set("raise_limits_with_age", 1)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 500)

    def test_without_steps_the_job_does_nothing(self) -> None:
        set_steps([])
        self.set_age(self.new, 400)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 50)

    def test_a_tenant_that_fails_holds_no_other_back(self) -> None:
        other = make_tenant(self.cluster, "next.frappe.test")
        for tenant in (self.new, other):
            self.set_age(tenant, 7)
        # Its ceiling has no limit of the cluster within it, so its raise fails.
        frappe.db.set_value("Mail Tenant", self.new.name, "max_daily_send_limit", 5)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 5)
        self.assertEqual(other.reload().max_daily_send_limit, 250)
        log = frappe.get_all("Error Log", pluck="method", order_by="creation desc", limit_page_length=1)
        self.assertIn(f"Limits of tenant {self.new.name} were not set", log[0])


class TestTenantLimitSteps(NewTenantTestCase):
    def test_the_steps_start_at_a_new_tenant_and_never_lower_a_limit(self) -> None:
        set_steps([])
        self.assertRaisesRegex(frappe.ValidationError, "must be for a tenant age of 0 days", add_step, 7, 250)
        set_steps([(0, 50, 3), (7, 250)])
        self.assertEqual(frappe.get_all(limit_steps.STEP, pluck="name"), ["Day 0", "Day 7"])
        self.assertRaises(frappe.DuplicateEntryError, add_step, 7, 500)
        for step, message in (
            ((30, 20), "The Max Daily Send Limit of the Tenant Limit Step at 30 days is below"),
            ((30, 500, 2), "The Max Domains of the Tenant Limit Step at 30 days is below"),
            ((3, 300), "The Max Daily Send Limit of the Tenant Limit Step at 7 days is below"),
        ):
            with self.subTest(step=step):
                self.assertRaisesRegex(frappe.ValidationError, message, add_step, *step)

        # A saved step is checked against the others too, and keeps its age.
        first = frappe.get_doc(limit_steps.STEP, "Day 0")
        first.max_daily_send_limit = 300
        self.assertRaisesRegex(frappe.ValidationError, "at 7 days is below", first.save)
        first.reload()
        first.tenant_age_days = 3
        self.assertRaises(frappe.CannotChangeConstantError, first.save)

    def test_the_form_shows_the_limits_read_only_while_the_job_sets_them(self) -> None:
        meta = frappe.get_meta("Mail Tenant")
        for field in limit_steps.LIMITS:
            with self.subTest(field=field):
                self.assertEqual(meta.get_field(field).read_only_depends_on, "eval:doc.raise_limits_with_age")

    def test_a_tenant_reaches_the_last_limit_that_a_step_sets(self) -> None:
        set_steps([(0, 50, 1), (7, 250), (30, 500, 3)])
        reached = [limit_steps.get_step_limits(days) for days in (0, 29, 30, 9999)]
        self.assertEqual([limits["max_daily_send_limit"] for limits in reached], [50, 250, 500, 500])
        # A step that leaves a limit at 0 does not set it: the one before holds.
        self.assertEqual([limits["max_domains"] for limits in reached], [1, 1, 3, 3])
        self.assertNotIn("max_accounts", reached[-1])

    def test_the_step_for_a_new_tenant_is_deleted_last(self) -> None:
        first = frappe.get_doc(limit_steps.STEP, "Day 0")
        self.assertRaisesRegex(frappe.ValidationError, "before the one for 0 days", first.delete)
        for name in ("Day 30", "Day 7", "Day 0"):
            frappe.delete_doc(limit_steps.STEP, name)
        self.assertEqual(limit_steps.get_steps(), [])

    def test_the_default_steps_are_added_only_where_there_are_none(self) -> None:
        limit_steps.add_default_steps()
        self.assertEqual(self.steps(), [(*step, 0, 0, 0, 0, 0) for step in STEPS])
        set_steps([])
        limit_steps.add_default_steps()
        self.assertEqual(self.steps(), list(limit_steps.DEFAULT_STEPS))

    def test_the_patch_adds_the_default_steps_and_holds_the_tenants_that_exist(self) -> None:
        set_steps([])
        add_default_tenant_limit_steps.execute()
        self.assertEqual(self.steps(), list(limit_steps.DEFAULT_STEPS))
        self.assertEqual(self.reload().raise_limits_with_age, 0)
        self.set_age(self.new, 9999)
        limit_steps.raise_aged_tenants()
        self.assertEqual(self.reload().max_daily_send_limit, 50)

    @staticmethod
    def steps() -> list[tuple]:
        return [
            (step["tenant_age_days"], *(step[field] for field in limit_steps.LIMITS))
            for step in limit_steps.get_steps()
        ]


class TestClientRaisesLimit(ClientFixtures, TenantApiTestCase):
    def setUp(self) -> None:
        super().setUp()
        frappe.set_user("Administrator")
        set_steps(STEPS)
        self.act_as_client()

    def test_a_client_s_new_tenant_starts_at_the_first_step_unless_it_names_a_limit(self) -> None:
        self.assertEqual(self.create()["limits"]["max_daily_send_limit"], 50)
        self.assertEqual(self.create("suite-3", limits={"max_accounts": 3})["limits"]["max_accounts"], 3)
        known = self.create("suite-2", limits={"max_daily_send_limit": 500})
        self.assertEqual(known["limits"]["max_daily_send_limit"], 500)
        self.assertEqual(known["limits"]["default_daily_send_limit"], 50)  # the cluster's default
        unlimited = self.create("suite-4", limits={"max_daily_send_limit": 0})["limits"]
        self.assertEqual((unlimited["max_daily_send_limit"], unlimited["send_limits"][-1]), (0, 100000))

    def test_a_client_raises_and_lifts_its_tenant_s_limit(self) -> None:
        tenant = self.create()["tenant"]
        raised = tenants.update_tenant(tenant, limits={"max_daily_send_limit": 250})["limits"]
        self.assertEqual(
            (raised["max_daily_send_limit"], raised["default_daily_send_limit"], raised["send_limits"]),
            (250, 250, [50, 250]),
        )
        lifted = tenants.update_tenant(tenant, limits={"max_daily_send_limit": 0})["limits"]
        self.assertEqual((lifted["max_daily_send_limit"], lifted["send_limits"][-1]), (0, 100000))
        for value in (2.5, "250", -1):
            with self.subTest(value=value):
                self.assertRaises(
                    InvalidInputError, tenants.update_tenant, tenant, limits={"max_daily_send_limit": value}
                )
        self.act_as_client(self.rival)
        self.assertRaises(
            frappe.DoesNotExistError, tenants.update_tenant, tenant, limits={"max_daily_send_limit": 250}
        )
