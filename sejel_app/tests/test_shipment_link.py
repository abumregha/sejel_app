import frappe
from frappe.tests.utils import FrappeTestCase


class TestShipmentArrivalLink(FrappeTestCase):
    """Verifies the invariant described in docs/BUSINESS_INVARIANTS.md §3 and
    the design in docs/superpowers/specs/2026-10-27-shipment-form-unification-design.md §4.

    The scheduled line (PR-15-F-05) and its arriving load are one pair. The
    unified shipment form records an arrival as Delivery.shipment_schedule set;
    the guards keep that link one-to-one so the monthly report merges a scheduled
    row with its load instead of double-counting both.
    """

    def setUp(self):
        suffix = frappe.utils.random_string(5)
        self.fuel = frappe.get_doc(
            {"doctype": "Fuel Type", "fuel_name": "بنزين QA " + suffix}
        ).insert(ignore_permissions=True)
        self.station = frappe.get_doc(
            {"doctype": "Station", "station_name": "محطة QA " + suffix}
        ).insert(ignore_permissions=True)
        self.deposit = frappe.get_doc({
            "doctype": "Station Deposit",
            "station": self.station.name,
            "invoice_number": "INV-" + frappe.utils.random_string(4),
            "invoice_date": "2026-10-01",
            "deposit_amount": 200000,
            "fuel_product": self.fuel.name,
        }).insert(ignore_permissions=True)

    def _schedule(self, deposit=None, **over):
        data = {
            "doctype": "Shipment Schedule",
            "station": self.station.name,
            "invoice_number": "INV-" + frappe.utils.random_string(4),
            "fuel_type": self.fuel.name,
            "quantity": 40000,
            "expected_shipping_date": "2026-10-01",
        }
        if deposit:
            data["deposit"] = deposit
        data.update(over)
        return frappe.get_doc(data).insert(ignore_permissions=True)

    def _delivery(self, sched, **over):
        data = {
            "doctype": "Delivery",
            "station": self.station.name,
            "shipment_schedule": sched.name,
            "requested_quantity": 40000,
            "expected_quantity": 40000,
            "order_date": "2026-10-02 08:00:00",
            "pre_reading": 100000,
            "post_reading": 139900,
        }
        data.update(over)
        return frappe.get_doc(data).insert(ignore_permissions=True)

    def _unscheduled_delivery(self, fuel_type=None, **over):
        data = {
            "doctype": "Delivery",
            "station": self.station.name,
            "fuel_type": fuel_type or self.fuel.name,
            "requested_quantity": 40000,
            "expected_quantity": 40000,
            "order_date": "2026-10-02 08:00:00",
            "is_unscheduled": 1,
        }
        data.update(over)
        return frappe.get_doc(data).insert(ignore_permissions=True)
    # ---- Existing schedule↔delivery link guards ----

    def test_cannot_link_a_schedule_that_is_already_delivered(self):
        already = self._schedule(deposit=self.deposit.name)
        d1 = self._delivery(already)
        already.delivery = d1.name
        already.status = "delivered"
        already.arrival_date = "2026-10-02"
        already.save()
        sched2 = self._schedule(deposit=self.deposit.name)
        d = frappe.get_doc({
            "doctype": "Delivery",
            "station": self.station.name,
            "shipment_schedule": sched2.name,
            "requested_quantity": 40000,
            "expected_quantity": 40000,
            "order_date": "2026-10-02 08:00:00",
        }).insert(ignore_permissions=True)
        d.shipment_schedule = already.name
        self.assertRaises(frappe.ValidationError, d.save)

    def test_cannot_link_the_same_delivery_to_two_schedules(self):
        sched = self._schedule(deposit=self.deposit.name)
        d = self._unscheduled_delivery()
        d.shipment_schedule = sched.name
        d.save()
        sched2 = self._schedule(deposit=self.deposit.name)
        d.shipment_schedule = sched2.name
        self.assertRaises(frappe.ValidationError, d.save)

    # ---- Positive: confirmed arrival keeps the pair one-to-one ----

    def test_confirmed_arrival_keeps_pair_one_to_one(self):
        sched = self._schedule(deposit=self.deposit.name)
        d = self._delivery(sched, request_date="2026-10-02")
        d.shipment_schedule = sched.name
        d.save()
        sched.delivery = d.name
        sched.status = "delivered"
        sched.arrival_date = "2026-10-02"
        sched.save()

        sched = frappe.get_doc("Shipment Schedule", sched.name)
        d = frappe.get_doc("Delivery", d.name)
        self.assertEqual(sched.status, "delivered")
        self.assertEqual(sched.delivery, d.name)
        self.assertEqual(d.shipment_schedule, sched.name)

        self.assertEqual(
            frappe.db.count("Shipment Schedule", {"delivery": d.name}),
            1,
            "no other schedule should point at this delivery",
        )
        self.assertEqual(
            frappe.db.count("Delivery", {"shipment_schedule": sched.name}),
            1,
            "no other delivery should point at this schedule",
        )

    # ---- Invariant: Deposit-first rule for new rows + auto-link matching ----

    def test_new_row_requires_deposit_or_matching_invoice(self):
        sched = frappe.get_doc({
            "doctype": "Shipment Schedule",
            "station": self.station.name,
            "fuel_type": self.fuel.name,
            "quantity": 40000,
            "expected_shipping_date": "2026-10-01",
        })
        self.assertRaises(frappe.ValidationError, sched.insert)

    def test_new_row_with_matching_invoice_auto_links_deposit(self):
        sched = self._schedule(invoice_number=self.deposit.invoice_number, deposit=None)
        self.assertEqual(sched.deposit, self.deposit.name)

    def test_new_row_with_non_matching_invoice_rejected(self):
        sched = frappe.get_doc({
            "doctype": "Shipment Schedule",
            "station": self.station.name,
            "fuel_type": self.fuel.name,
            "quantity": 40000,
            "expected_shipping_date": "2026-10-01",
            "invoice_number": "NO-DEPOSIT-999",
        })
        self.assertRaises(frappe.ValidationError, sched.insert)

    # ---- Invariant: delivered status gate ----

    def test_cannot_mark_delivered_without_linked_delivery(self):
        sched = self._schedule(deposit=self.deposit.name)
        sched.status = "delivered"
        self.assertRaises(frappe.ValidationError, sched.save)

    # ---- Invariant: arrival creates the pair + Stock Entry on confirmation ----

    def test_confirmed_arrival_creates_stock_entry(self):
        sched = self._schedule(deposit=self.deposit.name)
        d = self._delivery(sched)
        sched.status = "delivered"
        sched.delivery = d.name
        sched.arrival_date = "2026-10-02"
        sched.save()

        sched = frappe.get_doc("Shipment Schedule", sched.name)
        d = frappe.get_doc("Delivery", d.name)
        self.assertEqual(sched.status, "delivered")
        self.assertEqual(sched.delivery, d.name)
        self.assertEqual(d.shipment_schedule, sched.name)

        entries = frappe.get_all(
            "Stock Entry",
            filters={"shipment_schedule": sched.name},
            fields=["name"],
        )
        self.assertEqual(len(entries), 1, "exactly one Stock Entry per confirmed arrival")
        if entries:
            se = frappe.get_doc("Stock Entry", entries[0].name)
            self.assertEqual(se.entry_type, "delivery")
            self.assertEqual(se.station, sched.station)
            self.assertEqual(se.source, d.name)
            self.assertEqual(se.total_amount, sched.total_amount)
            self.assertEqual(se.status, "submitted")

