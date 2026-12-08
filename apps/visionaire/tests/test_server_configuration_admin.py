'''	Server configuration on the imaging server admin page (oak-tree/medical-imaging/sonador#86).

	The imaging servers are replaced by a fake at the HTTP layer under `microservices.control`, so the
	requests go through the same URL building, headers and error handling as in production. The fake
	answers as the Sonador plugin's `/sonador/configuration` routes do, and refuses any request whose
	credential is not the web application's credential bound to that server.
'''
import ast, json, os
from unittest import mock
from urllib.parse import urlparse

import requests

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission, User
from django.templatetags.static import static
from django.test import TestCase, override_settings
from django.urls import reverse

from guru.errors import OperationError
from guru.helpers import gsetting

from microservices.helpers import request_error_envelope

from orthancapi.errors import orthanc_request_error

from ..admin.serverconfig import TAKEOVER_HOLD_RELEASE_SECONDS as KEY, ImagingServerSetting
from ..auth.models.auth import PacsImagingServerUserAuthorization
from ..auth.servertoken import bound_server_token, decode_bound, InvalidServerToken
from ..models import PacsImagingServer
from ..remotesettings import RemoteSetting, RemoteSettingError

ROOT = '/sonador/configuration'


class FakeResponse(object):
	def __init__(self, status_code, body):
		self.status_code = status_code
		self.ok = status_code < 400
		self.content = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')

	def json(self, **kwargs):
		return json.loads(self.content.decode('utf-8'), **kwargs)


class FakeOrthanc(object):
	'''	The configuration routes of several imaging servers, one per control host
	'''
	def __init__(self):
		self.servers, self.calls, self.unreachable = {}, [], set()
		# Methods whose connection fails before the server acts, or after it has committed the change
		self.dropped, self.lost, self.server_errors, self.unexpected = set(), set(), set(), set()
		# Methods that time out waiting for the answer, are answered by a gateway in front of the
		# server, or are refused in the given format
		self.timeouts, self.gateway_errors, self.refusals = set(), set(), {}

	def add(self, server, minimum=10, enforced_minimum=None):
		self.servers[server.hostname] = {'pk': str(server.pk), 'row': None, 'minimum': minimum,
			'enforced': enforced_minimum if enforced_minimum is not None else minimum}

	def describe(self, s):
		row = s['row']
		return {'Key': KEY, 'Value': row if row is not None else 60, 'Default': 60,
			'Minimum': s['minimum'], 'Maximum': None, 'IsSet': row is not None,
			'UpdatedAt': '2026-12-02T12:00:00+00:00' if row is not None else None,
			'UpdatedBy': 'sonador' if row is not None else None}

	def request(self, method, url, **kwargs):
		self.calls.append((method, url))
		parsed = urlparse(url)
		if parsed.hostname in self.unreachable:
			raise requests.exceptions.ConnectionError('unreachable')
		s = self.servers.get(parsed.hostname)
		if s is None:
			raise requests.exceptions.ConnectionError('no such host')
		try:
			named = decode_bound((kwargs.get('headers') or {}).get('Authorization', '').split(' ', 1)[-1],
				gsetting('SERVER_APITOKEN'))
		except InvalidServerToken:
			named = None
		if named != s['pk']:
			return FakeResponse(403, {'Message': 'Forbidden', 'Reason': 'forbidden'})
		if method in self.timeouts:
			raise requests.exceptions.ReadTimeout('no answer in time')
		if method in self.gateway_errors:
			return FakeResponse(502, b'<html><body>Bad Gateway</body></html>')
		if method in self.refusals:
			return FakeResponse(409, self.refusals[method])
		if parsed.path == ROOT and method == 'GET' and method in self.unexpected:
			return FakeResponse(200, {'Key': KEY})
		if parsed.path == ROOT and method == 'GET':
			return FakeResponse(200, [self.describe(s)])
		if method in self.dropped:
			raise requests.exceptions.ConnectionError('connection lost before an answer')
		if method in self.server_errors:
			return FakeResponse(500, {'Message': 'Internal error', 'Reason': 'error'})
		if parsed.path != ROOT + '/' + KEY:
			return FakeResponse(404, {'Message': 'Configuration key is not declared.', 'Reason': 'unknown-key'})
		if method == 'PUT':
			value = (kwargs.get('json') or {}).get('Value')
			if isinstance(value, bool) or not isinstance(value, int) or value < s['enforced']:
				return FakeResponse(400, {'Message': '%s is out of range: at least %s.' % (KEY, s['enforced']),
					'Reason': 'invalid-value'})
			s['row'] = value
		elif method == 'DELETE':
			s['row'] = None
		if method in self.lost:
			raise requests.exceptions.ConnectionError('connection lost after the change was committed')
		if method in self.unexpected:
			return FakeResponse(200, {'Key': 'DeferredDelete.Other', 'Value': 1})
		return FakeResponse(200, self.describe(s))

	def get(self, url, **kwargs):
		return self.request('GET', url, **kwargs)

	def put(self, url, **kwargs):
		return self.request('PUT', url, **kwargs)

	def delete(self, url, **kwargs):
		return self.request('DELETE', url, **kwargs)

	def value(self, server):
		return self.servers[server.hostname]['row']


@override_settings(SERVER_APITOKEN='test-server-token')
class ServerConfigurationAdminTests(TestCase):

	def setUp(self):
		self.a = PacsImagingServer.objects.create(name='imaging-a', hostname='orthanc-a', port=8042, scheme='http')
		self.b = PacsImagingServer.objects.create(name='imaging-b', hostname='orthanc-b', port=8042, scheme='http')
		self.orthanc = FakeOrthanc()
		self.orthanc.add(self.a)
		self.orthanc.add(self.b)
		patcher = mock.patch('microservices.control.raw.requests', self.orthanc)
		patcher.start()
		self.addCleanup(patcher.stop)

		self.admin_a = User.objects.create_superuser('admin-a', 'a@example.org', 'pw')
		PacsImagingServerUserAuthorization.objects.create(server=self.a, user=self.admin_a)
		self.admin_both = User.objects.create_superuser('admin-both', 'b@example.org', 'pw')
		for server in (self.a, self.b):
			PacsImagingServerUserAuthorization.objects.create(server=server, user=self.admin_both)
		self.su_unattached = User.objects.create_superuser('su-unattached', 'c@example.org', 'pw')
		self.staff = User.objects.create_user('staff', 'd@example.org', 'pw', is_staff=True)
		self.staff.user_permissions.add(*Permission.objects.filter(
			codename__in=('view_pacsimagingserver', 'change_pacsimagingserver')))
		PacsImagingServerUserAuthorization.objects.create(server=self.a, user=self.staff)

	def url(self, server):
		return reverse('admin:visionaire_pacsimagingserver_configuration', args=(server.pk,))

	def change_url(self, server):
		return reverse('admin:visionaire_pacsimagingserver_change', args=(server.pk,))

	def post(self, target, value, key=KEY, **extra):
		data = {'settings-TOTAL_FORMS': '1', 'settings-INITIAL_FORMS': '1', 'settings-MIN_NUM_FORMS': '0',
			'settings-MAX_NUM_FORMS': '1000', 'settings-0-Key': key, 'settings-0-Value': value}
		data.update(extra)
		return self.client.post(self.url(target), data)

	# An attached superuser

	def test_the_page_shows_the_value_its_default_and_limits(self):
		self.client.force_login(self.admin_a)
		response = self.client.get(self.url(self.a))
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, '>Deferred Deletion Lock Timeout:</label>')
		self.assertContains(response, 'Time the imaging server keeps uploads blocked for a resource after another '
			'worker takes over its deletion.')
		self.assertContains(response, 'name="settings-0-Value" value="60"')
		self.assertContains(response, 'Default: 60 seconds (must be at least 10 seconds).')
		self.assertNotContains(response, 'Last read from the server')
		self.assertContains(response, 'placeholder="Default: 60"')
		self.assertEqual(self.orthanc.calls, [('GET', 'http://orthanc-a:8042/sonador/configuration')])

	def test_the_page_uses_the_admin_layout(self):
		self.client.force_login(self.admin_a)
		response = self.client.get(self.url(self.a))
		self.assertContains(response, '<title>Advanced configuration: imaging-a |')
		self.assertContains(response, '<h1>Advanced configuration: imaging-a</h1>', html=True)
		self.assertContains(response, '&rsaquo; Advanced\n</div>')
		# The aligned fieldset layout (label column, row padding, help text indent) comes from forms.css
		self.assertContains(response, '<link rel="stylesheet" href="%s">' % static('admin/css/forms.css'), html=True)
		self.assertContains(response, '<h2 id="settings-section-1-heading" class="fieldset-heading">File Deletion</h2>', html=True)
		self.assertContains(response, 'aria-describedby="id_settings-0-Value_helptext"')
		self.assertContains(response, '<div class="submit-row"><input type="submit" value="Save" class="default" '
			'name="_save"></div>', html=True)
		self.assertNotContains(response, 'kept by the Sonador plugin')
		self.assertNotContains(response, 'Leave a value empty')
		self.assertNotContains(response, 'Back to the imaging server')
		self.assertNotContains(response, '>Server configuration<')

	def test_setting_a_value_saves_it_on_the_server(self):
		self.client.force_login(self.admin_a)
		response = self.post(self.a, '7200')
		self.assertRedirects(response, self.url(self.a), fetch_redirect_response=False)
		self.assertEqual(self.orthanc.value(self.a), 7200)
		self.assertIn(('PUT', 'http://orthanc-a:8042/sonador/configuration/' + KEY), self.orthanc.calls)
		self.assertTrue(LogEntry.objects.filter(object_id=str(self.a.pk), change_message__contains='set to 7200').exists())
		response = self.client.get(self.url(self.a))
		self.assertContains(response, 'value="7200"')

	def test_submitting_the_shown_default_sends_nothing(self):
		self.client.force_login(self.admin_a)
		self.post(self.a, '60')
		self.assertEqual([c for c in self.orthanc.calls if c[0] != 'GET'], [])
		self.assertIsNone(self.orthanc.value(self.a))

	def test_an_unchanged_value_sends_nothing(self):
		self.orthanc.servers['orthanc-a']['row'] = 7200
		self.client.force_login(self.admin_a)
		self.post(self.a, '7200')
		self.assertEqual([c for c in self.orthanc.calls if c[0] != 'GET'], [])

	def test_a_value_below_the_limit_is_refused_by_the_form(self):
		self.client.force_login(self.admin_a)
		response = self.post(self.a, '5')
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'greater than or equal to 10')
		self.assertEqual([c for c in self.orthanc.calls if c[0] != 'GET'], [])
		self.assertIsNone(self.orthanc.value(self.a))

	def test_a_value_the_server_refuses_shows_the_servers_message(self):
		self.orthanc.add(self.a, minimum=None, enforced_minimum=10)
		self.client.force_login(self.admin_a)
		response = self.post(self.a, '5')
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, KEY + ' is out of range: at least 10.')
		self.assertContains(response, 'was not saved')
		self.assertNotContains(response, 'could not be confirmed')
		self.assertNotContains(response, 'set to 60')
		self.assertIsNone(self.orthanc.value(self.a))
		self.assertFalse(LogEntry.objects.filter(object_id=str(self.a.pk)).exists())

	def test_clearing_the_value_returns_it_to_the_default(self):
		self.orthanc.servers['orthanc-a']['row'] = 7200
		self.client.force_login(self.admin_a)
		response = self.post(self.a, '')
		self.assertEqual(response.status_code, 302)
		self.assertIn(('DELETE', 'http://orthanc-a:8042/sonador/configuration/' + KEY), self.orthanc.calls)
		self.assertIsNone(self.orthanc.value(self.a))
		self.assertContains(self.client.get(self.url(self.a)), 'name="settings-0-Value" value="60"')

	# A write whose outcome is not known

	def assertUnconfirmed(self, response, entered, stored):
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'The server did not confirm this change, so it may or may not have been saved. '
			'Reload the page to read the current value before trying again.')
		self.assertContains(response, 'A server configuration change could not be confirmed.')
		self.assertNotContains(response, 'was not saved')
		self.assertNotContains(response, 'reset to its default')
		self.assertNotContains(response, 'set to ')
		self.assertContains(response, 'name="settings-0-Value" value="%s"' % entered if entered else 'name="settings-0-Value"')
		self.assertEqual(self.orthanc.value(self.a), stored)
		self.assertFalse(LogEntry.objects.filter(object_id=str(self.a.pk)).exists())

	def test_a_reset_that_loses_its_connection_on_every_attempt_is_unconfirmed(self):
		self.orthanc.servers['orthanc-a']['row'] = 7200
		self.orthanc.dropped.add('DELETE')
		self.client.force_login(self.admin_a)
		response = self.post(self.a, '')
		self.assertUnconfirmed(response, '', 7200)
		self.assertEqual([c[0] for c in self.orthanc.calls].count('DELETE'), 2)

	def test_a_committed_reset_whose_answer_is_lost_is_unconfirmed(self):
		self.orthanc.servers['orthanc-a']['row'] = 7200
		self.orthanc.lost.add('DELETE')
		self.client.force_login(self.admin_a)
		self.assertUnconfirmed(self.post(self.a, ''), '', None)

	def test_a_committed_value_whose_answer_is_lost_is_unconfirmed(self):
		self.orthanc.lost.add('PUT')
		self.client.force_login(self.admin_a)
		self.assertUnconfirmed(self.post(self.a, '7200'), '7200', 7200)

	def test_a_committed_value_answered_with_another_setting_is_unconfirmed(self):
		self.orthanc.unexpected.add('PUT')
		self.client.force_login(self.admin_a)
		self.assertUnconfirmed(self.post(self.a, '7200'), '7200', 7200)

	def test_a_committed_reset_answered_with_another_setting_is_unconfirmed(self):
		self.orthanc.servers['orthanc-a']['row'] = 7200
		self.orthanc.unexpected.add('DELETE')
		self.client.force_login(self.admin_a)
		self.assertUnconfirmed(self.post(self.a, ''), '', None)

	def test_a_read_answered_with_something_else_is_reported_as_unreadable(self):
		self.orthanc.unexpected.add('GET')
		self.client.force_login(self.admin_a)
		response = self.client.get(self.url(self.a))
		self.assertContains(response, 'The server configuration could not be read:')
		self.assertNotContains(response, 'could not be confirmed')

	def test_a_server_error_on_a_write_is_unconfirmed(self):
		self.orthanc.server_errors.add('PUT')
		self.client.force_login(self.admin_a)
		self.assertUnconfirmed(self.post(self.a, '7200'), '7200', None)

	def test_a_write_that_times_out_is_unconfirmed(self):
		self.client.force_login(self.admin_a)
		self.orthanc.timeouts.update(('PUT', 'DELETE'))
		self.assertUnconfirmed(self.post(self.a, '7200'), '7200', None)
		self.assertEqual([c[0] for c in self.orthanc.calls].count('PUT'), 1)

	def test_a_write_answered_by_a_gateway_error_is_unconfirmed(self):
		self.orthanc.gateway_errors.add('PUT')
		self.client.force_login(self.admin_a)
		self.assertUnconfirmed(self.post(self.a, '7200'), '7200', None)

	def test_a_refusal_without_a_message_reports_its_status(self):
		for body in ({'Reason': 'conflict'}, {'Message': ''}, {'message': 'not the imaging server format'}, [1], b'refused'):
			self.orthanc.refusals['PUT'] = body
			self.client.force_login(self.admin_a)
			response = self.post(self.a, '7200')
			self.assertContains(response, 'The server refused the request (status 409).')
			self.assertContains(response, 'was not saved')
			self.assertNotContains(response, 'could not be confirmed')
			self.assertNotContains(response, 'not the imaging server format')

	def test_a_read_that_fails_is_reported_with_its_cause(self):
		self.client.force_login(self.admin_a)
		self.orthanc.gateway_errors.add('GET')
		self.assertContains(self.client.get(self.url(self.a)),
			'The server configuration could not be read: The server answered with an error (status 502).')
		self.orthanc.gateway_errors.clear()
		self.orthanc.timeouts.add('GET')
		self.assertContains(self.client.get(self.url(self.a)),
			'The server configuration could not be read: The server could not be reached.')
		self.orthanc.timeouts.clear()
		self.orthanc.refusals['GET'] = {'Message': 'Configuration is locked.'}
		self.assertContains(self.client.get(self.url(self.a)),
			'The server configuration could not be read: Configuration is locked.')

	def test_two_servers_hold_their_own_values(self):
		self.client.force_login(self.admin_both)
		self.post(self.a, '7200')
		self.post(self.b, '10800')
		self.assertEqual((self.orthanc.value(self.a), self.orthanc.value(self.b)), (7200, 10800))
		self.assertContains(self.client.get(self.url(self.a)), 'name="settings-0-Value" value="7200"')
		self.assertContains(self.client.get(self.url(self.b)), 'name="settings-0-Value" value="10800"')

	def test_each_request_carries_the_credential_bound_to_its_server(self):
		# The fake refuses a credential bound to another server
		self.client.force_login(self.admin_a)
		other = {'Authorization': bound_server_token(self.b.pk)}
		with mock.patch.object(PacsImagingServer, 'sonador_auth', new_callable=mock.PropertyMock, return_value=other):
			response = self.client.get(self.url(self.a))
		self.assertContains(response, 'could not be read')

	# The server is unreachable

	def test_an_unreachable_server_is_reported_and_the_server_can_still_be_saved(self):
		self.orthanc.unreachable.add('orthanc-a')
		self.client.force_login(self.admin_a)
		response = self.client.get(self.url(self.a))
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'The server configuration could not be read: The server could not be reached.')
		self.assertNotContains(response, 'name="settings-0-Value"')

		response = self.post(self.a, '7200')
		self.assertContains(response, 'could not be read')
		self.assertEqual([c for c in self.orthanc.calls if c[0] != 'GET'], [])

		# The change form makes no request to the server, and its other fields save
		self.orthanc.calls.clear()
		response = self.client.get(self.change_url(self.a))
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, self.url(self.a))
		self.assertEqual(self.orthanc.calls, [])
		data = self.change_form_data(response)
		data['description'] = 'saved while the server is down'
		response = self.client.post(self.change_url(self.a), data)
		self.assertEqual(response.status_code, 302, getattr(response, 'context', None) and
			[f.errors for f in [response.context['adminform'].form]])
		self.a.refresh_from_db()
		self.assertEqual(self.a.description, 'saved while the server is down')
		self.assertEqual(self.orthanc.calls, [])

	def change_form_data(self, response):
		'''	The values the change form was rendered with, as a browser would post them
		'''
		data = {}
		form = response.context['adminform'].form
		for name, field in form.fields.items():
			value = form[name].value()
			if value is None or value is False:
				continue
			data[form.add_prefix(name)] = 'on' if value is True else value
		for inline in response.context['inline_admin_formsets']:
			formset = inline.formset
			for name, value in formset.management_form.initial.items():
				data['%s-%s' % (formset.prefix, name)] = value
		return data

	# Who may read or change the values: active staff with the imaging server model's permissions. Saving
	# needs the change permission, reading the view or the change permission; superusers hold both.

	def staff_with(self, username, *codenames):
		user = User.objects.create_user(username, '%s@example.org' % username, 'pw', is_staff=True)
		user.user_permissions.add(*Permission.objects.filter(
			content_type__app_label='visionaire', codename__in=codenames))
		return user

	def assertAllowed(self, user, server, link=True):
		self.client.force_login(user)
		response = self.client.get(self.url(server))
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'name="_save"')
		self.assertContains(response, 'name="settings-0-Value"')
		self.assertRedirects(self.post(server, '7200'), self.url(server), fetch_redirect_response=False)
		self.assertEqual(self.orthanc.value(server), 7200)
		if link:
			self.assertContains(self.client.get(self.change_url(server)), self.url(server))

	def assertRefused(self, user, server, read=True):
		'''	403 with no request to the server: for the save, and for the read too unless `read` is allowed
		'''
		self.client.force_login(user)
		self.orthanc.calls.clear()
		if not read:
			self.assertEqual(self.client.get(self.url(server)).status_code, 403)
		self.assertEqual(self.post(server, '7200').status_code, 403)
		self.assertEqual(self.orthanc.calls, [])
		self.assertIsNone(self.orthanc.value(server))

	def test_a_superuser_attached_to_another_server_may_configure(self):
		self.assertAllowed(self.admin_a, self.b)

	def test_an_unattached_superuser_may_configure(self):
		self.assertAllowed(self.su_unattached, self.a)

	def test_a_staff_user_with_view_and_change_permissions_may_configure(self):
		self.assertAllowed(self.staff, self.a)

	def test_a_staff_user_with_the_change_permission_may_read_and_save(self):
		self.assertAllowed(self.staff_with('staff-change', 'change_pacsimagingserver'), self.a)

	def test_a_staff_user_with_only_the_view_permission_may_read_and_not_save(self):
		user = self.staff_with('staff-view', 'view_pacsimagingserver')
		self.client.force_login(user)
		response = self.client.get(self.url(self.a))
		self.assertEqual(response.status_code, 200)
		self.assertContains(response, 'Deferred Deletion Lock Timeout')
		self.assertNotContains(response, 'name="_save"')
		self.assertNotContains(response, 'name="settings-0-Value"')
		self.assertContains(response, '<div class="readonly">60</div>', html=True)
		self.assertContains(self.client.get(self.change_url(self.a)), self.url(self.a))
		self.assertRefused(user, self.a, read=True)

	def test_a_staff_user_without_the_permissions_is_refused_with_no_request(self):
		self.assertRefused(self.staff_with('staff-bare'), self.a, read=False)

	def test_a_staff_user_with_other_permissions_only_is_refused_with_no_request(self):
		user = self.staff_with('staff-other', 'add_pacsimagingserver', 'delete_pacsimagingserver')
		self.assertRefused(user, self.a, read=False)

	def test_the_api_rule_is_not_the_pages_rule(self):
		'''	Attachment to the server, which the API requires, neither grants nor is needed for the page
		'''
		user = self.staff_with('staff-attached')
		PacsImagingServerUserAuthorization.objects.create(server=self.a, user=user)
		self.assertRefused(user, self.a, read=False)
		self.assertAllowed(self.staff_with('staff-unattached', 'change_pacsimagingserver'), self.b)

	def assertSentToLogin(self, user, server):
		if user is not None:
			self.client.force_login(user)
		self.orthanc.calls.clear()
		for response in (self.client.get(self.url(server)), self.post(server, '7200')):
			self.assertEqual(response.status_code, 302)
			self.assertIn(reverse('admin:login'), response['Location'])
		self.assertEqual(self.orthanc.calls, [])
		self.assertIsNone(self.orthanc.value(server))

	def test_a_user_without_admin_site_access_is_sent_to_the_login_page(self):
		user = User.objects.create_user('member', 'f@example.org', 'pw')
		PacsImagingServerUserAuthorization.objects.create(server=self.a, user=user)
		self.assertSentToLogin(user, self.a)

	def test_an_inactive_staff_user_is_sent_to_the_login_page(self):
		self.staff.is_active = False
		self.staff.save()
		self.assertSentToLogin(self.staff, self.a)

	def test_an_anonymous_caller_is_sent_to_the_login_page(self):
		self.assertSentToLogin(None, self.a)

	def test_the_link_is_shown_to_an_attached_superuser(self):
		self.client.force_login(self.admin_a)
		response = self.client.get(self.change_url(self.a))
		self.assertContains(response, '<a href="%s">Advanced</a>' % self.url(self.a), html=True)
		self.assertNotContains(response, 'Server configuration')
		self.assertEqual(self.orthanc.calls, [])

	# The server comes from the URL

	def test_a_submitted_server_identifier_is_ignored(self):
		self.client.force_login(self.admin_a)
		self.post(self.a, '7200', **{'server': str(self.b.pk), 'settings-0-server': str(self.b.pk),
			'object_id': str(self.b.pk)})
		self.assertEqual((self.orthanc.value(self.a), self.orthanc.value(self.b)), (7200, None))
		self.assertFalse(any('orthanc-b' in url for _, url in self.orthanc.calls))

	def test_a_submitted_key_must_name_the_setting(self):
		self.client.force_login(self.admin_a)
		response = self.post(self.a, '7200', key='DeferredDelete.Other')
		self.assertContains(response, 'The settings on the server have changed.')
		self.assertEqual([c for c in self.orthanc.calls if c[0] != 'GET'], [])

	def test_forged_form_counts_bind_only_the_listed_settings(self):
		self.client.force_login(self.admin_a)
		response = self.post(self.a, '7200', **{'settings-TOTAL_FORMS': '5', 'settings-INITIAL_FORMS': '5',
			'settings-1-Key': KEY, 'settings-1-Value': '9000'})
		self.assertEqual(response.status_code, 302)
		self.assertEqual(self.orthanc.value(self.a), 7200)

	def test_other_methods_are_not_allowed(self):
		self.client.force_login(self.admin_a)
		self.assertEqual(self.client.put(self.url(self.a)).status_code, 405)
		self.assertEqual(self.client.delete(self.url(self.a)).status_code, 405)
		self.assertEqual(self.orthanc.calls, [])

	def test_a_post_without_a_csrf_token_is_refused(self):
		client = self.client_class(enforce_csrf_checks=True)
		client.force_login(self.admin_a)
		self.assertEqual(client.post(self.url(self.a), {'settings-0-Value': '7200'}).status_code, 403)
		self.assertEqual(self.orthanc.calls, [])


class RequestErrorReadingTests(TestCase):
	'''	How a failed control request is read: by the generic setting as an Acorn service answers, and
		by the imaging server's setting as Orthanc answers
	'''
	URL = 'http://orthanc-a:8042/sonador/configuration/' + KEY

	def error(self, status, body):
		return OperationError('failed', details=request_error_envelope(
			status, self.URL, body if isinstance(body, (str, bytes)) else json.dumps(body)))

	def test_the_generic_setting_reads_an_acorn_message(self):
		setting = RemoteSetting(None, {'Key': KEY})
		error = setting._remote_error(self.error(400, {'message': 'Out of range.', 'Message': 'Other format'}))
		self.assertEqual((error.message, error.status, error.unconfirmed), ('Out of range.', 400, False))
		error = setting._remote_error(self.error(400, {'Message': 'Other format'}))
		self.assertEqual(error.message, 'The server refused the request (status 400).')

	def test_the_imaging_server_setting_reads_an_orthanc_message(self):
		setting = ImagingServerSetting(None, {'Key': KEY})
		error = setting._remote_error(self.error(400, {'Message': 'Out of range.', 'message': 'Other format'}))
		self.assertEqual((error.message, error.status, error.unconfirmed), ('Out of range.', 400, False))
		error = setting._remote_error(self.error(500, {'Message': 'Internal error'}))
		self.assertEqual((error.message, error.status), ('Internal error', 500))

	def test_a_write_is_unconfirmed_unless_the_server_refused_it(self):
		setting = ImagingServerSetting(None, {'Key': KEY})
		refused = setting._remote_error(self.error(400, {'Message': 'Out of range.'}), write=True)
		self.assertEqual((refused.message, refused.unconfirmed), ('Out of range.', False))
		unknown = (self.error(500, {'Message': 'Internal error'}), self.error(502, '<html></html>'),
			self.error(None, ''), self.error(200, 'not json'), OperationError('failed'),
			OperationError('failed', details='not an envelope'))
		for err in unknown:
			error = setting._remote_error(err, write=True)
			self.assertTrue(error.unconfirmed, err.details)
			self.assertIn('did not confirm this change', error.message)

	def test_a_read_reports_what_is_known(self):
		setting = ImagingServerSetting(None, {'Key': KEY})
		cases = (
			(self.error(None, ''), 'The server could not be reached.'),
			(OperationError('failed'), 'The server could not be reached.'),
			(self.error(200, 'not json'), 'The server gave an answer that could not be read.'),
			(self.error(404, ''), 'The server refused the request (status 404).'),
			(self.error(502, '<html></html>'), 'The server answered with an error (status 502).'),
		)
		for err, message in cases:
			error = setting._remote_error(err)
			self.assertIsInstance(error, RemoteSettingError)
			self.assertEqual((error.message, error.unconfirmed), (message, False))

	def test_the_orthanc_reader(self):
		read = orthanc_request_error(self.error(404, {'HttpStatus': 404, 'Message': 'Unknown resource',
			'Details': 'No such key', 'OrthancStatus': 17, 'Reason': 'unknown-key'}))
		self.assertEqual((read.status, read.message, read.details, read.orthanc_status, read.reason),
			(404, 'Unknown resource', 'No such key', 17, 'unknown-key'))
		self.assertTrue(read.refused)
		self.assertFalse(read.outcome_unknown)

		for err in (self.error(502, '<html></html>'), self.error(500, [1]), OperationError('failed'), ValueError('other'),
				self.error(500, {'Message': 7, 'Details': None, 'OrthancStatus': '17', 'Reason': ''})):
			read = orthanc_request_error(err)
			self.assertEqual((read.message, read.details, read.orthanc_status, read.reason), (None, None, None, None))
			self.assertTrue(read.outcome_unknown)


class GenericComponentTests(TestCase):
	'''	The remote setting, its collection and its form import nothing from the Sonador apps, and send
		every request through microservices.control
	'''
	ALLOWED = {'logging', 'posixpath', 'django', 'guru', 'microservices'}

	def test_the_generic_module_imports_nothing_from_the_sonador_apps(self):
		path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'remotesettings.py')
		tree = ast.parse(open(path).read())
		roots = set()
		for node in ast.walk(tree):
			if isinstance(node, ast.Import):
				roots.update(alias.name.split('.')[0] for alias in node.names)
			elif isinstance(node, ast.ImportFrom):
				self.assertEqual(node.level, 0, 'relative import in remotesettings.py')
				roots.add(node.module.split('.')[0])
		self.assertTrue(roots <= self.ALLOWED, roots - self.ALLOWED)

	def test_every_request_goes_through_microservices_control(self):
		path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'remotesettings.py')
		source = open(path).read()
		for call in ('requests.get', 'requests.put', 'requests.post', 'requests.delete', 'requests.request'):
			self.assertNotIn(call, source)
