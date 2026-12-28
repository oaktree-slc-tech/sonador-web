'''	Authorization of the DICOMweb hidden-series route (oak-tree/medical-imaging/orthanc-sonador#72).

	The plugin registers the route under its DICOMweb root, the default `/dicom-web/` or
	`SonadorDicomWebRoot` (`/sonador/dicom-web/`), and the authorization plugin forwards the path as an
	unclassified system access without normalizing the root or carrying the query. Sonador re-derives
	the study from the exact endpoint so that `view` on the study decides a GET.
'''
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import SimpleTestCase, TestCase

from orthancapi import apisettings as orthanc_api

from ..auth.forms.orthanc import OrthancServiceAuthorizationForm
from ..auth.models.auth import PacsImagingServerGroupAuthorization
from ..auth.views.service.orthanc_auth import OrthancServiceAuthorizationView
from ..models import PacsImagingServer


STUDY_UID = '1.2.840.113619.2.55.3'
OTHER_STUDY_UID = '1.2.840.113619.2.55.4'
ROOTS = ('/dicom-web', '/sonador/dicom-web')


def hidden_series(root, study_uid=STUDY_UID, suffix=''):
	return '%s/studies/%s/hidden-series%s' % (root, study_uid, suffix)


def classify(uri):
	form = OrthancServiceAuthorizationForm.__new__(OrthancServiceAuthorizationForm)
	return form.clean_auth_request({'level': orthanc_api.ORTHANC_SYSTEM, 'resource': uri, 'uri': uri, 'method': 'get'})


# Exact endpoint under either root; the query is not part of the plugin's URI, but must not decide when present
ENDPOINT_URIS = [hidden_series(root, suffix=suffix) for root in ROOTS
	for suffix in ('', '/', '?archive=1', '?q=comments', '?x=/worklists/acl/user/manage')]

# Unrelated paths which stay system accesses
UNRELATED_URIS = [hidden_series(root, suffix=suffix) for root in ROOTS for suffix in ('/1.2.3', '/x', '-x')] + [
	'/dicom-web/series/%s/hidden-series' % STUDY_UID,
	'/dicom-web/studies/%s/series' % STUDY_UID,
	'/other/dicom-web/studies/%s/hidden-series' % STUDY_UID,
	'/studies/%s/hidden-series' % STUDY_UID,
	'/sonador/studies/%s/hidden-series' % STUDY_UID,
]


class HiddenSeriesClassificationTests(SimpleTestCase):

	def test_the_endpoint_is_re_derived_to_its_study_under_either_root(self):
		for uri in ENDPOINT_URIS:
			cleaned = classify(uri)
			self.assertEqual(cleaned['level'], orthanc_api.ORTHANC_RESOURCE_STUDY, uri)
			self.assertEqual(cleaned['dicom_uid'], STUDY_UID, uri)

	def test_unrelated_paths_stay_system_accesses(self):
		for uri in UNRELATED_URIS:
			cleaned = classify(uri)
			self.assertEqual(cleaned['level'], orthanc_api.ORTHANC_SYSTEM, uri)
			self.assertIsNone(cleaned.get('dicom_uid'), uri)


class HiddenSeriesStudyGrantTests(TestCase):
	'''	A member whose only grant is `view` on one study, held as a resource ACL on the imaging server,
		through the authorization view with the request as the form classifies it
	'''

	def setUp(self):
		self.server = PacsImagingServer.objects.create(name='hidden-series-server')
		self.group = Group.objects.create(name='hidden-series-readers')
		PacsImagingServerGroupAuthorization.objects.create(server=self.server, group=self.group, resource='*')
		self.member = User.objects.create_user('reader', 'reader@example.org')
		self.member.groups.add(self.group)

	def _decide(self, uri, granted_study=STUDY_UID):
		# The imaging server's resource ACL lookup: `view` on the granted study, nothing elsewhere
		def local_acl(user, resource, orthanc_id, method, level, dicom_uid=None):
			return {'view': True} if level == orthanc_api.ORTHANC_RESOURCE_STUDY and dicom_uid == granted_study else {}

		cleaned = classify(uri)
		view = OrthancServiceAuthorizationView()
		view.request = None
		view.form = SimpleNamespace(server=self.server, user=self.member, data=cleaned, cleaned_data=cleaned,
			is_valid=lambda: True, expires_in=60)

		with mock.patch.object(PacsImagingServerGroupAuthorization, 'orthanc_resource_auth', side_effect=local_acl):
			return view.get_authorization_response({}).get('granted')

	def test_a_view_grant_on_the_study_admits_the_endpoint(self):
		for uri in ENDPOINT_URIS:
			self.assertIs(self._decide(uri), True, uri)

	def test_a_grant_on_another_study_refuses_it(self):
		for uri in ENDPOINT_URIS:
			self.assertIs(self._decide(uri, granted_study=OTHER_STUDY_UID), False, uri)

	def test_unrelated_paths_are_not_admitted_by_the_study_grant(self):
		for uri in UNRELATED_URIS:
			self.assertIs(self._decide(uri), False, uri)

	def test_only_a_get_is_a_view(self):
		for root in ROOTS:
			cleaned = classify(hidden_series(root))
			for method in ('post', 'put', 'delete'):
				cleaned['method'] = method
				view = OrthancServiceAuthorizationView()
				view.request = None
				view.form = SimpleNamespace(server=self.server, user=self.member, data=cleaned, cleaned_data=cleaned,
					is_valid=lambda: True, expires_in=60)
				with mock.patch.object(PacsImagingServerGroupAuthorization, 'orthanc_resource_auth', return_value={'view': True}):
					self.assertIs(view.get_authorization_response({}).get('granted'), False, (root, method))
