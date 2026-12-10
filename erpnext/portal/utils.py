import frappe


def set_default_role(doc, method):
	"""Set customer, supplier, student, guardian based on email"""
	if frappe.flags.setting_role or frappe.flags.in_migrate:
		return

	roles = frappe.get_roles(doc.name)

	contact_name = frappe.get_value("Contact", dict(email_id=doc.email))
	if contact_name:
		contact = frappe.get_doc("Contact", contact_name)
		for link in contact.links:
			frappe.flags.setting_role = True
			if link.link_doctype == "Customer" and "Customer" not in roles:
				doc.add_roles("Customer")
			elif link.link_doctype == "Supplier" and "Supplier" not in roles:
				doc.add_roles("Supplier")


def create_customer_or_supplier():
	"""Based on the default Role (Customer, Supplier), create a Customer / Supplier.
	Called on_session_creation hook.
	"""
	user = frappe.session.user

	if frappe.db.get_value("User", user, "user_type") != "Website User":
		return

	user_roles = frappe.get_roles()
	portal_settings = frappe.get_single("Portal Settings")
	default_role = portal_settings.default_role

	if default_role not in ["Customer", "Supplier"]:
		return

	# create customer / supplier if the user has that role
	if portal_settings.default_role and portal_settings.default_role in user_roles:
		doctype = portal_settings.default_role
	else:
		doctype = None

	if not doctype:
		return

	if party_exists(doctype, user):
		return

	fullname = frappe.utils.get_fullname(user)
	party = create_party(doctype, fullname)
	alternate_doctype = "Customer" if doctype == "Supplier" else "Supplier"

	if party_exists(alternate_doctype, user):
		# if user is both customer and supplier, alter fullname to avoid contact name duplication
		fullname += "-" + doctype

	create_party_contact(doctype, fullname, user, party.name)
	return party


def create_party(doctype, fullname):
	party = frappe.new_doc(doctype)
	# Can't set parent party as group

	party.update(
		{
			f"{doctype.lower()}_name": fullname,
			f"{doctype.lower()}_type": "Individual",
		}
	)

	party.flags.ignore_mandatory = True
	party.insert(ignore_permissions=True)

	return party


def create_party_contact(doctype, fullname, user, party_name):
	contact = frappe.new_doc("Contact")
	contact.update({"first_name": fullname, "email_id": user})
	contact.append("links", dict(link_doctype=doctype, link_name=party_name))
	contact.append("email_ids", dict(email_id=user, is_primary=1))
	contact.flags.ignore_mandatory = True
	contact.insert(ignore_permissions=True)



# GATE-PARTY-RELINK : un lien dynamique porte le NOM DU PARTI, jamais celui
# du Contact. Sur un Contact existant non lie, on retrouve le parti existant
# (ou on le cree) puis on le lie ; aucune ecriture si le lien est deja bon.
# Voir frappe/image/website_party_relink_fix.py.
def _party_relink_has_field(doctype, fieldname):
	"""Le doctype porte-t-il ce champ ? (Customer.is_group, Supplier.email_id…)"""
	try:
		return bool(frappe.get_meta(doctype).has_field(fieldname))
	except Exception:
		return False


def _party_relink_contacts(email):
	"""Contacts rattaches a `email` : champ primaire, puis table `Contact Email`."""
	names = []
	try:
		found = frappe.get_all("Contact", filters={"email_id": email}, pluck="name", limit=20) or []
	except Exception:
		found = []
	for name in found:
		if name and name not in names:
			names.append(name)
	try:
		found = frappe.get_all("Contact Email", filters={"email_id": email}, pluck="parent", limit=20) or []
	except Exception:
		found = []
	for name in found:
		if name and name not in names:
			names.append(name)
	return names


def _party_relink_links(contact_name, doctype):
	"""`link_name` des liens dynamiques du Contact vers `doctype`, lus en base."""
	try:
		found = frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": "Contact", "parent": contact_name, "link_doctype": doctype},
			pluck="link_name",
			limit=20,
		) or []
	except Exception:
		found = []
	return [name for name in found if name]


def _party_relink_valid_link(contact, doctype):
	"""Premier lien du Contact qui pointe vers un parti REELLEMENT existant."""
	for link in contact.links or []:
		if link.link_doctype == doctype and link.link_name and frappe.db.exists(doctype, link.link_name):
			return link.link_name
	return None


def _party_relink_resolve(doctype, email):
	"""Parti EXISTANT pour cet email, ou None.

	Deux sources, dans cet ordre : le parti qui porte lui-meme l'email, puis le
	parti auquel est deja rattache un Contact du meme email. C'est ce second
	chemin qui evite le doublon quand seul le Contact existe encore.
	"""
	if _party_relink_has_field(doctype, "email_id"):
		filters = {"email_id": email}
		if _party_relink_has_field(doctype, "is_group"):
			filters["is_group"] = 0
		try:
			rows = frappe.get_all(doctype, filters=filters, pluck="name", order_by="creation asc", limit=5) or []
		except Exception:
			rows = []
		for name in rows:
			if name and frappe.db.exists(doctype, name):
				return name

	for contact_name in _party_relink_contacts(email):
		for name in _party_relink_links(contact_name, doctype):
			if frappe.db.exists(doctype, name):
				return name

	return None


def _party_relink_create(doctype, email):
	"""Creer le parti par le flow standard du module (pas de reinventaire)."""
	try:
		fullname = frappe.utils.get_fullname(frappe.session.user)
	except Exception:
		fullname = None
	fullname = fullname or email.split("@")[0]

	creator = None
	fname = None
	for candidate_name in ("create_primary_party", "create_party"):
		candidate = globals().get(candidate_name)
		if callable(candidate):
			creator = candidate
			fname = candidate_name
			break
	if creator is None:
		frappe.log_error(
			title="GATE-PARTY-RELINK: aucun createur de parti",
			message="%s: ni create_primary_party ni create_party dans %s" % (doctype, __name__),
		)
		return None

	try:
		party = creator(doctype, fullname)
	except TypeError:
		# variante a trois arguments (doctype, fullname, email)
		party = creator(doctype, fullname, email)

	name = getattr(party, "name", None)
	if not name and isinstance(party, str):
		name = party
	return name if name and frappe.db.exists(doctype, name) else None


def _party_relink_lock(key, timeout=15):
	"""Verrou nomme MariaDB : un seul writer par (site, doctype, email).

	Les verrous `filelock` de frappe ne traversent pas les conteneurs : deux
	gunicorn sur deux pods ecriraient encore en meme temps. GET_LOCK est cote
	serveur, donc partage par tous les workers.
	"""
	import contextlib
	import hashlib

	lock_name = "gpl:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:48]

	@contextlib.contextmanager
	def _locked():
		acquired = False
		try:
			row = frappe.db.sql("SELECT GET_LOCK(%s, %s)", (lock_name, timeout))
			acquired = bool(row and row[0] and int(row[0][0] or 0) == 1)
		except Exception:
			# instance sans GET_LOCK : on continue sans verrou plutot que bloquer
			acquired = False
		try:
			yield acquired
		finally:
			if acquired:
				try:
					frappe.db.sql("SELECT RELEASE_LOCK(%s)", (lock_name,))
				except Exception:
					pass

	return _locked()


def _party_relink_apply(contact, doctype, party):
	"""Lier le Contact au parti. Aucun save() si rien ne change (anti-deadlock)."""
	changed = False

	for link in list(contact.links or []):
		if (
			link.link_doctype == doctype
			and link.link_name
			and not frappe.db.exists(doctype, link.link_name)
		):
			# lien casse (ex. `link_name` = nom du Contact) : il n'a aucune
			# valeur metier et ferait echouer la validation -> on le retire
			contact.remove(link)
			changed = True

	present = any(
		link.link_doctype == doctype and link.link_name == party
		for link in (contact.links or [])
	)
	if not present:
		# GATE-PARTY-RELINK : le NOM DU PARTI, jamais le nom du Contact
		contact.append("links", {"link_doctype": doctype, "link_name": party})
		changed = True

	if not changed:
		# rien a ecrire : pas de save(), donc pas de verrou InnoDB inutile
		return True

	contact.save(ignore_permissions=True)
	return True


def party_exists(doctype, email):
	"""Le website user a-t-il deja son parti ? Sinon, le retrouver et le lier.

	Version GATE-PARTY-RELINK — voir frappe/image/website_party_relink_fix.py.

	La version d'origine, sur un Contact existant sans lien vers `doctype`,
	ajoutait `link_name=<nom du Contact>` : `Dynamic Link.validate` cherche ce
	nom dans `tabCustomer`, echoue (`LinkValidationError: Link Name: Test-7`)
	et annule la transaction de login -> HTTP 417 ; le client n'est jamais cree.

	Regles :
	  - un lien valide existe -> True, AUCUNE ecriture ;
	  - sinon on resout le parti EXISTANT (email du parti, ou lien dynamique
	    d'un Contact portant le meme email) et on le lie par son nom ;
	  - aucun parti -> on le cree par le flow standard puis on le lie ;
	  - aucun Contact pour cet email -> False, le flow standard cree
	    Contact + parti avec le bon `link_name`.
	"""
	if not doctype or not email:
		return False

	contacts = _party_relink_contacts(email)
	if not contacts:
		return False

	contact = None
	for contact_name in contacts:
		try:
			doc = frappe.get_doc("Contact", contact_name)
		except (frappe.DoesNotExistError, frappe.ValidationError):
			continue
		if _party_relink_valid_link(doc, doctype):
			# deja lie : on ne lit que, on n'ecrit rien
			return True
		if contact is None:
			contact = doc

	if contact is None:
		return False

	party = None
	try:
		key = "%s|%s|%s" % (getattr(frappe.local, "site", ""), doctype, email)
		with _party_relink_lock(key) as locked:
			if locked:
				# un autre worker a pu poser le lien pendant l'attente du verrou
				contact.reload()
				if _party_relink_valid_link(contact, doctype):
					return True
			party = _party_relink_resolve(doctype, email) or _party_relink_create(doctype, email)
			if not party:
				return False
			return _party_relink_apply(contact, doctype, party)
	except Exception:
		# un lien secondaire ne doit jamais faire echouer une connexion
		frappe.log_error(
			title="GATE-PARTY-RELINK: relink Contact/parti echoue",
			message=frappe.get_traceback(),
		)
		return bool(party)
