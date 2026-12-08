"""	Administrative routes of an imaging server, and bulk delete (oak-tree/medical-imaging/sonador#87).

	A route under one of the administrative prefixes answers a superuser attached to the server and the
	internal user that stands for the web application, and no one else, whatever a group policy grants.
	Bulk delete needs the Delete permission on the whole server.
"""
from types import SimpleNamespace

from django.contrib.auth.models import Group, User
from django.test import RequestFactory, TestCase, override_settings

from orthancapi import apisettings as orthanc_api

from ..apisettings import SONADOR_PERMS, SONADOR_USERNAME
from ..auth.models.auth import PacsImagingServerGroupAuthorization, PacsImagingServerUserAuthorization
from ..auth.views.service.orthanc_auth import OrthancServiceAuthorizationView
from ..models import PacsImagingServer


# One route of each prefix, as the authorization plugin sends them (level `system`, the full URI)
ADMIN_ROUTES = [
	('GET', '/sonador/deletions'),
	('POST', '/sonador/deletions/0b1e2c3d-0000-4000-8000-000000000001/cancel'),
	('GET', '/sonador/deletion-submissions/0b1e2c3d-0000-4000-8000-000000000002'),
	('PUT', '/sonador/configuration/DeferredDelete.TakeoverHoldReleaseSeconds'),
	('GET', '/sonador/storage'),
	('POST', '/sonador/storage/reconcile'),
	('GET', '/s3/deferred-delete/status'),
	('POST', '/s3/deferred-delete/pacing/holders/clear'),
	('GET', '/sonador/deletions?state=accepted'),
]
SYSTEM = orthanc_api.ORTHANC_SYSTEM
BULK = orthanc_api.ORTHANC_TOOLS_BULK_DELETE


class AdminRouteTests(TestCase):

	def setUp(self):
		self.server = PacsImagingServer.objects.create(name='imaging')
		self.other = PacsImagingServer.objects.create(name='other')

		def group(name, server, resource='*', **perms):
			g = Group.objects.create(name=name)
			PacsImagingServerGroupAuthorization.objects.create(server=server, group=g, resource=resource, **perms)
			return g

		admins = group('admins', self.server)
		everything = group('everything', self.server, **{p: True for p in SONADOR_PERMS})
		deleters = group('deleters', self.server, remove=True, view=True, query=True)
		scoped = group('scoped', self.server, resource='/studies/67110e78-66f6fcca-6b3b9eaf-aa98fa62-0dd3a6e6',
			remove=True, view=True)
		elsewhere = group('elsewhere', self.other, remove=True, view=True)

		self.su_attached = User.objects.create_superuser('su-attached', 'a@example.org', 'pw')
		self.su_attached.groups.add(admins)
		self.su_unattached = User.objects.create_superuser('su-unattached', 'b@example.org', 'pw')
		self.staff = User.objects.create_user('staff', 'c@example.org', is_staff=True)
		PacsImagingServerUserAuthorization.objects.create(server=self.server, user=self.staff)
		self.member = User.objects.create_user('member-everything', 'd@example.org')
		self.member.groups.add(everything)
		self.deleter = User.objects.create_user('deleter', 'e@example.org')
		self.deleter.groups.add(deleters)
		self.scoped = User.objects.create_user('scoped', 'f@example.org')
		self.scoped.groups.add(scoped)
		self.elsewhere = User.objects.create_user('elsewhere', 'g@example.org')
		self.elsewhere.groups.add(elsewhere)

	def decide(self, user, method, uri):
		return self.server.user_has_perm(user, uri, None, method.lower(), SYSTEM)

	def test_the_prefixes(self):
		for _, uri in ADMIN_ROUTES:
			self.assertTrue(orthanc_api.is_admin_route(uri), uri)
		for uri in ('/sonador/deletionsx', '/s3x/status', '/sonador', '/studies/x', '', None, '/tools/bulk-delete'):
			self.assertFalse(orthanc_api.is_admin_route(uri), uri)

	def test_only_an_attached_superuser_is_granted(self):
		for method, uri in ADMIN_ROUTES:
			self.assertEqual(self.decide(self.su_attached, method, uri), (True, None), uri)
			for user in (self.su_unattached, self.staff, self.member, self.deleter, self.scoped, self.elsewhere):
				self.assertEqual(self.decide(user, method, uri), (False, None), '%s %s' % (user, uri))

	def test_a_wildcard_policy_with_every_permission_does_not_grant_an_admin_route(self):
		self.assertTrue(all(self.server.server_perms(self.member)[p] for p in SONADOR_PERMS))
		for method, uri in ADMIN_ROUTES:
			self.assertFalse(self.decide(self.member, method, uri)[0], uri)

	def test_bulk_delete_needs_the_delete_permission_on_the_whole_server(self):
		self.assertEqual(self.decide(self.su_attached, 'POST', BULK), (True, None))
		# Granted for the duration of the policy that gives the permission (15 s by default)
		self.assertEqual(self.decide(self.member, 'POST', BULK), (True, 15))
		self.assertEqual(self.decide(self.deleter, 'POST', BULK), (True, 15))
		# A grant on one resource, a policy on another server, staff and an unattached superuser are not enough
		for user in (self.scoped, self.elsewhere, self.staff, self.su_unattached):
			self.assertEqual(self.decide(user, 'POST', BULK), (False, None), user)

	def test_an_existing_route_is_decided_as_before(self):
		study = '67110e78-66f6fcca-6b3b9eaf-aa98fa62-0dd3a6e6'
		self.assertEqual(self.server.user_has_perm(self.su_attached, '/studies/%s' % study, study, 'delete',
			orthanc_api.ORTHANC_RESOURCE_STUDY), (True, None))
		self.assertEqual(self.server.user_has_perm(self.su_unattached, '/studies/%s' % study, study, 'get',
			orthanc_api.ORTHANC_RESOURCE_STUDY), (False, None))


@override_settings(CACHE_ENABLED=False)
class DecisionViewTests(TestCase):
	'''	The view in front of the model: the internal user, an unresolved user, and the response cache key
	'''
	def setUp(self):
		self.server = PacsImagingServer.objects.create(name='imaging')

	def view(self, user, uri, valid=True, token='api-token-value'):
		v = OrthancServiceAuthorizationView()
		v.request = RequestFactory().post('/visionaire/api/pacs/%s/auth/orthanc' % self.server.pk)
		data = {'token_key': 'Authorization', 'token_value': token, 'level': SYSTEM, 'method': 'get', 'uri': uri}
		v.form = SimpleNamespace(is_valid=lambda: valid, cleaned_data=data if valid else {}, data=data,
			user=user, server=self.server, expires_in=60)
		return v

	def test_the_internal_user_is_granted_every_admin_route(self):
		for _, uri in ADMIN_ROUTES:
			self.assertTrue(self.view(SONADOR_USERNAME, uri).get_authorization_response({})['granted'], uri)

	def test_a_request_whose_user_is_not_resolved_is_refused(self):
		for _, uri in ADMIN_ROUTES:
			self.assertFalse(self.view(None, uri).get_authorization_response({})['granted'], uri)
			self.assertFalse(self.view(None, uri, valid=False).get_authorization_response({})['granted'], uri)

	def test_the_cache_key_differs_per_caller(self):
		uri = '/sonador/deletions'
		a = self.view(None, uri, token='token-of-a')
		b = self.view(None, uri, token='token-of-b')
		key_a = a.cache_auth_response_key(form_data=a.form.data)
		self.assertEqual(key_a, a.cache_auth_response_key(form_data=a.form.data))
		self.assertNotEqual(key_a, b.cache_auth_response_key(form_data=b.form.data))


class ServerCredentialTests(TestCase):
	'''	FR-5: the web application's server credential, bound to one imaging server
	'''
	def setUp(self):
		from django.conf import settings
		self.apitoken = getattr(settings, 'SERVER_APITOKEN', None)
		self.server = PacsImagingServer.objects.create(name='imaging')
		self.other = PacsImagingServer.objects.create(name='other')

	def legacy(self):
		from django.core import signing
		from secure.helpers import server_encrypt_data
		return 'server-token %s' % signing.dumps(server_encrypt_data(self.apitoken).decode('utf-8'))

	def bound(self, server_pk, **change):
		from django.core import signing
		from secure.helpers import server_encrypt_data
		from ..auth import servertoken
		payload = {'v': 2, 'server': str(server_pk), 'token': server_encrypt_data(self.apitoken).decode('utf-8')}
		payload.update(change)
		return 'server-token v2.%s' % signing.dumps(payload, salt=servertoken.BOUND_SALT)

	def tampered(self):
		value = self.server.sonador_auth['Authorization']
		return value[:-3] + ('AAA' if not value.endswith('AAA') else 'BBB')

	def decision(self, token, server=None):
		from ..auth.forms.orthanc import OrthancServiceAuthorizationForm
		form = OrthancServiceAuthorizationForm(data={'token_key': 'Authorization', 'token_value': token,
			'level': SYSTEM, 'method': 'get', 'uri': '/sonador/deletions'}, server=server or self.server)
		return form.is_valid() and form.user == SONADOR_USERNAME

	def introspection_form(self, token, server=None):
		from ..auth.forms.orthanc import ImagingServerIntegrationAuthorizationForm
		form = ImagingServerIntegrationAuthorizationForm(data={'token_key': 'Authorization', 'token_value': token},
			server=server or self.server)
		return form.is_valid() and form.user == SONADOR_USERNAME

	def introspect(self, token, server=None):
		import json
		from ..auth.views.service.orthanc import PacsImagingServerAuthUserProfileView
		server = server or self.server
		request = RequestFactory().post('/visionaire/api/pacs/%s/user/introspect/profile' % server.pk,
			data=json.dumps({'token_key': 'Authorization', 'token_value': token}), content_type='application/json')
		response = PacsImagingServerAuthUserProfileView.as_view(cache_validation=False)(request, serverid=server.pk)
		return response.status_code, (json.loads(response.content) if response.content else {})

	def test_the_generated_credential_is_bound_to_its_server(self):
		value = self.server.sonador_auth['Authorization']
		self.assertTrue(value.startswith('server-token v2.'))
		self.assertNotEqual(value, self.other.sonador_auth['Authorization'])

	def test_the_decision_accepts_a_credential_bound_to_this_server_and_refuses_another(self):
		self.assertTrue(self.decision(self.server.sonador_auth['Authorization']))
		self.assertFalse(self.decision(self.other.sonador_auth['Authorization']))
		self.assertFalse(self.decision(self.bound('does-not-exist')))

	def test_the_decision_still_accepts_the_unbound_form(self):
		self.assertTrue(self.decision(self.legacy()))

	def test_introspection_accepts_only_a_credential_bound_to_this_server(self):
		self.assertTrue(self.introspection_form(self.server.sonador_auth['Authorization']))
		self.assertFalse(self.introspection_form(self.other.sonador_auth['Authorization']))
		self.assertFalse(self.introspection_form(self.bound('does-not-exist')))
		self.assertFalse(self.introspection_form(self.legacy()))

	def test_an_invalid_bound_credential_is_refused_everywhere_and_never_read_as_the_unbound_form(self):
		from secure.helpers import server_encrypt_data
		invalid = [
			self.tampered(),
			self.bound(self.server.pk, v=3),
			self.bound(self.server.pk, server=''),
			self.bound(self.server.pk, token='not-encrypted'),
			self.bound(self.server.pk, token=server_encrypt_data('another-token').decode('utf-8')),
			'server-token v2.' + self.legacy().split(' ', 1)[1],
		]
		for token in invalid:
			self.assertFalse(self.decision(token), token[:40])
			self.assertFalse(self.introspection_form(token), token[:40])

	def test_introspection_answers_the_web_application_as_the_internal_superuser(self):
		status, body = self.introspect(self.server.sonador_auth['Authorization'])
		self.assertEqual(status, 200)
		self.assertEqual(body['user']['username'], SONADOR_USERNAME)
		self.assertTrue(body['user']['is_superuser'])
		self.assertEqual(str(body['server']), str(self.server.pk))
		for token in (self.other.sonador_auth['Authorization'], self.legacy(), self.tampered()):
			status, body = self.introspect(token)
			self.assertFalse((body.get('user') or {}).get('is_superuser'), token[:40])
			self.assertNotEqual((body.get('user') or {}).get('username'), SONADOR_USERNAME)

	def test_introspection_reads_the_credential_as_the_plugin_forwards_it(self):
		'''	The plugin splits `Authorization: server-token <value>` into the key and the value
		'''
		import json
		from ..auth.views.service.orthanc import PacsImagingServerAuthUserProfileView
		def introspect(token, server=self.server):
			key, value = token.split(' ', 1)
			request = RequestFactory().post('/visionaire/api/pacs/%s/user/introspect/profile' % server.pk,
				data=json.dumps({'token_key': key, 'token_value': value}), content_type='application/json')
			response = PacsImagingServerAuthUserProfileView.as_view(cache_validation=False)(request, serverid=server.pk)
			return response.status_code, (json.loads(response.content) if response.content else {})

		status, body = introspect(self.server.sonador_auth['Authorization'])
		self.assertEqual(status, 200)
		self.assertEqual(body['user']['username'], SONADOR_USERNAME)
		self.assertTrue(body['user']['is_superuser'])
		for token in (self.other.sonador_auth['Authorization'], self.legacy(), self.tampered()):
			status, body = introspect(token)
			self.assertNotEqual((body.get('user') or {}).get('username'), SONADOR_USERNAME, token[:40])

	def test_the_web_applications_job_and_configuration_calls_are_granted_on_its_server_only(self):
		from ..auth.forms.orthanc import OrthancServiceAuthorizationForm
		for method, uri in (('GET', '/sonador/deletions'), ('PUT', '/sonador/configuration/DeferredDelete.TakeoverHoldReleaseSeconds'),
				('POST', '/sonador/deletions/0b1e2c3d-0000-4000-8000-000000000001/cancel')):
			for token, expected in ((self.server.sonador_auth['Authorization'], True), (self.other.sonador_auth['Authorization'], False)):
				view = OrthancServiceAuthorizationView()
				view.request = RequestFactory().post('/')
				view.form = OrthancServiceAuthorizationForm(data={'token_key': 'Authorization', 'token_value': token,
					'level': SYSTEM, 'method': method.lower(), 'uri': uri}, server=self.server)
				view.form.is_valid()
				self.assertEqual(bool(view.get_authorization_response({}).get('granted')), expected, (uri, expected))


class BulkGrantDurationTests(TestCase):
	'''	A bulk-delete grant lasts as long as the shortest policy that gives it
	'''
	def setUp(self):
		self.server = PacsImagingServer.objects.create(name='imaging')
		self.user = User.objects.create_user('deleter', 'e@example.org')
		self.long = Group.objects.create(name='long')
		self.short = Group.objects.create(name='short')
		self.long_policy = PacsImagingServerGroupAuthorization.objects.create(server=self.server, group=self.long,
			resource='*', remove=True, duration=300)
		self.short_policy = PacsImagingServerGroupAuthorization.objects.create(server=self.server, group=self.short,
			resource='*', remove=True, duration=15)
		self.user.groups.add(self.long)

	def respond(self, expires_in=3600):
		view = OrthancServiceAuthorizationView()
		view.request = RequestFactory().post('/')
		data = {'token_key': 'Authorization', 'token_value': 't', 'level': SYSTEM, 'method': 'post', 'uri': BULK}
		view.form = SimpleNamespace(is_valid=lambda: True, cleaned_data=data, data=data, user=self.user,
			server=self.server, expires_in=expires_in)
		return view.get_authorization_response({})

	def test_the_response_validity_is_the_policy_duration_not_the_credential_lifetime(self):
		r = self.respond()
		self.assertTrue(r['granted'])
		self.assertEqual(r['validity'], 300)
		self.user.groups.add(self.short)
		self.assertEqual(self.respond()['validity'], 15)

	def test_a_policy_without_server_wide_remove_does_not_count(self):
		other = Group.objects.create(name='scoped')
		PacsImagingServerGroupAuthorization.objects.create(server=self.server, group=other,
			resource='/studies/x', remove=True, duration=5)
		self.user.groups.add(other)
		self.assertEqual(self.respond()['validity'], 300)

	def test_after_revocation_the_next_decision_is_refused(self):
		r = self.respond()
		self.assertEqual(r['validity'], 300)
		self.long_policy.remove = False
		self.long_policy.save()
		r = self.respond()
		self.assertFalse(r['granted'])


@override_settings(CACHE_ENABLED=True, CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
	'LOCATION': 'admin-route-authorization'}})
class CachedDecisionTests(TestCase):
	'''	A cached decision is bound to the imaging server it was made for: through the actual endpoint,
		a grant cached on one server never answers a request to another, and a repeat on the same server
		is answered from the cache
	'''
	def setUp(self):
		from django.core.cache import cache
		from secure.models import ApiAccessToken
		cache.clear()
		self.a = PacsImagingServer.objects.create(name='server-a')
		self.b = PacsImagingServer.objects.create(name='server-b')
		deleters = Group.objects.create(name='deleters-on-a')
		PacsImagingServerGroupAuthorization.objects.create(server=self.a, group=deleters, resource='*', remove=True, duration=60)
		PacsImagingServerGroupAuthorization.objects.create(server=self.b, group=Group.objects.create(name='viewers-on-b'),
			resource='*', view=True)
		self.deleter = User.objects.create_user('deleter-a', 'h@example.org')
		self.deleter.groups.add(deleters)
		self.deleter_token = ApiAccessToken.objects.create(user=self.deleter)
		self.plugin = User.objects.create_user('plugin-account', 'p@example.org', is_superuser=True, is_staff=True)
		self.plugin_token = ApiAccessToken.objects.create(user=self.plugin)

	def authorize(self, server, token_key, token_value, uri, method):
		import base64, json
		from unittest import mock
		from django.urls import reverse
		credentials = base64.b64encode(('%s:%s' % (self.plugin.username, self.plugin_token.token)).encode()).decode()
		decisions = []
		original = OrthancServiceAuthorizationView.get_authorization_response
		def counted(view, adata, *args, **kwargs):
			decisions.append(uri)
			return original(view, adata, *args, **kwargs)
		with mock.patch.object(OrthancServiceAuthorizationView, 'get_authorization_response', counted):
			response = self.client.post(reverse('auth-service:service-orthanc', args=(server.pk,)),
				json.dumps({'token-key': token_key, 'token-value': token_value, 'uri': uri, 'method': method, 'level': SYSTEM}),
				content_type='application/json', HTTP_AUTHORIZATION='Basic %s' % credentials)
		body = json.loads(response.content) if response.content else {}
		return bool(body.get('granted')), len(decisions)

	def test_a_grant_for_the_web_application_on_one_server_does_not_answer_another(self):
		token = self.a.sonador_auth['Authorization']
		self.assertEqual(self.authorize(self.a, 'Authorization', token, '/sonador/deletions', 'get'), (True, 1))
		# The same server, the same request: answered from the cache, with no decision made
		self.assertEqual(self.authorize(self.a, 'Authorization', token, '/sonador/deletions', 'get'), (True, 0))
		# Another server: a decision is made, and the credential bound to server A is refused there
		self.assertEqual(self.authorize(self.b, 'Authorization', token, '/sonador/deletions', 'get'), (False, 1))

	def test_a_bulk_grant_from_a_policy_on_one_server_does_not_answer_another(self):
		token = self.deleter_token.token
		self.assertEqual(self.authorize(self.a, 'api-token', token, BULK, 'post'), (True, 1))
		self.assertEqual(self.authorize(self.a, 'api-token', token, BULK, 'post'), (True, 0))
		self.assertEqual(self.authorize(self.b, 'api-token', token, BULK, 'post'), (False, 1))

	def test_the_cache_key_names_the_server(self):
		v = OrthancServiceAuthorizationView()
		v.request = RequestFactory().post('/')
		data = {'token_key': 'Authorization', 'token_value': 't', 'level': SYSTEM, 'method': 'get', 'uri': '/sonador/deletions'}
		v.form = SimpleNamespace(server=self.a)
		key_a = v.cache_auth_response_key(form_data=data)
		v.form = SimpleNamespace(server=self.b)
		self.assertNotEqual(key_a, v.cache_auth_response_key(form_data=data))
