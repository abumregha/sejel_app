import frappe
from frappe.tests.utils import FrappeTestCase

from sejel_app.sejel_app.doctype.shipment.shipment import (
	COMPANY_ONLY_FIELDS,
	detect_anomalies,
	get_company_settings,
	get_deposit_balance,
)


class TestShipment(FrappeTestCase):
	"""Phase 1 acceptance tests for the unified Shipment model.

	Every rule in spec section C is covered here. API-level checks (station
	scoping, cross-role probes, report content) belong to Phase 2.
	"""

	def setUp(self):
		self.suffix = frappe.utils.random_string(6)
		self.fuel = frappe.get_doc({
			"doctype": "Fuel Type", "fuel_name": "بنزين QA " + self.suffix,
		}).insert(ignore_permissions=True)
		self.company = frappe.get_doc({
			"doctype": "Marketing Company",
			"company_name": "شركة QA " + self.suffix,
			"deposits_enabled": 0,
			"require_invoice_number": 0,
			"shortage_gap_tolerance_liters": 200,
			"pending_invoice_alert_days": 7,
		}).insert(ignore_permissions=True)
		self.station = frappe.get_doc({
			"doctype": "Station",
			"station_name": "محطة QA " + self.suffix,
			"marketing_company": self.company.name,
		}).insert(ignore_permissions=True)

	def _company(self, **over):
		for field, value in over.items():
			self.company.set(field, value)
		self.company.save(ignore_permissions=True)
		return self.company

	def _deposit(self, amount=100000):
		return frappe.get_doc({
			"doctype": "Station Deposit",
			"station": self.station.name,
			"invoice_number": "DEP-" + frappe.utils.random_string(5),
			"invoice_date": "2026-11-01",
			"deposit_amount": amount,
			"fuel_product": self.fuel.name,
		}).insert(ignore_permissions=True)

	def _shipment(self, station=None, **over):
		data = {
			"doctype": "Shipment",
			"station": station or self.station.name,
			"fuel_type": self.fuel.name,
			"shipment_date": "2026-11-10",
			"invoice_source": "company",
			"invoice_number": "INV-" + frappe.utils.random_string(5),
			"invoiced_qty": 40000,
		}
		data.update(over)
		return frappe.get_doc(data).insert(ignore_permissions=True)

	def _user(self, email, role):
		if not frappe.db.exists("User", email):
			frappe.get_doc({
				"doctype": "User", "email": email,
				"username": email.split("@")[0], "first_name": "QA",
				"send_welcome_email": 0, "user_type": "System User",
				"roles": [{"role": role}],
			}).insert(ignore_permissions=True)
		return email

	# ---- C1 ----

	def test_invoiced_qty_must_be_positive(self):
		with self.assertRaises(frappe.ValidationError):
			self._shipment(invoiced_qty=0)
		with self.assertRaises(frappe.ValidationError):
			self._shipment(invoiced_qty=-1)

	# ---- C2 ----

	def test_manual_invoice_requires_number_and_tracks_sales_number(self):
		with self.assertRaises(frappe.MandatoryError):
			self._shipment(invoice_source="manual", invoice_number=None)
		shipment = self._shipment(invoice_source="manual", invoice_number=None,
			manual_invoice_number="PORT-" + self.suffix)
		self.assertEqual(shipment.invoice_status, "pending_number")
		shipment.sales_invoice_number = "SALES-" + self.suffix
		shipment.save(ignore_permissions=True)
		self.assertEqual(shipment.invoice_status, "complete")

	# ---- C3 ----

	def test_invoice_number_optional_by_default_and_required_by_company_setting(self):
		shipment = self._shipment(invoice_number=None)
		self.assertEqual(shipment.invoice_status, "pending_number")
		self._company(require_invoice_number=1)
		with self.assertRaises(frappe.MandatoryError):
			self._shipment(invoice_number=None)

	# ---- C4 ----

	def test_pre_post_measurements_are_subtracted_and_post_before_pre_rejected(self):
		shipment = self._shipment(pre_reading=10000, post_reading=48200, stated_shortage=1000)
		self.assertEqual(shipment.measured_qty, 38200)
		self.assertEqual(shipment.measured_shortage, 1800)
		self.assertEqual(shipment.shortage_gap, 800)
		with self.assertRaises(frappe.ValidationError):
			self._shipment(pre_reading=48200, post_reading=10000)

	def test_standalone_measured_qty_is_accepted_without_inferring_readings(self):
		shipment = self._shipment(measured_qty=38500, stated_shortage=1000)
		self.assertIsNone(shipment.pre_reading)
		self.assertIsNone(shipment.post_reading)
		self.assertEqual(shipment.measured_qty, 38500)
		self.assertEqual(shipment.measured_shortage, 1500)
		self.assertEqual(shipment.shortage_gap, 500)

	# ---- C5 / C6 / C7 ----

	def test_shortage_math_and_bounds(self):
		shipment = self._shipment(measured_qty=41000, stated_shortage=1000)
		self.assertEqual(shipment.measured_shortage, 0)
		self.assertEqual(shipment.shortage_gap, -1000)
		unmeasured = self._shipment()
		self.assertIsNone(unmeasured.measured_shortage)
		self.assertIsNone(unmeasured.shortage_gap)
		with self.assertRaises(frappe.ValidationError):
			self._shipment(measured_qty=39000, stated_shortage=-1)
		with self.assertRaises(frappe.ValidationError):
			self._shipment(measured_qty=39000, stated_shortage=40001)

	# ---- C8 ----

	def test_anomaly_warnings_are_structured_and_non_blocking(self):
		self._shipment(invoiced_qty=40000)
		doc = frappe.get_doc({
			"doctype": "Shipment", "station": self.station.name,
			"fuel_type": self.fuel.name, "shipment_date": "2026-11-11",
			"invoice_number": "INV-BIG", "invoiced_qty": 40000,
			"pre_reading": 0, "post_reading": 90000, "stated_shortage": 0,
		})
		warnings = detect_anomalies(doc)
		codes = {w["code"] for w in warnings}
		self.assertIn("measured_over_invoiced", codes)
		self.assertIn("measured_over_previous", codes)
		self.assertTrue(all(w["severity"] == "warning" for w in warnings))
		# Model-level save is allowed; the API enforces confirm_anomaly (Phase 2).
		doc.insert(ignore_permissions=True)
		doc.flags.confirm_anomaly = 1
		doc.save(ignore_permissions=True)

	# ---- C9 ----

	def test_received_requires_measurement_or_explicit_confirmation(self):
		with self.assertRaises(frappe.ValidationError):
			self._shipment(status="received")
		confirmed = frappe.get_doc({
			"doctype": "Shipment", "station": self.station.name,
			"fuel_type": self.fuel.name, "shipment_date": "2026-11-12",
			"invoice_number": "INV-U", "invoiced_qty": 40000, "status": "received",
		})
		confirmed.flags.confirm_unmeasured = 1
		confirmed.insert(ignore_permissions=True)
		self.assertEqual(confirmed.received_unmeasured, 1)
		measured = self._shipment(status="received", measured_qty=39000)
		self.assertEqual(measured.received_unmeasured, 0)

	# ---- C10 ----

	def test_deposit_requires_company_module_and_unit_price(self):
		deposit = self._deposit()
		with self.assertRaises(frappe.ValidationError):
			self._shipment(deposit=deposit.name, unit_price=2.5)
		self._company(deposits_enabled=1)
		with self.assertRaises(frappe.MandatoryError):
			self._shipment(deposit=deposit.name)
		shipment = self._shipment(deposit=deposit.name, unit_price=2.5)
		self.assertEqual(shipment.unit_price, 2.5)

	# ---- D: computed deposit balance ----

	def test_deposit_balance_is_computed_and_updates_immediately(self):
		deposit = self._deposit(100000)
		self._company(deposits_enabled=1)
		first = self._shipment(deposit=deposit.name, unit_price=2.5, invoiced_qty=10000)
		second = self._shipment(deposit=deposit.name, unit_price=2.5, invoiced_qty=20000)
		self.assertEqual(get_deposit_balance(deposit.name), 25000)
		first.invoiced_qty = 20000
		first.save(ignore_permissions=True)
		self.assertEqual(get_deposit_balance(deposit.name), 0)
		self.assertFalse(frappe.get_meta("Station Deposit").has_field("allocated_amount"))

	# ---- E: permlevel behaviour ----

	def test_company_only_fields_are_permlevel_one(self):
		meta = frappe.get_meta("Shipment")
		for fieldname in COMPANY_ONLY_FIELDS:
			self.assertEqual(meta.get_field(fieldname).permlevel, 1)

	def test_manager_cannot_read_or_write_company_fields(self):
		self._company(deposits_enabled=1)
		deposit = self._deposit()
		shipment = self._shipment(deposit=deposit.name, unit_price=2.5)
		manager = self._user("qa.shipment.manager@test.local", "Sejel Manager")

		frappe.set_user(manager)
		try:
			doc = frappe.get_doc("Shipment", shipment.name)
			doc.apply_fieldlevel_read_permissions()
			self.assertIsNone(doc.get("unit_price"))
			self.assertIsNone(doc.get("deposit"))
			doc.unit_price = 9.99
			doc.deposit = None
			doc.save()
			self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "unit_price"), 2.5)
			self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "deposit"), deposit.name)
		finally:
			frappe.set_user("Administrator")

	def test_company_user_can_read_and_write_company_fields(self):
		self._company(deposits_enabled=1)
		deposit = self._deposit()
		shipment = self._shipment(deposit=deposit.name, unit_price=2.5)
		company_user = self._user("qa.shipment.company@test.local", "Sejel Company")

		frappe.set_user(company_user)
		try:
			doc = frappe.get_doc("Shipment", shipment.name)
			doc.apply_fieldlevel_read_permissions()
			self.assertEqual(doc.unit_price, 2.5)
			self.assertEqual(doc.deposit, deposit.name)
			doc.unit_price = 3.75
			doc.save()
			self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "unit_price"), 3.75)
		finally:
			frappe.set_user("Administrator")

	def test_settings_fall_back_to_defaults_without_a_marketing_company(self):
		station = frappe.get_doc({
			"doctype": "Station", "station_name": "محطة QA بلا شركة " + self.suffix,
		}).insert(ignore_permissions=True)
		settings = get_company_settings(station.name)
		self.assertEqual(settings, {
			"deposits_enabled": 0,
			"require_invoice_number": 0,
			"shortage_gap_tolerance_liters": 200,
			"pending_invoice_alert_days": 7,
		})
		shipment = self._shipment(station=station.name, invoice_number=None)
		self.assertEqual(shipment.invoice_status, "pending_number")
