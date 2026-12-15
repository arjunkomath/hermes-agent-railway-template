# Hermes Agent Railway Template

Deploy [Hermes Agent](https://github.com/NousResearch/hermes-agent) on Railway using the official Nous Research image, dashboard, and s6 process supervision. A minimal compatibility entrypoint maps variables from existing template deployments before handing control to the upstream `/init` process.

[![Deploy on Railway](https://railway.com/button.svg)](https://railway.com/deploy/hermes-agent)

## Railway configuration

The Dockerfile is pinned to this official image:

```text
nousresearch/hermes-agent:v1.0.4-desktop@sha256:a40ad60c05492438665c5198c2b83e4111410a599c5f862f20f578fa61b28736
```

`v1.0.4-desktop` (digest-pinned) is Hermes Agent v1.0.4 — published 2026-12-14, rolling up the ~829 PRs merged since v1.0.0 across the v1.0.1–v1.0.4 patch tags — in its `HERMES_BOT_DESKTOP=1` variant: identical Hermes code, plus the Bot Desktop display stack (tigervnc-standalone-server, Xfce components, dbus-x11, xauth, chromium; ~233 MB) that the Bot Screen needs against a headless Railway host (DEVS-1068). Changes that matter to this deployment: Slack `@`-reference hardening (shared files, user-group handles and forwarded text kept literal) plus a forwarding fix; Telegram retires a broken httpx write pool instead of failing every retry (#156504); MCP keepalive ping falls back to `list_tools` and configured OAuth client secrets are never sent to another authorization server; hot `SessionStore` reads/writes moved off the global lock and routing saves are fenced (fewer `state.db` write-lock stalls); and plugin auto-update is now on by default. The single-gateway topology is unchanged: named-profile s6 slots are registered down and the root slot shows their intent and multiplexes them (`gateway.multiplex_profiles: true` on our root config). `_config_version` 57 → 59, migrated on boot by `docker/stage2-hook.sh` (58 pins `voice.voice_chat_mode: chained` on existing homes, 59 drops the deprecated `voice.gpt_live.model: gpt-live-1` — neither touches our config). The explicit tag is pinned so a `stable`/`latest` re-point cannot move this service silently; the digest is the linux/amd64 manifest entry. The compatibility entrypoint delegates to this release's upstream entrypoint dispatcher so both normal PID-1 startup and Railway runtimes with an init wrapper are supported.
Note for upgrades: the Slack thread-status anchor `_AGENT_SESSIONS_SUPPORTED` is still present at v1.0.4 and the status path is unchanged, so `saga-patches/slack-legacy-status.sh` remains required. The boot reconciler still registers every named-profile slot DOWN by design (`reconcile_profile_gateways` present, `/run/hermes-service` scandir unchanged) and the root slot multiplexes them, which is the topology `saga-patches/code-review-gateway.sh` already enforces through its multiplex branch — keep the patch and its COPY line. `saga-patches/deadline-abandoned-worker.sh` anchors were re-verified against v1.0.4's `agent/deadline.py` (each appears exactly once) and the Dockerfile build-time gate still enforces it.

Use these service settings:

| Setting | Value |
|---|---|
| Start command | `/usr/local/bin/hermes-railway-entrypoint gateway run` |
| Volume mount | `/data` |
| Public port | `8080` |
| Health-check path | `/api/status` |
| Health-check timeout | `900` s (`railway.toml`) |
| Replicas | `1` |

Railway continues building this GitHub repository so existing template consumers receive update notifications. The compatibility entrypoint only translates legacy environment variables, then executes the official image's `/init`; s6-overlay still supervises the Hermes gateway and dashboard.

### Variables

```dotenv
PORT=8080
ADMIN_USERNAME=admin
ADMIN_PASSWORD=<generated-password>
```

The compatibility entrypoint maps the existing `ADMIN_USERNAME` and sealed `ADMIN_PASSWORD` values to the official dashboard variables before starting `/init`. Existing deployments therefore keep the same login without adding, copying, revealing, or re-entering credentials. It does not modify `config.yaml`. If `ADMIN_PASSWORD` is absent, it generates and logs a password as the previous template did.

For zero-interaction migration, a stable 32-byte dashboard session-signing secret is derived from `ADMIN_PASSWORD`. Derivation supports legacy passwords shorter than Hermes's 16-byte minimum signing-key length while preserving the existing login. After migration, operators may add `HERMES_DASHBOARD_BASIC_AUTH_SECRET` as an independent sealed value containing at least 32 random bytes. Rotating only this secret logs dashboard users out; it does not change the dashboard password or Hermes data. Neither the password nor the derived secret is written to `config.yaml`.

The Dockerfile supplies the remaining official variables:

```dotenv
HERMES_HOME=/data/.hermes
HERMES_WRITE_SAFE_ROOT=/data/.hermes
HERMES_LAZY_INSTALL_TARGET=/data/.hermes/lazy-packages
HERMES_DASHBOARD=1
HERMES_DASHBOARD_HOST=0.0.0.0
HERMES_GATEWAY_BOOTSTRAP_STATE=running
```

The entrypoint maps `PORT` to `HERMES_DASHBOARD_PORT` at runtime.

Provider credentials, messaging channels, models, skills, profiles, and gateway state are managed through the official dashboard and persisted under `/data/.hermes`.

## Local patches

`saga-patches/` holds operator patches applied on top of the pinned upstream image. They are copied into `/etc/cont-init.d/`, so they run as root on every container start, before any supervised service. Each one is idempotent, must exit 0 unconditionally (a non-zero cont-init script aborts the container), and verifies its own edit before touching the installed tree.

| Patch | Purpose | Delete when |
|---|---|---|
| `slack-legacy-status.sh` | Forces the Slack adapter onto the legacy `assistant.threads.setStatus` / `setTitle` methods. Hermes v0.21.3 ships slack-sdk ≥ 3.44 and prefers `agents.sessions.setStatus`, but that endpoint only accepts the enum `active\|processing\|suspended\|closed`; Hermes sends free-form phrases ("is thinking..."), Slack answers `invalid_arguments`, the adapter swallows it, and the Slack thread indicator disappears. | Upstream stops sending free-form text to `agents.sessions.setStatus`, or Slack retires the legacy assistant API. |
| `code-review-gateway.sh` | Restores the named-profile gateway slots at boot. Hermes v0.21.4's `container_boot.reconcile_profile_gateways` registers every named slot DOWN (multiplex-only convergence) while the root gateway refuses to multiplex inside an s6 container (`gateway_migrate._host_supports_migration`), so nothing serves the secondary profile and its bot goes dark on every container restart. Also strips the `--replace` flag the rendered run script carries, which the host-singleton guard refuses (respawn storm). Under multiplex `(gateway.multiplex_profiles: true` on this host's root config) the hook only keeps the slots parked down and injects the profile `home/bin` onto the root slot's `PATH`. | Upstream's boot reconciler starts named slots again — i.e. `/data/.hermes/logs/container-boot.log` shows `action=started` for the profile on a fresh boot — or the root slot's rendered run script stops needing the profile `PATH` injection. |
| `deadline-abandoned-worker.sh` | Bounds and makes observable the abandoned-worker leak in `agent/deadline.py`. `run_bounded_sync` starts a daemon worker per call and, on timeout, logs `worker abandoned` and returns — leaking that thread forever (its own docstring says so), and the leaked worker keeps any lock it held. Measured 2026-12-04: **14** abandoned workers across all log rotations, all `terminal.wait:LocalEnvironment`, and **23** `state.db … writer mutex unavailable` warnings naming one of them as the holder — so a leak blocks unrelated sessions. It also churns threads (~7,900 `Thread-N` creations over 8.4h against 140–170 live) and the container's `pids.max=1000` cgroup hit its cap **1,589** times, but **this leak is not claimed to be that cause**: 14 threads is 1.4% of the cap, and the real producer is unidentified. The hook adds a module-level registry that reaps finished workers with `join(timeout=0)` on the next acquisition, warns at ≥8 live workers naming each label and age (rate-limited to one line per 60s), and escalates at ERROR when a worker *or task* outlives its deadline by `max(300s, 10×timeout)` — for both the sync and async flavours. It does not kill threads (impossible in CPython) and changes no timeout, caller deadline or config value: a timed-out terminal command still returns `timed_out=True`. Reporting is sample-driven, so a wedged worker is named on the next call through the layer, not at the instant it wedges. | Upstream stops abandoning the worker — i.e. `agent/deadline.py` ships its own abandoned-worker registry or a bounded worker. The Dockerfile also runs this patch against the pinned image's `deadline.py` at **build** time, so an upstream refactor that moves its anchors fails the build instead of silently disabling the mitigation. |

## Upgrading Hermes

Update the pinned release and digest in `Dockerfile` deliberately after reviewing the upstream [release notes](https://github.com/NousResearch/hermes-agent/releases) and validating the new image. Do not use `latest`. Because the template remains GitHub-backed, merging an upgrade to the default branch notifies existing template consumers.

See the official [Hermes Docker documentation](https://hermes-agent.nousresearch.com/docs/user-guide/docker) for image behavior and configuration details.
