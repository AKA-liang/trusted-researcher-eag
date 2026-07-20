"""Explicit provider configuration; adapters themselves never read environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass

import httpx

from .base import SearchProvider
from .bocha import BochaProvider
from .brave import BraveProvider
from .exa import ExaProvider
from .searxng import SearXNGProvider


@dataclass(frozen=True, slots=True)
class ProviderConfiguration:
    name: str
    environment_variable: str
    configured: bool


_ENVIRONMENT = {
    "bocha": "BOCHA_API_KEY",
    "brave": "BRAVE_SEARCH_API_KEY",
    "exa": "EXA_API_KEY",
    "searxng": "SEARXNG_BASE_URL",
}


def provider_configuration(environment: dict[str, str] | None = None) -> list[ProviderConfiguration]:
    values = environment if environment is not None else os.environ
    return [
        ProviderConfiguration(name, variable, bool(values.get(variable, "").strip()))
        for name, variable in _ENVIRONMENT.items()
    ]


def configured_providers(
    client: httpx.AsyncClient,
    *,
    names: set[str] | None = None,
    environment: dict[str, str] | None = None,
) -> dict[str, SearchProvider]:
    values = environment if environment is not None else os.environ
    requested = names or set(_ENVIRONMENT)
    providers: dict[str, SearchProvider] = {}
    if "bocha" in requested and values.get("BOCHA_API_KEY"):
        providers["bocha"] = BochaProvider(client, values["BOCHA_API_KEY"])
    if "brave" in requested and values.get("BRAVE_SEARCH_API_KEY"):
        providers["brave"] = BraveProvider(client, values["BRAVE_SEARCH_API_KEY"])
    if "exa" in requested and values.get("EXA_API_KEY"):
        providers["exa"] = ExaProvider(client, values["EXA_API_KEY"])
    if "searxng" in requested and values.get("SEARXNG_BASE_URL"):
        providers["searxng"] = SearXNGProvider(client, values["SEARXNG_BASE_URL"])
    return providers
