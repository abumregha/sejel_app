import frappe
from frappe.model.document import Document


class ShipmentSchedule(Document):
	def validate(self):
		self.sync_invoice_number()
		self.validate_invoice_number()
		self.validate_deposit_first_for_new_rows()
		self.enforce_create_status()
		self._sync_delivery_from_db()
		self.validate_delivered_requires_delivery()
		self.calculate_total()
		self._validate_delivery_exists()
		self._ensure_stock_entry_for_confirmed_arrival()

	def sync_invoice_number(self):
		"""When a deposit is attached, force invoice_number + station from it."""
		if self.deposit:
			dep = frappe.get_doc("Station Deposit", self.deposit)
			self.invoice_number = dep.invoice_number
			self.station = dep.station

	def validate_invoice_number(self):
		if not self.invoice_number:
			frappe.throw("اختر الفاتورة / الإيداع قبل الحفظ")

	def validate_deposit_first_for_new_rows(self):
		"""New scheduled rows must come from a deposit or match a real deposit.

		Workflow-level rule, not a DB constraint, so legacy
		invoice-without-deposit rows can still be edited.
		"""
		if not self.is_new():
			return
		if self.deposit:
			return
		if self.invoice_number and self.station:
			match = frappe.db.get_value(
				"Station Deposit",
				{"invoice_number": self.invoice_number, "station": self.station},
				"name",
			)
			if match:
				self.deposit = match
				return
		frappe.throw("اختر الفاتورة / الإيداع قبل الحفظ")

	def enforce_create_status(self):
		if self.is_new():
			self.status = "scheduled"

	def _sync_delivery_from_db(self):
		"""If Delivery.link_schedule already linked this schedule in DB, pick it up."""
		if self.is_new() or self.delivery:
			return
		db_delivery = frappe.db.get_value("Shipment Schedule", self.name, "delivery")
		if db_delivery:
			self.delivery = db_delivery

	def validate_delivered_requires_delivery(self):
		if self.status == "delivered" and not self.delivery:
			frappe.throw("لا يمكن اعتماد حالة «مُسلّمة» دون ربط الشحنة الواردة (زر استلام)")

	def _validate_delivery_exists(self):
		if self.delivery and not frappe.db.exists("Delivery", self.delivery):
			frappe.throw("الشحنة الواردة المرتبطة غير موجودة")

	def calculate_total(self):
		qty = float(self.quantity or 0)
		price = float(self.unit_price or 0)
		self.total_amount = qty * price

	def sync_delivery_from_delivery_doc(self, delivery):
		"""Called by Delivery.link_schedule to reflect the link without conflicting saves."""
		if not delivery or not delivery.shipment_schedule:
			return
		if delivery.shipment_schedule != self.name:
			return
		if self.delivery != delivery.name:
			self.delivery = delivery.name
			frappe.db.set_value("Shipment Schedule", self.name, "delivery", delivery.name, update_modified=False)

	def _ensure_stock_entry_for_confirmed_arrival(self):
		"""Create delivery Stock Entry once when arrival is confirmed (delivered + linked).

		Delivery is saved in a separate request, so a failure here does not lose the receipt;
		the caller gets an error/warning and can retry the schedule confirmation.
		"""
		if self.status != "delivered" or not self.delivery:
			return
		if self.is_new():
			return
		if frappe.db.exists("Stock Entry", {"shipment_schedule": self.name}):
			return
		self.create_delivery_stock_entry(self.delivery)

	def create_delivery_stock_entry(self, delivery_name):
		delivery = frappe.get_doc("Delivery", delivery_name)
		arrival_date = delivery.arrival_date or frappe.utils.nowdate()
		if hasattr(arrival_date, "date"):
			arrival_date = arrival_date.date()
		doc = frappe.get_doc({
			"doctype": "Stock Entry",
			"station": self.station,
			"entry_type": "delivery",
			"source": delivery_name,
			"shipment_schedule": self.name,
			"total_amount": float(self.total_amount or 0),
			"date": arrival_date,
			"status": "submitted",
			"details": [
				{
					"item": self.fuel_type or "Fuel",
					"quantity": float(self.quantity or 0),
					"unit_price": float(self.unit_price or 0),
					"amount": float(self.total_amount or 0),
				}
			],
		})
		doc.insert(ignore_permissions=True)
		doc.submit()
		return doc.name

	def on_update(self):
		# Keep DB delivery in sync if set during this save
		if self.delivery:
			frappe.db.set_value("Shipment Schedule", self.name, "delivery", self.delivery, update_modified=False)
