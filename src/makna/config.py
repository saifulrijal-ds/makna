"""Settings: connection settings and secrets from environment variables, the rest from TOML.

Secrets and connection settings come only from the environment (NFR-4). Non-secret settings
(search weights, tag map, dialect, governance) come from `config/makna.toml`.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from makna.model.governance import (
    DEFAULT_MIN_GROUP_SIZE,
    MIN_GROUP_SIZE_FLOOR,
    GovernanceMode,
    GovernancePolicy,
)
from makna.model.search import EmbeddingSettings, SearchSettings

ENV_PREFIX = "MAKNA_"
DEFAULT_CONFIG_PATH = Path("config/makna.toml")

# Environment variables that must be set. Field name -> variable name is ENV_PREFIX + upper().
REQUIRED_VARIABLES = ("MAKNA_DATABASE_URL", "MAKNA_SECRET_KEY")

EmbeddingProvider = Literal["fastembed", "ollama", "openai_compatible", "hash"]


class ConfigError(Exception):
    """Settings could not be loaded. The message names the variable or file at fault."""


class GovernanceSettings(BaseModel):
    """`[governance]` of `config/makna.toml` (D-29).

    `mode` is `strict` (the default), `custom`, or `off`, written in lower case. Booleans and the
    minimum must be real TOML booleans and integers (a string or 1 for true is an error), and
    the settings cannot be changed after loading. The three booleans are rules of `custom`
    only: setting one in any other mode is an error, because a rule that is silently ignored
    would look like protection. `min_group_size` may be set in `strict` (at least 2) and in
    `custom` (0 turns the rule off, otherwise at least 2). In `off` it is ignored (the rule is
    off), but the same limits are checked: 1 and negative numbers are always errors, and 0 is
    accepted only in `custom`. `policy()` builds the `GovernancePolicy` the compiler is given.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    team: str = "data-governance"
    mode: GovernanceMode = "strict"
    min_group_size: StrictInt = DEFAULT_MIN_GROUP_SIZE
    allow_personal_filters: StrictBool | None = None
    apply_masks: StrictBool | None = None
    allow_unmasked_personal: StrictBool | None = None

    @field_validator("min_group_size")
    @classmethod
    def _check_minimum(cls, value: int, info: ValidationInfo) -> int:
        if value < 0 or value == 1:
            custom = info.data.get("mode") == "custom"
            raise ValueError(
                f"{value} is not allowed: use at least {MIN_GROUP_SIZE_FLOOR}, because a group of "
                "one is a single record" + (" (or 0 to turn the rule off)" if custom else "")
            )
        if value == 0 and info.data.get("mode", "strict") != "custom":
            raise ValueError(
                "0 (rule off) is allowed only in mode custom; use at least "
                f'{MIN_GROUP_SIZE_FLOOR}, or set mode = "custom"'
            )
        return value

    @field_validator("allow_personal_filters", "apply_masks", "allow_unmasked_personal")
    @classmethod
    def _custom_only(cls, value: bool | None, info: ValidationInfo) -> bool | None:
        mode = info.data.get("mode", "strict")
        if value is not None and mode != "custom":
            raise ValueError(
                f"is a rule of mode custom and cannot be set in mode {mode}; set mode = "
                '"custom" or remove it'
            )
        return value

    def policy(self) -> GovernancePolicy:
        """The policy of this configuration."""
        if self.mode == "off":
            return GovernancePolicy.off()
        if self.mode == "strict":
            return GovernancePolicy.strict(self.min_group_size)
        return GovernancePolicy.custom(
            min_group_size=self.min_group_size,
            allow_personal_filters=bool(self.allow_personal_filters),
            apply_masks=True if self.apply_masks is None else self.apply_masks,
            allow_unmasked_personal=bool(self.allow_unmasked_personal),
        )


class EngineSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # How long one query of the engine connector may run (the freshness aggregate, table
    # introspection) before the engine cancels it. See `makna.engine.postgres`.
    statement_timeout_seconds: int = Field(default=30, ge=1)


class SensitivitySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tag_map: dict[str, str] = Field(
        default_factory=lambda: {
            "PII.Sensitive": "personal",
            "PersonalData.Personal": "personal",
            "PII.NonSensitive": "confidential",
        }
    )


_HOST_PATTERN = re.compile(
    r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?)(:[0-9]{1,5})?"
)


class McpSettings(BaseModel):
    """`[mcp]` of `config/makna.toml`: the MCP endpoint at `/mcp` (ARCHITECTURE section 12).

    `allowed_hosts` are the host names (or `host:port`) the server may be reached by, besides
    localhost: the SDK refuses a request whose `Host` header is not on the list (421) to defeat
    DNS rebinding. Write each as a client would in its URL, for example `makna.example.org`; no
    scheme, no path, no wildcard.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed_hosts: tuple[str, ...] = ()

    @field_validator("allowed_hosts")
    @classmethod
    def _check_hosts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for host in value:
            if not _HOST_PATTERN.fullmatch(host):
                raise ValueError(
                    "each host is a name such as makna.example.org, with an optional :port; "
                    "no scheme, path, or wildcard"
                )
        return value


MIN_SECRET_KEY_LENGTH = 32

_ENGINE_CATALOG_PATTERN = re.compile(r"[^.\s]+")


class OpenMetadataSettings(BaseModel):
    """`[catalog.openmetadata]` of `config/makna.toml` (ARCHITECTURE section 6.1, CON-2).

    `services` maps the name of an OpenMetadata database service to the catalog name the query
    engine uses (the first part of `engine_fqn`); a table of a service that is not listed is
    skipped. The token is not here: it comes only from `MAKNA_OPENMETADATA_TOKEN`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str
    services: dict[str, str]
    source_name: str = "openmetadata"
    page_size: Annotated[int, Field(strict=True, ge=1, le=1000)] = 100
    max_pages: Annotated[int, Field(strict=True, ge=1, le=100_000)] = 1000
    timeout_seconds: Annotated[float, Field(gt=0, le=600)] = 30.0
    total_seconds: Annotated[float, Field(gt=0, le=86_400)] = 900.0

    @field_validator("services")
    @classmethod
    def _services(cls, value: dict[str, str]) -> dict[str, str]:
        if not value:
            raise ValueError('list at least one service, as service-name = "engine-catalog"')
        for service, catalog in value.items():
            if not service.strip() or _ENGINE_CATALOG_PATTERN.fullmatch(catalog) is None:
                raise ValueError(
                    "each value is the engine's catalog name: not empty, no dot, no whitespace"
                )
        return value

    @field_validator("source_name")
    @classmethod
    def _named(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value


DEFAULT_CATALOG_FILE = Path("data/catalog/lending.catalog.yaml")
"""The sample catalog export: the file `makna catalog sync` reads when it is given none."""


class CatalogSettings(BaseModel):
    """`[catalog]` of `config/makna.toml`.

    `source` and `file` say what the Sync button of `/admin/catalog` (WP-19C) reads: the form
    carries no source, path, or option, so a person who can click the button cannot point the
    application at another file or server. `makna catalog sync` keeps its own `--source` and
    `--file` options.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["file", "openmetadata"] = "file"
    file: Path = DEFAULT_CATALOG_FILE
    openmetadata: OpenMetadataSettings | None = None


class WebSettings(BaseModel):
    """`[web]` of `config/makna.toml`: the web pages (ARCHITECTURE section 13).

    `development` is for the local development stack, which is served over plain HTTP: it leaves
    the `Secure` flag off the session cookie, because a browser would not send a `Secure` cookie
    back over `http://`. It is false unless set, and `MAKNA_WEB_DEVELOPMENT` overrides the file.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    development: StrictBool = False


class Settings(BaseModel):
    # An error never shows the value it refused: a short secret key or a database URL with its
    # password would otherwise appear in the traceback.
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    # From the environment (secrets and connection settings).
    database_url: SecretStr
    secret_key: SecretStr
    definitions_repo: str | None = None
    engine_url: SecretStr | None = None
    embedding_provider: EmbeddingProvider = "fastembed"
    embedding_api_key: SecretStr | None = None
    openmetadata_token: SecretStr | None = None
    # Two-person approval is on unless this is true (D-11).
    allow_self_approval: bool = False

    @field_validator("secret_key")
    @classmethod
    def _long_enough(cls, value: SecretStr) -> SecretStr:
        # The session cookies are signed with a key derived from this value, and a viewer holds
        # one of them, so a short value can be recovered from it offline. Never show the value.
        if len(value.get_secret_value()) < MIN_SECRET_KEY_LENGTH:
            raise ValueError(
                f"must be at least {MIN_SECRET_KEY_LENGTH} characters, for example "
                "the output of: openssl rand -hex 32"
            )
        return value

    # From config/makna.toml.
    dialect: str = "postgres"
    search: SearchSettings = Field(default_factory=SearchSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    governance: GovernanceSettings = Field(default_factory=GovernanceSettings)
    sensitivity: SensitivitySettings = Field(default_factory=SensitivitySettings)
    engine: EngineSettings = Field(default_factory=EngineSettings)
    mcp: McpSettings = Field(default_factory=McpSettings)
    web: WebSettings = Field(default_factory=WebSettings)
    catalog: CatalogSettings = Field(default_factory=CatalogSettings)


_ENV_FIELDS = (
    "database_url",
    "secret_key",
    "definitions_repo",
    "engine_url",
    "embedding_provider",
    "embedding_api_key",
    "openmetadata_token",
    "allow_self_approval",
)


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: invalid TOML: {error}") from error


def _collect_values(env: Mapping[str, str], config_path: Path | str | None) -> dict[str, Any]:
    """The TOML file's values with the environment's overrides applied."""
    values: dict[str, Any] = _read_toml(Path(config_path or DEFAULT_CONFIG_PATH))
    for field in _ENV_FIELDS:
        value = env.get(ENV_PREFIX + field.upper())
        if value:
            values[field] = value
    cache_dir = env.get(ENV_PREFIX + "EMBEDDING_CACHE_DIR")
    if cache_dir:
        embedding = dict(values.get("embedding") or {})
        embedding["fastembed"] = {**(embedding.get("fastembed") or {}), "cache_dir": cache_dir}
        values["embedding"] = embedding
    development = env.get(ENV_PREFIX + "WEB_DEVELOPMENT")
    if development:
        values["web"] = {**(values.get("web") or {}), "development": _env_bool(development)}
    allow = env.get(ENV_PREFIX + "EMBEDDING_ALLOW_DOWNLOAD")
    if allow:
        embedding = dict(values.get("embedding") or {})
        embedding["fastembed"] = {**(embedding.get("fastembed") or {}), "allow_download": allow}
        values["embedding"] = embedding
    return values


def _env_bool(value: str) -> bool | str:
    """`true` or `false` in any letter case is a boolean; anything else stays text, so that the
    settings model names the mistake (a typo must not turn the Secure flag off silently)."""
    lowered = value.strip().lower()
    return {"true": True, "false": False}.get(lowered, value)


def _problems(error: ValidationError) -> str:
    problems = []
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"])
        name = ENV_PREFIX + where.upper() if where in _ENV_FIELDS else where
        if where == "web.development":
            name = "web.development (MAKNA_WEB_DEVELOPMENT)"
        problems.append(f"{name}: {item['msg']}")
    return "Invalid settings: " + "; ".join(problems)


def load_settings(
    env: Mapping[str, str] | None = None, config_path: Path | str | None = None
) -> Settings:
    """Load settings. Raises ConfigError naming the variable when a required one is missing.

    `env` defaults to `os.environ`. A missing config file means defaults; an empty variable
    counts as missing.
    """
    if env is None:
        import os

        env = os.environ

    missing = [name for name in REQUIRED_VARIABLES if not env.get(name)]
    if missing:
        raise ConfigError("Missing required environment variable(s): " + ", ".join(missing))

    try:
        return Settings.model_validate(_collect_values(env, config_path))
    except ValidationError as error:
        raise ConfigError(_problems(error)) from None


class SearchRuntime(BaseModel):
    """What the indexer and the search need: the provider choice and the search weights.

    Operator commands (`makna index build`, `makna search`) use this, so they do not require
    `MAKNA_SECRET_KEY`.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    embedding_provider: EmbeddingProvider = "fastembed"
    embedding_api_key: SecretStr | None = None
    search: SearchSettings = Field(default_factory=SearchSettings)
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings)


def load_search_runtime(
    env: Mapping[str, str] | None = None, config_path: Path | str | None = None
) -> SearchRuntime:
    """The search settings of `config/makna.toml` and the embedding variables of the environment."""
    if env is None:
        import os

        env = os.environ
    try:
        return SearchRuntime.model_validate(_collect_values(env, config_path))
    except ValidationError as error:
        raise ConfigError(_problems(error)) from None


def load_tag_map(config_path: Path | str | None = None) -> dict[str, str]:
    """The catalog-tag to sensitivity mapping (`[sensitivity.tag_map]`) without the secrets.

    Operator commands that only need the mapping (`makna catalog sync`) use this, so they do not
    require `MAKNA_SECRET_KEY`. A missing config file means the default mapping.
    """
    values = _read_toml(Path(config_path or DEFAULT_CONFIG_PATH))
    try:
        return dict(SensitivitySettings.model_validate(values.get("sensitivity", {})).tag_map)
    except ValidationError as error:
        raise ConfigError(f"Invalid settings: sensitivity: {error}") from error


class EngineRuntime(BaseModel):
    """What the engine connector needs: the read-only URL and the statement timeout.

    Operator commands (`makna catalog compare`) use this, so they do not require
    `MAKNA_SECRET_KEY`. `engine_url` is None when `MAKNA_ENGINE_URL` is not set.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    engine_url: SecretStr | None = None
    engine: EngineSettings = Field(default_factory=EngineSettings)


def load_engine_runtime(
    env: Mapping[str, str] | None = None, config_path: Path | str | None = None
) -> EngineRuntime:
    """`MAKNA_ENGINE_URL` and the `[engine]` settings of `config/makna.toml`."""
    if env is None:
        import os

        env = os.environ
    try:
        return EngineRuntime.model_validate(_collect_values(env, config_path))
    except ValidationError as error:
        raise ConfigError(_problems(error)) from None


class GovernanceRuntime(BaseModel):
    """What the indexer's derived facts need: the governance policy and the SQL dialect.

    `makna index build` and the development stack's `init` use this, so they do not require
    `MAKNA_SECRET_KEY`.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    dialect: str = "postgres"
    governance: GovernanceSettings = Field(default_factory=GovernanceSettings)


def load_governance_runtime(
    env: Mapping[str, str] | None = None, config_path: Path | str | None = None
) -> GovernanceRuntime:
    """The `[governance]` settings and the dialect of `config/makna.toml`."""
    if env is None:
        import os

        env = os.environ
    try:
        return GovernanceRuntime.model_validate(_collect_values(env, config_path))
    except ValidationError as error:
        raise ConfigError(_problems(error)) from None


class OpenMetadataRuntime(BaseModel):
    """What the OpenMetadata connector needs: its settings and the token.

    `makna catalog sync --source openmetadata` uses this, so it does not require
    `MAKNA_SECRET_KEY`. `openmetadata_token` is None when `MAKNA_OPENMETADATA_TOKEN` is not set.
    """

    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)

    openmetadata_token: SecretStr | None = None
    catalog: CatalogSettings = Field(default_factory=CatalogSettings)


def load_openmetadata_runtime(
    env: Mapping[str, str] | None = None, config_path: Path | str | None = None
) -> OpenMetadataRuntime:
    """`MAKNA_OPENMETADATA_TOKEN` and the `[catalog.openmetadata]` settings."""
    if env is None:
        import os

        env = os.environ
    try:
        return OpenMetadataRuntime.model_validate(_collect_values(env, config_path))
    except ValidationError as error:
        raise ConfigError(_problems(error)) from None
