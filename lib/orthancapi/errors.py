'''	Reader for the errors an Orthanc server gives in answer to a request sent through
	`microservices.control`.

	Orthanc, and the Sonador plugin's routes, answer a refused request with a JSON object. `Message`
	describes the refusal. Orthanc's own routes may add `Details` and the numeric `OrthancStatus`;
	the plugin's routes may add `Reason`, a short code for the kind of refusal.
'''
from collections import namedtuple

from microservices.helpers import RequestErrorDetails, request_error_details

ORTHANC_ERROR_MESSAGE = 'Message'
ORTHANC_ERROR_DETAILS = 'Details'
ORTHANC_ERROR_STATUS = 'OrthancStatus'
ORTHANC_ERROR_REASON = 'Reason'


class OrthancRequestError(namedtuple('OrthancRequestError',
		('status', 'message', 'details', 'orthanc_status', 'reason', 'request'))):
	'''	What an Orthanc server answered to a failed request.

		@attribute status (int or None): HTTP status of the answer, None when no answer arrived
		@attribute message (str or None): the server's description of the refusal
		@attribute details (str or None): further description, when the server gave one
		@attribute orthanc_status (int or None): Orthanc's own error code
		@attribute reason (str or None): the plugin's code for the kind of refusal
		@attribute request (microservices.helpers.RequestErrorDetails): the request error it was read from
	'''
	__slots__ = ()

	@property
	def refused(self):
		'''	@returns bool: True if the server answered that it did not carry out the request
		'''
		return self.request.refused

	@property
	def outcome_unknown(self):
		'''	@returns bool: True if the request may or may not have been carried out
		'''
		return self.request.outcome_unknown


def _member(body, name, types):
	value = body.get(name)
	return value if isinstance(value, types) and not isinstance(value, bool) and value != '' else None


def orthanc_request_error(err):
	'''	Read what an Orthanc server answered to a failed request.

		@input err (Exception or microservices.helpers.RequestErrorDetails): exception raised by a
			request method of `microservices.control`, or the details already read from it

		@returns OrthancRequestError: its members are None where the answer did not give them
	'''
	request = err if isinstance(err, RequestErrorDetails) else request_error_details(err)
	body = request.json

	return OrthancRequestError(request.status,
		_member(body, ORTHANC_ERROR_MESSAGE, str), _member(body, ORTHANC_ERROR_DETAILS, str),
		_member(body, ORTHANC_ERROR_STATUS, int), _member(body, ORTHANC_ERROR_REASON, str), request)
