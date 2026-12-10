# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from contextlib import contextmanager

import frappe
import frappe.defaults
from erpnext.accounts.utils import get_account_name
from erpnext.selling.doctype.quotation.quotation import _make_sales_order
from frappe import _, throw
from frappe.contacts.doctype.address.address import get_address_display
from frappe.contacts.doctype.contact.contact import get_contact_name
from frappe.utils import cint, cstr, flt, get_fullname, add_days, now, datetime, format_datetime, get_datetime
from frappe.utils.nestedset import get_root_of

from webshop.webshop.doctype.webshop_settings.webshop_settings import (
	get_shopping_cart_settings,
)
from webshop.webshop.utils.product import get_web_item_qty_in_stock


class WebsitePriceListMissingError(frappe.ValidationError):
	pass


@contextmanager
def system_permissions():
	"""Run cart writes with system permissions.

	The cart is edited by website users, who have no read access on Item, Account
	and the like. erpnext checks those while pricing and validating the Quotation,
	so only the party lookups may run as the website user.

	`frappe.set_user` can't be used here, as it also resets `form_dict`,
	`session.data` and `session.sid`. So swap the user along with the caches that
	are scoped to it, and put the previous ones back afterwards.
	"""
	user = frappe.session.user
	user_perms = frappe.local.user_perms
	new_doc_templates = frappe.local.new_doc_templates

	frappe.session.user = "Administrator"
	frappe.local.user_perms = None
	frappe.local.new_doc_templates = {}
	try:
		yield
	finally:
		frappe.session.user = user
		frappe.local.user_perms = user_perms
		frappe.local.new_doc_templates = new_doc_templates


def set_cart_count(quotation=None):
	if cint(frappe.db.get_singles_value("Webshop Settings", "enabled")):
		if not quotation:
			quotation = _get_cart_quotation()
		cart_count = cstr(cint(quotation.get("total_qty")))

		if hasattr(frappe.local, "cookie_manager"):
			frappe.local.cookie_manager.set_cookie("cart_count", cart_count)


@frappe.whitelist()
def get_cart_quotation(doc=None):
	party = get_party()

	if not doc:
		quotation = _get_cart_quotation(party)
		doc = quotation
		set_cart_count(quotation)

	addresses = get_address_docs(party=party)
	click_n_collect_warehouses = frappe.db.get_all('Warehouse', {'avaible_on_website': True}, ['name', 'warehouse_name'])
	click_n_collect_addresses = get_wh_addresses(click_n_collect_warehouses)
	d_date = doc.delivery_date or None
	if doc.items:
		payment_terms_template = update_payment_terms(get_shopping_cart_settings().payment_terms_template)
		tc_name = update_tc(get_shopping_cart_settings().terms_and_conditions)
		if not doc.customer_address and addresses:
			update_cart_address("billing", addresses[0].name)
	else:
		payment_terms_template = None
		tc_name = None

	if not doc.customer_address and addresses:
		update_cart_address("billing", addresses[0].name)

	return {
		"doc": decorate_quotation_doc(doc),
		"shipping_addresses": get_shipping_addresses(party),
		"billing_addresses": get_billing_addresses(party),
		"shipping_rules": get_applicable_shipping_rules(party),
		"delivery_date": d_date,
		"tc_name": tc_name,
		"terms": get_terms_and_conditions(tc_name),
		"payment_terms_template": payment_terms_template,
		"click_n_collect_addresses": [{"name": address.name, "title": address.address_title, "display": address.display} for address in click_n_collect_addresses],
		"cart_settings": frappe.get_cached_doc("Webshop Settings"),
	}


@frappe.whitelist()
def get_shipping_addresses(party=None):
	if not party:
		party = get_party()
	addresses = get_address_docs(party=party)
	return [
		{
			"name": address.name,
			"title": address.address_title,
			"display": address.display,
		}
		for address in addresses
		if address.address_type == "Shipping"
	]


@frappe.whitelist()
def get_billing_addresses(party=None):
	if not party:
		party = get_party()
	addresses = get_address_docs(party=party)
	return [
		{
			"name": address.name,
			"title": address.address_title,
			"display": address.display,
		}
		for address in addresses
		if address.address_type == "Billing"
	]


@contextmanager
def cart_customer_group(customer_group):
	"""Porte le groupe client du panier pendant la creation du client.

	GATE-WEBSHOP-PLACE-ORDER

	erpnext v16 : `_make_sales_order(source_name, target_doc=None,
	ignore_permissions=False, args=None)` n'a plus de `customer_group`. Le tiers est
	resolu par `quotation._make_customer(source_name)`, et un client cree depuis un
	Lead prend son groupe dans `frappe.db.get_default("Customer Group")`
	(erpnext/crm/doctype/lead/lead.py::_make_customer). Le defaut global du site
	etant vide, on y porte `Webshop Settings.default_customer_group` le temps du
	mapping, puis on restaure la valeur precedente.
	"""
	if not customer_group:
		yield
		return

	previous = frappe.defaults.get_user_default("Customer Group")
	if previous == customer_group:
		yield
		return

	frappe.defaults.set_user_default("Customer Group", customer_group)
	try:
		yield
	finally:
		if previous:
			frappe.defaults.set_user_default("Customer Group", previous)
		else:
			frappe.defaults.clear_user_default("Customer Group")


@frappe.whitelist()
def place_order():
	quotation = _get_cart_quotation()
	cart_settings = frappe.get_cached_doc("Webshop Settings")
	quotation.company = cart_settings.company
	quotation.tc_name = cart_settings.terms_and_conditions
	quotation.terms = get_terms_and_conditions(quotation.tc_name)
	choose_delivery_date = cart_settings.choose_delivery_date

	if quotation.quotation_to == "Lead" and quotation.party_name:
		# company used to create customer accounts
		frappe.defaults.set_user_default("company", quotation.company)

	if not (quotation.shipping_address_name or quotation.customer_address):
		frappe.throw(_("Set Shipping Address or Billing Address"))

	if choose_delivery_date:
		update_delivery_date(delivery_date=quotation.delivery_date)
		quotation = _get_cart_quotation()

	quotation.flags.ignore_permissions = True
	with system_permissions():
		quotation.submit()

	customer_group = cart_settings.default_customer_group

	with cart_customer_group(customer_group):
		sales_order = frappe.get_doc(
			_make_sales_order(quotation.name, ignore_permissions=True)
		)
	sales_order.payment_schedule = []

	if not cint(cart_settings.allow_items_not_in_stock):
		for item in sales_order.get("items"):
			item.warehouse = frappe.db.get_value(
				"Website Item", {"item_code": item.item_code}, "website_warehouse"
			)
			is_stock_item = frappe.db.get_value("Item", item.item_code, "is_stock_item")

			if is_stock_item:
				item_stock = get_web_item_qty_in_stock(item.item_code, "website_warehouse")
				if not cint(item_stock.in_stock):
					throw(_("{0} Not in Stock").format(item.item_code))
				if item.qty > item_stock.stock_qty:
					throw(_("Only {0} in Stock for item {1}").format(item_stock.stock_qty, item.item_code))

	sales_order.flags.ignore_permissions = True
	with system_permissions():
		sales_order.insert()
		sales_order.submit()

	if hasattr(frappe.local, "cookie_manager"):
		frappe.local.cookie_manager.delete_cookie("cart_count")

	return sales_order.name


@frappe.whitelist()
def request_for_quotation():
	quotation = _get_cart_quotation()
	quotation.flags.ignore_permissions = True

	with system_permissions():
		if get_shopping_cart_settings().save_quotations_as_draft:
			quotation.save()
		else:
			quotation.submit()

	return quotation.name

@frappe.whitelist()
def get_delivery_date():
	quotation = _get_cart_quotation()
	# date seule dd/mm/yyyy : le contrôle Datetime du panier (hide_timezone, datepicker
	# date-seule) rejette "dd/mm/yyyy HH:MM" -> msgprint "must be in format dd/mm/yyyy"
	# au chargement du panier (constat 13/11). L'heure reste stockée côté serveur.
	# format SYSTÈME (yyyy-mm-dd HH:mm:ss) : c'est le contrat du contrôle Datetime
	# (frappe.datetime.str_to_obj/convert_to_user_tz) ; les formats "user" (dd/mm/yyyy)
	# servent à l'affichage, pas à set_value — cf msgprint "20/58/2026" (constat 13/11).
	d_date = str(quotation.delivery_date) if quotation.delivery_date else None
	return d_date

def parse_delivery_date(value):
	"""Lit la date de livraison du panier selon le date_format du site.

	GATE-WEBSHOP-DELIVERY-DATE. `frappe.utils.get_datetime` est fiable en ISO
	(fromisoformat) mais ambigu en `dd/mm/yyyy` : il delegue a
	`dateutil.parser.parse()` sans dayfirst et lit « 05/12/2026 » comme le
	12 mai (mesure live). On applique donc le format du site avant de retomber
	sur le comportement historique.
	"""
	if value is None or value == "":
		return None
	if isinstance(value, datetime.datetime):
		return value

	text = cstr(value).strip()
	date_format = cstr(frappe.get_system_settings("date_format") or "dd-mm-yyyy").lower()

	# 1. ISO 8601 (format emis par cart.js) : non ambigu
	iso = text.replace("T", " ")
	for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
		try:
			return datetime.datetime.strptime(iso, fmt)
		except ValueError:
			pass

	# 2. format du site : dd/... => jour en premier, mm/... => mois en premier
	day_first = date_format.startswith("dd")
	order = ("%d", "%m", "%Y") if day_first else ("%m", "%d", "%Y")
	for sep in ("/", "-", "."):
		for tail in (" %H:%M:%S", " %H:%M", ""):
			try:
				return datetime.datetime.strptime(text, sep.join(order) + tail)
			except ValueError:
				pass

	# 3. dernier recours : comportement historique
	return get_datetime(text)


@frappe.whitelist()
def update_delivery_date(delivery_date=None):
	quotation = _get_cart_quotation()
	minimum_d_day = frappe.db.get_single_value("Webshop Settings", "minimum_days_delivery_date")
	minimum_d_date = add_days(get_datetime(now()), minimum_d_day)
	if delivery_date == None:
		d_date = minimum_d_date
		return d_date
	d_date = parse_delivery_date(delivery_date)
	# GATE-WEBSHOP-DELIVERY-DATE : comparaison par JOUR — le panier ne choisit
	# pas d'heure (controle date-seul, hide_timezone) ; comparer un 00:00 a un
	# minimum porteur de l'heure courante rejetait le jour limite (rejet fantome).
	if d_date.date() < minimum_d_date.date():
		frappe.throw(_("La date & l'heure de livraison minimales sont {0}").format(format_datetime(minimum_d_date)))
	else:
		quotation.delivery_date = d_date
		quotation.flags.ignore_permissions = True
		quotation.save()

	return d_date

@frappe.whitelist()
def update_cart(item_code, qty, additional_notes=None, with_items=False):
	quotation = _get_cart_quotation()

	empty_card = False
	qty = flt(qty)
	if qty == 0:
		quotation_items = quotation.get("items", {"item_code": ["!=", item_code]})
		if quotation_items:
			quotation.set("items", quotation_items)
		else:
			empty_card = True

	else:
		warehouse = frappe.get_cached_value(
			"Website Item", {"item_code": item_code}, "website_warehouse"
		)

		quotation_items = quotation.get("items", {"item_code": item_code})
		if not quotation_items:
			quotation.append(
				"items",
				{
					"doctype": "Quotation Item",
					"item_code": item_code,
					"qty": qty,
					"additional_notes": additional_notes,
					"warehouse": warehouse,
				},
			)
		else:
			quotation_items[0].qty = qty
			quotation_items[0].warehouse = warehouse
			quotation_items[0].additional_notes = additional_notes

	apply_cart_settings(quotation=quotation)

	quotation.flags.ignore_permissions = True
	quotation.payment_schedule = []
	if not empty_card:
		quotation.save()
	else:
		quotation.delete()
		quotation = None

	set_cart_count(quotation)

	if cint(with_items):
		context = get_cart_quotation(quotation)
		return {
			"items": frappe.render_template(
				"templates/includes/cart/cart_items.html", context
			),
			"total": frappe.render_template(
				"templates/includes/cart/cart_items_total.html", context
			),
			"taxes_and_totals": frappe.render_template(
				"templates/includes/cart/cart_payment_summary.html", context
			),
		}
	else:
		return {"name": quotation.name}


@frappe.whitelist()
def get_shopping_cart_menu(context=None):
	if not context:
		context = get_cart_quotation()

	return frappe.render_template("templates/includes/cart/cart_dropdown.html", context)


@frappe.whitelist()
def add_new_address(doc):
	doc = frappe.parse_json(doc)
	doc.update({"doctype": "Address"})
	address = frappe.get_doc(doc)
	address.save(ignore_permissions=True)

	return address


@frappe.whitelist(allow_guest=True)
def create_lead_for_item_inquiry(lead, subject, message):
	lead = frappe.parse_json(lead)
	lead_doc = frappe.new_doc("Lead")
	for fieldname in ("lead_name", "company_name", "email_id", "phone"):
		lead_doc.set(fieldname, lead.get(fieldname))

	lead_doc.set("lead_owner", "")

	if not frappe.db.exists("Lead Source", "Product Inquiry"):
		frappe.get_doc({"doctype": "Lead Source", "source_name": "Product Inquiry"}).insert(
			ignore_permissions=True
		)

	lead_doc.set("source", "Product Inquiry")

	try:
		lead_doc.save(ignore_permissions=True)
	except frappe.exceptions.DuplicateEntryError:
		frappe.clear_messages()
		lead_doc = frappe.get_doc("Lead", {"email_id": lead["email_id"]})

	lead_doc.add_comment(
		"Comment",
		text="""
		<div>
			<h5>{subject}</h5>
			<p>{message}</p>
		</div>
	""".format(subject=subject, message=message),
	)

	return lead_doc


@frappe.whitelist()
def get_terms_and_conditions(terms_name):
	return frappe.db.get_value("Terms and Conditions", terms_name, "terms")

def update_tc(terms_name):
	quotation = _get_cart_quotation()
	quotation.flags.ignore_permissions = True
	quotation.tc_name = terms_name
	quotation.save()

def update_payment_terms(payment_terms_template):
	quotation = _get_cart_quotation()
	quotation.flags.ignore_permissions = True
	quotation.payment_terms_template = payment_terms_template
	quotation.payment_schedule = []
	quotation.save()

@frappe.whitelist()
def update_cart_address(address_type, address_name):
	quotation = _get_cart_quotation()
	address_doc = frappe.get_doc("Address", address_name).as_dict()
	address_display = get_address_display(address_doc)
	address_template = "templates/includes/cart/address_card.html"

	if address_type.lower() == "billing":
		quotation.customer_address = address_name
		quotation.address_display = address_display
		quotation.shipping_address_name = quotation.shipping_address_name or address_name
		address_doc = next((doc for doc in get_billing_addresses() if doc["name"] == address_name), None)
	elif address_type.lower() == "shipping":
		quotation.shipping_address_name = address_name
		quotation.shipping_address = address_display
		quotation.customer_address = quotation.customer_address or address_name
		address_doc = next(
			(doc for doc in get_shipping_addresses() if doc["name"] == address_name), None
		)
	elif address_type.lower() == "click_n_collect":
		quotation.shipping_address_name = address_name
		quotation.shipping_address = address_display
		# GATE-CHECKOUT-BILLING-ADDRESS — le lieu de retrait est une adresse
		# d'ENTREPOT : elle ne doit jamais devenir l'adresse de facturation (le
		# controleur amont la refuserait au save, donc pendant le remplissage).
		# A defaut de facturation, on n'autofill qu'avec une adresse DU CLIENT ;
		# sinon on laisse vide et le client est invite a en creer une.
		quotation.customer_address = quotation.customer_address or _billing_fallback(
			get_party()
		)
		_drop_foreign_billing_address(quotation)
		address_template = "templates/includes/cart/address_card_wh.html"
		addr_obj = address_doc
		address_doc = { "name": address_doc.name, "title": address_doc.address_title, "display": address_display }
	apply_cart_settings(quotation=quotation)

	quotation.flags.ignore_permissions = True
	with system_permissions():
		quotation.save()

	context = get_cart_quotation(quotation)
	context["address"] = address_doc

	return {
		"taxes": frappe.render_template("templates/includes/cart/cart_items_total.html",
			context),
		"address": frappe.render_template(address_template,
			context)
	}


def guess_territory():
	territory = None
	geoip_country = frappe.session.get("session_country")
	if geoip_country:
		territory = frappe.db.get_value("Territory", geoip_country)

	return territory or get_root_of("Territory")


def decorate_quotation_doc(doc):
	for d in doc.get("items", []):
		item_code = d.item_code
		fields = ["web_item_name", "thumbnail", "website_image", "description", "route"]

		# Variant Item
		if not frappe.db.exists("Website Item", {"item_code": item_code}):
			variant_data = frappe.db.get_values(
				"Item",
				filters={"item_code": item_code},
				fieldname=["variant_of", "item_name", "image"],
				as_dict=True,
			)[0]
			item_code = variant_data.variant_of
			fields = fields[1:]
			d.web_item_name = variant_data.item_name

			if variant_data.image:  # get image from variant or template web item
				d.thumbnail = variant_data.image
				fields = fields[2:]

		d.update(frappe.db.get_value("Website Item", {"item_code": item_code}, fields, as_dict=True))

		website_warehouse = frappe.get_cached_value(
			"Website Item", {"item_code": item_code}, "website_warehouse"
		)

		d.warehouse = website_warehouse

	return doc


def _party_address_names(quotation):
	"""Adresses rattachees au tiers du panier, par Dynamic Link.

	GATE-CHECKOUT-BILLING-ADDRESS

	Meme requete que `accounts_controller.validate_party_address` : c'est la
	seule liste qui fait foi pour l'adresse de facturation.
	"""
	party_type, party = quotation.get("quotation_to"), quotation.get("party_name")
	if not (party_type and party):
		return set()
	return set(
		frappe.get_all(
			"Dynamic Link",
			{"link_doctype": party_type, "link_name": party, "parenttype": "Address"},
			pluck="parent",
		)
	)


def _drop_foreign_billing_address(quotation):
	"""Retire une facturation qui n'appartient pas au tiers du panier.

	GATE-CHECKOUT-BILLING-ADDRESS

	Les paniers click & collect anterieurs a ce correctif portent le lieu de
	retrait (adresse d'ENTREPOT) dans `customer_address` ; le controleur amont la
	refuse au moindre save, donc en PLEIN remplissage. On la retire ici, en
	memoire : une facturation absente est un etat legal du panier, et le controle
	amont reste l'arbitre au moment de la soumission.
	"""
	customer_address = quotation.get("customer_address")
	if not customer_address:
		return False
	if customer_address in _party_address_names(quotation):
		return False
	quotation.customer_address = ""
	quotation.address_display = ""
	return True


def _billing_fallback(party):
	"""Facturation de secours, prise UNIQUEMENT chez le client.

	GATE-CHECKOUT-BILLING-ADDRESS

	Facturation d'abord, puis n'importe quelle adresse du client ; jamais le lieu
	de retrait, qui est une adresse d'entrepot et n'appartient pas au tiers.
	"""
	billing = [address.get("name") for address in get_billing_addresses(party)]
	billing = [name for name in billing if name]
	if billing:
		return billing[0]
	addresses = get_address_docs(party=party)
	return addresses[0].name if addresses else ""


def _get_cart_quotation(party=None):
	"""Return the open Quotation of type "Shopping Cart" or make a new one"""
	if not party:
		party = get_party()

	quotation = frappe.get_all(
		"Quotation",
		fields=["name"],
		filters={
			"party_name": party.name,
			"contact_email": frappe.session.user,
			"order_type": "Shopping Cart",
			"docstatus": 0,
		},
		order_by="modified desc",
		limit_page_length=1,
	)

	if quotation:
		qdoc = frappe.get_doc("Quotation", quotation[0].name)
	else:
		company = frappe.db.get_single_value("Webshop Settings", "company")
		qdoc = frappe.get_doc(
			{
				"doctype": "Quotation",
				"naming_series": get_shopping_cart_settings().quotation_series or "QTN-CART-",
				"quotation_to": party.doctype,
				"company": company,
				"order_type": "Shopping Cart",
				"status": "Draft",
				"docstatus": 0,
				"__islocal": 1,
				"party_name": party.name,
			}
		)

		qdoc.contact_person = frappe.db.get_value("Contact", {"email_id": frappe.session.user})
		qdoc.contact_email = frappe.session.user
		minimum_d_day = frappe.db.get_single_value("Webshop Settings", "minimum_days_delivery_date")
		minimum_d_date = add_days(get_datetime(now()), minimum_d_day)
		qdoc.delivery_date = minimum_d_date

		qdoc.flags.ignore_permissions = True
		with system_permissions():
			qdoc.run_method("set_missing_values")
		apply_cart_settings(party, qdoc)

	# GATE-CHECKOUT-BILLING-ADDRESS — panier anterieur au correctif : le lieu de
	# retrait a pu y etre enregistre comme facturation. Retire en memoire (aucun
	# save ici, le loader n'ecrit pas) avant tout rendu ou soumission.
	_drop_foreign_billing_address(qdoc)

	return qdoc


def update_party(fullname, company_name=None, mobile_no=None, phone=None):
	party = get_party()

	party.customer_name = company_name or fullname
	party.customer_type = "Company" if company_name else "Individual"

	contact_name = frappe.db.get_value("Contact", {"email_id": frappe.session.user})
	contact = frappe.get_doc("Contact", contact_name)
	contact.first_name = fullname
	contact.last_name = None
	contact.customer_name = party.customer_name
	contact.mobile_no = mobile_no
	contact.phone = phone
	contact.flags.ignore_permissions = True
	contact.save()

	party_doc = frappe.get_doc(party.as_dict())
	party_doc.flags.ignore_permissions = True
	party_doc.save()

	qdoc = _get_cart_quotation(party)
	if not qdoc.get("__islocal"):
		qdoc.customer_name = company_name or fullname
		qdoc.flags.ignore_permissions = True
		with system_permissions():
			qdoc.run_method("set_missing_lead_customer_details")
			qdoc.save()


def apply_cart_settings(party=None, quotation=None):
	if not party:
		party = get_party()
	if not quotation:
		quotation = _get_cart_quotation(party)

	cart_settings = frappe.get_cached_doc("Webshop Settings")

	with system_permissions():
		set_price_list_and_rate(quotation, cart_settings)

		quotation.run_method("calculate_taxes_and_totals")

		set_taxes(quotation, cart_settings)

		_apply_shipping_rule(party, quotation, cart_settings)


def set_price_list_and_rate(quotation, cart_settings):
	"""set price list based on billing territory"""

	_set_price_list(cart_settings, quotation)

	# reset values
	quotation.price_list_currency = quotation.currency = quotation.plc_conversion_rate = (
		quotation.conversion_rate
	) = None
	for item in quotation.get("items"):
		item.price_list_rate = item.discount_percentage = item.rate = item.amount = None

	# refetch values
	quotation.run_method("set_price_list_and_item_details")

	if hasattr(frappe.local, "cookie_manager"):
		# set it in cookies for using in product page
		frappe.local.cookie_manager.set_cookie("selling_price_list", quotation.selling_price_list)


def _set_price_list(cart_settings, quotation=None):
	"""Set price list based on customer or shopping cart default"""
	from erpnext.accounts.party import get_default_price_list

	party_name = quotation.get("party_name") if quotation else get_party().get("name")
	selling_price_list = None

	# check if default customer price list exists
	if party_name and frappe.db.exists("Customer", party_name):
		selling_price_list = get_default_price_list(frappe.get_doc("Customer", party_name))

	# check default price list in shopping cart
	if not selling_price_list:
		selling_price_list = cart_settings.price_list

	if quotation:
		quotation.selling_price_list = selling_price_list

	return selling_price_list


def set_taxes(quotation, cart_settings):
	"""set taxes based on billing territory"""
	from erpnext.accounts.party import set_taxes

	customer_group = frappe.db.get_value("Customer", quotation.party_name, "customer_group")

	quotation.taxes_and_charges = set_taxes(
		quotation.party_name,
		"Customer",
		quotation.transaction_date,
		quotation.company,
		customer_group=customer_group,
		supplier_group=None,
		tax_category=quotation.tax_category,
		billing_address=quotation.customer_address,
		shipping_address=quotation.shipping_address_name,
		use_for_shopping_cart=1,
	)
	#
	# 	# clear table
	quotation.set("taxes", [])
	#
	# 	# append taxes
	quotation.append_taxes_from_master()
	quotation.append_taxes_from_item_tax_template()


def get_party(user=None):
	if not user:
		user = frappe.session.user

	contact_name = get_contact_name(user)
	party = None

	if contact_name:
		contact = frappe.get_doc("Contact", contact_name)
		if contact.links:
			party_doctype = contact.links[0].link_doctype
			party = contact.links[0].link_name

	cart_settings = frappe.get_cached_doc("Webshop Settings")

	debtors_account = ""

	if cart_settings.enable_checkout:
		debtors_account = get_debtors_account(cart_settings)

	if party:
		doc = frappe.get_doc(party_doctype, party)
		if doc.doctype in ["Customer", "Supplier"]:
			if not frappe.db.exists("Portal User", {"parent": doc.name, "user": user}):
				doc.append("portal_users", {"user": user})
				doc.flags.ignore_permissions = True
				doc.flags.ignore_mandatory = True
				doc.save()

		return doc

	elif not frappe.db.exists("Portal User", {"user": user}):
		if not cart_settings.enabled:
			frappe.local.flags.redirect_location = "/contact"
			raise frappe.Redirect
		customer = frappe.new_doc("Customer")
		fullname = get_fullname(user)
		customer.update(
			{
				"customer_name": fullname,
				"customer_type": "Individual",
				"customer_group": get_shopping_cart_settings().default_customer_group,
				"territory": get_root_of("Territory"),
			}
		)

		customer.append("portal_users", {"user": user})

		if debtors_account:
			customer.update({"accounts": [{"company": cart_settings.company, "account": debtors_account}]})

		customer.flags.ignore_mandatory = True
		customer.insert(ignore_permissions=True)

		contact = frappe.new_doc("Contact")
		contact.update({"first_name": fullname, "email_ids": [{"email_id": user, "is_primary": 1}]})
		contact.append("links", dict(link_doctype="Customer", link_name=customer.name))
		contact.flags.ignore_mandatory = True
		contact.insert(ignore_permissions=True)

		return customer
	else:
		customer = frappe.db.get_value("Portal User", {"user": user}, ["parent"])

		if frappe.db.exists("Customer", customer):
			return frappe.get_doc("Customer", customer)


def get_debtors_account(cart_settings):
	if not cart_settings.payment_gateway_account:
		frappe.throw(_("Payment Gateway Account not set"), _("Mandatory"))

	payment_gateway_account_currency = frappe.get_doc(
		"Payment Gateway Account", cart_settings.payment_gateway_account
	).currency

	account_name = _("Debtors ({0})").format(payment_gateway_account_currency)

	debtors_account_name = get_account_name(
		"Receivable",
		"Asset",
		is_group=0,
		account_currency=payment_gateway_account_currency,
		company=cart_settings.company,
	)

	if not debtors_account_name:
		debtors_account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_type": "Receivable",
				"root_type": "Asset",
				"is_group": 0,
				"parent_account": get_account_name(
					root_type="Asset", is_group=1, company=cart_settings.company
				),
				"account_name": account_name,
				"currency": payment_gateway_account_currency,
			}
		).insert(ignore_permissions=True)

		return debtors_account.name

	else:
		return debtors_account_name

def get_wh_addresses(warehouses):
	address_names = []
	for warehouse in warehouses:
		address_names += frappe.db.get_all('Dynamic Link', fields=('parent'),
			filters=dict(parenttype='Address', link_doctype='Warehouse', link_name=warehouse.name))

	out = []
	for a in address_names:
		address = frappe.get_doc('Address', a.parent)
		address.display = get_address_display(address.as_dict())
		out.append(address)
	
	return out

def get_address_docs(
	doctype=None,
	txt=None,
	filters=None,
	limit_start=0,
	limit_page_length=20,
	party=None,
):
	if not party:
		party = get_party()

	if not party:
		return []

	address_names = frappe.db.get_all(
		"Dynamic Link",
		fields=("parent"),
		filters=dict(parenttype="Address", link_doctype=party.doctype, link_name=party.name),
	)

	out = []

	for a in address_names:
		address = frappe.get_doc("Address", a.parent)
		address.display = get_address_display(address.as_dict())
		out.append(address)

	return out


@frappe.whitelist()
def apply_shipping_rule(shipping_rule):
	quotation = _get_cart_quotation()

	quotation.shipping_rule = shipping_rule

	apply_cart_settings(quotation=quotation)

	quotation.flags.ignore_permissions = True
	with system_permissions():
		quotation.save()

	context =  get_cart_quotation(quotation)
	sr_doc = frappe.get_doc("Shipping Rule", shipping_rule)
	rule = { "name": shipping_rule, "description": sr_doc.description, "click_n_collect": sr_doc.click_n_collect  }
	context["rule"] = rule

	return {
		"taxes": frappe.render_template("templates/includes/cart/cart_items_total.html",
			context),
		"shipping_rule": frappe.render_template("templates/includes/cart/shipping_rule_card.html",
			context),
		"cart_address": frappe.render_template("templates/includes/cart/cart_address.html",
			context),
		}

def _apply_shipping_rule(party=None, quotation=None, cart_settings=None):
	if not quotation.shipping_rule:
		shipping_rules = get_shipping_rules(quotation, cart_settings)

		if not shipping_rules:
			return

		elif quotation.shipping_rule not in shipping_rules:
			quotation.shipping_rule = shipping_rules[0]

	if quotation.shipping_rule:
		quotation.run_method("apply_shipping_rule")
		quotation.run_method("calculate_taxes_and_totals")


def get_applicable_shipping_rules(party=None, quotation=None):
	shipping_rules = get_shipping_rules(quotation)

	if shipping_rules:
		# we need this in sorted order as per the position of the rule in the settings page
		return [[rule, rule] for rule in shipping_rules]


def get_shipping_rules(quotation=None, cart_settings=None):
	if not quotation:
		quotation = _get_cart_quotation()

	shipping_rules = []
	if quotation.shipping_address_name:
		country = frappe.db.get_value("Address", quotation.shipping_address_name, "country")
		if country:
			sr_country = frappe.qb.DocType("Shipping Rule Country")
			sr = frappe.qb.DocType("Shipping Rule")
			query = (
				frappe.qb.from_(sr_country)
				.join(sr)
				.on(sr.name == sr_country.parent)
				.select(sr.name)
				.distinct()
				.where(
					(sr_country.country == country)
					& (sr.disabled != 1)
					& (sr.shipping_rule_type == "Selling")
				)
			)
			result = query.run(as_list=True)
			shipping_rules = [x[0] for x in result]

	return shipping_rules


def get_address_territory(address_name):
	"""Tries to match city, state and country of address to existing territory"""
	territory = None

	if address_name:
		address_fields = frappe.db.get_value("Address", address_name, ["city", "state", "country"])
		for value in address_fields:
			territory = frappe.db.get_value("Territory", value)
			if territory:
				break

	return territory


def show_terms(doc):
	return doc.tc_name


@frappe.whitelist(allow_guest=True)
def apply_coupon_code(applied_code, applied_referral_sales_partner):
	quotation = True

	if not applied_code:
		frappe.throw(_("Please enter a coupon code"))

	coupon_list = frappe.get_all("Coupon Code", filters={"coupon_code": applied_code})
	if not coupon_list:
		frappe.throw(_("Please enter a valid coupon code"))

	coupon_name = coupon_list[0].name

	from erpnext.accounts.doctype.pricing_rule.utils import validate_coupon_code

	validate_coupon_code(coupon_name)
	quotation = _get_cart_quotation()
	quotation.ignore_pricing_rule = 0
	quotation.coupon_code = coupon_name
	quotation.flags.ignore_permissions = True
	with system_permissions():
		quotation.save()

	if applied_referral_sales_partner:
		sales_partner_list = frappe.get_all(
			"Sales Partner", filters={"referral_code": applied_referral_sales_partner}
		)
		if sales_partner_list:
			sales_partner_name = sales_partner_list[0].name
			quotation.referral_sales_partner = sales_partner_name
			quotation.flags.ignore_permissions = True
			with system_permissions():
				quotation.save()

	return quotation


@frappe.whitelist(allow_guest=True)
def remove_coupon_code():
	quotation = _get_cart_quotation()
	quotation.coupon_code = ""
	quotation.referral_sales_partner = ""
	quotation.flags.ignore_permissions = True

	# reset discount amount if coupon code is removed (on desk it is done in client side)
	# as we are enabling ignore_pricing_rule, so we also need to manually reset discount percentage
	quotation.discount_amount = 0
	quotation.additional_discount_percentage = 0
	quotation.ignore_pricing_rule = 1

	with system_permissions():
		quotation.save()

	return quotation
