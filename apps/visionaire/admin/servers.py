from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed, HttpResponseRedirect
from django.shortcuts import reverse
from django.template.response import TemplateResponse
from django.urls import path
from django.utils.html import format_html

from guru.helpers import gsetting

from secure.models import ApiAccess, ApiAccessToken
from secure.admin import ApiAccessAdmin, ApiAccessTokenAdmin

from ..auth.models import SocialAuthorizationServer, PacsImagingServerGroupAuthorization
from ..models import PacsImagingServer, DicomImagingModality, RemoteDICOMwebServer
from ..remotesettings import RemoteSettingError
from .serverconfig import ImagingServerConfiguration, ImagingServerSettingFormset, formset_sections, \
	user_may_configure, user_may_read_configuration


class PacsImagingServerGroupAuthorizationInline(admin.TabularInline):
	model = PacsImagingServerGroupAuthorization
	extra = 0
	autocomplete_fields = ('group',)


class DicomModalityAdminInline(admin.TabularInline):
	model = DicomImagingModality
	extra = 0


class RemoteDICOMWebServerAdminInline(admin.StackedInline):
	model = RemoteDICOMwebServer
	extra = 0
	exclude = ('default',)
	fields = (
		'name',
		('scheme', 'hostname', 'port'),
		'description',
		('username', 'password'),
	)


class PacsImagingServerAdmin(admin.ModelAdmin):
	'''	Admin instance for accessing and managing PACS servers from Sonador
	'''
	list_display = ('server_id', 'name', 'active', 'hostname',  'port', 'description', 'admin_pacs_server_admin')
	list_filter = ('active',)
	search_fields = ('name', 'hostname', 'description')
	
	inlines = (PacsImagingServerGroupAuthorizationInline, DicomModalityAdminInline, RemoteDICOMWebServerAdminInline)
	change_form_template = 'admin/visionaire/pacsimagingserver/change_form.html'
	configuration_template = 'admin/visionaire/pacsimagingserver/server_configuration.html'

	class Media:
		css = { 'all': ('css/sonador.admin.css',) }

	def get_urls(self):
		return [
			path('<path:object_id>/configuration/', self.admin_site.admin_view(self.server_configuration_view),
				name='visionaire_pacsimagingserver_configuration'),
		] + super().get_urls()

	def change_view(self, request, object_id, form_url='', extra_context=None):
		extra_context = dict(extra_context or {})
		server = self.get_object(request, unquote(object_id))
		if server is not None and user_may_read_configuration(request.user):
			extra_context['server_configuration_url'] = reverse(
				'%s:visionaire_pacsimagingserver_configuration' % self.admin_site.name, args=(server.pk,))
		return super().change_view(request, object_id, form_url=form_url, extra_context=extra_context)

	def server_configuration_view(self, request, object_id):
		'''	The settings the Sonador plugin keeps on this imaging server (oak-tree/medical-imaging/sonador#86).
			The server is the one named in the URL. A staff user reads them with the imaging server model's
			view or change permission and saves them with its change permission. The checks run before any
			request to the server.
		'''
		server = self.get_object(request, unquote(object_id))
		if server is None:
			return self._get_obj_does_not_exist_redirect(request, self.opts, object_id)
		if not user_may_read_configuration(request.user):
			raise PermissionDenied
		if request.method not in ('GET', 'POST'):
			return HttpResponseNotAllowed(['GET', 'POST'])
		can_change = user_may_configure(request.user)
		if request.method == 'POST' and not can_change:
			raise PermissionDenied

		formset, error = None, None
		try:
			collection = ImagingServerConfiguration.fetch(server)
		except RemoteSettingError as err:
			collection, error = None, err.message

		if collection is not None:
			if request.method == 'POST':
				formset = ImagingServerSettingFormset(request.POST, collection=collection, prefix='settings')
				if formset.is_valid():
					changes = formset.save()
					for key, (action, value) in changes:
						description = 'reset to its default' if action == 'reset' else 'set to %s' % value
						self.log_change(request, server, 'Server configuration: %s %s.' % (key, description))
						messages.success(request, 'Server configuration: %s %s.' % (key, description))
					if not any(form.errors for form in formset.forms):
						if not changes:
							messages.info(request, 'No server configuration value was changed.')
						return HttpResponseRedirect(request.path)
				failed = [form for form in formset.forms if form.errors]
				if any(getattr(form, 'unconfirmed', False) for form in failed):
					messages.warning(request, 'A server configuration change could not be confirmed. Reload the page '
						'to read the current values before trying again.')
				if any(not getattr(form, 'unconfirmed', False) for form in failed):
					messages.error(request, 'A server configuration value was not saved. See the message below.')
			else:
				formset = ImagingServerSettingFormset(collection=collection, prefix='settings')
				# Without the change permission the values are shown as text, not as fields
				if not can_change:
					for form in formset.forms:
						form.editable = False

		context = dict(self.admin_site.each_context(request),
			title='Advanced configuration: %s' % server.name,
			subtitle=None,
			opts=self.opts,
			original=server,
			server=server,
			formset=formset,
			sections=formset_sections(formset) if formset is not None else [],
			error=error,
			can_change=can_change,
			change_url=reverse('%s:visionaire_pacsimagingserver_change' % self.admin_site.name, args=(server.pk,)),
		)
		return TemplateResponse(request, self.configuration_template, context)

	@admin.display(description='Server ID')
	def server_id(self, obj):
		return obj.pk

	def get_list_display(self, request):
		'''	The "Admin" column links to Orthanc Explorer 2 only for a user who can open it (an attached
			superuser, `PacsImagingServer.user_may_launch_web_applications`)
		'''
		user = request.user

		@admin.display(description='')
		def admin_pacs_server_admin(obj):
			return self.admin_pacs_server_admin(obj, user)

		return [admin_pacs_server_admin if field == 'admin_pacs_server_admin' else field
			for field in super().get_list_display(request)]

	def admin_pacs_server_admin(self, obj, user):
		'''	Link to Orthanc Explorer 2 on the server, for a user who can open it
		'''
		if not obj.user_may_launch_web_applications(user):
			return ''
		return format_html('<a href="{}" target="_blank">{}</a>',
				reverse('auth-service:orthanc-admin-redirect', args=(obj.pk,)), 'Admin')

	def admin_pacs_server_explorer(self, obj, user):
		'''	Link to the legacy Orthanc explorer on the server, for a user who can open it
		'''
		if not obj.user_may_launch_web_applications(user):
			return ''
		return format_html('<a href="{}" target="_blank">{}</a>',
				reverse('auth-service:orthanc-explorer-redirect', args=(obj.pk,)), 'Explorer')


class ImagingServerAdminMixin(object):
	'''	Mixin instance which can be used to manage interactions with Orthanc API resources
	'''
	def get_readonly_fields(self, request, obj=None):
		rfields = super(ImagingServerAdminMixin, self).get_readonly_fields(request, obj=obj)
		if obj and obj.pk:
			rfields = ('server', 'name') + tuple(rfields)

		return rfields
