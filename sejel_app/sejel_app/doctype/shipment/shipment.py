import frappe
from frappe import _
from frappe.model.document import Document

# Company-only fields. Kept here as the single source of truth for the API and
# reports so that no later endpoint has to remember which columns are sensitive.
COMPANY_ONLY_FIELDS = ("deposit", "unit_price")

DEFAULT_COMPANY_SETTINGS = {
	"deposits_enabled": 0,
	"require_invoice_number": 0,
	"shortage_gap_tolerance_liters": 200,
	"pending_invoice_alert_days": 7,
}


def get_company_settings(station):
	"""Resolve company settings through Station.marketing_company.

	A station without a marketing company uses the documented defaults. This is
	read at validation time (not cached) so a company setting change takes
	effect on the next save without a migrate.
	"""
	settings = dict(DEFAULT_COMPANY_SETTINGS)
	if not station:
		return settings
	company = frappe.db.get_value("Station", station, "marketing_company")
	if company and frappe.db.exists("Marketing Company", company):
		doc = frappe.get_doc("Marketing Company", company)
		for field in settings:
			value = doc.get(field)
			if value is not None:
				settings[field] = value
	return settings


def detect_anomalies(doc):
	"""Structured warnings for suspicious measurements.

	This never raises: the SPA calls the matching API check first, shows a
	confirm dialog and resubmits with `confirm_anomaly=1`. The flags are also
	stored on the in-memory doc so a caller can inspect them after save.
	"""
	warnings = []
	measured = doc.get("measured_qty")
	# Preflight checks arrive before validate(), so derive the measured value
	# for warning purposes only. Storage still requires an explicit value or
	# a full pre/post pair (see calculate_measurement).
	if measured is None and doc.get("pre_reading") is not None and doc.get("post_reading") is not None:
		measured = doc.post_reading - doc.pre_reading
	if measured is None:
		return warnings

	invoiced = doc.get("invoiced_qty") or 0
	if measured > invoiced * 1.05:
		warnings.append({
			"code": "measured_over_invoiced",
			"severity": "warning",
			"message": _("الكمية المقيسة أعلى من الكمية المفوترة بأكثر من ٥٪ — يرجى التأكيد"),
			"measured_qty": measured,
			"invoiced_qty": invoiced,
		})

	previous = frappe.db.sql(
		"""select max(invoiced_qty) from `tabShipment`
		where station = %s and name != %s""",
		(doc.get("station"), doc.get("name") or ""),
	)
	largest = previous[0][0] if previous and previous[0] else None
	if largest and measured > 2 * largest:
		warnings.append({
			"code": "measured_over_previous",
			"severity": "warning",
			"message": _("الكمية المقيسة أكبر من ضعف أكبر شحنة سابقة لهذه المحطة — يرجى التأكيد"),
			"measured_qty": measured,
			"largest_previous_invoiced_qty": largest,
		})
	return warnings


def get_deposit_balance(deposit):
	"""Company-module balance: deposits minus invoiced shipments, computed by
	query. Nothing is stored on Station Deposit by the new flow.
	"""
	amount = frappe.db.get_value("Station Deposit", deposit, "deposit_amount")
	if amount is None:
		return None
	allocated = frappe.db.sql(
		"""select coalesce(sum(invoiced_qty * coalesce(unit_price, 0)), 0)
		from `tabShipment` where deposit = %s""",
		(deposit,),
	)
	return (amount or 0) - (allocated[0][0] or 0)


def get_station_deposit_balance(station):
	"""Arrival-based deposit balance and chronological balance record.

	Deposits add to the balance; a Shipment deducts `invoiced_qty * unit_price`
	once it arrives (`status == "received"`). Scheduled/in-transit shipments are
	listed as pending allocations without reducing the arrival-based balance.
	All amounts are computed in the backend — the SPA never derives money.
	"""
	settings = get_company_settings(station)
	result = {
		"enabled": bool(settings["deposits_enabled"]),
		"currency": "د.ل",
		"deposit_total": 0.0,
		"deducted_total": 0.0,
		"pending_total": 0.0,
		"balance": 0.0,
		"balance_including_pending": 0.0,
		"last_arrival": None,
		"entries": [],
	}
	if not result["enabled"] or not station:
		return result

	deposits = frappe.get_all(
		"Station Deposit", filters={"station": station},
		fields=["name", "invoice_number", "invoice_date", "deposit_amount", "creation"],
		order_by="invoice_date asc, creation asc",
	)
	if not deposits:
		return result

	shipments = frappe.get_all(
		"Shipment", filters={"deposit": ["in", [d.name for d in deposits]]},
		fields=["name", "shipment_date", "creation", "status", "invoiced_qty",
			"unit_price", "invoice_number", "manual_invoice_number"],
		order_by="shipment_date asc, creation asc",
	)
	entries = []
	for d in deposits:
		entries.append({
			"type": "deposit",
			"date": str(d.invoice_date or ""),
			"reference": d.invoice_number or d.name,
			"label": "وديعة",
			"amount": float(d.deposit_amount or 0),
			"status": None,
			"deducted": True,
			"sort_key": (str(d.invoice_date or ""), str(d.creation or ""), 0, d.name),
		})
	for s in shipments:
		received = s.status == "received"
		entries.append({
			"type": "shipment",
			"date": str(s.shipment_date or ""),
			"reference": s.invoice_number or s.manual_invoice_number or s.name,
			"label": "خصم شحنة مستلمة" if received else "شحنة بانتظار الاستلام",
			"amount": float(s.invoiced_qty or 0) * float(s.unit_price or 0),
			"status": s.status,
			"deducted": received,
			"sort_key": (str(s.shipment_date or ""), str(s.creation or ""), 1, s.name),
		})
	entries.sort(key=lambda e: e["sort_key"])

	balance = 0.0
	deducted_total = 0.0
	pending_total = 0.0
	last_arrival = None
	for e in entries:
		if e["type"] == "deposit":
			balance += e["amount"]
		elif e["deducted"]:
			balance -= e["amount"]
			deducted_total += e["amount"]
			last_arrival = {"date": e["date"], "reference": e["reference"], "amount": e["amount"]}
		else:
			pending_total += e["amount"]
		e.pop("sort_key")
		e["balance"] = balance if e["deducted"] else None

	result.update({
		"deposit_total": sum(float(d.deposit_amount or 0) for d in deposits),
		"deducted_total": deducted_total,
		"pending_total": pending_total,
		"balance": balance,
		"balance_including_pending": balance - pending_total,
		"last_arrival": last_arrival,
		"entries": list(reversed(entries)),  # newest first for the UI
	})
	return result


class Shipment(Document):
	def validate(self):
		self.validate_invoiced_qty()
		self.set_invoice_status()
		self.calculate_measurement()
		self.validate_shortages()
		self.validate_status()
		self.validate_company_fields()
		# Non-persisted: callers can read doc.anomaly_warnings after save.
		self.anomaly_warnings = detect_anomalies(self)

	def validate_invoiced_qty(self):
		invoiced = self.get("invoiced_qty")
		if invoiced is None or float(invoiced) <= 0:
			frappe.throw(_("كمية الفاتورة يجب أن تكون أكبر من صفر"), frappe.ValidationError)

	def set_invoice_status(self):
		source = self.invoice_source or "company"
		if source == "manual":
			if not self.manual_invoice_number:
				frappe.throw(_("رقم الفاتورة اليدوية مطلوب"), frappe.MandatoryError)
			self.invoice_status = "complete" if self.sales_invoice_number else "pending_number"
			return

		settings = get_company_settings(self.station)
		if settings["require_invoice_number"] and not self.invoice_number:
			frappe.throw(_("رقم الفاتورة مطلوب لهذه المحطة"), frappe.MandatoryError)
		self.invoice_status = "pending_number" if not self.invoice_number else "complete"

	def calculate_measurement(self):
		pre = self.get("pre_reading")
		post = self.get("post_reading")
		if pre is not None and post is not None:
			if post < pre:
				frappe.throw(_("قراءة بعد التفريغ لا يمكن أن تكون أقل من القراءة قبل التفريغ"), frappe.ValidationError)
			self.measured_qty = post - pre
		# A standalone measured_qty is accepted as-is. Never derive pre/post
		# from it, and never derive it from a single reading.

	def validate_shortages(self):
		invoiced = float(self.invoiced_qty)
		stated = self.get("stated_shortage")
		stated = 0 if stated is None else float(stated)
		self.stated_shortage = stated
		if stated < 0 or stated > invoiced:
			frappe.throw(_("العجز المذكور يجب أن يكون بين صفر وكمية الفاتورة"), frappe.ValidationError)

		measured = self.get("measured_qty")
		if measured is None:
			self.measured_shortage = None
			self.shortage_gap = None
			return
		self.measured_shortage = max(0.0, invoiced - float(measured))
		self.shortage_gap = self.measured_shortage - stated

	def validate_status(self):
		if self.status == "received" and self.get("measured_qty") is None:
			if self.flags.confirm_unmeasured:
				self.received_unmeasured = 1
			elif not self.get("received_unmeasured"):
				frappe.throw(
					_("لا يمكن تسجيل الاستلام دون كمية مقيسة أو تأكيد عدم القياس"),
					frappe.ValidationError,
				)
			return
		self.received_unmeasured = 0

	def validate_company_fields(self):
		settings = get_company_settings(self.station)
		if self.get("deposit") and not settings["deposits_enabled"]:
			frappe.throw(_("الودائع غير مفعّلة لشركة هذه المحطة"), frappe.ValidationError)
		if self.get("deposit") and self.get("unit_price") is None:
			frappe.throw(_("سعر الوحدة مطلوب عند اختيار وديعة"), frappe.MandatoryError)
