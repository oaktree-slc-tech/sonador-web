'''	Settings that a microservice server keeps and an administrator changes remotely: a remote object for
	one setting, a collection for the settings of a server, and the form and formset that edit them.

	The server publishes a configuration resource of this shape:

	*	`GET <root>`: a list of settings
	*	`GET`, `PUT` and `DELETE <root>/<key>`: one setting; `PUT` takes `{"Value": ...}` and `DELETE`
		returns the setting to its default. Each answers the setting as it now stands.

	A setting is a JSON object with `Key`, `Value`, `Default`, `Minimum`, `Maximum`, `IsSet`, `UpdatedAt`
	and `UpdatedBy`. When the server refuses a request, the message it gives is shown to the
	administrator. The message is read as an Acorn service gives it (`message`); a project whose server
	answers in another format overrides `error_message()`.

	The server keeps the only copy. Every request goes through `microservices.control`, and the module
	imports nothing from a project's apps; a project supplies the resource root, the control address,
	the credential and the reading of a refusal by subclassing.

	A write whose outcome is not known (no answer, a server error, or an answer that is not the setting)
	is reported as unconfirmed and
	never as refused: the server may have kept the change before the answer was lost.
'''
import logging, posixpath

from django import forms

from guru.errors import OperationError

from microservices.control import server_controlurl, server_controloperation_get, \
	server_controloperation_put, server_controloperation_delete
from microservices.forms import MicroserviceRemoteObjectForm, MicroserviceRemoteObjectFormset, \
	microservice_remoteobject_formset_factory
from microservices.helpers import request_error_details, request_error_message
from microservices.remote import MicroserviceRemoteObject, MicroserviceRemoteObjectCollection

logger = logging.getLogger(__name__)

UNREACHABLE_MESSAGE = 'The server could not be reached.'
REFUSED_MESSAGE = 'The server refused the request (status %s).'
SERVER_ERROR_MESSAGE = 'The server answered with an error (status %s).'
UNREADABLE_MESSAGE = 'The server gave an answer that could not be read.'
UNCONFIRMED_MESSAGE = 'The server did not confirm this change, so it may or may not have been saved. ' \
	'Reload the page to read the current value before trying again.'


class RemoteSettingError(Exception):
	'''	A request about a setting failed. `message` is the server's own message when it gave one.
		`unconfirmed` is True for a write whose outcome is not known.
	'''
	def __init__(self, message, status=None, unconfirmed=False):
		super().__init__(message)
		self.message = message
		self.status = status
		self.unconfirmed = unconfirmed


class RemoteServerMixin(object):
	'''	The address, credential and request options of the server a setting belongs to. Subclasses set
		`resource_root` and may override `control_server()`, `request_headers()` and `error_message()`.
	'''
	resource_root = None
	timeout = 10
	retry_limit = 1

	def control_server(self):
		return getattr(self.server, 'control', self.server)

	def request_headers(self):
		return None

	def request_options(self):
		return {'headers': self.request_headers(), 'timeout': self.timeout, 'retry_limit': self.retry_limit}

	def error_message(self, details):
		'''	The message the server gave for an answer with an error status.

			@input details (microservices.helpers.RequestErrorDetails): the failed request
			@returns str or None: None when the answer carries no message
		'''
		return request_error_message(details)

	def _remote_error(self, err, write=False):
		'''	The error to report for a failed control request.

			@input err (OperationError): exception raised by the control request
			@input write (bool): the request changes the setting
			@returns RemoteSettingError: unconfirmed for a write that the server did not refuse
		'''
		details = request_error_details(err)
		if write and details.outcome_unknown:
			return RemoteSettingError(UNCONFIRMED_MESSAGE, status=details.status, unconfirmed=True)
		if not details.answered:
			return RemoteSettingError(UNREACHABLE_MESSAGE)
		if details.status < 400:
			return RemoteSettingError(UNREADABLE_MESSAGE, status=details.status)
		return RemoteSettingError(self.error_message(details)
			or (REFUSED_MESSAGE if details.refused else SERVER_ERROR_MESSAGE) % details.status, status=details.status)

	def _request(self, call, *args, write=False, **kwargs):
		'''	@input write (bool): the request changes the setting; a failure that is not a refusal by the
				server (a 4xx status) is then reported as unconfirmed
			@raises RemoteSettingError
		'''
		if self.server is None or not self.resource_root:
			raise RemoteSettingError('No server or configuration resource is set.')
		try:
			return call(*args, **dict(self.request_options(), **kwargs))
		except OperationError as err:
			logger.info('Remote setting request to %s failed: %s' % (self.server, type(err).__name__))
			raise self._remote_error(err, write=write)


class RemoteSetting(RemoteServerMixin, MicroserviceRemoteObject):
	'''	One setting a server keeps
	'''
	uid_attr_name = 'Key'

	@property
	def resource(self):
		return posixpath.join(self.resource_root, self.uid)

	def _update(self, rdata):
		if not isinstance(rdata, dict) or rdata.get(self.uid_attr_name) != self.uid:
			raise RemoteSettingError('The server answered with an unexpected setting.')
		self._objectdata = dict(rdata)
		return self

	def _written(self, rdata):
		'''	Take the answer to a write. An answer that is not this setting leaves the outcome unknown.
		'''
		try:
			return self._update(rdata)
		except RemoteSettingError:
			raise RemoteSettingError(UNCONFIRMED_MESSAGE, unconfirmed=True)

	def refresh(self):
		return self._update(self._request(server_controloperation_get,
			server_controlurl(self.control_server(), resource=self.resource)))

	def save(self, value):
		'''	Ask the server to keep `value`. The setting then holds what the server answered.
			@raises RemoteSettingError
		'''
		rdata = self._request(server_controloperation_put, self.control_server(), {'Value': value},
			resource=self.resource, write=True)
		self._written(rdata)
		self.signalPostSave()
		return self

	def reset(self):
		'''	Return the setting to the server's default
			@raises RemoteSettingError
		'''
		self.signalPreDelete()
		self._written(self._request(server_controloperation_delete, self.control_server(), resource=self.resource,
			write=True))
		self.signalPostDelete()
		return self


class RemoteSettingCollection(RemoteServerMixin, MicroserviceRemoteObjectCollection):
	'''	The settings of one server, in the order the server lists them
	'''
	model = RemoteSetting

	def _init_collection_models(self):
		return [self.model(self.server, dict(item)) for item in self._objectdata
			if isinstance(item, dict) and item.get(self.model.uid_attr_name)]

	@classmethod
	def fetch(cls, server):
		'''	@raises RemoteSettingError
		'''
		collection = cls(server, [])
		rdata = collection._request(server_controloperation_get,
			server_controlurl(collection.control_server(), resource=cls.resource_root))
		if not isinstance(rdata, list):
			raise RemoteSettingError('The server answered with an unexpected list of settings.')
		return cls(server, list(rdata))

	def get(self, key):
		for setting in self:
			if setting.uid == key:
				return setting
		return None


def _value_field(setting, label, help_text):
	'''	A form field for the setting's value, of the type of its default, with the server's limits.
		None for a type the form does not edit.
	'''
	default = setting.json.get('Default')
	minimum, maximum = setting.json.get('Minimum'), setting.json.get('Maximum')
	options = {'required': False, 'label': label, 'help_text': help_text}
	if isinstance(default, bool):
		return None
	if isinstance(default, int):
		return forms.IntegerField(min_value=minimum, max_value=maximum, **options)
	if isinstance(default, float):
		return forms.FloatField(min_value=minimum, max_value=maximum, **options)
	if isinstance(default, str):
		return forms.CharField(**options)
	return None


class RemoteSettingForm(MicroserviceRemoteObjectForm):
	'''	The value of one setting, shown with the value the server uses. An empty value returns the
		setting to its default; an unchanged value sends nothing. The field takes its
		type and its limits from the server's answer; `labels` names the keys a project knows and `units`
		the unit of their values.
	'''
	model = RemoteSetting
	labels = {}
	units = {}

	Key = forms.CharField(widget=forms.HiddenInput, required=False)

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		setting = self.instance
		label, help_text = self.labels.get(setting.uid, (setting.uid, ''))
		field = _value_field(setting, label, help_text)
		self.editable = field is not None
		if field is not None:
			field.widget.attrs['placeholder'] = 'Default: %s' % setting.json.get('Default')
			self.fields['Value'] = field
		self.initial['Value'] = setting.json.get('Value')
		self.label, self.help_text = label, help_text
		self.unit = self.units.get(setting.uid, '')

	def clean(self):
		cleaned = super().clean()
		if cleaned.get('Key') != self.instance.uid:
			raise forms.ValidationError('The settings on the server have changed. Reload the page.')
		return cleaned

	def change(self):
		'''	What saving the form asks of the server: ('set', value), ('reset', None) or None
		'''
		if not self.editable or 'Value' not in self.cleaned_data:
			return None
		value, setting = self.cleaned_data['Value'], self.instance.json
		if value is None or value == '':
			return ('reset', None) if setting.get('IsSet') else None
		if value == setting.get('Value'):
			return None
		return ('set', value)

	def save(self):
		'''	Send the change to the server. A refusal or an unconfirmed outcome is added to the form's
			errors, and `unconfirmed` is set for the latter.
			@returns the change the server confirmed, or None
		'''
		self.unconfirmed = False
		change = self.change()
		if change is None:
			return None
		try:
			if change[0] == 'reset':
				self.instance.reset()
			else:
				self.instance.save(change[1])
		except RemoteSettingError as err:
			self.unconfirmed = err.unconfirmed
			self.add_error('Value' if 'Value' in self.fields else None, err.message)
			return None
		return change


class RemoteSettingFormset(MicroserviceRemoteObjectFormset):
	'''	The settings of one server: one form for each setting the server listed, whatever form counts
		were submitted. A form is bound to the setting of its position in the collection, and its hidden
		key must name that setting.
	'''
	def initial_form_count(self):
		return len(self.collection)

	def total_form_count(self):
		return len(self.collection)

	def save(self):
		'''	@returns [(key, change)] for the settings the server accepted
		'''
		return [(form.instance.uid, change) for form in self.forms for change in [form.save()] if change]


def remote_setting_formset_factory(form=RemoteSettingForm, model=RemoteSetting):
	return microservice_remoteobject_formset_factory(model, form=form, formset=RemoteSettingFormset, extra=0)
