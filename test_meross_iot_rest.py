
import unittest
from unittest.mock import patch, MagicMock
import functools
import json
import os
import tempfile
import urllib.error
from get_docker_secret import get_docker_secret
import meross_iot_rest
from meross_iot_rest import app

class MerossIotRestTestCase(unittest.TestCase):

    def setUp(self):
        app.config['TESTING'] = True
        self.client = app.test_client()
        meross_iot_rest.meross_initialized = True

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
        meross_iot_rest.meross_initialized = False
        response = self.client.get('/healthcheck')
        self.assertEqual(response.status_code, 500)
        self.assertIn(b'Meross loop not initialised', response.data)

    def test_sockets_operation_on(self):
        with patch('meross_iot_rest.device_operations_queue') as mock_queue:
            response = self.client.get('/sockets/on/1')
            self.assertEqual(response.status_code, 202)
            mock_queue.put.assert_called_with(('on', 1))

    def test_sockets_operation_off(self):
        with patch('meross_iot_rest.device_operations_queue') as mock_queue:
            response = self.client.get('/sockets/off/2')
            self.assertEqual(response.status_code, 202)
            mock_queue.put.assert_called_with(('off', 2))

    def test_sockets_operation_toggle(self):
        with patch('meross_iot_rest.device_operations_queue') as mock_queue:
            response = self.client.get('/sockets/toggle/0')
            self.assertEqual(response.status_code, 202)
            mock_queue.put.assert_called_with(('toggle', 0))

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

    @patch('meross_iot_rest.urllib.request.urlopen')
    def test_discord_notification_skipped_without_webhook(self, mock_urlopen):
        with patch('meross_iot_rest.DISCORD_WEBHOOK_URL', None):
            meross_iot_rest.notify_business_event("App started", "The app has started.")

        mock_urlopen.assert_not_called()

    @patch('meross_iot_rest.urllib.request.urlopen')
    def test_discord_notification_sent_with_app_identity(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.__enter__.return_value.status = 204
        mock_urlopen.return_value = mock_response

        with patch('meross_iot_rest.DISCORD_WEBHOOK_URL', 'https://discord.example/webhook'), \
                patch('meross_iot_rest.APP_NAME', 'Meross Test App'):
            meross_iot_rest.notify_error("Meross initialization failed")

        request = mock_urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["username"], "Meross Test App")
        self.assertEqual(payload["embeds"][0]["title"], "Meross initialization failed")
        self.assertEqual(payload["embeds"][0]["description"], "An error occurred. Check the application logs.")
        self.assertEqual(payload["embeds"][0]["footer"]["text"], "Meross Test App")

    @patch('meross_iot_rest.urllib.request.urlopen')
    def test_discord_notification_logs_connection_failure_detail(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError("connection refused")

        with patch('meross_iot_rest.DISCORD_WEBHOOK_URL', 'https://discord.example/webhook'), \
                self.assertLogs(level='WARNING') as logs:
            meross_iot_rest.notify_error("Meross initialization failed")

        self.assertIn(
            "Discord notification could not be sent: URLError: <urlopen error connection refused>",
            logs.output[0],
        )

    @patch('meross_iot_rest.urllib.request.urlopen')
    def test_discord_notification_logs_http_error_body(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            'https://discord.example/webhook',
            400,
            'Bad Request',
            {},
            MagicMock(read=MagicMock(return_value=b'{"message":"invalid webhook"}')),
        )

        with patch('meross_iot_rest.DISCORD_WEBHOOK_URL', 'https://discord.example/webhook'), \
                self.assertLogs(level='WARNING') as logs:
            meross_iot_rest.notify_error("Meross initialization failed")

        self.assertIn(
            'Discord notification failed with status 400: {"message":"invalid webhook"}',
            logs.output[0],
        )


class ReadCredentialTestCase(unittest.TestCase):

    def setUp(self):
        secrets_dir = tempfile.TemporaryDirectory()
        self.addCleanup(secrets_dir.cleanup)
        self.secrets_dir = secrets_dir.name
        # Real library, pointed at a temporary secrets folder instead of /run/secrets.
        patcher = patch(
            'meross_iot_rest.get_docker_secret',
            functools.partial(get_docker_secret, secrets_dir=self.secrets_dir),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_secret(self, name, value):
        with open(os.path.join(self.secrets_dir, name), 'w') as secret_file:
            secret_file.write(value + '\n')

    def test_env_var_used(self):
        with patch.dict(os.environ, {'MEROSS_EMAIL': 'env@example.com'}):
            self.assertEqual(
                meross_iot_rest.read_credential('MEROSS_EMAIL', 'meross_email'), 'env@example.com')

    def test_docker_secret_used_when_env_var_unset(self):
        self.write_secret('meross_email', 'secret@example.com')
        with patch.dict(os.environ, clear=True):
            self.assertEqual(
                meross_iot_rest.read_credential('MEROSS_EMAIL', 'meross_email'), 'secret@example.com')

    def test_docker_secret_used_when_env_var_empty(self):
        self.write_secret('meross_email', 'secret@example.com')
        with patch.dict(os.environ, {'MEROSS_EMAIL': ''}):
            self.assertEqual(
                meross_iot_rest.read_credential('MEROSS_EMAIL', 'meross_email'), 'secret@example.com')

    def test_env_var_wins_over_docker_secret(self):
        self.write_secret('meross_email', 'secret@example.com')
        with patch.dict(os.environ, {'MEROSS_EMAIL': 'env@example.com'}):
            self.assertEqual(
                meross_iot_rest.read_credential('MEROSS_EMAIL', 'meross_email'), 'env@example.com')

    def test_optional_webhook_unset_everywhere_is_none(self):
        with patch.dict(os.environ, clear=True):
            self.assertIsNone(
                meross_iot_rest.read_credential('DISCORD_WEBHOOK_URL', 'discord_webhook_url'))


if __name__ == '__main__':
    unittest.main()
