'''	User management API: both forms of the URL, access, and the order of the user list.
'''
import datetime, json

from django.contrib.auth.models import User
from django.test import TestCase

from ..auth.views.user import UserManagementFilterForm
from ..models.userpref import UserPref


USERS = '/visionaire/api/user'
JSON = 'application/json; charset=utf-8'


class UserManagementApiTests(TestCase):

	def setUp(self):
		self.admin = User.objects.create_superuser('admin', 'admin@example.org')
		self.member = User.objects.create_user('member', 'member@example.org')

	def urls(self, path=''):
		return ('%s%s' % (USERS, path), '%s%s/' % (USERS, path))

	def test_the_list_is_returned_with_and_without_a_trailing_slash(self):
		self.client.force_login(self.admin)
		for url in self.urls():
			with self.subTest(url=url):
				response = self.client.get(url)
				self.assertEqual((response.status_code, response['Content-Type']), (200, JSON))
				self.assertEqual([u['username'] for u in response.json()], ['admin', 'member'])

	def test_a_user_is_returned_with_and_without_a_trailing_slash(self):
		self.client.force_login(self.admin)
		for url in self.urls('/%d' % self.member.pk):
			with self.subTest(url=url):
				response = self.client.get(url)
				self.assertEqual(response.status_code, 200)
				user = json.loads(response.content)
				self.assertEqual((user['id'], user['username']), (self.member.pk, 'member'))
				self.assertNotIn('password', user)

	def test_an_unknown_user_is_not_found(self):
		self.client.force_login(self.admin)
		for url in self.urls('/%d' % (self.member.pk + 1000)):
			with self.subTest(url=url):
				self.assertEqual(self.client.get(url).status_code, 404)

	def test_access_is_limited_to_superusers(self):
		for path in ('', '/%d' % self.admin.pk):
			for url in self.urls(path):
				with self.subTest(url=url):
					self.client.logout()
					self.assertEqual(self.client.get(url).status_code, 401)
					self.client.force_login(self.member)
					self.assertEqual(self.client.get(url).status_code, 403)

	def test_a_user_is_updated_and_removed_with_and_without_a_trailing_slash(self):
		self.client.force_login(self.admin)
		for n in range(2):
			user = User.objects.create_user('temporary-%d' % n, 'temporary@example.org')
			UserPref.objects.create(user=user)
			url = self.urls('/%d' % user.pk)[n]
			with self.subTest(url=url):
				response = self.client.patch(url, json.dumps({ 'first_name': 'Changed' }), content_type='application/json')
				self.assertEqual(response.status_code, 200, response.content)
				user.refresh_from_db()
				self.assertEqual(user.first_name, 'Changed')

				self.assertEqual(self.client.delete(url).status_code, 200)
				self.assertFalse(User.objects.filter(pk=user.pk).exists())
				self.assertFalse(UserPref.objects.filter(user_id=user.pk).exists())

	def test_a_user_is_created_with_and_without_a_trailing_slash(self):
		self.client.force_login(self.admin)
		for n, url in enumerate(self.urls()):
			with self.subTest(url=url):
				response = self.client.post(url, json.dumps({ 'username': 'created-%d' % n, 'email': 'created@example.org',
					'password1': 'A-long-passphrase-1', 'password2': 'A-long-passphrase-1' }), content_type='application/json')
				self.assertEqual(response.status_code, 200, response.content)
				self.assertTrue(User.objects.filter(username='created-%d' % n).exists())


class UserListOrderTests(TestCase):

	def setUp(self):
		self.admin = User.objects.create_superuser('admin', 'admin@example.org', last_name='Shared')
		for n in range(24):
			User.objects.create_user('user-%02d' % n, 'user@example.org', last_name='Shared')

		# Rewrite the first rows, which moves them in an unordered PostgreSQL result
		for user in User.objects.order_by('pk')[:5]:
			user.save()

		self.client.force_login(self.admin)

	def pages(self, **params):
		return [u['id'] for page in (1, 2, 3) for u in self.client.get(USERS, dict(params, page=page, items=10)).json()]

	def test_pages_are_in_primary_key_order(self):
		self.assertEqual(self.pages(), sorted(User.objects.values_list('pk', flat=True)))

	def test_users_with_the_same_value_keep_primary_key_order(self):
		self.assertEqual(self.pages(order_by='last_name'), sorted(User.objects.values_list('pk', flat=True)))

	def test_a_requested_order_is_kept(self):
		self.assertEqual(self.pages(order_by='-username'), list(User.objects.order_by('-username').values_list('pk', flat=True)))


class UserListOrderByTests(TestCase):

	def setUp(self):
		def when(day):
			return datetime.datetime(2026, 1, day, tzinfo=datetime.timezone.utc)

		self.admin = User.objects.create_superuser('admin', 'admin@example.org', last_name='Beta')
		self.client.force_login(self.admin)
		for username, last_name, joined, login in (
			('carol', 'Alpha', when(3), when(5)), ('alice', 'Beta', when(1), None), ('bob', 'Alpha', when(2), when(6))):
			User.objects.create_user(username, 'user@example.org', last_name=last_name, date_joined=joined, last_login=login)
		User.objects.filter(pk=self.admin.pk).update(date_joined=when(4), last_login=when(4))

	def usernames(self, **params):
		response = self.client.get(USERS, params)
		self.assertEqual(response.status_code, 200, response.content)
		return [u['username'] for u in response.json()]

	def test_order_in_both_directions(self):
		self.assertEqual(self.usernames(order_by='username'), ['admin', 'alice', 'bob', 'carol'])
		self.assertEqual(self.usernames(order_by='-username'), ['carol', 'bob', 'alice', 'admin'])
		self.assertEqual(self.usernames(order_by='date_joined'), ['alice', 'bob', 'carol', 'admin'])
		self.assertEqual(self.usernames(order_by='-date_joined'), ['admin', 'carol', 'bob', 'alice'])

	def test_users_without_a_login_are_ordered_as_the_oldest_login(self):
		self.assertEqual(self.usernames(order_by='-last_login'), ['bob', 'carol', 'admin', 'alice'])
		self.assertEqual(self.usernames(order_by='last_login'), ['alice', 'admin', 'carol', 'bob'])

	def test_order_by_several_fields(self):
		for params in ({ 'order_by': 'last_name,-username' }, { 'order_by[]': ['last_name', '-username'] }):
			with self.subTest(params=params):
				self.assertEqual(self.usernames(**params), ['carol', 'bob', 'alice', 'admin'])

	def test_equal_values_are_in_primary_key_order(self):
		self.assertEqual(self.usernames(order_by='-last_name'), ['admin', 'alice', 'carol', 'bob'])
		self.assertEqual(self.usernames(order_by=''), ['admin', 'carol', 'alice', 'bob'])

	def test_order_is_combined_with_filters_and_pages(self):
		self.assertEqual(self.usernames(order_by='-username', last_name='Alpha'), ['carol', 'bob'])
		self.assertEqual(self.usernames(order_by='username', page=2, items=2), ['bob', 'carol'])

	def test_the_ordering_value_is_not_part_of_the_response(self):
		self.assertNotIn('last_login_order', self.client.get(USERS).json()[0])

	def test_other_values_are_refused(self):
		for value in ('unknown', 'password', '-password', '--username', '-', 'groups__name'):
			with self.subTest(order_by=value):
				form = UserManagementFilterForm({ 'order_by': value }, filtermodel=User)
				self.assertFalse(form.is_valid())
				self.assertIn('%s is not one of the available choices' % value, form.errors['order_by'][0])
