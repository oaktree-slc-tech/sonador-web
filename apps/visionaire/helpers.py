from guru.helpers import gsetting
from wgtauth.services.apisettings import ACCESS_TOKEN_MAX_AGE, \
	API_REFERRER_REFERER_HEADER, API_AUTHORIZATION_HEADER, API_ACCESS_APITOKEN_QSPARAM, \
	API_ACCESS_TOKEN_QSPARAM, API_ACCESS_SERVER_TOKEN


SESSION_SALT = gsetting('SESSION_SALT', 'sonador-session-salt')

# Cookie in which the imaging server keeps the session token of a browser that opened one of its web
# applications (Orthanc Explorer 2, the legacy explorer) from Sonador. The authorization plugin
# forwards its value with the cookie's name as the token key.
ORTHANC_SESSION_COOKIE = 'sonador-orthanc-session'
