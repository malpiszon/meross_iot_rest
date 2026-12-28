#!/usr/bin/python3
import asyncio
import concurrent.futures
import http.client
import json
import logging
import os
import platform
import signal
import socket
import threading
import time
import urllib.error
import urllib.request
from queue import Queue
from datetime import datetime, timedelta, timezone
from enum import Enum
from importlib.metadata import version
from typing import NamedTuple
from get_docker_secret import get_docker_secret

from flask import Flask, jsonify, request
from meross_iot.controller.device import BaseDevice
from meross_iot.http_api import MerossHttpClient
from meross_iot.manager import MerossManager
from meross_iot.model.enums import OnlineStatus
from meross_iot.model.exception import CommandError, CommandTimeoutError
from meross_iot.model.http.error_codes import ErrorCodes
from meross_iot.model.http.exception import (
    BadLoginException, HttpApiError, TokenExpiredException, TooManyTokensException,
)
from meross_iot.model.push.online import OnlinePushNotification
from waitress import serve

EMAIL = get_docker_secret('meross_email')
PASSWORD = get_docker_secret('meross_password')
DISCORD_WEBHOOK_URL = get_docker_secret('discord_webhook_url')
API_BASE_URL = os.environ.get('MEROSS_API_BASE_URL', 'https://iotx-eu.meross.com')  # Default URL
APP_NAME = os.environ.get('APP_NAME', 'MerossIOT REST')
# Set at the image build; empty when the build isn't a release.
APP_VERSION = os.environ.get('APP_VERSION') or 'dev'
# The pod name on Kubernetes: two pods run side by side during a rollout.
HOSTNAME = socket.gethostname()
DISCORD_COLOR_SUCCESS = 0x2ECC71
DISCORD_COLOR_ERROR = 0xE74C3C
PLUG_TYPE = "mss620"  # a specific model with two outlets
# Rejected credentials that the library reports as a generic HttpApiError, not a BadLoginException.
REJECTED_LOGIN_CODES = {
    ErrorCodes.CODE_MISSING_USER,
    ErrorCodes.CODE_MISSING_PASSWORD,
    ErrorCodes.CODE_DISABLED_OR_DELETED_ACCOUNT,
    ErrorCodes.CODE_INVALID_EMAIL,
    ErrorCodes.CODE_BAD_PASSWORD_FORMAT,
    ErrorCodes.CODE_WRONG_EMAIL,
    ErrorCodes.USER_NAME_NOT_MATCHING,
}
# Meross limits or locks the account: retrying soon can prolong it.
THROTTLED_CODES = {
    ErrorCodes.REQUESTED_TOO_FREQUENTLY,
    ErrorCodes.OPERATION_IS_LOCKED,
    ErrorCodes.API_TOP_LIMIT_REACHED,
}

# --- Timings, in seconds ---
LOGIN_RETRY_MIN = 2
LOGIN_RETRY_MAX = 30
THROTTLED_RETRY = 1800
# A session that lasted this long resets the login retry delay.
STABLE_SESSION = 60
# Without a connection for this long, stop waiting for the library's reconnect and log in again.
RELOGIN_AFTER = 300
RECONNECT_CHECK_PAUSE = 15
# Meross suspends accounts for too many HTTP calls, and its limits are undocumented.
PLUG_LOOKUP_INTERVAL = 300
# First retry of a failed lookup; the next ones back off up to PLUG_LOOKUP_INTERVAL.
PLUG_LOOKUP_RETRY_MIN = 15
# A shorter outage, of Meross or the plug, is only logged: nobody can do much about a flaky connection.
OUTAGE_NOTIFY_AFTER = 60
# A command not finished this long after its request is dropped.
COMMAND_MAX_AGE = 15
# After a message about a lost command, further ones go only to the app's log for this long, or until a command
# succeeds or the app reports that the Meross connection is restored.
LOST_COMMAND_NOTIFY_INTERVAL = 12 * 3600
# Limit for reading the sockets' state after a command. Without an answer, the command still counts as done.
STATE_READ_TIMEOUT = 3
# The read ends this long before the command's deadline, or a confirmed command would be reported as lost.
STATE_READ_MARGIN = 0.5
# Requests waiting for a command's result at the same time. Each holds one of Waitress' 4 threads,
# which the health endpoints need too.
MAX_WAITING_REQUESTS = 2
# The library has no timeouts of its own for these. Each must stay well below LIVENESS_TIMEOUT,
# since the worker loop doesn't tick while it waits for one.
LOGIN_TIMEOUT = 30
DISCOVERY_TIMEOUT = 40
CONNECTION_CHECK_TIMEOUT = 15
LOGOUT_TIMEOUT = 3
LIVENESS_TIMEOUT = 60
# Together with LOGOUT_TIMEOUT, these keep the shutdown under the usual 10 s stop grace period.
SUBMIT_TIMEOUT = 2
WORKER_STOP_TIMEOUT = 4
DISCORD_FLUSH_TIMEOUT = 2
DISCORD_RETRY_MIN = 2
DISCORD_RETRY_MAX = 30
# Counted from the event, so that the messages queued during an outage don't each wait this long in turn.
DISCORD_RETRY_FOR = 300

# --- Logging ---
logging_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
root_logger = logging.getLogger()
for h in root_logger.handlers[:]:
    h.setFormatter(logging_formatter)
root_logger.setLevel(logging.INFO)


def is_not_enrollment_failure(record: logging.LogRecord) -> bool:
    """Drops the library's warning about devices it can't enroll, which it logs on every discovery.

    The app itself logs a missing plug, and one that is online but can't be enrolled.
    """
    return "Failed to enroll device" not in str(record.msg)


logging.getLogger('meross_iot.manager').addFilter(is_not_enrollment_failure)

# --- Discord messages, sent by their own thread so that a slow webhook blocks nothing ---
discord_queue: Queue = Queue()
# --- Set on the first shutdown signal ---
shutdown_requested = threading.Event()
waiting_slots = threading.BoundedSemaphore(MAX_WAITING_REQUESTS)

app = Flask(__name__)


class DiscordNotification(NamedTuple):
    title: str
    message: str
    color: int
    timestamp: datetime  # of the event, not of the delivery
    deadline: float  # no retries after it; monotonic, since a time sync can move the clock after a boot


def send_discord_notification(notification: DiscordNotification) -> None:
    """Tries to send the message once; raises when that fails."""
    if not DISCORD_WEBHOOK_URL:
        return

    payload = {
        "username": APP_NAME,
        "embeds": [
            {
                "title": notification.title,
                "description": notification.message,
                "color": notification.color,
                "footer": {"text": f"{APP_NAME} {APP_VERSION} | {HOSTNAME}"},
                "timestamp": notification.timestamp.isoformat(),
            }
        ],
    }

    request = urllib.request.Request(
        DISCORD_WEBHOOK_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"meross-iot-rest/{APP_VERSION}",
        },
        method="POST",
    )

    with urllib.request.urlopen(request, timeout=5):
        pass  # an error status raises HTTPError


def describe_discord_error(error: Exception) -> str:
    if isinstance(error, (ValueError, http.client.InvalidURL)):
        # The text can contain the webhook URL, which includes its token.
        return f"{type(error).__name__}, check the Discord webhook URL"
    if not isinstance(error, urllib.error.HTTPError):
        return f"{type(error).__name__}: {error}"
    try:
        body = error.read().decode("utf-8", errors="replace").strip()
    except Exception:
        body = ""  # the status is enough
    return f"status {error.code}: {body}" if body else f"status {error.code}"


def discord_retry_delay(error: Exception, delay: float) -> float | None:
    """Returns the seconds to wait before a retry, at least `delay`; None when a retry can't help."""
    if isinstance(error, urllib.error.HTTPError):
        if error.code == 429:
            try:
                return max(delay, float(error.headers.get("Retry-After", 0)))
            except ValueError:
                return delay
        return delay if error.code >= 500 else None
    # urllib wraps DNS, connection and sending errors in URLError. Errors while waiting for the response
    # come unwrapped; Discord may have posted the message by then, so a retry could duplicate it.
    return delay if isinstance(error, urllib.error.URLError) else None


def deliver_discord_notification(notification: DiscordNotification) -> None:
    """Sends the message, retrying temporary failures until its deadline or a shutdown."""
    delay = DISCORD_RETRY_MIN
    while True:
        # Read before the attempt: a shutdown during it still leaves one more.
        last_attempt = shutdown_requested.is_set()
        try:
            send_discord_notification(notification)
            return
        except Exception as e:
            reason = describe_discord_error(e)
            wait = discord_retry_delay(e, delay)
        if wait is None or last_attempt or time.monotonic() + wait > notification.deadline:
            logging.warning(f"Discord message '{notification.title}' not sent, giving up: {reason}")
            return
        logging.info(f"Discord message '{notification.title}' not sent, next attempt in {wait:g} s: {reason}")
        shutdown_requested.wait(wait)
        delay = min(delay * 2, DISCORD_RETRY_MAX)


def run_discord_sender() -> None:
    """Sends queued messages in order, until it gets None."""
    while (notification := discord_queue.get()) is not None:
        try:
            deliver_discord_notification(notification)
        except Exception as e:
            logging.warning(f"Discord notification failed: {type(e).__name__}: {e}")


def queue_discord_notification(title: str, message: str, color: int) -> None:
    discord_queue.put(DiscordNotification(
        title, message, color, datetime.now(timezone.utc), time.monotonic() + DISCORD_RETRY_FOR))


def notify_business_event(title: str, message: str) -> None:
    queue_discord_notification(title, message, DISCORD_COLOR_SUCCESS)


def notify_error(title: str, message: str = "An error occurred. Check the application logs.") -> None:
    queue_discord_notification(title, message, DISCORD_COLOR_ERROR)


def signal_handler(signum, frame):
    if shutdown_requested.is_set():
        logging.info(f"Signal {signum} received again; shutdown already in progress.")
        return
    logging.info(f"Signal {signum} received. Starting the shut down process.")
    shutdown_requested.set()
    # Waitress waits for its busy threads before serve() returns, so free the waiting ones now.
    worker.abort_commands()
    # Runs in the main thread, inside waitress' loop: SystemExit makes serve() return.
    raise SystemExit(0)


def run_asyncio_loop_forever(asyncio_loop):
    asyncio.set_event_loop(asyncio_loop)
    asyncio_loop.run_forever()


class Outcome(Enum):
    DONE = 'done'
    FAILED = 'failed'  # the plug answered with an error
    NOT_SENT = 'not sent'
    UNKNOWN = 'unknown'  # sent, but not confirmed: the plug may have switched


class CommandResult(NamedTuple):
    outcome: Outcome
    # When done and the state was asked for: whether each switched socket is on, None if unknown.
    states: dict[int, bool | None] = {}


class Command:
    """A queued operation. Changed only on the asyncio loop's thread; other threads wait for `result`."""

    def __init__(self, operation: str, socket_no: int, read_state: bool = False):
        self.operation = operation
        self.socket_no = socket_no
        self.read_state = read_state  # only when a request waits for it, since the read delays the next commands
        self.deadline = time.monotonic() + COMMAND_MAX_AGE
        self.sent = False
        self.result: concurrent.futures.Future[CommandResult] = concurrent.futures.Future()

    def finish(self, outcome: Outcome, states: dict[int, bool | None] | None = None) -> None:
        if not self.result.done():
            self.result.set_result(CommandResult(outcome, states or {}))

    def finish_unconfirmed(self) -> None:
        self.finish(Outcome.UNKNOWN if self.sent else Outcome.NOT_SENT)


async def read_states(device, command: Command) -> dict[int, bool | None]:
    """Asks the plug for the state of the switched sockets: it confirms a command for both only as a whole."""
    sockets = [command.socket_no] if command.socket_no else [1, 2]
    time_left = command.deadline - STATE_READ_MARGIN - time.monotonic()
    try:
        async with asyncio.timeout(min(STATE_READ_TIMEOUT, time_left)):
            await device.async_update()
        return {number: device.is_on(channel=number) for number in sockets}
    except (Exception, asyncio.CancelledError) as e:
        # Also when cancelled by a lost connection or a shutdown: the command itself has succeeded.
        logging.info(f"The sockets' state couldn't be read: {type(e).__name__}: {e}")
        if command.socket_no:
            # The library has stored the state that the plug confirmed. For both sockets it stores only channel 0.
            return {command.socket_no: device.is_on(channel=command.socket_no)}
        return dict.fromkeys(sockets)


async def devices_operation_async(device, command: Command):
    operation, socket_no = command.operation, command.socket_no
    try:
        await device.async_update()
        command.sent = True
        if operation == 'on':
            await device.async_turn_on(channel=socket_no)
            logging.info(f"Turned on socket {socket_no}.")
        elif operation == 'off':
            await device.async_turn_off(channel=socket_no)
            logging.info(f"Turned off socket {socket_no}.")
        elif operation == 'toggle':
            await device.async_toggle(channel=socket_no)
            logging.info(f"Toggled socket {socket_no}.")
        else:
            logging.error(f"Invalid operation: {operation}")
            notify_error("Invalid Meross operation requested", "An unsupported device operation was requested.")
            return
        command.finish(Outcome.DONE, await read_states(device, command) if command.read_state else None)
    except Exception as e:
        if isinstance(e, CommandError):
            command.finish(Outcome.FAILED)
        else:
            command.finish_unconfirmed()
        logging.exception(f"Error during devices operation: {e}")
        notify_error("Meross device operation failed",
                     f"{operation}, socket {socket_no}: {type(e).__name__}. Check the application logs.")


class LoginRejectedError(Exception):
    """Missing or wrong credentials: retrying can't help."""


def is_throttled(error: Exception) -> bool:
    return (isinstance(error, TooManyTokensException)
            or isinstance(error, HttpApiError) and error.error_code in THROTTLED_CODES)


class MerossWorker:
    """Keeps the Meross session alive and runs the commands.

    All state changes happen on the asyncio loop's thread, so they need no locks. Other threads
    only call submit(), abort_commands() and is_alive(), and read `connected`.
    """

    def __init__(self):
        self.connected = False
        self._loop = None
        self._task = None
        self._last_tick = None
        self._commands = asyncio.Queue()
        self._operation = None  # task of the command being run
        self._http_client = None
        self._manager = None
        self._dropped = False  # the MQTT connection dropped at least once in this session
        self._lost_at = 0.0
        self._outage_since = None
        self._outage_notified = False
        self._throttling_notified = False
        self._outage_losses = 0  # commands lost since _outage_since
        self._loss_notified_at = None  # None again after a success or an announced outage
        self._discovery_failing_since = None
        self._plug_uuid = None
        self._plug_missing_since = None
        self._plug_missing_notified = False

    # --- Called from other threads ---

    def start(self, asyncio_loop) -> None:
        self._loop = asyncio_loop
        self._tick()
        self._task = asyncio.run_coroutine_threadsafe(self._start(), asyncio_loop).result()

    def stop(self) -> None:
        asyncio.run_coroutine_threadsafe(self._stop(), self._loop).result(timeout=WORKER_STOP_TIMEOUT)

    def is_alive(self) -> bool:
        return (self._task is not None and not self._task.done()
                and time.monotonic() - self._last_tick < LIVENESS_TIMEOUT)

    def submit(self, operation: str, socket_no: int, read_state: bool = False) -> Command | None:
        """Queues a command; None when it can't be run now."""
        if self._loop is None:
            return None
        # Either the loop claims the command or the timeout cancels the claim, never both. Cancelling
        # `future` can't tell: that can succeed when the command is queued already.
        claim = concurrent.futures.Future()
        future = asyncio.run_coroutine_threadsafe(
            self._claim_and_enqueue(claim, operation, socket_no, read_state), self._loop)
        try:
            return future.result(timeout=SUBMIT_TIMEOUT)
        except TimeoutError:
            if claim.cancel():
                return None  # reported once the loop runs again
            return future.result()

    def abort_commands(self) -> None:
        """Ends all commands, and so the requests waiting for them. Doesn't block."""
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._drop_commands)

    # --- Worker loop ---

    async def _start(self) -> asyncio.Task:
        return asyncio.create_task(self.run())

    async def _stop(self) -> None:
        self._task.cancel()
        await asyncio.wait({self._task})

    def _tick(self) -> None:
        self._last_tick = time.monotonic()
        self._notify_outage_if_due()

    async def _sleep(self, seconds: float) -> None:
        """Sleeps, but keeps ticking."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self._tick()
            await asyncio.sleep(min(left, 1))
        self._tick()

    async def run(self) -> None:
        delay = LOGIN_RETRY_MIN
        while True:
            connected_at = None
            throttled = False
            try:
                await self._connect()
                connected_at = time.monotonic()
                await self._serve()
                logging.warning(f"No Meross connection for {RELOGIN_AFTER} s, logging in again.")
            except LoginRejectedError as e:
                # Not retried: repeated bad logins could lock the account.
                logging.error(f"Meross login rejected, not retrying: {e}")
                notify_error("Meross login rejected",
                             "Check the Meross credentials and restart the app. It will not retry by itself.")
                self._outage_since = None  # replaced by the message above
                break
            except Exception as e:
                logging.error(f"Meross session failed: {type(e).__name__}: {e}")
                throttled = is_throttled(e)
                if throttled:
                    self._notify_throttled(e)  # first, so that it replaces the generic message
                self._mark_lost()
            finally:
                await self._close_session()
            if connected_at is not None and time.monotonic() - connected_at >= STABLE_SESSION:
                delay = LOGIN_RETRY_MIN
            if throttled:
                logging.warning(f"Meross is throttling the account, next login in {THROTTLED_RETRY} s.")
                await self._sleep(THROTTLED_RETRY)
                continue
            logging.info(f"Next Meross login in {delay} s.")
            await self._sleep(delay)
            delay = min(delay * 2, LOGIN_RETRY_MAX)
        while True:
            await self._sleep(1)

    async def _connect(self) -> None:
        if not EMAIL:
            raise LoginRejectedError("Meross email not set.")
        if not PASSWORD:
            raise LoginRejectedError("Meross password not set.")
        logging.info("Connecting to Meross.")
        self._dropped = False
        self._discovery_failing_since = None
        self._tick()
        async with asyncio.timeout(LOGIN_TIMEOUT):
            try:
                creds = await MerossHttpClient.async_login(api_base_url=API_BASE_URL, email=EMAIL, password=PASSWORD)
            except BadLoginException as e:
                raise LoginRejectedError(f"{type(e).__name__}: {e}") from e
            except HttpApiError as e:
                if e.error_code in REJECTED_LOGIN_CODES:
                    raise LoginRejectedError(e.error_code.name) from e
                raise
            # Kept from here on, so that a failure below still logs out.
            self._http_client = MerossHttpClient(cloud_credentials=creds)
            self._http_client = await MerossHttpClient.async_from_cloud_creds(creds)
        # The library's own discovery on each connect would only cost HTTP calls and, at the start, log the
        # plug as new. After a reconnect, _check_connection() and _look_for_plug() refresh the plug.
        self._manager = MerossManager(http_client=self._http_client, auto_discovery_on_connection=False)
        self._manager.register_push_notification_handler_coroutine(self._on_push)
        await self._discover(DISCOVERY_TIMEOUT)
        if self._dropped:
            raise ConnectionError("The connection dropped during the device discovery.")
        self._mark_connected()

    async def _serve(self) -> None:
        """Runs commands until the connection has been down for RELOGIN_AFTER."""
        next_lookup = 0.0
        while True:
            self._tick()
            if not self.connected:
                if time.monotonic() - self._lost_at >= RELOGIN_AFTER:
                    return
                if await self._check_connection():
                    self._mark_connected()
                    next_lookup = 0.0  # the plug's status may be stale
                else:
                    await self._sleep(RECONNECT_CHECK_PAUSE)
                continue

            plug = self._online_plug()
            if plug is not None:
                self._mark_plug_found()
                next_lookup = 0.0
            else:
                self._drop_commands()
                if time.monotonic() >= next_lookup:
                    next_lookup = await self._look_for_plug() + time.monotonic()
                    continue
                self._notify_plug_missing_if_due()

            try:
                command = await asyncio.wait_for(self._commands.get(), timeout=1)
            except TimeoutError:
                continue
            await self._run_command(command)

    async def _close_session(self) -> None:
        manager, http_client = self._manager, self._http_client
        self._manager = self._http_client = self._plug_uuid = None
        self.connected = False
        self._drop_commands()
        if manager:
            try:
                manager.close()
            except Exception as e:
                logging.warning(f"Error closing the Meross manager: {type(e).__name__}: {e}")
            # close() misses a client whose thread is reconnecting at that moment: it would connect
            # and live on next to the new session. There is no public way to stop it. loop_stop()
            # waits for the thread, hence not on the event loop.
            for client in manager._mqtt_clients.values():
                threading.Thread(target=client.loop_stop, daemon=True).start()
        if http_client:
            try:
                async with asyncio.timeout(LOGOUT_TIMEOUT):
                    await http_client.async_logout()
                logging.info("Logged out of Meross.")
            except Exception as e:
                logging.warning(f"Meross logout failed: {type(e).__name__}: {e}")

    # --- Connection ---

    async def _discover(self, timeout: float) -> None:
        self._tick()
        async with asyncio.timeout(timeout):
            # The library enrolls new devices one by one and waits 10 s for each that doesn't answer,
            # so other devices could use up the whole timeout.
            devices = await self._http_client.async_list_devices()
            plugs = [device for device in devices if device.device_type == PLUG_TYPE]
            # The library's first MQTT connect blocks the event loop, so no timeout can interrupt it:
            # leave it the whole LIVENESS_TIMEOUT.
            self._tick()
            await self._manager.async_device_discovery(cached_http_device_list=plugs)
        self._tick()
        enrolled = {plug.uuid for plug in self._manager.find_devices(device_type=PLUG_TYPE)}
        for plug in plugs:
            if plug.online_status == OnlineStatus.ONLINE and plug.uuid not in enrolled:
                logging.warning(f"The {PLUG_TYPE} device {plug.dev_name} ({plug.uuid}) is online, "
                                "but it couldn't be enrolled: it didn't answer the library's query.")

    async def _check_connection(self) -> bool:
        """Tells whether Meross can be reached, waiting a moment for the library to reconnect."""
        self._tick()
        self._dropped = False
        devices = self._manager.find_devices()
        try:
            if not devices:
                # The library opens the MQTT connection for the first online device, so without
                # one the HTTP API is all there is to check.
                await self._discover(CONNECTION_CHECK_TIMEOUT)
            else:
                async with asyncio.timeout(CONNECTION_CHECK_TIMEOUT):
                    await devices[0].async_update()
        except (CommandTimeoutError, CommandError):
            pass  # sent through the broker, only the device didn't answer properly
        except TokenExpiredException:
            raise
        except Exception as e:
            if is_throttled(e):
                raise
            logging.info(f"No Meross connection: {type(e).__name__}: {e}")
            return False
        # An unanswered command looks the same when the connection dropped again while waiting.
        return not self._dropped

    async def _on_push(self, notification, devices, manager) -> None:
        # The library reports a dropped MQTT connection as an UNKNOWN status of each device;
        # devices never send that status themselves.
        if (manager is self._manager and isinstance(notification, OnlinePushNotification)
                and notification.status == OnlineStatus.UNKNOWN.value):
            self._dropped = True
            if self.connected:
                self._mark_lost()

    def _mark_connected(self) -> None:
        logging.info("Connected to Meross.")
        self.connected = True
        self._notify_outage_if_due()
        if self._outage_notified:
            now = datetime.now(timezone.utc)
            # The first message can be lost when a DNS or internet outage outlasts the retries,
            # so this one has it all.
            message = (f"It was unavailable since {self._outage_since:%Y-%m-%d %H:%M:%S} UTC, "
                       f"for {timedelta(seconds=round((now - self._outage_since).total_seconds()))}.")
            if self._outage_losses:
                message += f" Commands lost in that time: {self._outage_losses}."
            notify_business_event("Meross connection restored", message)
            # The message about a lost command can be lost in the same way.
            self._loss_notified_at = None
        self._outage_since = None
        self._outage_losses = 0
        self._outage_notified = False
        self._throttling_notified = False

    def _mark_lost(self) -> None:
        self.connected = False
        self._lost_at = time.monotonic()
        if self._outage_since is None:
            logging.warning("Meross is unavailable.")
            self._outage_since = datetime.now(timezone.utc)
        self._drop_commands()  # after the above, so that they count as lost in this outage
        self._notify_outage_if_due()

    def _notify_outage_if_due(self) -> None:
        if (self._outage_since is not None and not self._outage_notified
                and datetime.now(timezone.utc) - self._outage_since >= timedelta(seconds=OUTAGE_NOTIFY_AFTER)):
            self._outage_notified = True
            notify_error("Meross unavailable", "The app keeps trying to reconnect.")

    def _notify_throttled(self, error: Exception) -> None:
        """Names the cause once per outage, without OUTAGE_NOTIFY_AFTER: the wait is much longer anyway."""
        if self._throttling_notified:
            return
        self._throttling_notified = True
        self._outage_notified = True  # no generic message after this one, but the recovery is announced
        cause = "too many open sessions" if isinstance(error, TooManyTokensException) else error.error_code.name
        notify_error("Meross is blocking logins",
                     f"Cause: {cause}. The app tries again every {THROTTLED_RETRY / 60:g} minutes. "
                     "Don't restart it: it would log in at once, which can prolong the block.")

    # --- Plug ---

    def _online_plug(self) -> BaseDevice | None:
        plugs = {plug.uuid: plug for plug in self._manager.find_devices(device_type=PLUG_TYPE)}
        if self._plug_uuid not in plugs:
            online = [uuid for uuid, plug in plugs.items() if plug.online_status == OnlineStatus.ONLINE]
            # Once chosen, a plug is kept for the session, so commands never move to another one.
            self._plug_uuid = online[0] if len(online) == 1 else None
        plug = plugs.get(self._plug_uuid)
        return plug if plug is not None and plug.online_status == OnlineStatus.ONLINE else None

    async def _look_for_plug(self) -> float:
        """Runs a discovery and returns the number of seconds to wait before the next one."""
        try:
            await self._discover(DISCOVERY_TIMEOUT)
        except TokenExpiredException:
            raise
        except Exception as e:
            logging.warning(f"Device discovery failed: {type(e).__name__}: {e}")
            if is_throttled(e):
                # A new session can't help. In this one, the plug can still come back by a push.
                self._mark_plug_missing()
                return THROTTLED_RETRY
            if self.connected and not await self._check_connection():
                self._mark_lost()
            self._discovery_failing_since = self._discovery_failing_since or time.monotonic()
            failing_for = time.monotonic() - self._discovery_failing_since
            if failing_for >= RELOGIN_AFTER:
                raise ConnectionError("The device discovery keeps failing, logging in again.") from e
            return min(max(failing_for, PLUG_LOOKUP_RETRY_MIN), PLUG_LOOKUP_INTERVAL)
        self._discovery_failing_since = None
        if self.connected and self._online_plug() is None:
            self._mark_plug_missing()
        return PLUG_LOOKUP_INTERVAL

    def _mark_plug_missing(self) -> None:
        if self._plug_missing_since is None:
            self._plug_missing_since = time.monotonic()
            logging.error(f"There isn't exactly one online {PLUG_TYPE} device.")
        self._notify_plug_missing_if_due()

    def _notify_plug_missing_if_due(self) -> None:
        if (self._plug_missing_since is not None and not self._plug_missing_notified
                and time.monotonic() - self._plug_missing_since >= OUTAGE_NOTIFY_AFTER):
            self._plug_missing_notified = True
            notify_error("Meross device unavailable",
                         "The app needs exactly one supported online Meross device. It keeps looking for it.")

    def _mark_plug_found(self) -> None:
        if self._plug_missing_since is not None:
            logging.info(f"The {PLUG_TYPE} device is online.")
        if self._plug_missing_notified:
            notify_business_event("Meross device available", "The supported Meross device is online.")
        self._plug_missing_since = None
        self._plug_missing_notified = False
        self._discovery_failing_since = None

    # --- Commands ---

    async def _claim_and_enqueue(self, claim: concurrent.futures.Future, operation: str,
                                 socket_no: int, read_state: bool) -> Command | None:
        if not claim.set_running_or_notify_cancel():
            self._report_lost(operation, socket_no, "the app was busy")
            return None
        return await self._enqueue(operation, socket_no, read_state)

    async def _enqueue(self, operation: str, socket_no: int, read_state: bool = False) -> Command | None:
        if shutdown_requested.is_set() or not self.connected or self._online_plug() is None:
            self._report_lost(operation, socket_no, self._loss_reason())
            return None
        command = Command(operation, socket_no, read_state)
        self._commands.put_nowait(command)
        # The worker may be busy with a discovery for longer than that.
        self._loop.call_later(COMMAND_MAX_AGE, command.finish_unconfirmed)
        return command

    def _drop_commands(self) -> None:
        """Drops the queued commands and the running one, so that none runs after an outage."""
        while not self._commands.empty():
            self._drop(self._commands.get_nowait())
        if self._operation is not None:
            self._operation.cancel()

    def _drop(self, command: Command) -> None:
        self._report_lost(command.operation, command.socket_no, self._loss_reason())
        command.finish(Outcome.NOT_SENT)

    def _loss_reason(self) -> str:
        if shutdown_requested.is_set():
            return "the app is shutting down"
        if not self.connected:
            return "the app isn't connected to Meross"
        if self._online_plug() is None:
            return "the plug is unavailable"
        return f"not finished within {COMMAND_MAX_AGE} s"

    def _report_lost(self, operation: str, socket_no: int, reason: str, sent: bool = False) -> None:
        """Logs a command that was rejected, dropped or aborted, and sends a message unless one was sent lately."""
        title = "Meross command not confirmed" if sent else "Meross command not run"
        message = f"{operation}, socket {socket_no}: {reason}."
        if sent:
            message += " The plug may have switched."
        logging.warning(f"{title}: {message}")
        if self._outage_since is not None:
            self._outage_losses += 1
        now = time.monotonic()
        if self._loss_notified_at is not None and now - self._loss_notified_at < LOST_COMMAND_NOTIFY_INTERVAL:
            return
        self._loss_notified_at = now
        notify_error(title, f"{message}\nFurther lost commands won't be reported here for "
                            f"{LOST_COMMAND_NOTIFY_INTERVAL / 3600:g} hours, or until a command succeeds or a "
                            "restored connection is reported, only in the app's log.")

    async def _run_command(self, command: Command) -> None:
        plug = self._online_plug() if self.connected else None
        time_left = command.deadline - time.monotonic()
        if plug is None or time_left <= 0:
            self._drop(command)
            return
        description = f"operation: {command.operation}, socket: {command.socket_no}"
        logging.info(f"Handling {description}, device: {plug.type}")
        self._operation = asyncio.create_task(devices_operation_async(plug, command))
        try:
            await asyncio.wait({self._operation}, timeout=time_left)
        finally:
            if not self._operation.done() or self._operation.cancelled():
                self._report_lost(command.operation, command.socket_no, self._loss_reason(), command.sent)
            command.finish_unconfirmed()  # no effect when it has finished
            if command.result.result().outcome is Outcome.DONE:
                self._loss_notified_at = None
            self._operation.cancel()
            self._operation = None


worker = MerossWorker()


@app.route('/', methods=['GET'])
def index():
    return 'Hello to MerossIOT REST!', 200


@app.route('/healthcheck', methods=['GET'])
def healthcheck():
    """Readiness: is Meross connected now."""
    if worker.connected:
        return jsonify({"status": "OK"}), 200
    return jsonify({"status": "Not connected to Meross"}), 500


@app.route('/livez', methods=['GET'])
def livez():
    """Liveness: fails only when a restart can help, so never because of a Meross outage."""
    if worker.is_alive():
        return jsonify({"status": "OK"}), 200
    return jsonify({"status": "Worker loop stopped"}), 500


@app.route('/sockets/<operation>', methods=['GET'])
@app.route('/sockets/<operation>/<socket_no>', methods=['GET'])
def sockets_operation(operation, socket_no=0):
    try:
        socket_no = int(socket_no)
        # For mss620 socket numbers are between 1 and 2; 0 for all sockets
        if socket_no < 0 or socket_no > 2:
            return jsonify({"error": "Socket number out of bounds"}), 400

        allowed_operations = {"on", "off", "toggle"}
        if operation not in allowed_operations:
            return jsonify({"error": "Invalid operation"}), 400

    except ValueError:
        return jsonify({"error": "Invalid socket number"}), 400

    waits = accepts_html() and waiting_slots.acquire(blocking=False)
    try:
        command = worker.submit(operation, socket_no, read_state=waits)
        if command is None:
            return jsonify({"error": "Meross or the device is unavailable"}), 503
        if waits:
            return wait_for_result(command)
        return jsonify({"status": "Operation queued"}), 202
    finally:
        if waits:
            waiting_slots.release()


def accepts_html() -> bool:
    """Tells a person's browser from a script, whose usual `*/*` doesn't count."""
    return 'text/html' in request.headers.get('Accept', '').lower()


def wait_for_result(command: Command):
    try:
        # The worker finishes each command by its deadline, unless its loop hangs.
        result = command.result.result(timeout=COMMAND_MAX_AGE + 1)
    except TimeoutError:
        result = CommandResult(Outcome.UNKNOWN)
    if result.outcome is Outcome.DONE:
        names = {True: "on", False: "off", None: "unknown"}
        return jsonify({"status": "done", "sockets": {str(n): names[on] for n, on in result.states.items()}}), 200
    if result.outcome is Outcome.FAILED:
        return jsonify({"error": "The device answered with an error"}), 502
    if result.outcome is Outcome.NOT_SENT:
        return jsonify({"error": "The operation was not sent to the device"}), 503
    return jsonify({"error": "The device did not confirm the operation, it may have switched"}), 504


def main():
    library_versions = f"MerossIot {version('meross_iot')}, Python {platform.python_version()}"
    logging.info(f"Starting the app, version {APP_VERSION} ({library_versions}).")
    discord_thread = threading.Thread(target=run_discord_sender, daemon=True)
    discord_thread.start()
    notify_business_event("App started", f"The MerossIOT REST app has started.\n{library_versions}")
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)
    loop = asyncio.new_event_loop()
    try:
        threading.Thread(target=run_asyncio_loop_forever, args=(loop,), daemon=True).start()
        worker.start(loop)
        serve(app, host='0.0.0.0', port=8080)
    except Exception as e:
        logging.error(f"Unexpected error {e}")
        notify_error("Unexpected app error")
    finally:
        logging.info("Shutting down app.")
        shutdown_requested.set()
        try:
            worker.stop()
        except Exception as e:
            logging.warning(f"Meross worker did not stop cleanly: {type(e).__name__}: {e}")
        notify_business_event("App stopped", "The MerossIOT REST app is shutting down.")
        discord_queue.put(None)
        discord_thread.join(timeout=DISCORD_FLUSH_TIMEOUT)
        if discord_thread.is_alive():
            logging.warning("Shutting down before all Discord messages were sent.")
        logging.shutdown()
        # A normal exit would wait for a DNS lookup still running in asyncio's thread pool.
        os._exit(0)


if __name__ == '__main__':
    main()
