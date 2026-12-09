"""	Opening the imaging server's web applications from Sonador through its launch route, and reading the
	session token from the imaging server's session cookie.
"""
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase
from django.urls import reverse

from orthancapi import apisettings as orthanc_api

from ..auth.forms.orthanc import OrthancServiceAuthorizationForm
from ..auth.models.auth import PacsImagingServerGroupAuthorization, PacsImagingServerUserAuthorization
from ..helpers import ORTHANC_SESSION_COOKIE, SESSION_SALT
from ..models import PacsImagingServer

from wgtauth.services.helpers import create_session_token


class LaunchRedirectTests(TestCase):

	def setUp(self):
		self.server = PacsImagingServer.objects.create(name='imaging', hostname='orthanc.example', port=8842, scheme='https')
		self.user = User.objects.create_superuser('launcher', 'launcher@example.org', 'pw')
		PacsImagingServerUserAuthorization.objects.create(server=self.server, user=self.user)
		self.client.force_login(self.user)

	def launch(self, name):
		response = self.client.get(reverse('auth-service:%s' % name, args=(self.server.pk,)))
		self.assertEqual(response.status_code, 302)
		location = urlsplit(response['Location'])
		return location, parse_qs(location.query)

	def test_the_explorers_open_through_the_launch_route(self):
		for name, page in (('orthanc-admin-redirect', 'ui/app/'), ('orthanc-explorer-redirect', 'app/explorer.html')):
			location, query = self.launch(name)
			self.assertEqual('%s://%s%s' % (location.scheme, location.netloc, location.path), self.server.url_orthanc_launch)
			self.assertEqual(self.server.url_orthanc_launch, 'https://orthanc.example:8842/sonador/launch')
			self.assertEqual(query['next'], [page])
			self.assertTrue(query['token'][0].startswith('h:'))

	def test_the_launch_token_names_the_users_session(self):
		_, query = self.launch('orthanc-admin-redirect')
		form = OrthancServiceAuthorizationForm(data={
			'token_key': 'token', 'token_value': query['token'][0], 'level': orthanc_api.ORTHANC_SYSTEM,
			'method': 'get', 'uri': '/system'}, server=self.server)
		form.is_valid()
		self.assertEqual(getattr(form, 'user', None), self.user)

	def test_an_anonymous_user_is_sent_to_login(self):
		self.client.logout()
		response = self.client.get(reverse('auth-service:orthanc-admin-redirect', args=(self.server.pk,)))
		self.assertEqual(response.status_code, 302)
		self.assertNotIn('sonador/launch', response['Location'])


class SessionCookieCredentialTests(TestCase):

	def setUp(self):
		self.server = PacsImagingServer.objects.create(name='imaging')
		self.user = User.objects.create_superuser('cookie-user', 'cookie@example.org', 'pw')
		self.client.force_login(self.user)
		self.token = create_session_token(self.client.session.session_key, salt=SESSION_SALT)

	def form(self, token_key, token_value):
		form = OrthancServiceAuthorizationForm(data={
			'token_key': token_key, 'token_value': token_value, 'level': orthanc_api.ORTHANC_SYSTEM,
			'method': 'get', 'uri': '/system'}, server=self.server)
		form.is_valid()
		return form

	def test_the_cookie_is_read_as_a_session_token(self):
		self.assertEqual(getattr(self.form(ORTHANC_SESSION_COOKIE, self.token), 'user', None), self.user)

	def test_a_tampered_cookie_resolves_no_user(self):
		tampered = self.token[:-3] + ('aaa' if not self.token.endswith('aaa') else 'bbb')
		self.assertNotEqual(getattr(self.form(ORTHANC_SESSION_COOKIE, tampered), 'user', None), self.user)

	def test_the_cookie_of_an_ended_session_resolves_no_user(self):
		self.client.logout()
		self.assertNotEqual(getattr(self.form(ORTHANC_SESSION_COOKIE, self.token), 'user', None), self.user)


class LaunchAccessTests(TestCase):
	"""	The "Admin" link and the launch redirect are for the users Orthanc answers: active superusers attached
		to the server, by a user or a group policy. Everyone else sees no link and is refused the redirect.
	"""
	def setUp(self):
		self.server = PacsImagingServer.objects.create(name='imaging', hostname='orthanc.example', port=8842, scheme='https')
		self.other = PacsImagingServer.objects.create(name='other', hostname='other.example', port=8842, scheme='https')

	def make(self, name, superuser=False, staff=False, attach=None, perms=()):
		user = User.objects.create_user(name, '%s@example.org' % name, 'pw', is_staff=staff or superuser,
			is_superuser=superuser)
		if perms:
			user.user_permissions.add(*Permission.objects.filter(content_type__app_label='visionaire', codename__in=perms))
		if attach == 'user':
			PacsImagingServerUserAuthorization.objects.create(server=self.server, user=user)
		elif attach == 'group':
			group = Group.objects.create(name='%s-group' % name)
			user.groups.add(group)
			PacsImagingServerGroupAuthorization.objects.create(server=self.server, group=group, resource='*',
				view=True, query=True)
		return user

	def link(self, name='orthanc-admin-redirect', server=None):
		return reverse('auth-service:%s' % name, args=((server or self.server).pk,))

	def changelist(self, user):
		self.client.force_login(user)
		response = self.client.get(reverse('admin:visionaire_pacsimagingserver_changelist'))
		self.assertEqual(response.status_code, 200)
		return response

	def assertLaunches(self, user):
		self.assertContains(self.changelist(user), 'href="%s"' % self.link())
		self.assertNotContains(self.changelist(user), 'href="%s"' % self.link(server=self.other))
		for name in ('orthanc-admin-redirect', 'orthanc-explorer-redirect'):
			response = self.client.get(self.link(name))
			self.assertEqual(response.status_code, 302)
			self.assertIn('/sonador/launch', response['Location'])

	def assertRefused(self, user, sees_list=True):
		if sees_list:
			self.assertNotContains(self.changelist(user), 'href="%s"' % self.link())
		self.client.force_login(user)
		for name in ('orthanc-admin-redirect', 'orthanc-explorer-redirect'):
			response = self.client.get(self.link(name))
			self.assertEqual(response.status_code, 403)
			self.assertNotIn('/sonador/launch', response.get('Location', ''))

	def test_a_superuser_attached_by_a_user_policy_launches(self):
		self.assertLaunches(self.make('su-user', superuser=True, attach='user'))

	def test_a_superuser_attached_by_a_group_policy_launches(self):
		self.assertLaunches(self.make('su-group', superuser=True, attach='group'))

	def test_an_unattached_superuser_is_refused(self):
		self.assertRefused(self.make('su-unattached', superuser=True))

	def test_attached_staff_with_the_change_permission_are_refused(self):
		perms = ('view_pacsimagingserver', 'change_pacsimagingserver')
		self.assertRefused(self.make('staff-user', staff=True, attach='user', perms=perms))
		self.assertRefused(self.make('staff-group', staff=True, attach='group', perms=perms))

	def test_unattached_staff_with_the_change_permission_are_refused(self):
		self.assertRefused(self.make('staff-unattached', staff=True, perms=('view_pacsimagingserver', 'change_pacsimagingserver')))

	def test_an_attached_member_who_is_not_staff_is_refused(self):
		self.assertRefused(self.make('member', attach='group'), sees_list=False)

	def test_an_inactive_attached_superuser_is_refused(self):
		user = self.make('su-inactive', superuser=True, attach='user')
		self.assertFalse(self.server.user_may_launch_web_applications(User(is_superuser=True, is_active=False)))
		user.is_active = False
		user.save()
		self.assertFalse(self.server.user_may_launch_web_applications(user))
