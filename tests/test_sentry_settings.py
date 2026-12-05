"""Sentry must start with a DSN and keep personal data out of the events it sends."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]

# Runs in a fresh interpreter because config.settings calls sentry_sdk.init at import.
# A view that raises is served through the production ASGI application (what Daphne
# runs); the envelope the SDK would send is captured instead of leaving the process.
PROBE = """
import asyncio, json, sys, types
import django
from django.conf import settings
django.setup()
import sentry_sdk
from asgiref.testing import ApplicationCommunicator
from django.db import connection
from django.urls import path
from django.views.decorators.csrf import csrf_exempt


class SignedInUser:
    pk = 7
    email = 'person@example.com'
    is_authenticated = True

    def get_username(self):
        return 'person-username'


@csrf_exempt
def boom(request):
    # What AuthenticationMiddleware/JWT auth would attach for a signed-in caller.
    request.user = SignedInUser()
    with connection.cursor() as cursor:
        cursor.execute('SELECT %s', ['sql-param-marker'])
    raise RuntimeError('probe')


urls = types.ModuleType('probe_urls')
urls.urlpatterns = [path('boom/', boom)]
sys.modules['probe_urls'] = urls
settings.ROOT_URLCONF = 'probe_urls'

client = sentry_sdk.get_client()
sent = []
client.transport.capture_envelope = sent.append

from config.asgi import application


async def call():
    body = json.dumps({'phone': '+998901112233', 'otp': '123456'}).encode()
    scope = {
        'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'POST',
        'scheme': 'http', 'path': '/boom/', 'raw_path': b'/boom/', 'query_string': b'q=1', 'root_path': '',
        'headers': [(b'host', b'testserver'), (b'content-type', b'application/json'),
                    (b'cookie', b'sessionid=cookie-secret; theme=dark')],
        'client': ('127.0.0.1', 5000), 'server': ('testserver', 80),
    }
    app = ApplicationCommunicator(application, scope)
    await app.send_input({'type': 'http.request', 'body': body, 'more_body': False})
    start = await app.receive_output(10)
    await app.receive_output(10)
    return start['status']


status = asyncio.run(call())
client.flush()
items = [item for envelope in sent for item in envelope.items]
events = [item.payload.json for item in items if item.type == 'event']
telemetry = [item.payload.json for item in items if item.type != 'event' and item.payload.json is not None]
print(json.dumps({'status': status, 'database': connection.settings_dict['NAME'], 'active': client.is_active(),
                  'environment': client.options['environment'],
                  'data_collection': client.options['data_collection'], 'events': events,
                  'telemetry': telemetry}))
"""


def test_sentry_telemetry_omits_user_cookies_body_and_sql_params(db):
    from django.db import connection

    env = {
        **os.environ,
        'DJANGO_SETTINGS_MODULE': 'config.settings',
        # Unroutable address; the transport is replaced before anything is sent.
        'SENTRY_DSN': 'https://public@127.0.0.1:9/1',
        'SENTRY_ENVIRONMENT': 'test-env',
        'SENTRY_AGENT_HINTS': '0',
        # Sample every trace so database spans are emitted and can be inspected.
        'SENTRY_TRACES_SAMPLE_RATE': '1.0',
        'DEBUG': 'True',
        'ALLOWED_HOSTS': 'testserver',
        'USE_MINIO': 'False',
        'CACHE_URL': '',
        'REDIS_URL': '',
        # The probe's SELECT goes to pytest-django's throwaway test database only.
        'DB_NAME': connection.settings_dict['NAME'],
    }
    result = subprocess.run(
        [sys.executable, '-c', PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report['status'] == 500
    assert report['active'] is True
    assert report['environment'] == 'test-env'
    assert len(report['events']) == 1
    event = report['events'][0]
    assert event['exception']['values'][-1]['value'] == 'probe'
    telemetry = json.dumps(report['telemetry'])
    assert 'SELECT %s' in telemetry, 'expected a database span in the sampled trace'
    assert report['database'] == connection.settings_dict['NAME']
    payload = json.dumps(event) + telemetry
    for secret in ('person@example.com', 'person-username', 'cookie-secret', '123456', '+998901112233',
                   'sql-param-marker'):
        assert secret not in payload
    assert not event.get('user')
    request = event['request']
    assert request['method'] == 'POST'
    assert request['url'].endswith('/boom/')
    assert not request.get('cookies')
    assert 'data' not in request
    # The SDK resolves data_collection itself (defaults filled in): the effective policy.
    collection = report['data_collection']
    assert collection['database_query_data'] is False
    assert collection['frame_context_lines'] == 5
