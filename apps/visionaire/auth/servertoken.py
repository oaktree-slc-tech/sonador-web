'''	The web application's server credential, bound to one imaging server (FR-5 of
	oak-tree/medical-imaging/sonador#87; decision in oak-tree/medical-imaging/imaging-development-env#106,
	note 51676).

	Form: `server-token v2.<signed payload>`. The payload is signed with Django's signing (salt of its
	own) and names the version, the imaging server and the deployment's server token, encrypted. The
	`v2.` marker keeps a bound credential from ever being read as the earlier, unbound form: a bound
	credential that does not verify is refused, and is not tried as the earlier form.

	The earlier form, `server-token <signed encrypted token>`, names no server. The authorization
	decision still accepts it, for compatibility; introspection does not.
'''
from django.core import signing

from guru.helpers import gsetting

from secure.helpers import server_encrypt_data, server_decrypt_data

from ..helpers import API_ACCESS_SERVER_TOKEN

BOUND_VERSION = 2
BOUND_MARKER = 'v2.'
BOUND_SALT = 'sonador.visionaire.server-token.v2'

# The form recorded on a credential provider and copied to the form that ran it (`token_payload`)
FORM_BOUND = 'bound'
FORM_UNBOUND = 'unbound'


class InvalidServerToken(ValueError):
	pass


def bound_server_token(server_pk, apitoken=None):
	'''	The value of the `Authorization` header for calls to the imaging server `server_pk`
	'''
	payload = {
		'v': BOUND_VERSION,
		'server': str(server_pk),
		'token': server_encrypt_data(apitoken or gsetting('SERVER_APITOKEN')).decode('utf-8'),
	}
	return '%s %s%s' % (API_ACCESS_SERVER_TOKEN, BOUND_MARKER, signing.dumps(payload, salt=BOUND_SALT))


def is_bound(signed_value):
	'''	`signed_value` is the credential without the `server-token` keyword
	'''
	return (signed_value or '').startswith(BOUND_MARKER)


def decode_bound(signed_value, apitoken):
	'''	The imaging server a bound credential names, once its signature, its version and its encrypted
		token have been verified.

		@returns str: primary key of the imaging server
		@raises InvalidServerToken
	'''
	if not is_bound(signed_value):
		raise InvalidServerToken('not a bound server credential')
	try:
		payload = signing.loads(signed_value[len(BOUND_MARKER):], salt=BOUND_SALT)
	except signing.BadSignature:
		raise InvalidServerToken('bad signature')
	if not isinstance(payload, dict) or payload.get('v') != BOUND_VERSION or not payload.get('server') \
			or not isinstance(payload.get('token'), str):
		raise InvalidServerToken('malformed payload')
	try:
		token = server_decrypt_data(payload['token']).decode('utf-8')
	except Exception:
		raise InvalidServerToken('token does not decrypt')
	if not apitoken or token != apitoken:
		raise InvalidServerToken('token does not match')
	return str(payload['server'])


def server_token_form(form):
	'''	For a form whose credential resolved to the internal user: (FORM_BOUND, server) or
		(FORM_UNBOUND, None); None when the credential was not a server credential
	'''
	payload = getattr(form, 'token_payload', None)
	if isinstance(payload, dict) and payload.get('server_token') in (FORM_BOUND, FORM_UNBOUND):
		return payload['server_token'], payload.get('server')
	return None
