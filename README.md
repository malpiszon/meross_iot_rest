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
- Secrets taken from Docker secrets (`get-docker-secret` lib).
- Optional Discord notifications for app lifecycle events and important errors.

## Configuration

Required Docker secrets:

- `meross_email`
- `meross_password`

Optional Docker secret:

- `discord_webhook_url` - enables Discord notifications when provided.

Optional environment variables:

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
