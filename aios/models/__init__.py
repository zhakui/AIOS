"""Model management: backends, configuration, profiles, tasks, gateway, context.

The split that used to be one file. `backends` talk to a provider and know nothing about
configuration; `config` parses models.json and hands the result to `backends`; `profiles`
is the runtime category -> profile registry; `tasks` is the task state machine over a
backend; `gateway` is the single seam the run layer may cross to reach any of it.
"""
from .backends import (CLOUD_PROVIDERS, FixtureBackend, OpenAICompatibleBackend,
                       backend_from_profile_config, backend_from_env, create_backend,
                       read_api_key_file, resolve_cloud_config, storable_profile_config)
from .config import backend_from_config, load_model_config, select_profile
from .gateway import InProcessModelGateway, ModelGateway
from .naming import CATEGORY, CATEGORY_ALIASES, DEFAULT_CATEGORY, PROFILE, category_of
from .profiles import ModelProfiles
from .tasks import TERMINAL, AIRuntime

__all__ = [
    "CLOUD_PROVIDERS", "FixtureBackend", "OpenAICompatibleBackend",
    "backend_from_profile_config", "backend_from_env", "create_backend",
    "read_api_key_file", "resolve_cloud_config", "storable_profile_config",
    "backend_from_config", "load_model_config", "select_profile",
    "InProcessModelGateway", "ModelGateway",
    "CATEGORY", "CATEGORY_ALIASES", "DEFAULT_CATEGORY", "PROFILE", "category_of",
    "ModelProfiles", "TERMINAL", "AIRuntime",
]