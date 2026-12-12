"""Export a validated model connection to the local installer environment."""
from __future__ import annotations

import json

from ..model_providers import (
    EXPLICIT_APIS, PROVIDER_PRESETS, SUPPORTED_APIS, ProviderConfigError,
    normalize_base_url, normalize_connection,
)

__all__ = [
    "CHAT_KEY_ENV", "EXPLICIT_APIS", "PROVIDER_PRESETS", "SUPPORTED_APIS",
    "ProviderConfigError", "connection_environment", "normalize_base_url", "normalize_connection",
]

CHAT_KEY_ENV = "FORGEFLOW_CHAT_API_KEY"


def connection_environment(connection: dict, api_key: str) -> dict[str, str]:
    """Map one validated route into shared chat/worker configuration."""
    return {"FORGEFLOW_ASSISTANT_PROFILE": connection["preset"],
            "FORGEFLOW_ASSISTANT_PROVIDER": connection["provider"],
            "FORGEFLOW_ASSISTANT_API": connection["api"],
            "FORGEFLOW_ASSISTANT_MODEL": connection["model"],
            "FORGEFLOW_ASSISTANT_BASE_URL": connection["base_url"],
            "FORGEFLOW_ASSISTANT_API_KEY_ENV": CHAT_KEY_ENV,
            "FORGEFLOW_MODEL_PROVIDER": connection["provider"], "FORGEFLOW_MODEL_API": connection["api"],
            "FORGEFLOW_MODEL": connection["model"], "FORGEFLOW_MODEL_BASE_URL": connection["base_url"],
            "FORGEFLOW_MODEL_API_KEY": api_key, CHAT_KEY_ENV: api_key,
            "FORGEFLOW_MODEL_INPUT": json.dumps(connection["input"], separators=(",", ":")),
            "FORGEFLOW_MODEL_CATALOG_NATIVE": "true" if connection["catalog_native"] else "false",
            "FORGEFLOW_DSH_MODEL": connection["model"], "FORGEFLOW_DSH_PROVIDER": connection["provider"]}
