'''	Access to the administrative credential routes, and refusal of the credentials of inactive users:
	an API token, a signed URL, a signed body, a session and the Authorization header on the API, a swept
	set of API routes with an API token, and an API token in Orthanc authorization decisions, cached or
	not. The web application's server credential and static assets keep their own authorization paths.
'''
import base64, json
from unittest import mock

from django.contrib.auth.models import AnonymousUser, Group, User
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from gateway import urls as gateway_urls
from guru import auth as guru_auth
from orthancapi import apisettings as orthanc_api
from secure.helpers import api_request, server_encrypt_data

from ..admin.auth import SonadorApiAccess, SonadorApiAccessToken
from ..auth import urls as auth_urls
from ..auth.helpers import bearertoken_api_request_authentication
from ..auth.forms.integrations import IntegrationAuthorizationForm
from ..auth.models.auth import PacsImagingServerGroupAuthorization
from ..auth.views.cred import SonadorAdminUserTokenManagementView
from ..auth.views.service.orthanc_auth import OrthancServiceAuthorizationView, advance_auth_response_generation
from ..models import PacsImagingServer
from ..urls import secure as secure_urls


API = '/visionaire/api'
JSON = 'application/json'


def basic(username, secret):
	return 'Basic %s' % base64.b64encode(('%s:%s' % (username, secret)).encode()).decode()


class CredentialTestCase(TestCase):

	def setUp(self):
		self.admin = User.objects.create_superuser('admin', 'admin@example.org', 'pw')
		self.member = User.objects.create_user('member', 'member@example.org', 'pw')
		self.target = User.objects.create_superuser('target', 'target@example.org', 'pw')

		self.tokens = { u: SonadorApiAccessToken.objects.create(user=u) for u in (self.admin, self.member, self.target) }
		self.access = { u: SonadorApiAccess.objects.create(user=u) for u in (self.admin, self.member, self.target) }

	def deactivate(self, user):
		User.objects.filter(pk=user.pk).update(is_active=False)

	def records(self):
		'''	Every credential with its owner and stored fields
		'''
		return (
			sorted((str(t.token), t.user_id, t.description, t.ctime) for t in SonadorApiAccessToken.objects.all()),
			sorted((t.access_id, str(t.secret_key), t.user_id, t.description, t.ctime) for t in SonadorApiAccess.objects.all()))

	def secrets(self, access_ids=True):
		'''	Every credential value of the fixtures; access IDs are identifiers, listed in full to their owner
		'''
		return [str(t.token) for t in self.tokens.values()] + [str(a.secret_key) for a in self.access.values()] \
			+ ([a.access_id for a in self.access.values()] if access_ids else [])

	def assertNothingDisclosed(self, response, context, access_ids=True):
		'''	No credential value appears in the response. Failures name positions, not values.
		'''
		body = response.content.decode()
		self.assertEqual([i for i, value in enumerate(self.secrets(access_ids)) if value in body], [], context)

	def call(self, method, path, user, data=None):
		return self.client.generic(method.upper(), path, json.dumps(data or {}), content_type=JSON,
			headers={ 'api-token': self.tokens[user].token })


class AdministrativeCredentialRouteTests(CredentialTestCase):

	def requests(self, user):
		'''	Every method of the three routes, for the credentials of the provided user
		'''
		token, access = { 'token': self.tokens[user].token }, self.access[user].access_id
		root = '%s/user/%s/cred' % (API, user.pk)

		return [(m, '%s/token/' % root, token) for m in ('GET', 'OPTIONS', 'POST', 'PUT', 'DELETE')] \
			+ [(m, '%s/access/' % root, {}) for m in ('GET', 'OPTIONS', 'POST')] \
			+ [(m, '%s/access/%s/' % (root, access), {}) for m in ('GET', 'PATCH', 'PUT', 'DELETE')]

	def assertRefused(self, send, subject, status=403):
		for method, path, data in self.requests(subject):
			before = self.records()
			response = send(method, path, data)
			self.assertEqual(response.status_code, status, (method, path))
			self.assertNothingDisclosed(response, (method, path))
			self.assertEqual(self.records(), before, (method, path))

	def assertTokenRefused(self, caller, subject):
		self.assertRefused(lambda method, path, data: self.call(method, path, caller, data), subject)

	def session(self, method, path, data):
		return self.client.generic(method, path, json.dumps(data), content_type=JSON)

	def test_an_ordinary_user_is_refused_for_another_account(self):
		self.assertTokenRefused(self.member, self.target)

	def test_an_ordinary_user_is_refused_for_their_own_account(self):
		self.assertTokenRefused(self.member, self.member)

	def test_an_ordinary_user_with_a_session_is_refused(self):
		self.client.force_login(self.member)
		self.assertRefused(self.session, self.target)
		self.assertRefused(self.session, self.member)

	def test_staff_are_refused(self):
		User.objects.filter(pk=self.member.pk).update(is_staff=True)
		self.assertTokenRefused(self.member, self.target)

	def test_an_inactive_administrator_is_refused(self):
		self.deactivate(self.admin)
		self.assertTokenRefused(self.admin, self.target)

	def test_an_anonymous_request_is_refused(self):
		self.assertRefused(self.session, self.target, status=401)

	def test_an_active_administrator_issues_lists_and_revokes_credentials(self):
		for kind, model, key in (('token', SonadorApiAccessToken, 'token'), ('access', SonadorApiAccess, 'access_id')):
			path = '%s/user/%s/cred/%s/' % (API, self.member.pk, kind)

			self.assertEqual(self.call('POST', path, self.admin, { 'description': 'issued' }).status_code, 200, kind)
			issued = model.objects.get(description='issued')
			self.assertEqual(issued.user, self.member)

			# The listing shows the issued record as the API represents it, and nothing of another account
			listing = self.call('GET', path, self.admin)
			self.assertEqual(listing.status_code, 200, kind)
			entries = listing.json()
			self.assertEqual({ e['user']['id'] for e in entries }, { self.member.pk }, kind)
			shown = [e for e in entries if e.get('description') == 'issued']
			self.assertEqual(len(shown), 1, kind)
			if kind == 'token':
				head, tail = shown[0]['token'].split('-...-')
				self.assertTrue(issued.token.startswith(head) and issued.token.endswith(tail), kind)
			else:
				self.assertEqual(shown[0]['access_id'], issued.access_id)
			self.assertNothingDisclosed(listing, kind, access_ids=False)
			self.assertNotIn(self.access[self.admin].access_id, listing.content.decode(), kind)

			if kind == 'token':
				response = self.call('DELETE', path, self.admin, { 'token': issued.token })
			else:
				response = self.call('DELETE', '%s%s/' % (path, issued.access_id), self.admin)
			self.assertEqual(response.status_code, 200, kind)
			self.assertFalse(model.objects.filter(pk=getattr(issued, key)).exists())

	def test_users_still_manage_their_own_credentials(self):
		response = self.call('POST', '/auth/api/cred/token/', self.member, { 'description': 'own' })

		self.assertEqual(response.status_code, 200)
		self.assertEqual(SonadorApiAccessToken.objects.get(description='own').user, self.member)

	def test_the_view_refuses_callers_without_relying_on_the_route(self):
		view = SonadorAdminUserTokenManagementView.as_view(model=SonadorApiAccessToken)
		self.admin.is_active = False

		for user in (AnonymousUser(), self.member, self.admin):
			request = RequestFactory().get('/')
			request.user = user
			with self.assertRaises(PermissionDenied):
				view(request, userid=self.target.pk)


class InactiveUserCredentialTests(CredentialTestCase):
	'''	Each type of credential is accepted while its user is active and refused once the user is not
	'''
	path = '%s/user' % API

	def signed_url(self):
		access = self.access[self.admin]
		return self.client.get(guru_auth.create_signed_url(access.access_id, str(access.secret_key), self.path, url_safe=':,'))

	def signed_body(self):
		# The permission is what is under test, so the view behind it is not run
		access = self.access[self.admin]
		body = guru_auth.create_signature(access.access_id, str(access.secret_key), { 'query': 'x' })
		request = RequestFactory().post('/', json.dumps(body), content_type=JSON)
		request.user = AnonymousUser()
		return api_request(lambda *args: True)(lambda r: HttpResponse())(request)

	def header(self, value):
		return lambda: self.client.get(self.path, headers={ 'authorization': value })

	def assertFollowsActive(self, send):
		self.assertEqual(send().status_code, 200)
		self.deactivate(self.admin)
		self.assertIn(send().status_code, (401, 403))

	def test_api_token(self):
		self.assertFollowsActive(lambda: self.call('GET', self.path, self.admin))

	def test_signed_url(self):
		self.assertFollowsActive(self.signed_url)

	def test_signed_body(self):
		self.assertFollowsActive(self.signed_body)

	def test_api_token_in_the_authorization_header(self):
		self.assertFollowsActive(self.header('api-token %s' % self.tokens[self.admin].token))

	def test_access_id_and_secret_in_the_authorization_header(self):
		access = self.access[self.admin]
		self.assertFollowsActive(self.header(basic(access.access_id, access.secret_key)))

	def test_session(self):
		self.client.force_login(self.admin)
		self.assertFollowsActive(lambda: self.client.get(self.path))

	def test_authorization_form_drops_the_inactive_user(self):
		self.deactivate(self.admin)
		form = IntegrationAuthorizationForm({
			'token_key': 'Authorization', 'token_value': 'api-token %s' % self.tokens[self.admin].token })

		self.assertFalse(form.is_valid())
		self.assertIsNone(form.user)

	def test_the_swept_api_routes_refuse_the_token_of_an_inactive_administrator(self):
		'''	Each pattern of the three route lists, called directly with an API token. This is not every
			combination of route and credential type.
		'''
		self.deactivate(self.admin)
		patterns = secure_urls.urlpatterns_api + auth_urls.urlpatterns_auth_management + gateway_urls.urlpatterns_api
		self.assertGreater(len(patterns), 40)

		answered = set()
		for pattern in patterns:
			names = getattr(pattern.pattern, 'regex').groupindex
			for method in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
				request = RequestFactory().generic(method, '/', '{}', content_type=JSON,
					headers={ 'api-token': self.tokens[self.admin].token })
				request.user = AnonymousUser()
				request.session = self.client.session
				try:
					response = pattern.callback(request, **{ n: str(self.admin.pk) for n in names })
				except PermissionDenied:
					continue
				if response.status_code not in (401, 403):
					answered.add(pattern.name)

		# Browser sign-in routes, which redirect to the login page and take no API credential
		self.assertEqual(answered, { 'data-service-openid-login', 'data-service-openid-login-callback' })


class OrthancDecisionTestCase(CredentialTestCase):

	def setUp(self):
		super().setUp()
		self.server = PacsImagingServer.objects.create(name='credential-server')
		self.group = Group.objects.create(name='credential-readers')
		PacsImagingServerGroupAuthorization.objects.create(server=self.server, group=self.group, resource='*', view=True)
		for user in (self.admin, self.member, self.target):
			user.groups.add(self.group)

	def decide(self, user=None, token=None, uri=None, level='study', api_token=None):
		'''	The authorization plugin, with an active service account, asks about a credential: the API
			token of the user, another credential, or none (a static asset)
		'''
		study = '00000000-11111111-22222222-33333333-44444444'
		data = { 'level': level, 'method': 'get', 'orthanc-id': study, 'dicom-uid': '1.2.3', 'uri': uri or '/studies/%s' % study }
		if user is not None or api_token is not None:
			data.update({ 'token-key': 'api-token', 'token-value': api_token or self.tokens[user].token })
		elif token is not None:
			data.update({ 'token-key': 'Authorization', 'token-value': token })
		return self.client.post(
			reverse('auth-service:service-orthanc', kwargs={ 'serverid': self.server.pk }), json.dumps(data),
			content_type=JSON, headers={ 'authorization': basic('target', self.tokens[self.target].token) })

	def assertGranted(self, response, context=None):
		self.assertEqual(response.status_code, 200, context)
		self.assertIs(response.json()['granted'], True, context)

	def assertRefusedAsInactive(self, response, context=None):
		'''	The credential is rejected by validation, before a decision is made
		'''
		self.assertEqual(response.status_code, 400, context)
		body = json.loads(response.content)
		self.assertIs(body['granted'], False, context)
		self.assertEqual([e['message'] for e in json.loads(body['errors'])['__all__']],
			['The user account for the provided credential is not active'], context)



class OrthancAuthorizationTests(OrthancDecisionTestCase):

	def test_the_token_of_an_inactive_user_is_not_granted(self):
		# Every decision is made afresh here; cached decisions are covered by CachedOrthancAuthorizationTests
		with mock.patch('visionaire.auth.views.service.orthanc_auth.cache') as cache, \
				mock.patch.object(PacsImagingServerGroupAuthorization, 'orthanc_resource_auth', return_value={ 'view': True }):
			cache.get.return_value = None
			for user in (self.admin, self.member):
				self.assertGranted(self.decide(user), user)
				self.deactivate(user)
				self.assertRefusedAsInactive(self.decide(user), user)

	def test_an_inactive_service_account_is_refused(self):
		self.deactivate(self.target)
		self.assertEqual(self.decide(self.member).status_code, 403)

	@mock.patch.object(PacsImagingServerGroupAuthorization, 'orthanc_resource_auth', return_value={ 'view': True })
	def test_an_inactive_user_holds_no_permissions_on_the_server(self, _acl):
		for user in (self.admin, self.member):
			self.assertTrue(self.server.user_has_perm(user, '/studies/x', 'x', 'GET', orthanc_api.ORTHANC_RESOURCE_STUDY)[0])
			user.is_active = False
			self.assertEqual(self.server.user_has_perm(user, '/studies/x', 'x', 'GET', orthanc_api.ORTHANC_RESOURCE_STUDY),
				(False, None))


LOCMEM = { 'default': { 'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'credential-access' } }


@override_settings(CACHE_ENABLED=True, CACHES=LOCMEM)
@mock.patch.object(PacsImagingServerGroupAuthorization, 'orthanc_resource_auth', return_value={ 'view': True })
class CachedOrthancAuthorizationTests(OrthancDecisionTestCase):
	'''	A decision cached while the account was active is not served after the account is deactivated
		or deleted. Saving an account that stays active keeps the cached decisions.
	'''
	def setUp(self):
		from django.core.cache import cache
		cache.clear()
		super().setUp()

	def withdraw(self, user):
		'''	The account leaves the group whose policy grants the decision
		'''
		user.groups.remove(self.group)

	def assertServedFromCache(self, user):
		'''	The decision is granted although the server's policy no longer grants it
		'''
		self.withdraw(user)
		self.assertGranted(self.decide(user), 'cached')

	def test_deactivation_retires_a_cached_grant(self, _acl):
		self.assertGranted(self.decide(self.member))
		self.assertServedFromCache(self.member)

		with self.captureOnCommitCallbacks(execute=True):
			self.member.is_active = False
			self.member.save()
		self.assertRefusedAsInactive(self.decide(self.member))

	def test_deletion_retires_a_cached_grant(self, _acl):
		token = self.tokens[self.member].token
		self.assertGranted(self.decide(self.member))
		self.assertServedFromCache(self.member)

		with self.captureOnCommitCallbacks(execute=True):
			self.member.delete()
		self.assertFalse(SonadorApiAccessToken.objects.filter(token=token).exists())
		response = self.decide(api_token=token)
		self.assertEqual(response.status_code, 400)
		self.assertIs(json.loads(response.content)['granted'], False)

	def test_saving_an_active_account_keeps_cached_grants(self, _acl):
		self.assertGranted(self.decide(self.member))
		with self.captureOnCommitCallbacks(execute=True):
			self.member.first_name = 'Renamed'
			self.member.save()
			self.admin.save()
		self.assertServedFromCache(self.member)

	def test_a_decision_made_while_the_generation_changes_is_not_cached(self, _acl):
		evaluate = OrthancServiceAuthorizationView.get_authorization_response

		def generation_changes_during_evaluation(view, *args, **kwargs):
			decision = evaluate(view, *args, **kwargs)
			advance_auth_response_generation()
			return decision

		with mock.patch.object(OrthancServiceAuthorizationView, 'get_authorization_response',
				generation_changes_during_evaluation):
			self.assertGranted(self.decide(self.member))

		self.withdraw(self.member)
		self.assertIs(json.loads(self.decide(self.member).content)['granted'], False)

	def test_a_decision_made_in_a_stable_generation_is_cached(self, _acl):
		self.assertGranted(self.decide(self.member))
		self.assertServedFromCache(self.member)


class AccountChangeRetirementTests(TransactionTestCase):
	'''	Cached decisions are retired after a deactivation or deletion is written and committed, and not for
		a save that fails, rolls back or leaves the account active.
	'''
	def setUp(self):
		self.user = User.objects.create_user('account', 'account@example.org', 'pw')
		self.observed = []
		retire = mock.patch('visionaire.auth.views.service.orthanc_auth.advance_auth_response_generation',
			side_effect=lambda: self.observed.append(self.stored()))
		retire.start()
		self.addCleanup(retire.stop)

	def stored(self):
		'''	The account's stored active flag, or None once it is deleted
		'''
		return User.objects.filter(pk=self.user.pk).values_list('is_active', flat=True).first()

	def deactivate(self, **kwargs):
		self.user.is_active = False
		self.user.save(**kwargs)

	def test_a_deactivation_under_autocommit_retires_after_the_write(self):
		self.deactivate()
		self.assertEqual(self.observed, [False])

	def test_a_deactivation_in_a_transaction_retires_after_the_commit(self):
		with transaction.atomic():
			with transaction.atomic():
				self.deactivate()
			self.assertEqual(self.observed, [])
		self.assertEqual(self.observed, [False])

	def test_a_rolled_back_deactivation_retires_nothing(self):
		with self.assertRaises(RuntimeError), transaction.atomic():
			self.deactivate()
			raise RuntimeError
		self.assertEqual((self.observed, self.stored()), ([], True))

	def test_a_failed_save_retires_nothing(self):
		self.user.username = None
		with self.assertRaises(IntegrityError):
			self.deactivate()
		self.assertEqual((self.observed, self.stored()), ([], True))

	def test_a_partial_save_without_the_active_flag_retires_nothing(self):
		self.deactivate(update_fields=['first_name'])
		self.assertEqual((self.observed, self.stored()), ([], True))

	def test_a_partial_save_with_the_active_flag_retires(self):
		self.deactivate(update_fields=['is_active'])
		self.assertEqual(self.observed, [False])

	def test_saving_an_active_or_inactive_account_retires_nothing(self):
		self.user.first_name = 'Renamed'
		self.user.save()
		User.objects.filter(pk=self.user.pk).update(is_active=False)
		self.deactivate()
		self.assertEqual(self.observed, [])

	def test_a_deletion_retires_after_the_delete(self):
		self.user.delete()
		self.assertEqual(self.observed, [None])

	def test_a_rolled_back_deletion_retires_nothing(self):
		with self.assertRaises(RuntimeError), transaction.atomic():
			User.objects.get(pk=self.user.pk).delete()
			raise RuntimeError
		self.assertEqual((self.observed, self.stored()), ([], True))


class ServerCredentialTests(OrthancDecisionTestCase):
	'''	The web application's server credential and static assets name no account. The API's
		Authorization header adapter does not pass them on as a user, and the Orthanc decisions made
		for them are unchanged.
	'''
	def server_credential(self):
		from django.conf import settings
		from django.core import signing
		return 'server-token %s' % signing.dumps(server_encrypt_data(settings.SERVER_APITOKEN).decode('utf-8'))

	def test_the_adapter_returns_no_user_for_the_server_credential(self):
		request = RequestFactory().get('/', headers={ 'authorization': self.server_credential() })
		self.assertIsNone(bearertoken_api_request_authentication(request, (), {}))

	def test_the_adapter_returns_the_account_for_an_api_token(self):
		request = RequestFactory().get('/', headers={ 'authorization': 'api-token %s' % self.tokens[self.admin].token })
		self.assertEqual(bearertoken_api_request_authentication(request, (), {}), self.admin)

	def test_the_server_credential_is_refused_on_a_user_route(self):
		for path in (InactiveUserCredentialTests.path, '%s/user/%s/cred/token/' % (API, self.member.pk)):
			response = self.client.get(path, headers={ 'authorization': self.server_credential() })
			self.assertEqual(response.status_code, 401, path)
			self.assertNothingDisclosed(response, path)

	def test_the_server_credential_is_granted_by_orthanc_authorization(self):
		self.assertGranted(self.decide(token=self.server_credential()))

	def test_a_static_asset_is_granted_by_orthanc_authorization(self):
		self.assertGranted(self.decide(uri='/app/explorer.js', level='system'))
