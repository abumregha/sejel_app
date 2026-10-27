import frappe
from frappe.model.document import Document


class ShipmentSchedule(Document):
	def validate(self):
		self.sync_invoice_number()
		self.validate_invoice_number()
		self.enforce_create_status()
		self.validate_delivered_requires_delivery()
		self.calculate_total()

	def sync_invoice_number(self):
		if self.deposit:
			dep = frappe.get_doc("Station Deposit", self.deposit)
			self.invoice_number = dep.invoice_number
			self.station = dep.station

	def validate_invoice_number(self):
		if not self.invoice_number:
			frappe.throw("اختر الفاتورة / الإيداع قبل الحفظ")

	def enforce_create_status(self):
		if self.is_new():
			self.status = "scheduled"

	def validate_delivered_requires_delivery(self):
		if self.status == "delivered" and not self.delivery:
			frappe.throw("لا يمكن اعتماد حالة «مُسلّمة» دون ربط الشحنة الواردة (زر استلام)")

	def calculate_total(self):
		qty = float(self.quantity or 0)
		price = float(self.unit_price or 0)
		self.total_amount = qty * price
