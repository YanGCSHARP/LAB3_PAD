"""Configuration comes only from environment variables (12-factor).

In Docker Compose they are set in docker-compose.yml (+ secrets from .env),
in Kubernetes they come from the ConfigMap `eventpass-config` and the Secret `eventpass-secrets`.
Nothing environment-specific is baked into the images.
"""

import os


def env(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.getenv(name, default)
    if required and not value:
        raise RuntimeError(f"Environment variable {name} is required")
    return value or ""


def env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def env_float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def database_params() -> dict:
    """Connection parameters for asyncpg. Passed as keywords, so special characters
    in the password need no URL escaping."""
    return {
        "host": env("DATABASE_HOST", "postgres"),
        "port": env_int("DATABASE_PORT", 5432),
        "database": env("DATABASE_NAME", required=True),
        "user": env("DATABASE_USER", required=True),
        "password": env("DATABASE_PASSWORD", required=True),
    }


def rabbitmq_params() -> dict:
    return {
        "host": env("RABBITMQ_HOST", "rabbitmq"),
        "port": env_int("RABBITMQ_PORT", 5672),
        "login": env("RABBITMQ_USER", required=True),
        "password": env("RABBITMQ_PASSWORD", required=True),
    }
