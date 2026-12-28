# MerossIOT REST

[![GitHubPackage][GitHubPackageBadge]][GitHubPackageLink]
[![DockerPublishing][DockerPublishingBadge]][DockerLink]
[![DockerSize][DockerSizeBadge]][DockerLink]
[![DockerPulls][DockerPullsBadge]][DockerLink]

RESTed (Flask with Waitress) example of [MerosIot](https://github.com/albertogeniola/MerossIot) library.

Starts a Meross Manager infinite loop that executes operations received from REST endpoints on available devices.

- Right now only:
  - `mss620` device supported.
  - `on`, `off`, `toggle` operations supported.
- Credentials taken from Docker secrets, with environment variables as a fallback (`get-docker-secret` lib).
- Optional Discord notifications for app lifecycle events, outages of a minute or longer, logins blocked by Meross (at once, with the cause), lost commands and important errors. Messages show the time of the event; one that can't be sent is retried for up to 5 minutes.
- A command that is rejected, dropped or aborted is reported to Discord with the operation, the socket and the reason. After one such message, further lost commands aren't reported to Discord for 12 hours, or until a command succeeds or a restored Meross connection is reported, only in the app's log. The message about a restored Meross connection says how many were lost in the outage.
- Recovers from Meross and network outages without a restart. Wrong credentials are not retried, since that could lock the account: fix them and restart the app. When Meross throttles or locks the account, the next login waits 30 minutes. Don't restart the app then: it would log in at once, which can prolong the block.

## Endpoints

| Endpoint | Answers |
| --- | --- |
| `/sockets/<on\|off\|toggle>[/<0-2>]` | `202` when the command is queued (`0`, the default, means both sockets), `400` when it is invalid, `503` when Meross or the plug is unavailable. A command that can't run in time is dropped, never run after an outage. In a browser, shows the result instead, see below. |
| `/healthcheck` | Readiness: `200` while connected to Meross, otherwise `500`. An offline plug doesn't fail it. |
| `/livez` | Liveness: `500` when the worker loop has stopped or hangs, otherwise `200`. A Meross outage never fails it, so restart the container on this one, not on `/healthcheck`. |

A request to `/sockets` that accepts `text/html`, as browsers do, waits up to about 15 s for the result (at most 2 requests at a time, the next ones get the `202`):

| Status | Meaning |
| --- | --- |
| `200` | Done; the answer has the state of each switched socket, read from the plug afterwards, e.g. `{"sockets": {"1": "on", "2": "on"}, "status": "done"}`. When that read fails, a single socket has the state the plug confirmed, and both sockets are `unknown`. |
| `502` | The plug answered with an error. |
| `503` | Not sent to the plug, safe to repeat. |
| `504` | Sent, but not confirmed. The plug may have switched, so check it before repeating a `toggle`. |

## Configuration

Credentials are read from Docker secrets (files in `/run/secrets`). When a secret file is missing, the matching environment variable is used instead. Prefer secrets: environment variables are visible in `docker inspect` and the process environment. On Kubernetes, a Secret mounted as files at `/run/secrets` works the same way.

| Docker secret | Environment variable | |
| --- | --- | --- |
| `meross_email` | `MEROSS_EMAIL` | required |
| `meross_password` | `MEROSS_PASSWORD` | required |
| `discord_webhook_url` | `DISCORD_WEBHOOK_URL` | optional, enables Discord notifications |

Other optional environment variables:

- `MEROSS_API_BASE_URL` - defaults to `https://iotx-eu.meross.com`.
- `APP_NAME` - name shown in Discord messages, defaults to `MerossIOT REST`. Their footer also has the image version (`dev` when it isn't a release) and the hostname.

## Image tags

Pin a version tag, `X.Y.Z`, so Renovate or Dependabot can propose updates. Every image published from `master` gets a new version: on code changes, and also on rebuilds for a new MerossIot release or Python base image. Automatic publishes bump the patch; a manual workflow run can bump the minor or major instead. The `latest`, `sha-<commit>`, `merossiot-<version>` and `python-<tag>` tags are also published. `sha-<commit>` exists only for commits that were the head of `master` when published.

[GitHubPackageBadge]: https://github.com/malpiszon/meross_iot_rest/actions/workflows/build_and_push.yml/badge.svg
[GitHubPackageLink]: https://github.com/malpiszon/meross_iot_rest/pkgs/container/meross_iot_rest
[DockerPublishingBadge]: https://github.com/malpiszon/meross_iot_rest/actions/workflows/build_and_push.yml/badge.svg
[DockerPullsBadge]: https://badgen.net/docker/pulls/malpiszon/meross_iot_rest?icon=docker&label=Docker+Pulls&labelColor=black&color=green
[DockerSizeBadge]: https://badgen.net/docker/size/malpiszon/meross_iot_rest?icon=docker&label=Docker+Size&labelColor=black&color=green
[DockerLink]: https://hub.docker.com/r/malpiszon/meross_iot_rest
