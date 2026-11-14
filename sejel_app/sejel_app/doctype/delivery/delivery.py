import frappe
from frappe.model.document import Document


class Delivery(Document):
	def validate(self):
		self.link_schedule()
		self.calculate_shortage()
		self.validate_delivery_status()

	def link_schedule(self):
		if not self.shipment_schedule:
			return
		if not frappe.db.exists("Shipment Schedule", self.shipment_schedule):
			frappe.throw("جدول الشحنة المحدد غير موجود")
		# Prevent the same delivery from being linked to two different schedules
		if not self.is_new():
			old = self.get_doc_before_save()
			if old and old.shipment_schedule and old.shipment_schedule != self.shipment_schedule:
				frappe.throw("لا يمكن ربط نفس ورقة التسليم بجدولين مختلفين")
			# Also check if any other schedule points to this delivery
			other = frappe.db.get_value("Shipment Schedule", {"delivery": self.name, "name": ("!=", self.shipment_schedule)}, "name")
			if other:
				frappe.throw("لا يمكن ربط نفس ورقة التسليم بجدولين مختلفين")
		sched = frappe.get_doc("Shipment Schedule", self.shipment_schedule)
		if sched.delivery and sched.delivery != self.name:
			frappe.throw("تم تسجيل استلام هذه الشحنة المجدولة مسبقاً")
		if sched.delivery != self.name:
			sched.db_set("delivery", self.name, update_modified=False)
		if hasattr(sched, "sync_delivery_from_delivery_doc"):
			sched.sync_delivery_from_delivery_doc(self)
		if not self.invoice_number:
			self.invoice_number = sched.invoice_number
		if not self.fuel_type:
			self.fuel_type = sched.fuel_type
		if not self.supplier:
			self.supplier = sched.supplier
		if not self.scheduled_date:
			self.scheduled_date = sched.expected_shipping_date

	def calculate_shortage(self):
		if self.pre_reading is not None and self.post_reading is not None:
			self.received_quantity = self.post_reading - self.pre_reading
			expected = self.expected_quantity if self.expected_quantity is not None else 0
			self.shortage = max(0, expected - self.received_quantity)
			if self.received_quantity > 0 and self.status not in ("undelivered", "transit"):
				self.status = "received"
		elif self.received_quantity is None:
			self.received_quantity = 0
		if self.shortage is None:
			self.shortage = 0
		return self.shortage

	def validate_delivery_status(self):
		if self.status == "undelivered":
			self.received_quantity = 0
			self.shortage = self.expected_quantity or 0
			self.arrival_date = None
		elif self.status == "transit":
			self.arrival_date = None
		elif self.status == "received" and self.scheduled_date and not self.arrival_date:
			self.arrival_date = frappe.utils.now_datetime()
