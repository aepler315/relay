"""Construct adapters from config and retrieve model metadata on request."""

import os

import httpx

from relay.config import ProviderConfig
from relay.providers.anthropic import CAPABILITIES as ANTHROPIC_CAPABILITIES
from relay.providers.anthropic import AnthropicProvider
from relay.providers.base import Capabilities
from relay.providers.openai_compat import CAPABILITIES as OPENAI_COMPAT_CAPABILITIES
from relay.providers.openai_compat import OpenAICompatProvider


def _base_url(value: str) -> str:
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid provider base_url") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise ValueError(
            "Provider base_url must be an HTTP(S) URL without credentials, query, or fragment"
        )
    return str(url).rstrip("/")


def _api_key(config: ProviderConfig) -> str:
    key = os.environ.get(config.api_key_env, "").strip()
    if not key:
        raise ValueError(
            f"Provider key environment variable {config.api_key_env} is unset"
        )
    if any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError(
            f"Invalid provider key in environment variable {config.api_key_env}"
        )
    return key


def create_provider(config: ProviderConfig) -> AnthropicProvider | OpenAICompatProvider:
    if config.kind == "fake":
        raise ValueError("Supply a scripted fake provider")
    key = _api_key(config)
    if config.kind == "anthropic":
        if config.base_url is None:
            return AnthropicProvider(key)
        return AnthropicProvider(key, base_url=_base_url(config.base_url))
    return OpenAICompatProvider(
        key, base_url=_base_url(config.base_url or "https://api.openai.com/v1")
    )


def adapter_capabilities(config: ProviderConfig) -> Capabilities:
    """Return adapter defaults independently of credentials or connections."""
    if config.kind == "anthropic":
        return ANTHROPIC_CAPABILITIES
    if config.kind == "openai_compat":
        return OPENAI_COMPAT_CAPABILITIES
    return Capabilities()


def check_model(config: ProviderConfig, model: str) -> None:
    """Verify a configured model via its provider's metadata endpoint."""
    create_provider(config).check_model(model)
