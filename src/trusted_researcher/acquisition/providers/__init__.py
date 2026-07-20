"""Search-provider adapters that only emit provider-neutral candidate leads."""

from .base import ProviderError, SearchProvider
from .factory import configured_providers, provider_configuration

__all__ = [
    "ProviderError",
    "SearchProvider",
    "configured_providers",
    "provider_configuration",
]
