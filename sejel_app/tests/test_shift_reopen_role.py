import frappe
from frappe.tests.utils import FrappeTestCase


class TestShiftReopenRole(FrappeTestCase):
	"""Reopening a closed/submitted shift is a System Manager action only."""

	def setUp(self):
		suffix = frappe.utils.random_string(6).lower()
		self.station = frappe.get_doc({
			"doctype": "Station", "station_name": "محطة QA " + suffix,
		}).insert(ignore_permissions=True)
		self.shift = frappe.get_doc({
			"doctype": "Shift", "shift_name": "مناوبة QA " + suffix,
			"station": self.station.name, "date": "2026-11-10",
			"start_time": "06:00", "end_time": "14:00", "status": "scheduled",
		}).insert(ignore_permissions=True)
		self.shift.reload()  # normalise Time/Date values to DB strings before the status change
		self.shift.status = "submitted"
		self.shift.save(ignore_permissions=True)
		email = f"qa.reopen.mgr.{suffix}@test.local"
		frappe.get_doc({
			"doctype": "User", "email": email, "username": email.split("@")[0],
			"first_name": "QA", "send_welcome_email": 0, "user_type": "System User",
			"roles": [{"role": "Sejel Manager"}],
		}).insert(ignore_permissions=True)
		self.manager = email

	def test_manager_cannot_reopen(self):
		frappe.set_user(self.manager)
		try:
			with self.assertRaises(frappe.PermissionError):
				frappe.get_doc("Shift", self.shift.name).reopen_shift()
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("Shift", self.shift.name, "status"), "submitted")

	def test_system_manager_can_reopen_and_logs_correction(self):
		frappe.set_user("Administrator")
		frappe.get_doc("Shift", self.shift.name).reopen_shift()
		self.assertEqual(frappe.db.get_value("Shift", self.shift.name, "status"), "open")
		logs = frappe.get_all(
			"Shift Correction Log", filters={"parent": self.shift.name}, pluck="field_changed"
		)
		self.assertIn("status", logs)
