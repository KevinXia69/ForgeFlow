"""Pinned Pi provider configuration shared by benchmark agents and continuation workers."""
from __future__ import annotations

from typing import Any

from forgeflow.config import NebiusConfig, validate_thinking_mode

MODEL_CONTEXT_WINDOW = 1_048_576
# Nebius validates this ceiling against input + output context, not output alone.
# Pinned Pi's buildBaseOptions subtracts estimated context and 4096 safety tokens
# before emitting max_tokens. Evidence: build-inputs/nemotron-model-limits.json.
DEFAULT_MODEL_MAX_OUTPUT_TOKENS = 32768
MODEL_CONTEXT_SAFETY_TOKENS = 4096


def validate_max_output_tokens(value: int) -> int:
    """Validate the output ceiling; Pi reserves room for the current context."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= DEFAULT_MODEL_MAX_OUTPUT_TOKENS:
        raise ValueError(
            f"max_output_tokens must be an integer from 1 to {DEFAULT_MODEL_MAX_OUTPUT_TOKENS}."
        )
    return value


def resolve_max_output_tokens(value: int | None) -> int:
    """Default to the verified model ceiling, with Pi's per-request context clamp."""
    return DEFAULT_MODEL_MAX_OUTPUT_TOKENS if value is None else validate_max_output_tokens(value)


def build_models_config(
    config: NebiusConfig,
    model_id: str,
    *,
    max_output_tokens: int | None = None,
    thinking_mode: str = "provider-default",
) -> dict[str, Any]:
    """Pi 0.85.1 configuration; the key remains an environment reference.

    The verified model ceiling is reduced by pinned Pi for each request's input
    context and safety reserve. The optional thinking override is separate from
    the output budget and model capability declaration.
    """
    thinking_mode = validate_thinking_mode(thinking_mode)
    if not model_id or any(character.isspace() for character in model_id):
        raise ValueError("A nonempty Nebius model identifier is required.")
    max_output_tokens = resolve_max_output_tokens(max_output_tokens)
    result = {
        "providers": {
            "nebius": {
                "api": "openai-completions",
                "baseUrl": config.base_url,
                "apiKey": "$NEBIUS_API_KEY",
                "authHeader": True,
                "compat": {
                    "supportsStore": False,
                    "supportsDeveloperRole": False,
                    "supportsReasoningEffort": False,
                    "supportsStrictMode": False,
                    "maxTokensField": "max_tokens",
                },
                "models": [
                    {
                        "id": model_id,
                        "name": "ForgeFlow DeepSeek V4.1 Flash",
                        "input": ["text", "image"],
                        "reasoning": True,
                        "contextWindow": MODEL_CONTEXT_WINDOW,
                        "samplingParams": {"temperature": 1.0, "top_p": 0.95},
                    }
                ],
            }
        }
    }
    if max_output_tokens is not None:
        result["providers"]["nebius"]["models"][0]["maxTokens"] = max_output_tokens
    if thinking_mode == "off":
        result["providers"]["nebius"]["models"][0]["samplingParams"]["chat_template_kwargs"] = {
            "enable_thinking": False,
        }
    return result
