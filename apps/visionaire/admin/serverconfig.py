'''	Server configuration of an imaging server: the settings the Sonador plugin keeps in Orthanc
	(`/sonador/configuration`, oak-tree/medical-imaging/orthanc-sonador#65), set from the imaging server's
	admin page (oak-tree/medical-imaging/sonador#86).

	Orthanc keeps the only copy. The page is part of the Django admin: an active staff user reads the settings
	with the imaging server model's view or change permission and changes them with its change permission.
	The page checks this before any request, because the server sees only the web application's credential.
	Changes through the API (the CLI, the Python client) follow the imaging server's own rules instead.
'''
from django.contrib.auth import get_permission_codename

from orthancapi.errors import orthanc_request_error

from ..models import PacsImagingServer
from ..remotesettings import RemoteSetting, RemoteSettingCollection, RemoteSettingForm, \
	remote_setting_formset_factory

CONFIGURATION_RESOURCE = 'sonador/configuration'

TAKEOVER_HOLD_RELEASE_SECONDS = 'DeferredDelete.TakeoverHoldReleaseSeconds'

LABELS = {
	TAKEOVER_HOLD_RELEASE_SECONDS: ('Deferred Deletion Lock Timeout',
		'Time the imaging server keeps uploads blocked for a resource after another worker takes over its '
		'deletion.'),
}

# The page's sections, in order, each with the keys it shows. A key the server lists but no section names
# goes in the last section, OTHER_SECTION.
SECTIONS = (
	('File Deletion', (TAKEOVER_HOLD_RELEASE_SECONDS,)),
)
OTHER_SECTION = 'Other'


def _model_permission(action):
	opts = PacsImagingServer._meta
	return '%s.%s' % (opts.app_label, get_permission_codename(action, opts))


VIEW_PERMISSION = _model_permission('view')
CHANGE_PERMISSION = _model_permission('change')


def _staff(user):
	return bool(user and user.is_active and user.is_staff)


def user_may_read_configuration(user):
	'''	An active staff user with the imaging server model's view or change permission
	'''
	return _staff(user) and (user.has_perm(VIEW_PERMISSION) or user.has_perm(CHANGE_PERMISSION))


def user_may_configure(user):
	'''	An active staff user with the imaging server model's change permission
	'''
	return _staff(user) and user.has_perm(CHANGE_PERMISSION)


def formset_sections(formset):
	'''	@returns [(heading, [form])] for the sections that have a form, in page order
	'''
	known = {key: heading for heading, keys in SECTIONS for key in keys}
	grouped = {}
	for form in formset.forms:
		grouped.setdefault(known.get(form.instance.uid, OTHER_SECTION), []).append(form)
	order = [heading for heading, _ in SECTIONS] + [OTHER_SECTION]
	return [(heading, grouped[heading]) for heading in order if heading in grouped]


class ImagingServerSettingMixin(object):
	resource_root = CONFIGURATION_RESOURCE

	def request_headers(self):
		return self.server.sonador_auth

	def error_message(self, details):
		'''	The `Message` of the imaging server's answer
		'''
		return orthanc_request_error(details).message


class ImagingServerSetting(ImagingServerSettingMixin, RemoteSetting):
	pass


class ImagingServerConfiguration(ImagingServerSettingMixin, RemoteSettingCollection):
	model = ImagingServerSetting


class ImagingServerSettingForm(RemoteSettingForm):
	model = ImagingServerSetting
	labels = LABELS
	units = {TAKEOVER_HOLD_RELEASE_SECONDS: 'seconds'}


ImagingServerSettingFormset = remote_setting_formset_factory(ImagingServerSettingForm, ImagingServerSetting)
