
import asyncio
import http.client
import io
import logging
import threading
import time
import unittest
from unittest.mock import patch, AsyncMock, MagicMock
import json
import os
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from queue import Queue
from get_docker_secret import get_docker_secret
import meross_iot_rest
from meross_iot.manager import MerossManager
from meross_iot.model.enums import OnlineStatus
from meross_iot.model.exception import CommandError, CommandTimeoutError
from meross_iot.model.http.device import HttpDeviceInfo
from meross_iot.model.http.error_codes import ErrorCodes
from meross_iot.model.http.exception import (
    BadLoginException, HttpApiError, TokenExpiredException, TooManyTokensException, WrongMFA,
)
from meross_iot.model.push.online import OnlinePushNotification
from waitress import create_server
from meross_iot_rest import app, Command, CommandResult, MerossWorker, Outcome

BROWSER_HEADERS = {'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'}


class MerossIotRestTestCase(unittest.TestCase):

    def setUp(self):
        app.config['TESTING'] = True
        self.client = app.test_client()
        worker_patch = patch('meross_iot_rest.worker')
        self.worker = worker_patch.start()
        self.addCleanup(worker_patch.stop)

    def tearDown(self):
        pass

    def test_index(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'Hello to MerossIOT REST!')

    def test_healthcheck_ok(self):
        response = self.client.get('/healthcheck')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'OK', response.data)

    def test_healthcheck_not_ok(self):
        self.worker.connected = False
        response = self.client.get('/healthcheck')
        self.assertEqual(response.status_code, 500)
        self.assertIn(b'Not connected to Meross', response.data)

    def test_sockets_operation_on(self):
        response = self.client.get('/sockets/on/1')
        self.assertEqual(response.status_code, 202)
        self.worker.submit.assert_called_once_with('on', 1, read_state=False)

    def test_sockets_operation_off(self):
        response = self.client.get('/sockets/off/2')
        self.assertEqual(response.status_code, 202)
        self.worker.submit.assert_called_once_with('off', 2, read_state=False)

    def test_sockets_operation_toggle(self):
        response = self.client.get('/sockets/toggle/0')
        self.assertEqual(response.status_code, 202)
        self.worker.submit.assert_called_once_with('toggle', 0, read_state=False)

    def test_sockets_operation_unavailable(self):
        self.worker.submit.return_value = None
        response = self.client.get('/sockets/on/1')
        self.assertEqual(response.status_code, 503)

    def test_sockets_operation_invalid_while_unavailable(self):
        self.worker.submit.return_value = None
        self.assertEqual(self.client.get('/sockets/on/3').status_code, 400)

    def test_livez(self):
        self.worker.is_alive.return_value = True
        self.assertEqual(self.client.get('/livez').status_code, 200)
        self.worker.is_alive.return_value = False
        self.assertEqual(self.client.get('/livez').status_code, 500)

    def test_sockets_operation_invalid_operation(self):
        response = self.client.get('/sockets/invalid_op/1')
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Invalid operation', response.data)

    def test_sockets_operation_invalid_socket_no_str(self):
        response = self.client.get('/sockets/on/abc')
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Invalid socket number', response.data)
        
    def test_sockets_operation_invalid_socket_no_out_of_bounds(self):
        response = self.client.get('/sockets/on/3')
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Socket number out of bounds', response.data)


    def test_browser_gets_the_result(self):
        cases = (
            (CommandResult(Outcome.DONE, {1: True}), 200, {"status": "done", "sockets": {"1": "on"}}),
            (CommandResult(Outcome.DONE, {1: True, 2: False}), 200,
             {"status": "done", "sockets": {"1": "on", "2": "off"}}),
            (CommandResult(Outcome.DONE, {1: None}), 200, {"status": "done", "sockets": {"1": "unknown"}}),
            (CommandResult(Outcome.FAILED), 502, None),
            (CommandResult(Outcome.NOT_SENT), 503, None),
            (CommandResult(Outcome.UNKNOWN), 504, None),
        )
        for result, status, body in cases:
            with self.subTest(result=result):
                command = Command('toggle', 1)
                command.finish(*result)
                self.worker.submit.return_value = command
                response = self.client.get('/sockets/toggle/1', headers=BROWSER_HEADERS)
                self.worker.submit.assert_called_with('toggle', 1, read_state=True)
                self.assertEqual(response.status_code, status)
                if body:
                    self.assertEqual(response.json, body)
                else:
                    self.assertIn('error', response.json)

    def test_script_does_not_wait(self):
        self.worker.submit.return_value = Command('on', 1)
        for headers in ({}, {'Accept': '*/*'}, {'Accept': 'application/json'}):
            with self.subTest(headers=headers):
                self.assertEqual(self.client.get('/sockets/on/1', headers=headers).status_code, 202)

    def test_browser_stops_waiting_when_the_worker_hangs(self):
        self.worker.submit.return_value = Command('on', 1)
        with patch('meross_iot_rest.COMMAND_MAX_AGE', -0.99):
            response = self.client.get('/sockets/on/1', headers=BROWSER_HEADERS)
        self.assertEqual(response.status_code, 504)

    def test_health_endpoints_answer_while_requests_wait(self):
        self.worker.connected = True
        self.worker.is_alive.return_value = True
        command = Command('on', 1)
        self.worker.submit.return_value = command
        server = create_server(app, host='127.0.0.1', port=0)
        threading.Thread(target=server.run, daemon=True).start()
        self.addCleanup(server.task_dispatcher.shutdown)

        def get(path, headers=None):
            url = f'http://127.0.0.1:{server.effective_port}{path}'
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=2) as response:
                return response.status

        statuses = Queue()
        # More than Waitress has threads.
        for _ in range(6):
            threading.Thread(target=lambda: statuses.put(get('/sockets/on/1', BROWSER_HEADERS)), daemon=True).start()
        # Those over the limit don't wait.
        self.assertEqual([statuses.get(timeout=2) for _ in range(4)], [202] * 4)
        self.assertEqual(get('/livez'), 200)
        self.assertEqual(get('/healthcheck'), 200)
        self.assertTrue(statuses.empty())
        command.finish(Outcome.DONE, {1: True})
        self.assertEqual([statuses.get(timeout=2) for _ in range(2)], [200] * 2)


class LibraryLogFilterTestCase(unittest.IsolatedAsyncioTestCase):

    async def test_drops_only_the_enrollment_failure(self):
        device = MagicMock(online_status=OnlineStatus.OFFLINE, device_type='unknown', dev_name='example')

        with self.assertLogs('meross_iot.manager', level='WARNING') as logs:
            # The library's own code, so that a reworded message fails this test.
            enrolled = await MerossManager._async_enroll_new_http_dev(MagicMock(), device)
            logging.getLogger('meross_iot.manager').warning("Another warning")

        self.assertIsNone(enrolled)
        self.assertEqual(logs.output, ['WARNING:meross_iot.manager:Another warning'])


def http_error(status, headers=None, body=b''):
    return urllib.error.HTTPError(
        'https://discord.example/webhook', status, 'example', headers or {}, io.BytesIO(body))


class DiscordTestCase(unittest.TestCase):

    def setUp(self):
        self.configure(DISCORD_WEBHOOK_URL='https://discord.example/webhook', discord_queue=Queue())
        urlopen_patch = patch('meross_iot_rest.urllib.request.urlopen')
        self.urlopen = urlopen_patch.start()
        self.addCleanup(urlopen_patch.stop)
        meross_iot_rest.shutdown_requested.clear()
        self.addCleanup(meross_iot_rest.shutdown_requested.clear)

    def configure(self, **values):
        patcher = patch.multiple(meross_iot_rest, **values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_sender(self):
        """Sends what is queued without really waiting, and returns the waits."""
        meross_iot_rest.discord_queue.put(None)
        with patch.object(meross_iot_rest.shutdown_requested, 'wait') as wait:
            meross_iot_rest.run_discord_sender()
        return [call.args[0] for call in wait.call_args_list]

    def attempts(self):
        """The embed of each attempt."""
        return [json.loads(call.args[0].data)['embeds'][0] for call in self.urlopen.call_args_list]

    def titles(self):
        return [embed['title'] for embed in self.attempts()]

    def test_skipped_without_webhook(self):
        self.configure(DISCORD_WEBHOOK_URL=None)
        meross_iot_rest.notify_error("example")
        self.run_sender()
        self.urlopen.assert_not_called()

    def test_sent_with_app_identity(self):
        self.configure(APP_NAME='Meross Test App', APP_VERSION='1.2.3', HOSTNAME='example-pod')
        meross_iot_rest.notify_error("Meross initialization failed")
        self.assertEqual(self.run_sender(), [])

        request = self.urlopen.call_args.args[0]
        payload = json.loads(request.data)
        self.assertEqual(payload["username"], "Meross Test App")
        self.assertEqual(payload["embeds"][0]["title"], "Meross initialization failed")
        self.assertEqual(payload["embeds"][0]["description"], "An error occurred. Check the application logs.")
        self.assertEqual(payload["embeds"][0]["footer"]["text"], "Meross Test App 1.2.3 | example-pod")
        self.assertEqual(request.get_header("User-agent"), "meross-iot-rest/1.2.3")

    def test_temporary_failure_is_retried_in_order(self):
        for error in (urllib.error.URLError("DNS failure"), http_error(503)):
            with self.subTest(error=error):
                self.urlopen.reset_mock()
                self.urlopen.side_effect = [error, MagicMock(), MagicMock()]
                meross_iot_rest.notify_error("first")
                meross_iot_rest.notify_business_event("second", "message")
                self.assertEqual(self.run_sender(), [2])
                self.assertEqual(self.titles(), ["first", "first", "second"])

    def test_failure_a_retry_cannot_fix_or_could_duplicate_is_not_retried(self):
        for error in (http_error(400), http_error(404), ValueError("bad url"),
                      TimeoutError("timed out"), http.client.RemoteDisconnected("no response")):
            with self.subTest(error=error):
                self.urlopen.reset_mock()
                self.urlopen.side_effect = [error, MagicMock()]
                meross_iot_rest.notify_error("first")
                meross_iot_rest.notify_business_event("second", "message")
                with self.assertLogs(level='WARNING'):
                    self.assertEqual(self.run_sender(), [])
                self.assertEqual(self.titles(), ["first", "second"])

    def test_delay_doubles_up_to_the_maximum_until_the_limit(self):
        self.urlopen.side_effect = urllib.error.URLError("no network")
        now = 1000.0

        def wait(seconds):
            nonlocal now
            now += seconds
            waits.append(seconds)

        waits = []
        with patch('meross_iot_rest.time.monotonic', side_effect=lambda: now), \
                patch.object(meross_iot_rest.shutdown_requested, 'wait', wait), \
                self.assertLogs(level='WARNING') as logs:
            meross_iot_rest.notify_error("first")
            meross_iot_rest.notify_error("second")
            meross_iot_rest.discord_queue.put(None)
            meross_iot_rest.run_discord_sender()

        self.assertEqual(waits[:6], [2, 4, 8, 16, 30, 30])
        self.assertLessEqual(sum(waits), 300)
        # The second one waited behind the first, so it has little time left, not another 5 minutes.
        self.assertEqual(len(logs.output), 2)
        self.assertIn("second", self.titles())

    def test_message_past_its_limit_gets_one_attempt(self):
        self.configure(DISCORD_RETRY_FOR=0)
        self.urlopen.side_effect = urllib.error.URLError("no network")
        meross_iot_rest.notify_error("example")
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.run_sender(), [])
        self.assertEqual(self.titles(), ["example"])

    def test_rate_limit_respects_retry_after(self):
        for headers, expected in (({'Retry-After': '7'}, 7), ({'Retry-After': '1'}, 2), ({}, 2),
                                  ({'Retry-After': 'Wed, 21 Oct 2015 07:28:00 GMT'}, 2)):
            with self.subTest(headers=headers):
                self.urlopen.side_effect = [http_error(429, headers), MagicMock()]
                meross_iot_rest.notify_error("example")
                self.assertEqual(self.run_sender(), [expected])

    def test_rate_limit_longer_than_the_limit_gives_up(self):
        self.urlopen.side_effect = [http_error(429, {'Retry-After': '3600'})]
        meross_iot_rest.notify_error("example")
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.run_sender(), [])

    def test_timestamp_is_the_time_of_the_event(self):
        self.urlopen.side_effect = [urllib.error.URLError("no network"), MagicMock()]
        before = datetime.now(timezone.utc)
        meross_iot_rest.notify_error("example")
        after = datetime.now(timezone.utc)
        time.sleep(0.01)
        self.run_sender()

        timestamps = [datetime.fromisoformat(embed['timestamp']) for embed in self.attempts()]
        self.assertEqual(len(timestamps), 2)
        for timestamp in timestamps:
            self.assertTrue(before <= timestamp <= after)

    def test_logs_the_failure_detail(self):
        unreadable = http_error(400)
        unreadable.read = MagicMock(side_effect=OSError("reset"))
        for error, detail in ((http_error(400, body=b'{"message":"invalid webhook"}'),
                               'status 400: {"message":"invalid webhook"}'),
                              (unreadable, 'status 400'),
                              (TimeoutError("timed out"), 'TimeoutError: timed out')):
            with self.subTest(detail=detail):
                self.urlopen.side_effect = [error]
                meross_iot_rest.notify_error("example")
                with self.assertLogs(level='WARNING') as logs:
                    self.run_sender()
                self.assertTrue(logs.output[0].endswith(f"'example' not sent, giving up: {detail}"), logs.output[0])

    def test_malformed_webhook_url_is_not_logged(self):
        self.urlopen.side_effect = http.client.InvalidURL("'/api/web hooks/1/example-token'")
        for url in ('discord.example/api/webhooks/1/example-token',  # Request raises ValueError
                    'https://discord.example/api/web hooks/1/example-token'):
            with self.subTest(url=url):
                self.configure(DISCORD_WEBHOOK_URL=url)
                meross_iot_rest.notify_error("example")
                with self.assertLogs(level='WARNING') as logs:
                    self.run_sender()
                self.assertIn("check the Discord webhook URL", logs.output[0])
                self.assertNotIn("example-token", logs.output[0])

    def test_shutdown_warns_about_unsent_messages(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.configure(DISCORD_FLUSH_TIMEOUT=0.05, worker=MagicMock(), serve=MagicMock())
        for sender, warned in ((release.wait, True), (lambda: None, False)):
            with self.subTest(warned=warned), \
                    patch('meross_iot_rest.run_discord_sender', sender), \
                    patch('meross_iot_rest.signal.signal'), \
                    patch('meross_iot_rest.logging.shutdown'), \
                    patch('meross_iot_rest.os._exit') as mock_exit, \
                    self.assertLogs(level='INFO') as logs:
                meross_iot_rest.main()
                mock_exit.assert_called_once_with(0)
                self.assertEqual(any("before all Discord messages" in line for line in logs.output), warned)

    def test_shutdown_ends_the_wait_and_tries_each_message_once(self):
        self.configure(DISCORD_RETRY_MIN=30)
        attempted = threading.Event()

        def fail(*args, **kwargs):
            attempted.set()
            raise urllib.error.URLError("no network")

        self.urlopen.side_effect = fail
        meross_iot_rest.notify_error("first")
        meross_iot_rest.notify_error("second")
        sender = threading.Thread(target=meross_iot_rest.run_discord_sender, daemon=True)
        sender.start()
        self.assertTrue(attempted.wait(5))
        time.sleep(0.05)  # let it start waiting
        self.assertEqual(self.titles(), ["first"])

        meross_iot_rest.shutdown_requested.set()
        meross_iot_rest.notify_business_event("stopped", "message")
        meross_iot_rest.discord_queue.put(None)
        sender.join(timeout=1)
        self.assertFalse(sender.is_alive())
        self.assertEqual(self.titles(), ["first", "first", "second", "stopped"])


class DeviceOperationTestCase(unittest.IsolatedAsyncioTestCase):

    async def test_failure_notification_names_the_operation_but_not_the_error_text(self):
        device = MagicMock(async_update=AsyncMock(side_effect=CommandTimeoutError("private", "example", 1)))

        with patch('meross_iot_rest.notify_error') as notify_error, self.assertLogs(level='ERROR'):
            await meross_iot_rest.devices_operation_async(device, Command('toggle', 1))

        notify_error.assert_called_once_with(
            "Meross device operation failed", "toggle, socket 1: CommandTimeoutError. Check the application logs.")


class CredentialSourceTestCase(unittest.TestCase):
    """Pins the get-docker-secret defaults the app relies on: the secret file wins,
    and the upper-cased env var is the fallback when no file exists."""

    def setUp(self):
        secrets_dir = tempfile.TemporaryDirectory()
        self.addCleanup(secrets_dir.cleanup)
        self.secrets_dir = secrets_dir.name

    def read(self, name):
        # Same call as the app, pointed at a temporary folder instead of /run/secrets.
        return get_docker_secret(name, secrets_dir=self.secrets_dir)

    def write_secret(self, name, value):
        with open(os.path.join(self.secrets_dir, name), 'w') as secret_file:
            secret_file.write(value + '\n')

    def test_env_var_used_without_secret_file(self):
        with patch.dict(os.environ, {'MEROSS_EMAIL': 'env@example.com'}):
            self.assertEqual(self.read('meross_email'), 'env@example.com')

    def test_secret_file_used_without_env_var(self):
        self.write_secret('meross_email', 'secret@example.com')
        with patch.dict(os.environ, clear=True):
            self.assertEqual(self.read('meross_email'), 'secret@example.com')

    def test_secret_file_wins_over_env_var(self):
        self.write_secret('meross_email', 'secret@example.com')
        with patch.dict(os.environ, {'MEROSS_EMAIL': 'env@example.com'}):
            self.assertEqual(self.read('meross_email'), 'secret@example.com')

    def test_optional_webhook_unset_everywhere_is_none(self):
        with patch.dict(os.environ, clear=True):
            self.assertIsNone(self.read('discord_webhook_url'))


class SignalHandlerTestCase(unittest.TestCase):

    def setUp(self):
        meross_iot_rest.shutdown_requested.clear()

    def tearDown(self):
        meross_iot_rest.shutdown_requested.clear()

    def test_first_signal_stops_server(self):
        with self.assertRaises(SystemExit):
            meross_iot_rest.signal_handler(15, None)

        self.assertTrue(meross_iot_rest.shutdown_requested.is_set())

    def test_repeated_signal_is_ignored(self):
        with self.assertRaises(SystemExit):
            meross_iot_rest.signal_handler(15, None)

        with patch('meross_iot_rest.send_discord_notification') as mock_notify:
            meross_iot_rest.signal_handler(15, None)

        mock_notify.assert_not_called()


class FakePlug:
    type = 'mss620'
    uuid = 'example-plug'

    def __init__(self, manager, cloud):
        self.manager = manager
        self.cloud = cloud
        self.online_status = OnlineStatus.ONLINE
        self.states = {}  # as of the last update or command, like in the library

    async def async_update(self):
        await self.manager.mqtt_up.wait()  # like the library: no timeout of its own
        if self.cloud.drop_during_update:
            self.cloud.drop_during_update = False
            await self.manager.drop()
            raise CommandTimeoutError("no answer", self.uuid, 10)
        if not self.cloud.plug_online:
            raise CommandTimeoutError("no answer", self.uuid, 10)
        self.online_status = OnlineStatus.ONLINE
        self.states.update(self.cloud.sockets)
        self.cloud.updates += 1

    async def async_turn_on(self, channel):
        await self.cloud.command_gate.wait()
        if self.cloud.command_error:
            raise self.cloud.command_error
        self.cloud.commands.append(('on', channel))
        self.cloud.sockets.update(dict.fromkeys([channel] if channel else [1, 2], True))
        self.states[channel] = True  # for both sockets, only channel 0
        self.cloud.after_command()

    def is_on(self, channel):
        return self.states.get(channel)


class FakeManager:
    """Behaves like MerossManager: an offline plug that was never online is not registered."""

    def __init__(self, http_client, auto_discovery_on_connection=True):
        self.cloud = http_client.cloud
        self.cloud.managers.append(self)
        self.mqtt_up = asyncio.Event()
        self.mqtt_up.set()
        self.devices = []
        self.handler = None
        self.closed = False
        self._mqtt_clients = {}

    def register_push_notification_handler_coroutine(self, handler):
        self.handler = handler

    def find_devices(self, device_type=None):
        return list(self.devices)

    async def async_device_discovery(self, cached_http_device_list=None):
        if cached_http_device_list is None:
            cached_http_device_list = await self.cloud.async_list_devices()
        for device in cached_http_device_list:
            if device.device_type != FakePlug.type:
                await asyncio.sleep(0.05)  # enrolled one by one, waiting for each silent device
        if self.cloud.plug_online:
            if not self.devices:
                self.devices.append(FakePlug(self, self.cloud))
            self.devices[0].online_status = OnlineStatus.ONLINE
        elif self.devices:
            self.devices[0].online_status = OnlineStatus.OFFLINE

    async def drop(self):
        self.mqtt_up.clear()
        for device in self.devices:
            device.online_status = OnlineStatus.UNKNOWN
            await self.handler(OnlinePushNotification(device.uuid, {'online': {'status': -1}}), [device], self)

    def close(self):
        self.closed = True


class FakeCloud:
    """Stands in for MerossHttpClient, and holds the state the tests change."""

    def __init__(self):
        self.login_error = None
        self.log_error = None
        self.discovery_error = None
        self.drop_during_update = False
        self.silent_devices = 0
        self.plug_online = True
        self.logins = 0
        self.logouts = 0
        self.discoveries = 0
        self.managers = []
        self.commands = []
        self.command_error = None
        self.sockets = {1: False, 2: False}
        self.updates = 0
        self.after_command = lambda: None
        self.command_gate = asyncio.Event()
        self.command_gate.set()

    async def async_login(self, **kwargs):
        self.logins += 1
        if self.login_error:
            raise self.login_error
        return 'creds'

    async def async_from_cloud_creds(self, creds):
        if self.log_error:
            raise self.log_error
        return self(creds)

    def __call__(self, cloud_credentials):
        async def logout():
            self.logouts += 1
        return MagicMock(cloud=self, async_logout=logout, async_list_devices=self.async_list_devices)

    async def async_list_devices(self):
        self.discoveries += 1
        if self.discovery_error:
            raise self.discovery_error
        return [MagicMock(device_type='mss310')] * self.silent_devices + [MagicMock(device_type=FakePlug.type)]


class MerossWorkerBase(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.cloud = FakeCloud()
        self.notify_error = MagicMock()
        self.notify_ok = MagicMock()
        self.configure(
            MerossHttpClient=self.cloud, MerossManager=FakeManager,
            EMAIL='user@example.com', PASSWORD='example',
            notify_error=self.notify_error, notify_business_event=self.notify_ok,
            LOGIN_RETRY_MIN=0.01, LOGIN_RETRY_MAX=0.02, RECONNECT_CHECK_PAUSE=0.01,
            OUTAGE_NOTIFY_AFTER=0, CONNECTION_CHECK_TIMEOUT=0.05, PLUG_LOOKUP_INTERVAL=0.01,
        )
        self.worker = MerossWorker()

    def configure(self, **values):
        patcher = patch.multiple(meross_iot_rest, **values)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def start(self):
        self.worker._loop = asyncio.get_running_loop()
        self.worker._tick()
        self.worker._task = await self.worker._start()
        self.addAsyncCleanup(self.worker._stop)

    async def until(self, condition, timeout=5):
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.005)

    async def start_connected(self):
        await self.start()
        await self.until(lambda: self.worker.connected)

    def submit(self, operation='on', socket_no=1, read_state=True):
        # As a request thread does it.
        return asyncio.to_thread(self.worker.submit, operation, socket_no, read_state)

    def error_titles(self):
        return [call.args[0] for call in self.notify_error.call_args_list]


class MerossWorkerTestCase(MerossWorkerBase):

    async def test_connects_once_the_network_is_back(self):
        self.cloud.login_error = OSError("DNS timeout")
        await self.start()
        await self.until(lambda: self.cloud.logins >= 3)
        self.assertFalse(self.worker.connected)
        self.assertTrue(self.worker.is_alive())
        self.assertFalse(await self.submit())

        self.cloud.login_error = None
        await self.until(lambda: self.worker.connected)
        self.assertEqual(self.error_titles(), ["Meross unavailable", "Meross command not run"])
        self.notify_ok.assert_called_once()
        self.assertTrue(await self.submit())
        await self.until(lambda: self.cloud.commands)

    async def test_login_retry_delay_doubles_up_to_the_limit(self):
        self.configure(LOGIN_RETRY_MIN=2, LOGIN_RETRY_MAX=30)
        self.cloud.login_error = OSError("DNS timeout")
        delays = []

        async def sleep(seconds):
            delays.append(seconds)
            if len(delays) == 6:
                raise asyncio.CancelledError

        with patch.object(self.worker, '_sleep', sleep), self.assertRaises(asyncio.CancelledError):
            await self.worker.run()
        self.assertEqual(delays, [2, 4, 8, 16, 30, 30])

    async def test_rejected_login_is_not_retried(self):
        for error in (BadLoginException("wrong"), WrongMFA(), HttpApiError(ErrorCodes.CODE_INVALID_EMAIL),
                      HttpApiError(ErrorCodes.CODE_MISSING_USER), HttpApiError(ErrorCodes.CODE_MISSING_PASSWORD),
                      HttpApiError(ErrorCodes.USER_NAME_NOT_MATCHING)):
            with self.subTest(error=error):
                self.cloud.login_error = error
                self.cloud.logins = 0
                self.notify_error.reset_mock()
                self.worker = MerossWorker()
                await self.start()
                await asyncio.sleep(0.1)
                self.assertEqual(self.cloud.logins, 1)
                self.assertTrue(self.worker.is_alive())
                self.assertFalse(self.worker.connected)
                self.assertEqual(self.error_titles(), ["Meross login rejected"])

    async def test_login_rejected_during_an_outage_sends_no_outage_message(self):
        self.configure(OUTAGE_NOTIFY_AFTER=0.1)
        self.cloud.login_error = OSError("DNS timeout")
        await self.start()
        await self.until(lambda: self.cloud.logins >= 1)
        self.cloud.login_error = BadLoginException("wrong")
        await self.until(lambda: self.notify_error.called)
        await asyncio.sleep(0.15)
        self.worker._tick()
        self.assertEqual(self.error_titles(), ["Meross login rejected"])

    async def test_missing_credentials_are_not_retried(self):
        self.configure(PASSWORD=None)
        await self.start()
        await asyncio.sleep(0.1)
        self.assertEqual(self.cloud.logins, 0)
        self.assertTrue(self.worker.is_alive())
        self.notify_error.assert_called_once()

    async def test_other_api_error_is_retried(self):
        self.cloud.login_error = HttpApiError(ErrorCodes.SYSTEM_ERROR)
        await self.start()
        await self.until(lambda: self.cloud.logins >= 2)

    async def test_throttled_login_waits_long_and_keeps_the_retry_delay(self):
        self.configure(LOGIN_RETRY_MIN=2, LOGIN_RETRY_MAX=30)
        errors = [TooManyTokensException("disabled"), HttpApiError(ErrorCodes.REQUESTED_TOO_FREQUENTLY),
                  HttpApiError(ErrorCodes.API_TOP_LIMIT_REACHED), HttpApiError(ErrorCodes.OPERATION_IS_LOCKED),
                  OSError("DNS timeout")]
        self.cloud.login_error = errors[0]
        delays = []

        async def sleep(seconds):
            delays.append(seconds)
            if len(delays) == len(errors):
                raise asyncio.CancelledError
            self.cloud.login_error = errors[len(delays)]

        with patch.object(self.worker, '_sleep', sleep), self.assertRaises(asyncio.CancelledError):
            await self.worker.run()
        self.assertEqual(delays, [1800, 1800, 1800, 1800, 2])

    async def test_blocked_login_sends_one_message_per_outage(self):
        self.configure(THROTTLED_RETRY=0.01, RELOGIN_AFTER=0.05)
        self.cloud.login_error = TooManyTokensException("disabled")
        await self.start()
        await self.until(lambda: self.cloud.logins >= 3)
        self.assertEqual(self.error_titles(), ["Meross is blocking logins"])
        self.notify_ok.assert_not_called()

        self.cloud.login_error = None
        await self.until(lambda: self.worker.connected)
        self.assertEqual([call.args[0] for call in self.notify_ok.call_args_list], ["Meross connection restored"])

        # The next outage starts as a lost connection, so its generic message comes before the cause is known.
        self.notify_error.reset_mock()
        self.notify_ok.reset_mock()
        self.cloud.login_error = TooManyTokensException("disabled")
        logins = self.cloud.logins
        await self.cloud.managers[-1].drop()
        await self.until(lambda: self.cloud.logins >= logins + 3)
        self.assertEqual(self.error_titles(), ["Meross unavailable", "Meross is blocking logins"])
        self.cloud.login_error = None
        await self.until(lambda: self.worker.connected)
        self.notify_ok.assert_called_once()

    async def test_blocked_login_message_names_the_cause(self):
        for error, cause in ((TooManyTokensException("disabled"), "too many open sessions"),
                             (HttpApiError(ErrorCodes.OPERATION_IS_LOCKED), "OPERATION_IS_LOCKED")):
            with self.subTest(cause=cause):
                self.notify_error.reset_mock()
                MerossWorker()._notify_throttled(error)
                message = self.notify_error.call_args.args[1]
                self.assertIn(f"Cause: {cause}. The app tries again every 30 minutes.", message)

    async def test_blocked_login_wait_stays_live_but_not_ready_and_can_be_stopped(self):
        self.cloud.login_error = TooManyTokensException("disabled")
        with patch('meross_iot_rest.worker', self.worker):
            await self.start()
            await self.until(lambda: self.cloud.logins == 1)
            await asyncio.sleep(0.05)  # let it start waiting
            waiting_since = self.worker._last_tick
            await self.until(lambda: self.worker._last_tick > waiting_since)
            client = app.test_client()
            self.assertEqual(client.get('/livez').status_code, 200)
            self.assertEqual(client.get('/healthcheck').status_code, 500)
            self.assertEqual(self.cloud.logins, 1)
            async with asyncio.timeout(1):
                await self.worker._stop()

    async def test_throttled_discovery_keeps_the_session_and_reports_the_plug(self):
        self.configure(RELOGIN_AFTER=0.1)
        await self.start_connected()
        self.cloud.discovery_error = HttpApiError(ErrorCodes.REQUESTED_TOO_FREQUENTLY)
        discoveries = self.cloud.discoveries
        self.cloud.managers[0].devices[0].online_status = OnlineStatus.OFFLINE
        await self.until(lambda: self.notify_error.called)
        await asyncio.sleep(0.3)
        self.assertEqual(self.cloud.discoveries, discoveries + 1)
        self.assertEqual(self.cloud.logins, 1)
        self.assertEqual(self.error_titles(), ["Meross device unavailable"])

    async def test_silent_devices_do_not_block_the_connection(self):
        self.configure(DISCOVERY_TIMEOUT=0.1)
        self.cloud.silent_devices = 5
        await self.start_connected()
        self.assertEqual(self.cloud.logins, 1)
        self.assertTrue(await self.submit())

    async def test_failure_after_login_logs_out(self):
        self.cloud.log_error = OSError("reset")
        await self.start()
        await self.until(lambda: self.cloud.logins >= 2)
        self.assertGreaterEqual(self.cloud.logouts, 1)

    async def test_failed_discovery_closes_the_manager_and_logs_out(self):
        self.cloud.discovery_error = OSError("reset")
        await self.start()
        await self.until(lambda: self.cloud.logins >= 2)
        self.assertTrue(self.cloud.managers[0].closed)
        self.assertGreaterEqual(self.cloud.logouts, 1)

    async def test_short_drop_keeps_the_session(self):
        await self.start_connected()
        manager = self.cloud.managers[0]
        await manager.drop()
        self.assertFalse(self.worker.connected)
        self.assertFalse(await self.submit())
        await asyncio.sleep(0.1)
        self.assertFalse(self.worker.connected)

        manager.mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        self.assertEqual(self.cloud.logins, 1)
        self.assertEqual(self.error_titles(), ["Meross unavailable", "Meross command not run"])
        self.notify_ok.assert_called_once()

    async def test_drop_during_the_connection_check_is_not_a_connection(self):
        await self.start_connected()
        manager = self.cloud.managers[0]
        await manager.drop()
        self.cloud.drop_during_update = True
        manager.mqtt_up.set()
        await self.until(lambda: not self.cloud.drop_during_update)
        await asyncio.sleep(0.1)
        self.assertFalse(self.worker.connected)

        manager.mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        self.assertEqual(self.cloud.logins, 1)

    async def test_short_outage_is_silent_with_a_notification_threshold(self):
        self.configure(OUTAGE_NOTIFY_AFTER=60)
        await self.start_connected()
        await self.cloud.managers[0].drop()
        self.cloud.managers[0].mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        self.notify_error.assert_not_called()
        self.notify_ok.assert_not_called()

    async def test_long_outage_is_notified_after_the_threshold(self):
        self.configure(OUTAGE_NOTIFY_AFTER=0.1)
        await self.start_connected()
        await self.cloud.managers[0].drop()
        self.notify_error.assert_not_called()
        await self.until(lambda: self.notify_error.called)
        self.cloud.managers[0].mqtt_up.set()
        await self.until(lambda: self.notify_ok.called)

    async def test_long_drop_leads_to_a_new_login(self):
        self.configure(RELOGIN_AFTER=0.1)
        await self.start_connected()
        await self.cloud.managers[0].drop()
        await self.until(lambda: self.worker.connected)
        self.assertEqual(self.cloud.logins, 2)
        self.assertTrue(self.cloud.managers[0].closed)
        self.assertEqual(self.cloud.logouts, 1)
        self.assertEqual(self.error_titles(), ["Meross unavailable"])
        self.notify_ok.assert_called_once()

    async def test_plug_offline_at_start_is_used_once_online(self):
        self.cloud.plug_online = False
        await self.start_connected()
        await self.until(lambda: self.notify_error.called)
        self.assertFalse(await self.submit())
        self.assertEqual(self.error_titles(), ["Meross device unavailable", "Meross command not run"])
        self.assertTrue(self.worker.connected)

        self.cloud.plug_online = True
        await self.until(lambda: self.notify_ok.called)
        self.assertTrue(await self.submit())
        await self.until(lambda: self.cloud.commands)
        self.assertEqual(self.cloud.logins, 1)

    async def test_short_plug_gap_only_reports_the_lost_command(self):
        self.configure(OUTAGE_NOTIFY_AFTER=60)
        await self.start_connected()
        self.cloud.plug_online = False
        self.cloud.managers[0].devices[0].online_status = OnlineStatus.OFFLINE
        self.assertFalse(await self.submit())
        await self.until(lambda: self.worker._plug_missing_since is not None)
        self.assertTrue(self.worker.connected)

        self.cloud.plug_online = True
        await self.until(lambda: self.worker._plug_missing_since is None)
        self.assertTrue(await self.submit())
        self.assertEqual(self.error_titles(), ["Meross command not run"])
        self.notify_ok.assert_not_called()

    async def test_long_plug_gap_is_notified_after_the_threshold(self):
        # No second lookup: the message must not wait for one.
        self.configure(OUTAGE_NOTIFY_AFTER=0.3, PLUG_LOOKUP_INTERVAL=300)
        await self.start_connected()
        plug = self.cloud.managers[0].devices[0]
        self.cloud.plug_online = False
        plug.online_status = OnlineStatus.OFFLINE
        await self.until(lambda: self.worker._plug_missing_since is not None)
        self.notify_error.assert_not_called()
        await self.until(lambda: self.notify_error.called)
        plug.online_status = OnlineStatus.ONLINE
        await self.until(lambda: self.notify_ok.called)
        self.assertEqual(self.error_titles(), ["Meross device unavailable"])
        self.notify_ok.assert_called_once()

    async def test_lost_connection_is_noticed_without_any_device(self):
        self.cloud.plug_online = False
        await self.start_connected()
        self.cloud.discovery_error = OSError("DNS timeout")
        await self.until(lambda: not self.worker.connected)
        self.cloud.discovery_error = None
        await self.until(lambda: self.worker.connected)

    async def test_expired_token_leads_to_a_new_login(self):
        self.cloud.plug_online = False
        await self.start_connected()
        self.cloud.discovery_error = TokenExpiredException("expired")
        await self.until(lambda: self.cloud.logins >= 2)

    async def test_failing_discovery_with_mqtt_up_leads_to_a_new_login(self):
        self.configure(RELOGIN_AFTER=0.1)
        await self.start_connected()
        self.cloud.plug_online = False
        self.cloud.managers[0].devices[0].online_status = OnlineStatus.OFFLINE
        self.cloud.discovery_error = OSError("HTTP API down")
        await self.until(lambda: self.cloud.logins >= 2)

    async def test_failed_lookup_is_retried_before_the_regular_interval(self):
        self.configure(PLUG_LOOKUP_INTERVAL=300, PLUG_LOOKUP_RETRY_MIN=0.05)
        await self.start_connected()
        self.cloud.plug_online = False  # or the connection check would already bring it back
        self.cloud.discovery_error = OSError("DNS timeout")
        self.cloud.managers[0].devices[0].online_status = OnlineStatus.UNKNOWN
        await self.until(lambda: self.worker._discovery_failing_since is not None)
        self.cloud.plug_online = True
        self.cloud.discovery_error = None
        await self.until(lambda: self.worker._online_plug() is not None)
        self.assertEqual(self.cloud.logins, 1)

    async def test_failed_lookups_back_off_up_to_the_regular_interval(self):
        self.configure(PLUG_LOOKUP_INTERVAL=300, PLUG_LOOKUP_RETRY_MIN=15, RELOGIN_AFTER=1000)
        self.worker._manager = FakeManager(self.cloud('creds'))
        self.worker._http_client = self.cloud('creds')
        self.cloud.discovery_error = OSError("DNS timeout")
        for failing_for, expected in ((0, 15), (60, 60), (500, 300)):
            with self.subTest(failing_for=failing_for):
                self.worker._discovery_failing_since = time.monotonic() - failing_for
                self.assertAlmostEqual(await self.worker._look_for_plug(), expected, delta=1)

    async def test_plug_back_by_a_push_clears_the_discovery_failure(self):
        # The lookups are far apart, so only the push can clear it.
        self.configure(PLUG_LOOKUP_INTERVAL=300, PLUG_LOOKUP_RETRY_MIN=300)
        await self.start_connected()
        plug = self.cloud.managers[0].devices[0]
        self.cloud.plug_online = False
        self.cloud.discovery_error = OSError("HTTP API down")
        plug.online_status = OnlineStatus.OFFLINE
        await self.until(lambda: self.worker._discovery_failing_since is not None)
        plug.online_status = OnlineStatus.ONLINE
        await self.until(lambda: self.worker._discovery_failing_since is None)

    async def test_commands_from_before_a_drop_never_run(self):
        await self.start_connected()
        self.cloud.command_gate.clear()
        self.assertTrue(await self.submit(socket_no=1))
        self.assertTrue(await self.submit(socket_no=2))
        await self.until(lambda: self.worker._operation is not None)

        manager = self.cloud.managers[0]
        await manager.drop()
        self.cloud.command_gate.set()
        manager.mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        self.assertTrue(await self.submit(socket_no=0))
        await self.until(lambda: self.cloud.commands)
        await asyncio.sleep(0.05)
        self.assertEqual(self.cloud.commands, [('on', 0)])

    async def test_late_command_is_dropped(self):
        self.configure(COMMAND_MAX_AGE=0.05)
        await self.start_connected()
        self.cloud.command_gate.clear()
        self.assertTrue(await self.submit(socket_no=1))
        self.assertTrue(await self.submit(socket_no=2))
        await asyncio.sleep(0.2)
        self.cloud.command_gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(self.cloud.commands, [])

    async def result(self, command):
        return await asyncio.wait_for(asyncio.wrap_future(command.result), timeout=1)

    async def test_command_result_done(self):
        await self.start_connected()
        self.assertEqual(await self.result(await self.submit(socket_no=1)), CommandResult(Outcome.DONE, {1: True}))

    async def test_command_result_has_the_state_read_from_each_socket(self):
        await self.start_connected()
        self.assertEqual(await self.result(await self.submit(socket_no=0)),
                         CommandResult(Outcome.DONE, {1: True, 2: True}))
        # Confirmed, but only one socket switched.
        self.cloud.after_command = lambda: self.cloud.sockets.update({2: False})
        self.assertEqual(await self.result(await self.submit(socket_no=0)),
                         CommandResult(Outcome.DONE, {1: True, 2: False}))

    async def test_state_is_not_read_when_no_request_waits_for_it(self):
        await self.start_connected()
        updates = self.cloud.updates
        self.assertEqual(await self.result(await self.submit(read_state=False)), CommandResult(Outcome.DONE))
        self.assertEqual(self.cloud.updates, updates + 1)  # only the one before the command

    async def test_command_is_done_when_the_state_cannot_be_read(self):
        await self.start_connected()
        self.cloud.after_command = lambda: setattr(self.cloud, 'plug_online', False)
        self.assertEqual(await self.result(await self.submit(socket_no=0)),
                         CommandResult(Outcome.DONE, {1: None, 2: None}))
        self.notify_error.assert_not_called()

    async def test_state_read_at_the_deadline_does_not_make_the_command_lost(self):
        self.configure(COMMAND_MAX_AGE=0.6, STATE_READ_TIMEOUT=30)
        await self.start_connected()
        self.cloud.after_command = self.cloud.managers[0].mqtt_up.clear
        self.assertEqual(await self.result(await self.submit()), CommandResult(Outcome.DONE, {1: True}))
        await self.until(lambda: self.worker._operation is None)
        self.notify_error.assert_not_called()

    async def test_command_is_done_when_the_state_read_hangs_or_the_connection_drops(self):
        self.configure(STATE_READ_TIMEOUT=0.05)
        await self.start_connected()
        manager = self.cloud.managers[0]
        self.cloud.after_command = manager.mqtt_up.clear
        self.assertEqual(await self.result(await self.submit()), CommandResult(Outcome.DONE, {1: True}))
        manager.mqtt_up.set()

        self.configure(STATE_READ_TIMEOUT=30)
        command = await self.submit()
        await self.until(lambda: len(self.cloud.commands) == 2)
        await manager.drop()
        self.assertEqual(await self.result(command), CommandResult(Outcome.DONE, {1: True}))

    async def test_command_result_of_a_failure(self):
        await self.start_connected()
        for error, outcome in ((CommandError({}), Outcome.FAILED),
                               (CommandTimeoutError("no answer", 'example', 10), Outcome.UNKNOWN)):
            with self.subTest(outcome=outcome):
                self.cloud.command_error = error
                self.assertEqual((await self.result(await self.submit())).outcome, outcome)

    async def test_command_result_when_the_plug_does_not_answer_the_update(self):
        await self.start_connected()
        self.cloud.plug_online = False
        self.assertEqual((await self.result(await self.submit())).outcome, Outcome.NOT_SENT)

    async def test_drop_ends_the_running_and_the_queued_command_at_once(self):
        await self.start_connected()
        self.cloud.command_gate.clear()
        running = await self.submit(socket_no=1)
        queued = await self.submit(socket_no=2)
        await self.until(lambda: running.sent)
        await self.cloud.managers[0].drop()
        self.assertEqual((await self.result(running)).outcome, Outcome.UNKNOWN)
        self.assertEqual((await self.result(queued)).outcome, Outcome.NOT_SENT)

    async def test_late_command_result(self):
        self.configure(COMMAND_MAX_AGE=0.05)
        await self.start_connected()
        self.cloud.command_gate.clear()
        running = await self.submit(socket_no=1)
        queued = await self.submit(socket_no=2)
        queued.deadline = running.deadline
        self.assertEqual((await self.result(running)).outcome, Outcome.UNKNOWN)
        self.assertEqual((await self.result(queued)).outcome, Outcome.NOT_SENT)

    async def test_late_command_result_while_a_discovery_hangs(self):
        self.configure(COMMAND_MAX_AGE=0.05)
        await self.start_connected()
        plug = self.cloud.managers[0].devices[0]
        discovery_started = asyncio.Event()

        async def hanging_discovery(timeout):
            discovery_started.set()
            await asyncio.Event().wait()

        with patch.object(self.worker, '_discover', hanging_discovery):
            plug.online_status = OnlineStatus.OFFLINE
            await asyncio.wait_for(discovery_started.wait(), timeout=5)
            plug.online_status = OnlineStatus.ONLINE  # by a push
            command = await self.submit()
            self.assertEqual((await self.result(command)).outcome, Outcome.NOT_SENT)

    async def test_shutdown_signal_ends_the_commands_and_rejects_new_ones(self):
        self.addCleanup(meross_iot_rest.shutdown_requested.clear)
        self.configure(worker=self.worker)
        await self.start_connected()
        self.cloud.command_gate.clear()
        running = await self.submit(socket_no=1)
        queued = await self.submit(socket_no=2)
        await self.until(lambda: running.sent)
        with self.assertRaises(SystemExit):
            meross_iot_rest.signal_handler(15, None)
        self.assertEqual((await self.result(running)).outcome, Outcome.UNKNOWN)
        self.assertEqual((await self.result(queued)).outcome, Outcome.NOT_SENT)
        self.assertIsNone(await self.submit())

    def assert_one_loss(self, title, text):
        """Checks the only error message, without its closing note about further losses."""
        self.assertEqual(self.error_titles(), [title])
        self.assertEqual(self.notify_error.call_args.args[1].split("\n")[0], text)

    async def test_rejected_command_is_reported(self):
        self.configure(OUTAGE_NOTIFY_AFTER=60)
        await self.start_connected()
        manager = self.cloud.managers[0]

        self.cloud.plug_online = False
        manager.devices[0].online_status = OnlineStatus.OFFLINE
        self.assertIsNone(await self.submit('toggle', 2))
        self.assert_one_loss("Meross command not run", "toggle, socket 2: the plug is unavailable.")

        self.notify_error.reset_mock()
        self.worker._loss_notified_at = None
        await manager.drop()
        self.assertIsNone(await self.submit('off', 1))
        self.assert_one_loss("Meross command not run", "off, socket 1: the app isn't connected to Meross.")

    async def test_command_rejected_by_a_blocked_loop_is_reported(self):
        self.configure(SUBMIT_TIMEOUT=0.01)
        await self.start_connected()
        submitted = asyncio.create_task(self.submit())
        await asyncio.sleep(0)  # starts the thread
        time.sleep(0.2)
        self.assertIsNone(await submitted)
        await self.until(lambda: self.notify_error.called)
        self.assert_one_loss("Meross command not run", "on, socket 1: the app was busy.")
        self.assertEqual(self.cloud.commands, [])

    async def test_command_queued_as_the_timeout_expires_is_not_reported_lost(self):
        self.configure(SUBMIT_TIMEOUT=0.05)
        await self.start_connected()
        enqueue = self.worker._enqueue

        async def enqueue_and_block(*args):
            command = await enqueue(*args)
            time.sleep(0.3)  # the request thread times out before it can get the command
            return command

        with patch.object(self.worker, '_enqueue', enqueue_and_block):
            command = await self.submit()
        self.assertIsNotNone(command)
        self.assertEqual((await self.result(command)).outcome, Outcome.DONE)
        self.assertEqual(self.error_titles(), [])

    async def test_command_dropped_from_the_queue_is_reported(self):
        self.configure(OUTAGE_NOTIFY_AFTER=60)
        await self.start_connected()
        # Queued and dropped before the worker can take it.
        await self.worker._enqueue('on', 1)
        await self.cloud.managers[0].drop()
        self.assert_one_loss("Meross command not run", "on, socket 1: the app isn't connected to Meross.")

    async def test_command_aborted_while_running_is_reported(self):
        self.configure(OUTAGE_NOTIFY_AFTER=60)
        await self.start_connected()
        self.cloud.command_gate.clear()
        command = await self.submit()
        await self.until(lambda: command.sent)
        await self.cloud.managers[0].drop()
        await self.until(lambda: self.notify_error.called)
        self.assert_one_loss("Meross command not confirmed",
                             "on, socket 1: the app isn't connected to Meross. The plug may have switched.")

    async def test_command_that_takes_too_long_is_reported(self):
        self.configure(COMMAND_MAX_AGE=0.05)
        await self.start_connected()
        self.cloud.command_gate.clear()
        await self.submit()
        await self.until(lambda: self.notify_error.called)
        self.assert_one_loss("Meross command not confirmed",
                             "on, socket 1: not finished within 0.05 s. The plug may have switched.")

    async def test_repeated_losses_send_one_message_until_a_success_or_the_interval(self):
        self.configure(OUTAGE_NOTIFY_AFTER=60)
        await self.start_connected()
        manager = self.cloud.managers[0]
        await manager.drop()
        with self.assertLogs(level='WARNING') as logs:
            for operation in ('on', 'on', 'off'):
                self.assertIsNone(await self.submit(operation))
        self.assertEqual(sum("Meross command not run" in line for line in logs.output), 3)
        self.assertEqual(self.error_titles(), ["Meross command not run"])

        # A new short outage alone doesn't allow the next message, a success does.
        manager.mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        await manager.drop()
        self.assertIsNone(await self.submit())
        self.assertEqual(self.error_titles(), ["Meross command not run"])
        manager.mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        self.assertEqual((await self.result(await self.submit())).outcome, Outcome.DONE)
        await self.until(lambda: self.worker._operation is None)
        await manager.drop()
        self.assertIsNone(await self.submit())
        self.assertEqual(self.error_titles(), ["Meross command not run"] * 2)

        self.worker._loss_notified_at -= meross_iot_rest.LOST_COMMAND_NOTIFY_INTERVAL
        self.assertIsNone(await self.submit())
        self.assertEqual(self.error_titles(), ["Meross command not run"] * 3)

    async def test_loss_after_an_announced_outage_is_reported_again(self):
        await self.start_connected()
        manager = self.cloud.managers[0]
        for _ in range(2):
            await manager.drop()
            self.assertIsNone(await self.submit())
            self.assertIsNone(await self.submit())
            manager.mqtt_up.set()
            await self.until(lambda: self.worker.connected)
        self.assertEqual(self.error_titles().count("Meross command not run"), 2)

    async def test_command_lost_to_a_shutdown_is_not_blamed_on_an_outage(self):
        self.addCleanup(meross_iot_rest.shutdown_requested.clear)
        self.configure(LOST_COMMAND_NOTIFY_INTERVAL=0, worker=self.worker)
        await self.start_connected()
        self.cloud.command_gate.clear()
        running = await self.submit(socket_no=1)
        await self.submit(socket_no=2)
        await self.until(lambda: running.sent)
        with self.assertRaises(SystemExit):
            meross_iot_rest.signal_handler(15, None)
        await self.until(lambda: self.notify_error.call_count == 2)
        await self.worker._stop()
        self.assertEqual([call.args[1].split("\n")[0] for call in self.notify_error.call_args_list], [
            "on, socket 2: the app is shutting down.",
            "on, socket 1: the app is shutting down. The plug may have switched."])

    async def test_running_command_is_reported_when_the_worker_is_stopped(self):
        await self.start_connected()
        self.cloud.command_gate.clear()
        command = await self.submit()
        await self.until(lambda: command.sent)
        await self.worker._stop()
        self.assertEqual(self.error_titles(), ["Meross command not confirmed"])

    async def test_error_from_the_plug_is_reported_once(self):
        await self.start_connected()
        self.cloud.command_error = CommandError({})
        await self.result(await self.submit())
        await self.until(lambda: self.worker._operation is None)
        self.assertEqual(self.error_titles(), ["Meross device operation failed"])

    async def test_restored_message_counts_the_lost_commands(self):
        await self.start_connected()
        manager = self.cloud.managers[0]
        await self.worker._enqueue('on', 1)
        await manager.drop()
        self.assertIsNone(await self.submit())
        manager.mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        self.assertIn("Commands lost in that time: 2.", self.notify_ok.call_args.args[1])

        await manager.drop()
        manager.mqtt_up.set()
        await self.until(lambda: self.worker.connected)
        self.assertEqual(self.notify_ok.call_count, 2)
        self.assertNotIn("lost", self.notify_ok.call_args.args[1])

    async def test_not_alive_when_the_loop_hangs_or_stops(self):
        await self.start_connected()
        self.assertTrue(self.worker.is_alive())
        with patch('meross_iot_rest.LIVENESS_TIMEOUT', 0):
            self.assertFalse(self.worker.is_alive())
        await self.worker._stop()
        self.assertFalse(self.worker.is_alive())

    async def test_slow_device_list_leaves_the_mqtt_connect_the_whole_liveness_timeout(self):
        listed_at = None
        tick_at_enrollment = None

        async def list_devices():
            nonlocal listed_at
            await asyncio.sleep(0.05)
            listed_at = time.monotonic()
            return []

        async def discovery(cached_http_device_list):
            nonlocal tick_at_enrollment
            tick_at_enrollment = self.worker._last_tick

        self.worker._http_client = MagicMock(async_list_devices=list_devices)
        self.worker._manager = MagicMock(async_device_discovery=discovery)
        await self.worker._discover(1)
        self.assertGreaterEqual(tick_at_enrollment, listed_at)

    async def test_logs_only_online_plugs_that_were_not_enrolled(self):
        def plug(name, online_status):
            device = MagicMock(device_type=FakePlug.type, uuid=name, online_status=online_status)
            device.dev_name = name
            return device

        plugs = [plug('example-enrolled', OnlineStatus.ONLINE), plug('example-silent', OnlineStatus.ONLINE),
                 plug('example-offline', OnlineStatus.OFFLINE)]
        other = MagicMock(device_type='mss310', uuid='example-other', online_status=OnlineStatus.ONLINE)
        self.worker._http_client = MagicMock(async_list_devices=AsyncMock(return_value=[*plugs, other]))
        self.worker._manager = MagicMock(async_device_discovery=AsyncMock())
        self.worker._manager.find_devices.return_value = plugs[:1]

        with self.assertLogs(level='WARNING') as logs:
            await self.worker._discover(1)

        self.assertEqual(len(logs.output), 1)
        self.assertIn('example-silent', logs.output[0])

    async def test_stop_interrupts_a_retry_delay(self):
        self.configure(LOGIN_RETRY_MIN=30)
        self.cloud.login_error = OSError("DNS timeout")
        await self.start()
        await self.until(lambda: self.cloud.logins == 1)
        async with asyncio.timeout(1):
            await self.worker._stop()

    async def test_stop_logs_out(self):
        await self.start_connected()
        await self.worker._stop()
        self.assertTrue(self.cloud.managers[0].closed)
        self.assertEqual(self.cloud.logouts, 1)


class FakeMqttClient:
    """Stands in for the paho client under the library's real manager, with one plug behind it."""

    def __init__(self, **kwargs):
        self.connected = False
        self.socket_on = False

    def user_data_set(self, userdata):
        self.userdata = userdata

    def username_pw_set(self, **kwargs):
        pass

    def tls_set_context(self, context):
        pass

    def connect(self, **kwargs):
        pass

    def is_connected(self):
        return self.connected

    def loop_start(self):
        if not self.connected:
            self.go_up()

    def loop_stop(self):
        pass

    def disconnect(self):
        self.connected = False

    def go_up(self):
        self.connected = True
        self.on_connect(self, self.userdata, 0, None)

    def go_down(self):
        self.connected = False
        self.on_disconnect(self, self.userdata, 1)

    def subscribe(self, topics):
        self.on_subscribe(self, self.userdata, 1, None)
        return 0, 1

    def publish(self, topic, payload):
        message = json.loads(payload)
        header = message['header']
        answer = {}
        if header['namespace'] == 'Appliance.System.Ability':
            answer = {'ability': {name: {} for name in (
                'Appliance.System.All', 'Appliance.System.Online', 'Appliance.Control.ToggleX')}}
        elif header['namespace'] == 'Appliance.System.All':
            answer = {'all': {'system': {'online': {'status': 1}},
                              'digest': {'togglex': [{'channel': 1, 'onoff': int(self.socket_on)}]}}}
        elif header['namespace'] == 'Appliance.Control.ToggleX':
            self.socket_on = message['payload']['togglex']['onoff'] == 1
        ack = {'header': {**header, 'method': header['method'] + 'ACK'}, 'payload': answer}
        self.on_message(self, self.userdata, MagicMock(topic=header['from'], payload=json.dumps(ack).encode()))


class LibraryManagerTestCase(MerossWorkerBase):
    """Runs the worker with the library's real manager."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        plug = HttpDeviceInfo(
            uuid='example-plug', online_status=1, dev_name='example', device_type='mss620', channels=[{}, {}, {}],
            fmware_version='1', hdware_version='1', domain='mqtt.example', reserved_domain='mqtt.example', bind_time=0)
        self.list_devices = AsyncMock(return_value=[plug])
        http_client = MagicMock(async_list_devices=self.list_devices, async_logout=AsyncMock())
        self.cloud.async_from_cloud_creds = AsyncMock(return_value=http_client)
        self.configure(MerossManager=MerossManager)
        for target, replacement in (('mqtt.Client', FakeMqttClient),
                                    ('verify_message_signature', lambda header, key: True)):
            patcher = patch(f'meross_iot.manager.{target}', replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_start_lists_the_devices_once(self):
        with self.assertNoLogs('meross_iot.manager', level='WARNING'):
            await self.start_connected()
            await asyncio.sleep(0.05)  # time for a discovery by the library
        self.assertEqual(self.list_devices.await_count, 1)

    async def test_refreshes_the_plug_after_a_reconnect(self):
        await self.start_connected()
        plug = self.worker._online_plug()
        client, = self.worker._manager._mqtt_clients.values()

        client.go_down()
        await self.until(lambda: not self.worker.connected)
        self.assertEqual(plug.online_status, OnlineStatus.UNKNOWN)
        self.assertFalse(await self.submit())
        client.socket_on = True  # switched by hand in the meantime
        client.go_up()
        await self.until(lambda: self.worker.connected)

        self.assertIs(self.worker._online_plug(), plug)
        self.assertTrue(plug.is_on(channel=1))
        self.assertTrue(await self.submit('off'))
        await self.until(lambda: not client.socket_on)
        self.assertEqual(self.list_devices.await_count, 1)


class WorkerThreadsTestCase(unittest.TestCase):

    def test_start_and_stop_from_another_thread(self):
        loop = asyncio.new_event_loop()
        threading.Thread(target=meross_iot_rest.run_asyncio_loop_forever, args=(loop,), daemon=True).start()
        self.addCleanup(loop.call_soon_threadsafe, loop.stop)
        worker = MerossWorker()
        self.assertFalse(worker.is_alive())
        self.assertFalse(worker.submit('on', 1))
        with patch('meross_iot_rest.EMAIL', None), patch('meross_iot_rest.notify_error'):
            worker.start(loop)
            self.assertTrue(worker.is_alive())
            started = time.monotonic()
            worker.stop()
        self.assertLess(time.monotonic() - started, 1)
        self.assertFalse(worker.is_alive())


if __name__ == '__main__':
    unittest.main()
