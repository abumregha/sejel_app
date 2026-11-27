import json

import frappe
from frappe.tests.utils import FrappeTestCase

from sejel_app.api import shipments as api
from sejel_app.api import views as views_mod
from sejel_app.api.scoping import apply_to_filters


class TestShipmentAPI(FrappeTestCase):
	"""Phase 2: role gates, station isolation, reports and idempotent writes.

	All calls are made directly to the whitelisted functions (the same ones the
	nginx rewrites target), so this is a real server-side probe, not a UI check.
	"""

	def setUp(self):
		# Lowercase: Frappe normalises User names, a mixed-case email would not
		# resolve when set_user() switches the session to test users.
		self.suffix = frappe.utils.random_string(6).lower()
		self.fuel = frappe.get_doc({
			"doctype": "Fuel Type", "fuel_name": "بنزين QA " + self.suffix,
		}).insert(ignore_permissions=True)
		self.company = frappe.get_doc({
			"doctype": "Marketing Company", "company_name": "شركة QA " + self.suffix,
			"deposits_enabled": 1, "require_invoice_number": 0,
			"shortage_gap_tolerance_liters": 200, "pending_invoice_alert_days": 7,
		}).insert(ignore_permissions=True)
		self.station_a = self._station("أ")
		self.station_b = self._station("ب")

	def _station(self, letter):
		return frappe.get_doc({
			"doctype": "Station", "station_name": f"محطة QA {letter} {self.suffix}",
			"marketing_company": self.company.name,
		}).insert(ignore_permissions=True)

	def _user(self, local, role, station=None):
		email = f"qa.{local}.{self.suffix}@test.local"
		data = {
			"doctype": "User", "email": email, "username": email.split("@")[0],
			"first_name": "QA", "send_welcome_email": 0, "user_type": "System User",
			"roles": [{"role": role}],
		}
		if station:
			data["sejel_station"] = station.name
		if role == "Sejel Company":
			data["sejel_company"] = self.company.name
		frappe.get_doc(data).insert(ignore_permissions=True)
		return email

	def _deposit(self, station, amount=100000):
		return frappe.get_doc({
			"doctype": "Station Deposit", "station": station.name,
			"invoice_number": "DEP-" + frappe.utils.random_string(5),
			"invoice_date": "2026-11-01", "deposit_amount": amount,
			"fuel_product": self.fuel.name,
		}).insert(ignore_permissions=True)

	def _shipment(self, station=None, **over):
		data = {
			"doctype": "Shipment", "station": (station or self.station_a).name,
			"fuel_type": self.fuel.name, "shipment_date": "2026-11-10",
			"invoice_source": "company",
			"invoice_number": "INV-" + frappe.utils.random_string(5),
			"invoiced_qty": 40000,
		}
		data.update(over)
		return frappe.get_doc(data).insert(ignore_permissions=True)

	def _as(self, user, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def test_auth_reports_company_as_its_own_spa_role(self):
		from sejel_app.api import auth as auth_api
		company = self._user("accessc", "Sejel Company")
		manager = self._user("accessm", "Sejel Manager")
		self.assertEqual(self._as(company, auth_api._build_user_response)["role"], "company")
		self.assertEqual(self._as(manager, auth_api._build_user_response)["role"], "manager")

	# ---- acceptance 6: company fields never leave the server ---------------

	def test_manager_and_supervisor_detail_omit_company_fields(self):
		deposit = self._deposit(self.station_a)
		shipment = self._shipment(deposit=deposit.name, unit_price=2.5)
		for role in ("Sejel Manager", "Sejel Supervisor"):
			user = self._user("no" + role[-4:], role)
			result = self._as(user, api.get_detail, shipment.name)
			self.assertNotIn("unit_price", result)
			self.assertNotIn("deposit", result)
		fields = views_mod.RESOURCES["shipments"][1]
		self.assertNotIn("unit_price", fields)
		self.assertNotIn("deposit", fields)

	def test_company_user_detail_keeps_company_fields(self):
		deposit = self._deposit(self.station_a)
		shipment = self._shipment(deposit=deposit.name, unit_price=2.5)
		user = self._user("company", "Sejel Company")
		result = self._as(user, api.get_detail, shipment.name)
		self.assertEqual(result["unit_price"], 2.5)
		self.assertEqual(result["deposit"], deposit.name)

	# ---- acceptance 10: cross-station isolation on every endpoint ----------

	def test_bound_supervisor_cannot_cross_stations(self):
		shipment_b = self._shipment(self.station_b)
		user = self._user("supa", "Sejel Supervisor", self.station_a)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.get_detail, shipment_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.create, {
				"station": self.station_b.name, "fuel_type": self.fuel.name,
				"shipment_date": "2026-11-11", "invoice_number": "INV-X", "invoiced_qty": 1000,
			})
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.update, shipment_b.name, {"notes": "تعديل"})
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.shipments_monthly_station, 11, 2026, self.station_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.shipments_anomalies, self.station_b.name)
		scoped = self._as(
			user, apply_to_filters, "Shipment", {"station": self.station_b.name}
		)
		self.assertEqual(scoped["station"], self.station_a.name)

	def test_bound_supervisor_can_work_own_station(self):
		shipment = self._shipment(self.station_a)
		user = self._user("supown", "Sejel Supervisor", self.station_a)
		self.assertEqual(self._as(user, api.get_detail, shipment.name)["name"], shipment.name)
		report = self._as(user, api.shipments_monthly_station, 11, 2026, self.station_a.name)
		self.assertEqual(report["totals"]["count"], 1)

	# ---- report 1: no money, no measurement --------------------------------

	def test_station_report_has_no_money_or_measurement_columns(self):
		deposit = self._deposit(self.station_a)
		self._shipment(deposit=deposit.name, unit_price=2.5, pre_reading=10000, post_reading=48200)
		user = self._user("mgr", "Sejel Manager")
		report = self._as(user, api.shipments_monthly_station, 11, 2026, self.station_a.name)
		blob = json.dumps(report, default=str)
		for forbidden in ("unit_price", "deposit_amount", "measured_qty", "stated_shortage",
					"measured_shortage", "shortage_gap"):
			self.assertNotIn(forbidden, blob)
		self.assertEqual(report["totals"]["count"], 1)
		self.assertEqual(report["totals"]["total_invoiced_qty"], 40000)

	def test_station_report_export_and_print_are_clean_and_rtl(self):
		self._shipment()
		user = self._user("mgr2", "Sejel Manager")
		resp = self._as(user, api.shipments_monthly_station_export, 11, 2026, self.station_a.name)
		self.assertTrue(resp.get_data().startswith(b"PK"))
		print_html = self._as(user, api.shipments_monthly_station_print, 11, 2026, self.station_a.name)
		self.assertIn('dir="rtl"', print_html)
		self.assertIn("size: A4", print_html)
		self.assertIn("تقرير الشحنات الشهري", print_html)
		for forbidden in ("unit_price", "deposit_amount", "measured_qty", "shortage_gap"):
			self.assertNotIn(forbidden, print_html)

	# ---- report 2: company-only measurements + deposit balance -------------

	def test_company_report_includes_measurement_and_balance_when_enabled(self):
		deposit = self._deposit(self.station_a, 100000)
		self._shipment(deposit=deposit.name, unit_price=2.5, invoiced_qty=10000,
			pre_reading=1000, post_reading=11000, stated_shortage=0)
		user = self._user("company2", "Sejel Company")
		report = self._as(user, api.shipments_monthly_company, 11, 2026, self.station_a.name)
		self.assertTrue(report["deposits_enabled"])
		self.assertEqual(report["deposits"][0]["balance"], 75000)
		self.assertEqual(report["rows"][0]["measured_qty"], 10000)
		self.assertEqual(report["rows"][0]["shortage_gap"], 0)
		self.company.deposits_enabled = 0
		self.company.save(ignore_permissions=True)
		report = self._as(user, api.shipments_monthly_company, 11, 2026, self.station_a.name)
		self.assertFalse(report["deposits_enabled"])
		self.assertEqual(report["deposits"], [])

	def test_non_company_roles_cannot_call_company_reports(self):
		self._shipment()
		for role in ("Sejel Manager", "Sejel Supervisor", "Sejel Finance"):
			user = self._user("r" + role[-4:], role)
			with self.assertRaises(frappe.PermissionError):
				self._as(user, api.shipments_monthly_company, 11, 2026, self.station_a.name)
			with self.assertRaises(frappe.PermissionError):
				self._as(user, api.shipments_anomalies, self.station_a.name)

	# ---- report 3: all four anomaly reasons --------------------------------

	def test_anomalies_report_detects_every_reason(self):
		self._shipment(invoice_number=None)  # missing invoice number
		self._shipment(invoice_source="manual", invoice_number=None,
			manual_invoice_number="PORT-" + self.suffix,
			shipment_date=frappe.utils.add_days(frappe.utils.today(), -10))
		self._shipment(pre_reading=10000, post_reading=48200, stated_shortage=1000)
		user = self._user("company3", "Sejel Company")
		self._as(user, api.create, {
			"station": self.station_a.name, "fuel_type": self.fuel.name,
			"shipment_date": "2026-11-12", "invoice_number": "INV-U",
			"invoiced_qty": 40000, "status": "received", "confirm_unmeasured": 1,
		})
		codes = set()
		for row in self._as(user, api.shipments_anomalies, self.station_a.name)["rows"]:
			codes.update(reason["code"] for reason in row["reasons"])
		self.assertEqual(codes, {
			"missing_invoice_number", "manual_invoice_pending",
			"shortage_gap_over_tolerance", "received_unmeasured",
		})

	# ---- anomaly confirmation and idempotency -----------------------------

	def test_anomaly_requires_confirmation_at_api_level(self):
		self._shipment()
		payload = {
			"station": self.station_a.name, "fuel_type": self.fuel.name,
			"shipment_date": "2026-11-13", "invoice_number": "INV-BIG",
			"invoiced_qty": 40000, "pre_reading": 0, "post_reading": 90000,
		}
		user = self._user("mgr3", "Sejel Manager")
		preflight = self._as(user, api.check_anomaly_warnings, payload)
		self.assertTrue(preflight["requires_confirmation"])
		self.assertIn("measured_over_previous", [w["code"] for w in preflight["warnings"]])
		with self.assertRaises(frappe.ValidationError):
			self._as(user, api.create, payload)
		created = self._as(user, api.create, dict(payload, confirm_anomaly=1))
		self.assertEqual(created["measured_qty"], 90000)

	def test_idempotent_create_returns_existing_shipment(self):
		user = self._user("mgr4", "Sejel Manager")
		payload = {
			"station": self.station_a.name, "fuel_type": self.fuel.name,
			"shipment_date": "2026-11-14", "invoice_number": "INV-ID",
			"invoiced_qty": 40000, "request_id": "stable-" + self.suffix,
		}
		first = self._as(user, api.create, payload)
		second = self._as(user, api.create, payload)
		self.assertEqual(first["name"], second["name"])
		self.assertEqual(frappe.db.count("Shipment", {"request_id": payload["request_id"]}), 1)
