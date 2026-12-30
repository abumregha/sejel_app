import frappe
from frappe.tests.utils import FrappeTestCase

from sejel_app.api import shipments as api


class TestShipmentBulkCreate(FrappeTestCase):
	"""Several shipments on the same day, entered in one call.

	Covers per-row isolation (one bad row must not lose the others), anomaly
	confirmation, station consistency, idempotency and role/station scoping.
	"""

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
			"marketing_company": self.company.name,
		}).insert(ignore_permissions=True)
		self.other_station = frappe.get_doc({
			"doctype": "Station", "station_name": "محطة أخرى " + self.suffix,
			"marketing_company": self.company.name,
		}).insert(ignore_permissions=True)

	def _row(self, qty=40000, **over):
		row = {
			"fuel_type": self.fuel.name, "shipment_date": "2026-12-30",
			"invoice_source": "company", "invoice_number": "INV-" + frappe.utils.random_string(5),
			"invoiced_qty": qty, "status": "received", "measured_qty": qty,
		}
		row.update(over)
		return row

	def _stored(self, station):
		return frappe.get_all("Shipment", filters={"station": station}, pluck="name")

	def test_creates_several_shipments_in_one_call(self):
		rows = [self._row(10000), self._row(20000), self._row(30000)]
		result = api.create_many(self.station.name, frappe.as_json(rows))
		self.assertEqual(len(result["created"]), 3)
		self.assertEqual(result["errors"], [])
		self.assertEqual(len(self._stored(self.station.name)), 3)
		self.assertEqual([c["row"] for c in result["created"]], [1, 2, 3])

	def test_one_bad_row_does_not_lose_the_others(self):
		rows = [self._row(10000), self._row(0, invoice_number="BAD"), self._row(12000)]
		result = api.create_many(self.station.name, frappe.as_json(rows))
		self.assertEqual([c["row"] for c in result["created"]], [1, 3])
		self.assertEqual(len(result["errors"]), 1)
		self.assertEqual(result["errors"][0]["row"], 2)
		self.assertFalse(result["errors"][0]["anomaly"])
		self.assertTrue(result["errors"][0]["message"])
		# two saved, one rejected — and nothing half-written
		self.assertEqual(len(self._stored(self.station.name)), 2)

	def test_anomaly_row_is_flagged_and_confirmable(self):
		# measured 3x the largest previous invoiced qty for the station
		api.create_many(self.station.name, frappe.as_json([self._row(10000)]))
		big = self._row(90000, measured_qty=90000)
		result = api.create_many(self.station.name, frappe.as_json([big]))
		self.assertEqual(result["created"], [])
		self.assertTrue(result["errors"][0]["anomaly"])
		self.assertTrue(result["requires_confirmation"])
		self.assertEqual(len(self._stored(self.station.name)), 1)

		confirmed = api.create_many(self.station.name, frappe.as_json([big]), confirm_anomaly=1)
		self.assertEqual(len(confirmed["created"]), 1)
		self.assertEqual(confirmed["errors"], [])
		self.assertEqual(len(self._stored(self.station.name)), 2)

	def test_row_station_must_match(self):
		rows = [self._row(10000), self._row(10000, station=self.other_station.name)]
		result = api.create_many(self.station.name, frappe.as_json(rows))
		self.assertEqual(len(result["created"]), 1)
		self.assertEqual(result["errors"][0]["row"], 2)
		self.assertEqual(self._stored(self.other_station.name), [])

	def test_request_id_makes_rows_idempotent(self):
		rows = [self._row(10000, request_id="bulk-fixed-1"), self._row(12000, request_id="bulk-fixed-2")]
		first = api.create_many(self.station.name, frappe.as_json(rows))
		self.assertEqual(len(first["created"]), 2)
		second = api.create_many(self.station.name, frappe.as_json(rows))
		self.assertEqual(len(second["created"]), 2)
		self.assertTrue(all(c["duplicate"] for c in second["created"]))
		self.assertEqual(len(self._stored(self.station.name)), 2)

	def test_rejects_empty_and_oversized_batches(self):
		with self.assertRaises(frappe.ValidationError):
			api.create_many(self.station.name, frappe.as_json([]))
		with self.assertRaises(frappe.ValidationError):
			api.create_many(self.station.name, frappe.as_json([self._row()] * (api.MAX_BULK_ROWS + 1)))

	def test_supervisor_is_confined_to_their_station(self):
		user = self._user("bulk-sup", "Sejel Supervisor", station=self.station.name)
		frappe.set_user(user)
		try:
			rows = frappe.as_json([self._row(5000)])
			ok = api.create_many(self.station.name, rows)
			self.assertEqual(len(ok["created"]), 1)
			with self.assertRaises(frappe.PermissionError):
				api.create_many(self.other_station.name, rows)
		finally:
			frappe.set_user("Administrator")

	def test_company_user_is_confined_to_their_company_stations(self):
		other_company = frappe.get_doc({
			"doctype": "Marketing Company", "company_name": "شركة ثانية " + self.suffix,
			"deposits_enabled": 1,
		}).insert(ignore_permissions=True)
		foreign = frappe.get_doc({
			"doctype": "Station", "station_name": "محطة خارجية " + self.suffix,
			"marketing_company": other_company.name,
		}).insert(ignore_permissions=True)
		user = self._user("bulk-co", "Sejel Company", company=self.company)
		frappe.set_user(user)
		try:
			self.assertEqual(len(api.create_many(self.station.name, frappe.as_json([self._row(5000)]))["created"]), 1)
			with self.assertRaises(frappe.PermissionError):
				api.create_many(foreign.name, frappe.as_json([self._row(5000)]))
		finally:
			frappe.set_user("Administrator")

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
