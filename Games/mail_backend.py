from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend
from django.core.mail.backends.smtp import EmailBackend as SMTPBackend

import io
import logging
from email.generator import BytesGenerator

logger = logging.getLogger(__name__)

def message_bytes(message):
    buffer = io.BytesIO()
    BytesGenerator(buffer, mangle_from_=False).flatten(message.message(), linesep='\r\n')
    return buffer.getvalue()

def send_via_ses_api(message):
    client = apps.get_app_config('Games').aws_email_client
    client.send_raw_email(Source=message.from_email, Destinations=message.recipients(), RawMessage={'Data': message_bytes(message)})

def send_via_ses_smtp(message):
    host = settings.SES_SMTP_HOST
    port = settings.SES_SMTP_PORT
    username = settings.SES_SMTP_USER
    password = settings.SES_SMTP_PASSWORD
    timeout = settings.SES_SMTP_TIMEOUT
    backend = SMTPBackend(host=host, port=port, username=username, password=password, use_tls=True, timeout=timeout, fail_silently=False)
    backend.send_messages([message])

def send_via_local_smtp(message):
    SMTPBackend(fail_silently=False).send_messages([message])

SEND_METHODS = {
    'ses_api': send_via_ses_api,
    'ses_smtp': send_via_ses_smtp,
    'local_smtp': send_via_local_smtp
}

class FallbackEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.methods = settings.EMAIL_METHODS
        if not self.methods:
            raise ImproperlyConfigured('EMAIL_METHODS is empty.')
        unknown = [method for method in self.methods if method not in SEND_METHODS]
        if unknown:
            raise ImproperlyConfigured(f'Unknown EMAIL_METHODS: {", ".join(unknown)}')

    def send_messages(self, email_messages):
        sent = 0
        for message in email_messages:
            if message.recipients() and self.send_one(message):
                sent += 1
        return sent

    def send_one(self, message):
        recipients = ', '.join(message.recipients())
        for (i, method) in enumerate(self.methods):
            try:
                SEND_METHODS[method](message)
                return True
            except Exception as error:
                if i + 1 < len(self.methods):
                    logger.warning(f'Sending email "{message.subject}" to "{recipients}" via "{method}" failed; trying {self.methods[i+1]}.', exc_info=True)
                    continue
                error.add_note(f'Every email method failed ({", ".join(self.methods)}) for "{message.subject}" to {recipients}.')
                if self.fail_silently:
                    logger.error(f'Sending email "{message.subject}" to {recipients} failed.', exc_info=True)
                    return False
                raise
