import frappe
from frappe.tests.utils import FrappeTestCase

from sejel_app.api import dashboard, shipments as api
from sejel_app.sejel_app.doctype.shipment.shipment import get_station_deposit_balance


class TestDepositBalanceRecord(FrappeTestCase):
	"""Arrival-based deposit balance record and dashboard indicator (company-only)."""

	def setUp(self):
		self.suffix = frappe.utils.random_string(6).lower()
		self.fuel = frappe.get_doc({
			"doctype": "Fuel Type", "fuel_name": "بنزين QA " + self.suffix,
		}).insert(ignore_permissions=True)
		self.company = frappe.get_doc({
			"doctype": "Marketing Company", "company_name": "شركة QA " + self.suffix,
			"deposits_enabled": 1, "require_invoice_number": 0,
			"shortage_gap_tolerance_liters": 200, "pending_invoice_alert_days": 7,
		}).insert(ignore_permissions=True)
		self.station = frappe.get_doc({
			"doctype": "Station", "station_name": "محطة QA " + self.suffix,
			"marketing_company": self.company.name, "day_close_time": "23:00",
		}).insert(ignore_permissions=True)
		self.deposit = frappe.get_doc({
			"doctype": "Station Deposit", "station": self.station.name,
			"invoice_number": "DEP-" + self.suffix, "invoice_date": "2026-11-01",
			"deposit_amount": 100000, "fuel_product": self.fuel.name,
		}).insert(ignore_permissions=True)

	def _shipment(self, qty, status):
		data = {
			"doctype": "Shipment", "station": self.station.name,
			"fuel_type": self.fuel.name, "shipment_date": "2026-11-10",
			"invoice_number": "INV-" + frappe.utils.random_string(5),
			"invoiced_qty": qty, "unit_price": 2.5, "deposit": self.deposit.name,
			"status": status,
		}
		if status == "received":
			data["measured_qty"] = qty
		return frappe.get_doc(data).insert(ignore_permissions=True)

	def _user(self, local, role, company=None, station=None):
		email = f"qa.{local}.{self.suffix}@test.local"
		data = {
			"doctype": "User", "email": email, "username": email.split("@")[0],
			"first_name": "QA", "send_welcome_email": 0, "user_type": "System User",
			"roles": [{"role": role}],
		}
		if company:
			data["sejel_company"] = company.name
		if station:
			data["sejel_station"] = station
		frappe.get_doc(data).insert(ignore_permissions=True)
		return email

	def _as(self, user, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def test_balance_deducts_only_on_arrival(self):
		first = self._shipment(10000, "received")
		record = get_station_deposit_balance(self.station.name)
		self.assertTrue(record["enabled"])
		self.assertEqual(record["deposit_total"], 100000)
		self.assertEqual(record["deducted_total"], 25000)
		self.assertEqual(record["pending_total"], 0)
		self.assertEqual(record["balance"], 75000)
		self.assertEqual(record["last_arrival"]["amount"], 25000)
		self.assertEqual(record["last_arrival"]["reference"], first.invoice_number)
		self.assertEqual(record["entries"][0]["type"], "shipment")
		self.assertEqual(record["entries"][0]["balance"], 75000)
		self.assertEqual(record["entries"][1]["type"], "deposit")
		self.assertEqual(record["entries"][1]["balance"], 100000)

		pending = self._shipment(4000, "scheduled")
		record = get_station_deposit_balance(self.station.name)
		self.assertEqual(record["balance"], 75000)
		self.assertEqual(record["pending_total"], 10000)
		self.assertEqual(record["balance_including_pending"], 65000)
		pending_entry = next(e for e in record["entries"] if e["reference"] == pending.invoice_number)
		self.assertFalse(pending_entry["deducted"])
		self.assertIsNone(pending_entry["balance"])

		pending.status = "received"
		pending.measured_qty = 4000
		pending.save(ignore_permissions=True)
		record = get_station_deposit_balance(self.station.name)
		self.assertEqual(record["balance"], 65000)
		self.assertEqual(record["deducted_total"], 35000)
		self.assertEqual(record["pending_total"], 0)
		self.assertEqual(record["last_arrival"]["amount"], 10000)

	def test_disabled_deposits_return_empty_record(self):
		self.company.deposits_enabled = 0
		self.company.save(ignore_permissions=True)
		record = get_station_deposit_balance(self.station.name)
		self.assertFalse(record["enabled"])
		self.assertEqual(record["balance"], 0)
		self.assertEqual(record["entries"], [])

	def test_record_and_dashboard_are_company_only(self):
		self._shipment(10000, "received")
		company_user = self._user("cb", "Sejel Company", company=self.company)
		unbound = self._user("cu", "Sejel Company")
		supervisor = self._user("sup", "Sejel Supervisor", station=self.station.name)

		record = self._as(company_user, api.get_deposit_balance_record, self.station.name)
		self.assertEqual(record["balance"], 75000)
		frappe.form_dict["station"] = self.station.name
		try:
			dash = self._as(company_user, dashboard.dashboard_station)
			self.assertEqual(dash["deposit_balance"]["balance"], 75000)
			with self.assertRaises(frappe.PermissionError):
				self._as(unbound, api.get_deposit_balance_record, self.station.name)
			with self.assertRaises(frappe.PermissionError):
				self._as(supervisor, api.get_deposit_balance_record, self.station.name)
			dash_sup = self._as(supervisor, dashboard.dashboard_station)
			self.assertIsNone(dash_sup["deposit_balance"])
		finally:
			frappe.form_dict.pop("station", None)
