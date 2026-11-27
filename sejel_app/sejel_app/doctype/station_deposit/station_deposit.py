import frappe
from frappe.model.document import Document


class StationDeposit(Document):
	"""Deposit master data. The balance is never stored: it is computed by
	query in api/shipments.get_deposit_balance() as deposits minus the sum of
	invoiced_qty × unit_price on linked Shipments.
	"""

	def validate(self):
		self.calculate_shipments_count()
		self.check_duplicate_invoice()

	def calculate_shipments_count(self):
		count = 0
		if getattr(self, "name", None) and self.name != "new-station-deposit-1":
			count = frappe.db.count("Shipment", {"deposit": self.name})
		if not count and self.invoice_number:
			count = frappe.db.count("Shipment", {"invoice_number": self.invoice_number})
		self.shipments_count = count

	def check_duplicate_invoice(self):
		if not self.invoice_number:
			return
		existing = frappe.db.get_value(
			"Station Deposit",
			{"invoice_number": self.invoice_number, "name": ["!=", self.name]},
			"name",
		)
		if existing:
			frappe.throw("يوجد إيداع بنفس رقم الفاتورة: {}".format(self.invoice_number))
