"""Configuration for AgntSpark Gateway.

Follows the same pydantic-settings convention as ``agntspark_core.config``,
but uses a dedicated ``AGNTSPARK_GATEWAY_`` prefix so the gateway's settings
never cross-wire with agntspark-core's ``AGNTSPARK_`` settings when both
processes share an environment (e.g. the same ``.env`` / compose file).
"""

from __future__ import annotations

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    """Global gateway settings, populated from the environment."""

    model_config = SettingsConfigDict(
        env_prefix="AGNTSPARK_GATEWAY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = "postgresql+asyncpg://agntspark:agntspark@localhost:5432/agntspark_gateway"
    jwt_secret: str = "dev-secret-change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60
    bcrypt_rounds: int = 12
    api_key_prefix: str = "agnt"
    # Who may create an account: anyone ("open"), only holders of an
    # admin-issued invite code ("invite"), or nobody ("closed").
    registration_mode: Literal["open", "invite", "closed"] = "open"

    # Stripe billing. Leaving the key or the Pro price unset disables it.
    stripe_secret_key: str | None = None
    stripe_webhook_secret: str | None = None
    stripe_price_pro: str | None = None
    # The console's public URL, where Stripe sends people back to and
    # password reset links point.
    public_base_url: str = "http://localhost:5173"

    # Outgoing email over SMTP (password reset). Unset smtp_host disables
    # sending. Resend: host smtp.resend.com, port 587, username "resend",
    # password = the API key; any other SMTP provider works the same way.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    # STARTTLS on smtp_port (587); set false only for a local test relay.
    smtp_starttls: bool = True
    email_from: str = "AgntSpark <no-reply@agntspark.com>"
    password_reset_ttl_minutes: int = 30
    cors_allow_origins: list[str] = ["http://localhost:5173"]
    redis_url: str | None = None
    log_level: str = "INFO"
    environment: str = "development"
    # Error reporting to Sentry (or a Sentry-compatible service such as
    # GlitchTip). Unset disables it.
    sentry_dsn: str | None = None
    sentry_traces_sample_rate: float = 0.0

    # Agent Runtime / Control Plane
    docker_socket: str = "unix:///var/run/docker.sock"
    docker_image: str = "agntspark/agent-runtime:latest"
    docker_network: str = "agntspark-net"
    # Public ingress for deployed agents: https://<slug>.<agent_base_domain>.
    # Unset disables it (AgentResponse.url stays null).
    agent_base_domain: str | None = None
    # Shared secret the edge proxy presents on /internal/ingress/route; unset
    # rejects every routing lookup.
    ingress_internal_token: str | None = None
    # Requests per minute one client IP may send an agent, unless its owner
    # sets its own rate_limit_rpm.
    ingress_default_rpm_per_ip: int = 120
    scheduler_interval_seconds: int = 30
    login_rate_limit_max_attempts: int = 10
    login_rate_limit_window_seconds: int = 300
    # Fernet key (44-char urlsafe-base64) for encrypting secret env vars at
    # rest. Generate a real one for production with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    secret_encryption_key: str = "Jyw3CWB_wTCDeOw8q_dNNJin6tfrQLnltmnRf0UB2T0="


_DEFAULT_SECRET_ENCRYPTION_KEY = GatewaySettings.model_fields["secret_encryption_key"].default
_DEFAULT_JWT_SECRETS = frozenset({"dev-secret-change-me", "change-me-in-production"})


def production_config_problems(cfg: GatewaySettings) -> list[str]:
    """What makes ``cfg`` unsafe to serve real users with; empty when fine.

    Only enforced when ``environment`` is ``production``: the defaults above
    are public (they're in this file), so a production gateway that silently
    fell back to them would accept forged tokens and decrypt nothing safely.
    """
    if cfg.environment != "production":
        return []
    problems = []
    if cfg.jwt_secret in _DEFAULT_JWT_SECRETS or len(cfg.jwt_secret) < 32:
        problems.append("JWT_SECRET is a default or shorter than 32 characters")
    if cfg.secret_encryption_key in (_DEFAULT_SECRET_ENCRYPTION_KEY, "change-me-in-production"):
        problems.append("SECRET_ENCRYPTION_KEY is the built-in development key")
    if cfg.stripe_secret_key and not cfg.stripe_webhook_secret:
        problems.append("STRIPE_SECRET_KEY is set without STRIPE_WEBHOOK_SECRET")
    return problems


settings = GatewaySettings()

__all__ = ["GatewaySettings", "production_config_problems", "settings"]
