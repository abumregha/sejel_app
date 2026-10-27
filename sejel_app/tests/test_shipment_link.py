import frappe
from frappe.tests.utils import FrappeTestCase


class TestShipmentArrivalLink(FrappeTestCase):
	"""The scheduled line (PR-15-F-05) and its arriving load are one pair.

	The unified shipment form records an arrival as Delivery.shipment_schedule
	set; the guards keep that link one-to-one so the monthly report merges a
	scheduled row with its load instead of double-counting both.
	"""

	def setUp(self):
		suffix = frappe.utils.random_string(5)
		self.fuel = frappe.get_doc(
			{"doctype": "Fuel Type", "fuel_name": "بنزين QA " + suffix}
		).insert(ignore_permissions=True)
		self.station = frappe.get_doc(
			{"doctype": "Station", "station_name": "محطة QA " + suffix}
		).insert(ignore_permissions=True)

	def _schedule(self, **over):
		data = {
			"doctype": "Shipment Schedule",
			"station": self.station.name,
			"invoice_number": "INV-" + frappe.utils.random_string(4),
			"fuel_type": self.fuel.name,
			"quantity": 40000,
			"expected_shipping_date": "2026-10-01",
		}
		data.update(over)
		return frappe.get_doc(data).insert(ignore_permissions=True)

	def _delivery(self, sched):
		return frappe.get_doc({
			"doctype": "Delivery",
			"station": self.station.name,
			"shipment_schedule": sched.name,
			"requested_quantity": 40000,
			"expected_quantity": 40000,
			"order_date": "2026-10-02 08:00:00",
			"pre_reading": 100000,
			"post_reading": 139900,
		}).insert(ignore_permissions=True)

	def test_create_forces_scheduled_status(self):
		s = self._schedule(status="cancelled")
		self.assertEqual(s.status, "scheduled")

	def test_missing_invoice_arabic_error(self):
		with self.assertRaises(frappe.ValidationError) as cm:
			self._schedule(invoice_number="")
		self.assertIn("اختر الفاتورة", str(cm.exception))

	def test_delivered_requires_linked_delivery(self):
		s = self._schedule()
		s.status = "delivered"
		with self.assertRaises(frappe.ValidationError) as cm:
			s.save()
		self.assertIn("مُسلّمة", str(cm.exception))

	def test_delivery_copies_schedule_fields(self):
		s = self._schedule()
		d = frappe.get_doc({
			"doctype": "Delivery",
			"station": self.station.name,
			"shipment_schedule": s.name,
			"requested_quantity": 40000,
			"expected_quantity": 40000,
			"order_date": "2026-10-02 08:00:00",
			"pre_reading": 100000,
			"post_reading": 139900,
		}).insert(ignore_permissions=True)
		self.assertEqual(d.invoice_number, s.invoice_number)
		self.assertEqual(d.fuel_type, s.fuel_type)
		self.assertEqual(str(d.scheduled_date), "2026-10-01")
		s.reload()
		s.delivery = d.name
		s.status = "delivered"
		s.save()
		self.assertEqual(s.status, "delivered")

	def test_double_arrival_rejected(self):
		s = self._schedule()
		d1 = self._delivery(s)
		s.reload()
		s.delivery = d1.name
		s.status = "delivered"
		s.save()
		with self.assertRaises(frappe.ValidationError) as cm:
			self._delivery(s)
		self.assertIn("تم تسجيل استلام", str(cm.exception))
