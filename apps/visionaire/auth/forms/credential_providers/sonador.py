'''	Credential provider used for detecting Sonador managed API tokens
	
	1. Session tokens
	2. Standing API tokens
	3. Sonador system token (superduperuser)
'''
import logging
from guru.helpers import gsetting

from wgtauth.apisettings import BASIC_AUTH_TYPE, \
	OAUTH_ACCESS_TOKEN, OAUTH_TOKEN_TYPE, OAUTH_TOKEN_TYPE_BEARER, OAUTH_EXPIRATION, \
	OAUTH_TOKEN_RESPONSE_TYPE, OAUTH_AUTHORIZATION_CODE_RESPONSE_TYPE
from wgtauth import hexsigning
from wgtauth.services.credential_providers.base import ServiceAuthorizationRequest
from wgtauth.services.credential_providers.platform import PlatformCredentialProvider

from ....apisettings import SONADOR_USERNAME
from ... import servertoken
from ....helpers import SESSION_SALT, ACCESS_TOKEN_MAX_AGE, \
	API_ACCESS_SERVER_TOKEN, API_ACCESS_TOKEN_QSPARAM, API_ACCESS_APITOKEN_QSPARAM, \
	API_REFERRER_REFERER_HEADER

logger = logging.getLogger(__name__)


class SonadorCredentialProvider(PlatformCredentialProvider):
	'''	Credential provider used for detecting and working with credentials issued by Sonador
	'''
	system_username = SONADOR_USERNAME
	system_apitoken = gsetting('SERVER_APITOKEN')
	session_salt = SESSION_SALT

	def clean(self):
		'''	The Sonador plugin forwards an `Authorization: server-token <value>` header as the key
			`server-token` and the value. The pair is read as the header it came from.
		'''
		value = self.data.get('token_value') or ''
		if self.data.get('token_key') == API_ACCESS_SERVER_TOKEN and value \
				and API_ACCESS_SERVER_TOKEN not in value and not self.data.get('referrer_token_key'):
			self.data = self.data.copy()
			self.data['token_value'] = '%s %s' % (API_ACCESS_SERVER_TOKEN, value.strip())
		return super().clean()

	def decode_server_token_authdata(self, cleaned_data, tokenvalue_kw='token_value'):
		'''	Decode the web application's server credential. A bound credential (`servertoken`) is
			verified in full and never read as the earlier, unbound form; the form that resolved is
			recorded in `token_payload` for the form that checks the server.
		'''
		svalue = (cleaned_data.get(tokenvalue_kw) or '').replace(API_ACCESS_SERVER_TOKEN, '').strip()
		if servertoken.is_bound(svalue):
			try:
				server = servertoken.decode_bound(svalue, self.system_apitoken)
			except servertoken.InvalidServerToken as err:
				logger.error('%s: bound server credential refused: %s' % (type(self).__name__, err))
				return cleaned_data
			if self.system_username:
				self.user = self.system_username
				self.expires_in = self.auth_expires_in_servertoken
				self.token_payload = {'server_token': servertoken.FORM_BOUND, 'server': server}
			return cleaned_data

		cleaned_data = super().decode_server_token_authdata(cleaned_data, tokenvalue_kw=tokenvalue_kw)
		if getattr(self, 'user', None) == self.system_username and self.system_username:
			self.token_payload = {'server_token': servertoken.FORM_UNBOUND, 'server': None}
		return cleaned_data
