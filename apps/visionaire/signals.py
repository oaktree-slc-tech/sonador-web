'''	Signals and event handlers
'''
import logging

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save

from django.contrib.sites.models import Site

from wgtauth.social.models import SocialAppProvider

from .auth.models import SocialAuthorizationServer
from .models.branding import SonadorSite

logger = logging.getLogger(__name__)


def authserver_check_token_validate(instance, instance_presave):
	'''	Check the authentication server to determine if the validate_token field changed.
		If so, disable token validation for any IdP instances which use the provider.
	'''
	# Token validation being removed from the provider instance: disable validation
	# for all affected IdP instances.
	if not instance.validate_token:

		# Retrieve social authorization servers with remote IdP token validation enabled
		for _idp in instance.socialauthorizationserver_set.filter(enable_idp_token_validation=True):

			# Disable and save
			_idp.enable_idp_token_validation = False
			_idp.save()


def oauth_provider_pre_save(sender, instance, *args, **kwargs):
	'''	Trigger checks and data synchroniztaion on IdP instances as a result of updates
		to the provider.
	'''
	try:

		# Retrieve instance of the provider from the database for comparison
		instance_presave = type(instance).objects.get(pk=instance.pk)

		# Ensure consistent token validation settings
		authserver_check_token_validate(instance, instance_presave)

	except type(instance).DoesNotExist: pass



def clear_site_lookups(sender, instance, *args, **kwargs):
	'''	Drop every cached sites framework lookup. Django caches by request host, with its port, so
		removing only the edited site's id and domain would leave those entries stale. Sonador's
		own resolution (`visionaire.sites`) reads the database on each request and does not use
		this cache.
	'''
	Site.objects.clear_cache()



def user_deactivating(sender, instance, using=None, update_fields=None, **kwargs):
	'''	Note whether this save deactivates an active account. The stored state is read before the write
		replaces it, on the database the save is written to.
	'''
	instance._retire_cached_decisions = instance.pk is not None and not instance.is_active \
		and (update_fields is None or 'is_active' in update_fields) \
		and sender._default_manager.using(using).filter(pk=instance.pk, is_active=True).exists()


def user_deactivated(sender, instance, using=None, **kwargs):
	'''	Retire cached Orthanc authorization decisions once the deactivation is written and committed
	'''
	if instance.__dict__.pop('_retire_cached_decisions', False):
		retire_cached_decisions(using)


def user_deleted(sender, instance, using=None, **kwargs):
	'''	Retire cached Orthanc authorization decisions once the deletion is committed
	'''
	retire_cached_decisions(using)


def retire_cached_decisions(using):
	'''	Replace the generation of cached decisions after the current transaction commits, or at once
		under autocommit. Nothing is replaced if the transaction rolls back.
	'''
	from .auth.views.service.orthanc_auth import advance_auth_response_generation
	transaction.on_commit(advance_auth_response_generation, using=using)


# Connect signals for processing
pre_save.connect(oauth_provider_pre_save, sender=SocialAppProvider)

# Saving or deleting the subclass does not signal `Site`, whose own receivers clear the cache
pre_save.connect(clear_site_lookups, sender=SonadorSite)
pre_delete.connect(clear_site_lookups, sender=SonadorSite)

# A credential does not outlive its account, including a decision cached while the account was active
pre_save.connect(user_deactivating, sender=get_user_model())
post_save.connect(user_deactivated, sender=get_user_model())
post_delete.connect(user_deleted, sender=get_user_model())
