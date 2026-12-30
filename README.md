# agntspark-gateway

API Gateway + Auth + Control Plane for the AgntSpark AI Agent hosting platform.

This service implements the REST API contract already assumed by
[`agntspark-sdk`](../agntspark-sdk) and [`agntspark-console`](../agntspark-console):
`Authorization: Bearer <token>` auth (accepting either a JWT session token or
a long-lived API key), served under `/v1`. It's also the Control Plane: it
owns agent identity/config in Postgres, drives the pinned
[`agntspark-core`](https://github.com/AgntSpark1/agntspark-core) commit in
`pyproject.toml` (`AgentRuntime`, Docker, single host) to create, redeploy,
scale, and remove containers, and runs a background scheduler that
health-checks running agents and, when an agent opted in, asks that runtime
to auto-scale. There is no public stop or restart endpoint: delete stops and
removes the containers.

## Quick start

```bash
cp .env.example .env
docker compose up -d postgres redis
pip install -e ".[dev]"
alembic upgrade head
uvicorn agntspark_gateway.main:app --reload
```

Deploying agents requires a local Docker daemon and the `agntspark-net`
network (`docker network create agntspark-net`) — `docker compose up`
creates both automatically for the containerized gateway; running the
gateway directly on the host needs a Docker socket the current user can
reach (`unix:///var/run/docker.sock` by default).

`docker compose up` (no service names) also brings up Prometheus
(`:9090`) and Grafana (`:3000`, anonymous viewer access, Prometheus
datasource pre-provisioned) alongside Postgres/Redis/gateway — see
Observability below.

## Production deploy (single host)

`deploy/` holds a one-host production stack: Postgres + Redis + gateway +
Caddy (auto-HTTPS, serves the console SPA and proxies `/v1/*`, `/healthz`,
and `/readyz`). On a fresh Ubuntu 24.04 VM:

```bash
sudo API_DOMAIN=agntapi.agntspark.com AGENT_DOMAIN=run.agntspark.com bash deploy/bootstrap.sh
```

`AGENT_DOMAIN` needs a DNS-only (not proxied) wildcard record
(`*.run.agntspark.com`) pointing at the host — see Agent ingress below.

To update a provisioned host, run `sudo bash deploy/deploy.sh` there: it
updates the gateway checkout first, then runs the new `bootstrap.sh` with the
domains from `.env`. `.github/workflows/deploy.yml` does the same over SSH
after CI passes on `main` (or on demand), once its `DEPLOY_*` secrets are set;
the key gets a forced command so it can run nothing else (see the comment in
`deploy/deploy.sh`).

The script is idempotent — re-run it to pull `main` of the gateway,
console, core and templates repos, rebuild the agent images
(`agntspark/agent-runtime` plus one `agntspark/template-<name>` per official
template, local to the host) and restart. It also hardens the host:

- `ufw` allows only 22/80/443; Docker publishes nothing except Caddy
  (`daemon.json` binds default port mappings to `127.0.0.1`).
- Tenant containers can't reach the cloud metadata server
  (`agntspark-block-metadata.service` drops 169.254.169.254 in
  `DOCKER-USER`); run the VM without a cloud service account anyway.
  On GCE that address is also the VPC DNS resolver, so `daemon.json`
  points containers at public resolvers instead — without it, no
  container can resolve anything.
- Postgres/Redis sit on an internal `platform` network; agents only join
  `agntspark-net`.
- Agents can't reach each other: `agntspark-net` uses a fixed bridge
  (`agnt-agents`, `10.89.0.0/16`) and
  `agntspark-isolate-agents.service` drops container-to-container traffic
  on it except to/from Caddy (`10.89.0.2`). Tenants talk to each other only
  via public URLs. The unit loads `br_netfilter` and sets
  `net.bridge.bridge-nf-call-iptables=1` first — same-bridge traffic
  otherwise never reaches iptables and the rules silently do nothing.
- `/metrics` is 404 at the edge.
- Nightly database backups: `agntspark-backup.timer` runs `deploy/backup.sh`
  at 03:17 UTC, writing a `pg_dump` archive to `/opt/agntspark/backups`
  (mode 600, 14 days kept; restore command in the script). Once
  `R2_ACCOUNT_ID`, `R2_BUCKET`, `R2_ACCESS_KEY_ID` and
  `R2_SECRET_ACCESS_KEY` are in `.env`, each archive is also copied to that
  Cloudflare R2 bucket (kept `R2_KEEP_DAYS`, default 30), so a lost VM
  doesn't take the backups with it. Each archive is first restored into a
  scratch database and checked before it's kept. Put a healthchecks.io
  (or compatible) URL in `BACKUP_PING_URL` to be alerted when a backup
  fails or stops running.

Secrets are generated once into `/opt/agntspark/.env` (mode 600). **Back
up `SECRET_ENCRYPTION_KEY`** — losing it makes every stored agent secret
unreadable.

## Agent ingress

Every agent gets a stable public URL, `https://<slug>.<agent_base_domain>`
(`AgentResponse.url`; null when `AGNTSPARK_GATEWAY_AGENT_BASE_DOMAIN` is
unset). The slug is `<agent-name>-<6 random chars>` because agent ids
(`agt_…`) are mixed-case with `_` and can't be DNS labels.

Caddy terminates these hostnames (`deploy/Caddyfile`) using two internal,
non-public gateway endpoints (`routers/ingress.py`):

- `GET /internal/ingress/tls-ask?domain=` — on-demand TLS permission: a
  certificate is only issued for hostnames of existing agents.
- `GET /internal/ingress/route` (`forward_auth`, requires
  `X-Agnt-Internal-Token` = `AGNTSPARK_GATEWAY_INGRESS_INTERNAL_TOKEN`) —
  maps `X-Agnt-Host` to a random running replica and returns it as
  `X-Agnt-Upstream: <container-ip>:<deploy.port>`. On the way it:
  1. rate limits the caller: `X-Agnt-Client-IP` (set by Caddy, never by the
     visitor) may send the agent `rate_limit_rpm` requests a minute, or
     `AGNTSPARK_GATEWAY_INGRESS_DEFAULT_RPM_PER_IP` (120) when unset → 429;
  2. for `access: "private"` agents, requires `Authorization: Bearer agk_…`
     matching one of the agent's access keys → 401;
  3. caps the agent across all callers at its owner's plan `max_agent_rpm`
     (admins exempt) → 429;
  4. counts the request for metering.

  Unknown agent → 404, nothing running → 503. Every refusal is shown to the
  visitor as-is. The per-caller limit comes before the key check, so
  strangers hammering a private agent don't use up its callers' allowance.
  Limits and unflushed counts live in the gateway process
  (`security/ingress_limits.py`), matching its single-process deployment.

In the production stack, traffic goes straight from Caddy to the container
over `agntspark-net`; the gateway is not on that network
(`deploy/docker-compose.prod.yml`). The local `docker-compose.yml` does
attach the gateway to `agntspark-net`. Caddy proxies to
`<container-ip>:<DeployConfig.port>` (default 8080), so the process must
listen on that port. The runtime still publishes container port `8080/tcp`
on the host; production `daemon.json` binds published ports to
`127.0.0.1`.

Certificates (`AGENT_TLS`, written to `.env` by `bootstrap.sh`):

- `on_demand` (default): one Let's Encrypt certificate per hostname on its
  first visit, allowed by `tls-ask`. Each hostname is then published in
  certificate transparency logs, and scanners start requesting it within
  minutes; it also costs one of Let's Encrypt's 50 new certificates per
  registered domain per week.
- `wildcard`: chosen automatically once `CLOUDFLARE_API_TOKEN` (a Cloudflare
  API token with Zone → DNS → Edit on the zone) is in `.env`. Caddy, built
  with the Cloudflare DNS provider (`deploy/caddy/Dockerfile`), gets a single
  `*.AGENT_DOMAIN` certificate through a DNS challenge, so agent hostnames
  never appear in those logs.

## Endpoints

| Method & path | Auth | Notes |
|---|---|---|
| `POST /v1/auth/register` | none | `{email,password,name,invite_code?}` → JWT |
| `GET /v1/auth/registration` | none | `{mode}`: `open`, `invite` (register needs `invite_code`) or `closed` |
| `POST /v1/auth/login` | none | `{email,password}` → JWT |
| `GET /v1/auth/me` | Bearer (JWT or key) | current user |
| `GET /healthz` | none | liveness |
| `GET /readyz` | none | 200 only when Postgres answers |
| `POST /v1/api-keys` | JWT only | mint a new API key (raw value shown once) |
| `GET /v1/api-keys` | Bearer | list caller's own keys |
| `DELETE /v1/api-keys/{id}` | Bearer | revoke a key |
| `POST /v1/admin/invites` | admin | `{note?,max_uses?,expires_in_days?}` → invite (raw `code` shown once) |
| `GET /v1/admin/invites` | admin | list invites with status (no raw codes) |
| `DELETE /v1/admin/invites/{id}` | admin | revoke an invite |
| `GET /v1/admin/users` | admin | users with role, plan, active flag and agent count |
| `PATCH /v1/admin/users/{id}` | admin | `{role?,plan?,is_active?}` (can't demote/deactivate yourself) |
| `GET /v1/account/usage` | Bearer | caller's plan, limits, current usage and this month's metered usage |
| `GET /v1/billing` | Bearer | plan, subscription status, whether Stripe is configured |
| `POST /v1/billing/checkout` | JWT, developer+ | Stripe Checkout URL for the Pro price |
| `POST /v1/billing/portal` | JWT, developer+ | Stripe customer-portal URL |
| `POST /v1/billing/webhook` | Stripe signature | syncs `users.plan` from the subscription |
| `POST /v1/agents` | Bearer | create (+ deploy immediately if `deploy` is given); `access` defaults to `private`, and then the response's `access_key` is the agent's first key (shown once) |
| `GET /v1/agents` | Bearer | list caller's own agents (filter by `status`/`tag`) |
| `GET /v1/agents/{id}` | Bearer | get one |
| `PATCH /v1/agents/{id}` | Bearer | `{access?, rate_limit_rpm?}` — `rate_limit_rpm: null` restores the default |
| `POST /v1/agents/{id}/access-keys` | Bearer | `{label?}` → access key (raw `key` shown once) |
| `GET /v1/agents/{id}/access-keys` | Bearer | list the agent's access keys (preview only) |
| `DELETE /v1/agents/{id}/access-keys/{key_id}` | Bearer | revoke an access key |
| `DELETE /v1/agents/{id}` | Bearer | stop + remove containers, delete the record |
| `POST /v1/agents/{id}/deploy` | Bearer | (re)deploy, optionally with a new `DeployConfig` |
| `POST /v1/agents/{id}/scale` | Bearer | manual scale up/down |
| `GET /v1/agents/{id}/logs` | Bearer | recent container logs (tail-based) |
| `GET /v1/agents/{id}/logs/stream` | Bearer | SSE, polls every 2s |
| `GET /v1/agents/{id}/metrics` | Bearer | live CPU/memory from Docker stats |
| `GET /v1/agents/{id}/metrics/stream` | Bearer | SSE, polls every `interval`s (min 5) |
| `GET /metrics` | none | Prometheus scrape endpoint (platform-wide, not per-agent; blocked at the edge in production) |

## Auth model

- **JWT** (`security/jwt.py`): HS256, 60 min expiry, issued at register/login.
- **API keys** (`security/api_keys.py`): reuses `agntspark_core.auth.APIKey`'s
  `agnt_<token_urlsafe(32)>` format and SHA-256 hashing, backed by Postgres
  instead of the in-memory `APIKeyStore` in agntspark-core. A key
  authenticates as its owner and inherits that user's current role.
  `scopes` are stored and returned; request handlers do not check them.
  `last_used_at` is returned and never written.
- A single `Authorization: Bearer <token>` header accepts either — the
  `agnt_` prefix unambiguously distinguishes an API key from a JWT.
- **Registration mode** (`AGNTSPARK_GATEWAY_REGISTRATION_MODE`): `open`
  (default for development), `invite` (production default in
  `deploy/docker-compose.prod.yml`) or `closed`. In invite mode, `register`
  consumes one use of an admin-issued `inv_…` code (stored only as SHA-256,
  row-locked, and counted in the same transaction as the new account); every
  bad-code case returns the same `403 INVALID_INVITE`.
- **Roles are enforced**: new accounts are `developer`. Creating, deploying,
  scaling, and deleting agents, changing access or rate limits, managing
  agent access keys, minting API keys, and starting Checkout or the billing
  portal need `developer`. A viewer can read agents, logs, metrics, usage,
  and billing status, and can list or revoke that account's API keys.
  `/v1/admin/*` needs `admin`.
- **Plan quotas** (`plans.py`, `services/quota_service.py`): each user has a
  `plan` (`free` or `pro`). Limits below are the values in `plans.py`.
  Checked before create/deploy/scale (and before the scheduler auto-scales),
  so an over-quota request returns `403 QUOTA_EXCEEDED` with
  `details.{resource,limit,current,requested}` and changes nothing. Admins
  are exempt; admins set plans via `PATCH /v1/admin/users/{id}`.
  `max_replicas` is the account-wide cap on running replicas, not a
  per-agent cap. Quota checks read current usage and then act without a
  lock, so two concurrent requests can overshoot slightly
  (`quota_service.py`).

  | Limit | Free | Pro |
  |---|---|---|
  | Agents | 3 | 20 |
  | Running replicas (account) | 3 | 20 |
  | Total vCPU | 3 | 16 |
  | Total memory | 1536 MB | 8192 MB |
  | CPU per replica | 1.0 | 2.0 |
  | Memory per replica | 1024 MB | 4096 MB |
  | Public URL requests/minute per agent | 300 | 3000 |

  The monthly price is not stored in this repository. `plans.py` comments
  that Pro is $29/month; Checkout charges whatever Stripe price
  `AGNTSPARK_GATEWAY_STRIPE_PRICE_PRO` points at.
- **Usage metering** (`services/metering_service.py`, table `usage_hours`):
  every scheduler tick adds running replicas × requested vCPU/memory × the
  seconds since the previous tick (capped at 3× the interval, so a stalled
  tick isn't counted as usage) to an hourly bucket per agent. Requests the
  edge routes to an agent are counted in memory and flushed into the same
  buckets (`requests`) on each tick and at shutdown; a crash loses at most
  one interval's count. `GET /v1/account/usage` includes this month's
  replica-, vCPU- and memory-GB-hours and requests under `period`.
  Metering is reported only. Nothing in this service invoices those hours
  or requests, and there is no prepaid balance or per-token charge.
- **Billing** (`services/billing_service.py`, `routers/billing.py`): Stripe
  subscriptions for the `pro` plan. `POST /v1/billing/checkout` returns a
  Stripe Checkout URL (creating the Stripe customer once),
  `POST /v1/billing/portal` a customer-portal URL, and
  `POST /v1/billing/webhook` (signature-verified) keeps `users.plan` in sync:
  `active`/`trialing`/`past_due` → `pro`, anything else → `free`.
  `past_due` keeps Pro while Stripe retries the payment. There is no
  separate grace-period clock in this service. Upgrade and cancel happen
  in Stripe Checkout and the customer portal; the webhook applies the
  result. Subscription events are applied from Stripe's current
  subscription state, not from a possibly stale event snapshot. Disabled
  (503 `BILLING_NOT_CONFIGURED`, `GET /v1/billing` → `enabled: false`) until
  `AGNTSPARK_GATEWAY_STRIPE_SECRET_KEY` and `..._STRIPE_PRICE_PRO` are set;
  the webhook also needs `..._STRIPE_WEBHOOK_SECRET`. Downgrading doesn't stop
  running agents — quotas only refuse new work. Model-provider usage is
  not billed here: the caller supplies the provider key (see below).

See `agntspark_gateway/roles.py` for the `Role` (core) ↔ `"viewer"/"developer"/"admin"`
(console) string mapping.

## Agent Runtime / Control Plane

- `agntspark_gateway/runtime.py` bridges async request handlers to
  `agntspark_core.runtime.AgentRuntime`'s blocking docker-py calls via
  `asyncio.to_thread`. One `AgentRuntime` instance lives on `app.state` for
  the process's lifetime and is reconciled against live Docker state at
  startup (`runtime.reconcile()`), so a gateway restart doesn't orphan
  already-deployed agents.
- `agntspark_gateway/scheduler.py` runs a background loop
  (`AGNTSPARK_GATEWAY_SCHEDULER_INTERVAL_SECONDS`, default 30s) that
  health-checks every active agent, syncs its DB status/replica count from
  live Docker state, and evaluates auto-scaling for agents with
  `auto_scale: true`. Health here means the container status is `running`
  or `healthy`. Three consecutive unhealthy checks mark the agent
  `crashed`. The scheduler does not restart a crashed container.
- **Lifecycle.** `POST /v1/agents` stores the record and, if `deploy` is
  present, starts containers. `POST /v1/agents/{id}/deploy` starts or
  replaces the desired config and calls `AgentRuntime.deploy` again.
  That runtime method creates containers named
  `agntspark-<agent_id>-<index>` and does not stop or remove containers
  already running for that agent, so redeploying a live agent can fail on
  a name conflict. `POST /v1/agents/{id}/scale` adds or removes replicas
  and will not scale below one replica. `DELETE /v1/agents/{id}` stops and
  removes the containers, then deletes the row. `runtime.stop_agent`
  exists in the gateway bridge and is unused by the HTTP API.
- **What deploy actually applies.** The gateway passes replicas, image,
  decrypted env, CPU, and memory into `AgentRuntime.deploy`. The pinned
  core runtime sets Docker `mem_limit` and `memswap_limit` to the memory
  limit, `cpu_quota` to `cpu * 100000` (Docker's default period), drops
  all capabilities and adds back `CHOWN`, `DAC_OVERRIDE`, `FOWNER`,
  `FSETID`, `KILL`, `SETGID`, `SETUID`, and `NET_BIND_SERVICE`, sets
  `no-new-privileges`, and caps PIDs at 512. It does not set a read-only
  root filesystem, a custom seccomp profile, or a non-default user
  namespace. `runtime`, `framework`, `command`, `args`,
  `health_check_path`, `gpu`, `gpu_type`, `disk_gb`, and
  `ephemeral_storage_gb` are stored and returned; they are not passed to
  Docker. `min_replicas` and `max_replicas` are stored too. Auto-scale
  uses the core runtime defaults instead: minimum 1, maximum 10, scale up
  above 75% average CPU, scale down below 22.5%, 60 second cooldown, one
  replica per evaluation. The gateway checks plan headroom before asking
  for another replica. This is CPU-threshold scaling on one host, not a
  request-rate or multi-host autoscaler. Replica traffic is spread by
  picking a random running container IP in `routers/ingress.py`.
- **Secrets**: `DeployConfig.env` entries with `secret: true` are
  Fernet-encrypted (`security/secrets.py`) before being stored in the
  `agents` table and only decrypted right before container injection —
  this is the MVP's "secret store." The decrypted values are ordinary
  container environment variables. Generate a real production key with
  `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
  and set `AGNTSPARK_GATEWAY_SECRET_ENCRYPTION_KEY`.
- **Isolation boundary.** Each replica is a Docker container that shares
  the host kernel. Production keeps tenant containers off the `platform`
  network (Postgres, Redis, gateway) and drops container-to-container
  traffic on `agnt-agents` except to and from Caddy. The gateway mounts
  the host Docker socket so it can start those siblings. Anyone who can
  use that socket can control the host.
- **Single-host, Docker-only.** `AgentRuntime` tracks containers in-memory
  on one Docker host — this matches the current single-VM production
  target (`deploy/`). Kubernetes support is future work, not implemented
  here.
- **Default runtime image.** Omit both `image` and `build_path` to run
  `settings.docker_image` (`agntspark/agent-runtime`, built from
  agntspark-core's Dockerfile), which serves runtime contract v1
  (`GET /health`, `POST /invoke` — see agntspark-core's README). The
  gateway passes `AGENT_ID`, `AGENT_NAME`, `SYSTEM_PROMPT` (empty when unset,
  so a template image keeps its own prompt), `LLM_MODEL` and
  `LLM_PROVIDER` (inferred from the model: `claude-*` → anthropic,
  `gemini-*` → google, else openai).
- **Bring your own LLM key.** `AgentConfigIn.api_key` is stored as a
  Fernet-encrypted secret env var named for the model's provider
  (`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GOOGLE_API_KEY`), shown masked,
  and kept across redeploys that don't redefine it.
- **No build pipeline.** Supplying only `build_path` returns
  `501 BUILD_NOT_SUPPORTED`.
- **Metrics are partial by design.** `cpu_percent`/`memory_mb`/`replicas`
  in `/v1/agents/{id}/metrics` are real, live Docker stats.
  `request_count`/`request_rate`/latency percentiles there are always 0:
  requests are counted per hour for usage (above), but latency and errors
  would need Caddy's response to reach the gateway, which `forward_auth`
  doesn't provide.
- **Login/register rate limiting**: `security/rate_limit.py` is a
  Redis-backed fixed-window counter per client IP
  (`AGNTSPARK_GATEWAY_LOGIN_RATE_LIMIT_MAX_ATTEMPTS`, default 10 per
  `AGNTSPARK_GATEWAY_LOGIN_RATE_LIMIT_WINDOW_SECONDS`, default 300s).
  Fails **open** (allows the request) if Redis is unreachable or
  `AGNTSPARK_GATEWAY_REDIS_URL` is unset — an MVP tradeoff that never
  blocks legitimate logins over a Redis outage, at the cost of losing
  brute-force protection during that outage.

## Data layer

- **Postgres** via `pgvector/pgvector:pg16` (drop-in for `postgres:16`,
  extension pre-built). `alembic/versions/0003_pgvector.py` enables the
  `vector` extension — no table uses it yet; it's there so an
  embedding-backed agent-memory/RAG feature doesn't need a database swap
  later.
- **Redis** (`docker-compose.yml`) currently backs the login/register rate
  limiter above. `agntspark_core.config.MemoryConfig` (per-agent
  conversation history) also defaults to a `redis_url` — the gateway
  doesn't wire that up itself; an agent template that wants it connects
  directly using whatever `REDIS_URL`-style env var you inject via
  `DeployConfig.env`.

## Observability

- **`GET /metrics`**: Prometheus exposition format, backed by
  `agntspark_core.metrics` — the same registry `AgentRuntime` already
  updates on every deploy/scale/health-check
  (`agntspark_containers_active`, `_container_cpu_percent`,
  `_container_memory_mb`, `_agents_total`, ...). Real numbers reflecting
  what this gateway process is actually doing, not a separate/fake source.
- **Prometheus + Grafana** (`docker-compose.yml`, `observability/`):
  Prometheus scrapes the gateway's `/metrics` every 15s
  (`observability/prometheus.yml`); Grafana comes up with that Prometheus
  pre-provisioned as its default datasource
  (`observability/grafana-datasource.yml`) and anonymous viewer access
  for local dev — no dashboards are pre-built yet, build them in the
  Grafana UI against the `agntspark_*` metric names above.
- **Logs and request ids** (`observability.py`): every response carries
  `X-Request-ID` (the caller's when it's 1–64 safe characters, otherwise a
  new one), bound to every log line for that request, with one access log
  line each (`/healthz`, `/readyz`, `/metrics` excepted). With
  `ENVIRONMENT=production` logs are one JSON object per line
  (`docker compose logs gateway | jq`). Unhandled errors return
  `500 {"code": "INTERNAL_ERROR", "details": {"request_id": ...}}`, so a
  user's report can be matched to the log line, never the exception text.
- **Production config guard**: with `ENVIRONMENT=production` the gateway
  refuses to start on the public default `JWT_SECRET` or
  `SECRET_ENCRYPTION_KEY`, or with Stripe configured but no webhook secret.
- **Readiness**: `GET /readyz` is 200 only when the database answers (503
  otherwise) and is served at the edge, unlike `/metrics`. The deploy smoke
  test uses it.
- **Uptime** (`.github/workflows/uptime.yml`): every 10 minutes GitHub
  Actions checks `/readyz` and that the console loads. A failed run is the
  alert: GitHub emails whoever last edited that schedule.
- **Error reporting**: set `SENTRY_DSN` in `/opt/agntspark/.env` (Sentry or
  a self-hosted GlitchTip) and unhandled errors are reported there with
  their stack trace. Request bodies and personal data are never sent.
- **Deliberately not built**: Jaeger (distributed tracing) and an ELK/log-
  aggregation stack. There's one service to trace today (no inter-service
  request chains yet) and Docker's own log buffer plus `/logs` already
  covers debugging at this scale — revisit both once there's an actual
  multi-hop request path or log volume that outgrows `docker logs`.

## Known follow-ups (not in this slice)

1. ~~Console `/api` vs gateway `/v1` mismatch~~ — the console now calls
   `/v1` directly (same origin in production via Caddy).
2. ~~No path to create the first `ADMIN` user~~ — `register` never grants
   admin (no public API should let a caller self-grant elevated
   privileges); `scripts/set_user_role.py --email ... --role admin` does it
   as a maintenance operation. Roles are enforced (see Auth model); teams
   and shared ownership of agents are not built.
3. Multi-project scoping (`X-AgntSpark-Project`) and refresh tokens are
   reserved (config fields exist) but not implemented.
4. ~~No per-agent public ingress~~ / ~~no auth in front of agents~~ — see
   Agent ingress above. Still missing: custom domains.
5. Per-agent latency and error metrics — requests are counted, but nothing
   sees responses yet, see above.
6. Log/metric streaming is poll-based (every 2s / `interval`s), not a true
   push from Docker's log-follow API — simpler, sufficient for the current
   scale, revisit if polling overhead becomes real.
7. Redeploying a running agent does not remove its current containers
   first. There is no stop or restart API.
8. Stored deploy fields that Docker never receives: `command`, `args`,
   `health_check_path`, GPU, disk, and the agent's own
   `min_replicas`/`max_replicas`.
9. API key `scopes` and `last_used_at` are stored or returned and are not
   enforced or updated.
