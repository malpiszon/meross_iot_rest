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
- Optional Discord notifications for app lifecycle events and important errors.

## Configuration

Credentials are read from Docker secrets (files in `/run/secrets`). When a secret file is missing, the matching environment variable is used instead. Prefer secrets: environment variables are visible in `docker inspect` and the process environment. On Kubernetes, a Secret mounted as files at `/run/secrets` works the same way.

| Docker secret | Environment variable | |
| --- | --- | --- |
| `meross_email` | `MEROSS_EMAIL` | required |
| `meross_password` | `MEROSS_PASSWORD` | required |
| `discord_webhook_url` | `DISCORD_WEBHOOK_URL` | optional, enables Discord notifications |

Other optional environment variables:

- `MEROSS_API_BASE_URL` - defaults to `https://iotx-eu.meross.com`.
- `APP_NAME` - name shown in Discord messages, defaults to `MerossIOT REST`.

## Image tags

Pin a version tag, `X.Y.Z` (or `X.Y`), so Renovate or Dependabot can propose updates. Every image published from `master` gets a new version: on code changes, and also on rebuilds for a new MerossIot release or Python base image. Automatic publishes bump the patch; a manual workflow run can bump the minor or major instead. The `latest`, `sha-<commit>`, `merossiot-<version>` and `python-<tag>` tags are also published. `sha-<commit>` exists only for commits that were the head of `master` when published.

[GitHubPackageBadge]: https://github.com/malpiszon/meross_iot_rest/actions/workflows/build_and_push.yml/badge.svg
[GitHubPackageLink]: https://github.com/malpiszon/meross_iot_rest/pkgs/container/meross_iot_rest
[DockerPublishingBadge]: https://github.com/malpiszon/meross_iot_rest/actions/workflows/build_and_push.yml/badge.svg
[DockerPullsBadge]: https://badgen.net/docker/pulls/malpiszon/meross_iot_rest?icon=docker&label=Docker+Pulls&labelColor=black&color=green
[DockerSizeBadge]: https://badgen.net/docker/size/malpiszon/meross_iot_rest?icon=docker&label=Docker+Size&labelColor=black&color=green
[DockerLink]: https://hub.docker.com/r/malpiszon/meross_iot_rest
