import frappe
from frappe.tests.utils import FrappeTestCase

from sejel_app.api import shipments as api
from sejel_app.api import dashboard, reports, views
from sejel_app.api.scoping import apply_to_filters, check_station, check_station_payload
from sejel_app.api.auth import _build_user_response


class TestCompanyScope(FrappeTestCase):
	"""Sejel Company is independent and fails closed.

	Bound company users see only stations of their marketing company; unbound
	company users see nothing. Existing station-bound roles keep their behaviour.
	"""

	def setUp(self):
		self.suffix = frappe.utils.random_string(6).lower()
		self.fuel = frappe.get_doc({"doctype": "Fuel Type", "fuel_name": "بنزين QA " + self.suffix}).insert(ignore_permissions=True)
		self.company_a = self._company("أ")
		self.company_b = self._company("ب")
		self.station_a1 = self._station("A1", self.company_a)
		self.station_a2 = self._station("A2", self.company_a)
		self.station_b = self._station("B1", self.company_b)

	def _company(self, letter):
		return frappe.get_doc({
			"doctype": "Marketing Company", "company_name": f"شركة QA {letter} {self.suffix}",
			"deposits_enabled": 1, "require_invoice_number": 0,
			"shortage_gap_tolerance_liters": 200, "pending_invoice_alert_days": 7,
		}).insert(ignore_permissions=True)

	def _station(self, code, company):
		return frappe.get_doc({
			"doctype": "Station", "station_name": f"محطة QA {code} {self.suffix}",
			"marketing_company": company.name,
		}).insert(ignore_permissions=True)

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
			data["sejel_station"] = station.name
		frappe.get_doc(data).insert(ignore_permissions=True)
		return email

	def _shipment(self, station, number):
		return frappe.get_doc({
			"doctype": "Shipment", "station": station.name, "fuel_type": self.fuel.name,
			"shipment_date": "2026-11-10", "invoice_number": number, "invoiced_qty": 40000,
		}).insert(ignore_permissions=True)

	def _as(self, user, fn, *args, **kwargs):
		frappe.set_user(user)
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user("Administrator")

	def _export(self, view, name):
		frappe.form_dict["view"] = view
		frappe.form_dict["name"] = name
		return views.export_station_excel_endpoint()

	# ---- auth role is independent ----

	def test_auth_maps_company_role_and_binding(self):
		bound = self._user("cb", "Sejel Company", self.company_a)
		unbound = self._user("cu", "Sejel Company")
		self.assertEqual(self._as(bound, _build_user_response)["role"], "company")
		self.assertEqual(self._as(bound, _build_user_response)["company_id"], self.company_a.name)
		self.assertEqual(self._as(unbound, _build_user_response)["role"], "company")
		self.assertIsNone(self._as(unbound, _build_user_response)["company_id"])

	# ---- bound company user: own stations only ----

	def test_bound_company_user_sees_only_own_company_stations(self):
		shipment_a = self._shipment(self.station_a1, "INV-A")
		shipment_b = self._shipment(self.station_b, "INV-B")
		user = self._user("cbound", "Sejel Company", self.company_a)

		station_filter = self._as(user, apply_to_filters, "Station", {})["name"]
		self.assertEqual(station_filter[0], "in")
		self.assertEqual(set(station_filter[1]), {self.station_a1.name, self.station_a2.name})
		shipment_filter = self._as(
			user, apply_to_filters, "Shipment", {"station": self.station_b.name}
		)["station"]
		self.assertEqual(shipment_filter[0], "in")
		self.assertEqual(set(shipment_filter[1]), {self.station_a1.name, self.station_a2.name})
		self.assertEqual(self._as(user, api.get_detail, shipment_a.name)["name"], shipment_a.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.get_detail, shipment_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, check_station, "Shipment", shipment_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, check_station_payload, "Shipment", {"station": self.station_b.name})
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.shipments_monthly_station, 11, 2026, self.station_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.shipments_monthly_company, 11, 2026, self.station_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.shipments_anomalies, self.station_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, reports._resolve_report_stations, self.station_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, dashboard._station_scoped_id, self.station_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, self._export, "station", self.station_b.name)
		report = self._as(user, api.shipments_monthly_station, 11, 2026, self.station_a1.name)
		self.assertEqual(report["totals"]["count"], 1)

	# ---- unbound company user: nothing, everywhere ----

	def test_unbound_company_user_is_denied_on_every_endpoint(self):
		shipment_a = self._shipment(self.station_a1, "INV-U")
		user = self._user("cunbound", "Sejel Company")

		self.assertEqual(self._as(user, apply_to_filters, "Station", {})["name"], ["in", []])
		self.assertEqual(self._as(user, apply_to_filters, "Shipment", {})["station"], ["in", []])
		with self.assertRaises(frappe.PermissionError):
			self._as(user, api.get_detail, shipment_a.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, check_station, "Shipment", shipment_a.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user, check_station_payload, "Shipment", {"station": self.station_a1.name})
		for endpoint, args in (
			(api.shipments_monthly_station, (11, 2026, self.station_a1.name)),
			(api.shipments_monthly_company, (11, 2026, self.station_a1.name)),
			(api.shipments_anomalies, (self.station_a1.name,)),
			(reports._resolve_report_stations, (self.station_a1.name,)),
			(dashboard._station_scoped_id, (self.station_a1.name,)),
			(self._export, ("station", self.station_a1.name)),
		):
			with self.assertRaises(frappe.PermissionError):
				self._as(user, endpoint, *args)

	# ---- company A cannot cross into company B ----

	def test_company_a_cannot_read_company_b(self):
		shipment_b = self._shipment(self.station_b, "INV-CROSS")
		user_a = self._user("cx", "Sejel Company", self.company_a)
		with self.assertRaises(frappe.PermissionError):
			self._as(user_a, api.get_detail, shipment_b.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(user_a, api.create, {
				"station": self.station_b.name, "fuel_type": self.fuel.name,
				"shipment_date": "2026-11-11", "invoice_number": "INV-NEW",
				"invoiced_qty": 1000,
			})

	# ---- station-level roles unchanged ----

	def test_station_bound_supervisor_and_manager_unchanged(self):
		shipment_a = self._shipment(self.station_a1, "INV-S")
		shipment_b = self._shipment(self.station_b, "INV-SB")
		supervisor = self._user("sup", "Sejel Supervisor", station=self.station_a1)
		manager = self._user("mgr", "Sejel Manager")

		self.assertEqual(self._as(supervisor, api.get_detail, shipment_a.name)["name"], shipment_a.name)
		with self.assertRaises(frappe.PermissionError):
			self._as(supervisor, api.get_detail, shipment_b.name)
		self.assertEqual(self._as(manager, api.get_detail, shipment_b.name)["name"], shipment_b.name)
		self.assertEqual(self._as(supervisor, _build_user_response)["role"], "supervisor")
		self.assertEqual(self._as(manager, _build_user_response)["role"], "manager")
