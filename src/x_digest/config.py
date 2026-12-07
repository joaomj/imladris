"""Validated application configuration."""

import os
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from . import credentials

DEFAULT_X_SCOPE = "bookmark.read tweet.read users.read offline.access"
DEFAULT_LLM_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_LLM_MODEL = "z-ai/glm-5.3-flash"
TELEGRAM_BOT_TOKEN_ACCOUNT = "telegram-bot-token"
TELEGRAM_CHAT_ID_ACCOUNT = "telegram-chat-id"


AUTO_IGNORE_ACCOUNTS_KEY = "ignore-accounts:auto"


def effective_ignore_accounts(
    configured: list[str] | None, automatic: list[str] | None
) -> list[str]:
    """Merge configured and auto-learned ignore entries, deduplicated in order."""
    merged: list[str] = []
    for entry in (*(configured or []), *(automatic or [])):
        text = str(entry).strip()
        if text and text not in merged:
            merged.append(text)
    return merged


def folder_is_ignored(folder_id: str, name: str, ignore_folders: list[str]) -> bool:
    """Return True when a folder ID or name matches an ignore entry."""
    if not ignore_folders:
        return False
    return any(
        folder_id == str(ignored) or name.casefold() == str(ignored).casefold()
        for ignored in ignore_folders
    )


def account_is_ignored(
    username: str | None, author_id: str | None, ignore_accounts: list[str]
) -> bool:
    """Return True when a username or author ID matches an ignore entry.

    Username matches are case-insensitive with an optional leading '@';
    author ID matches are exact.
    """
    if not ignore_accounts:
        return False
    normalized_username = str(username).strip().removeprefix("@").casefold() if username else None
    normalized_author = str(author_id).strip() if author_id else None
    for raw in ignore_accounts:
        entry = str(raw).strip().removeprefix("@")
        if not entry:
            continue
        if normalized_username is not None and entry.casefold() == normalized_username:
            return True
        if normalized_author is not None and entry == normalized_author:
            return True
    return False


def _username_for(item: dict[str, Any], authors: dict[str, dict[str, Any]]) -> str | None:
    """Resolve the username for one post item through the includes map."""
    author = authors.get(str(item.get("author_id") or ""))
    if isinstance(author, dict):
        username = author.get("username")
        return str(username) if username else None
    return None


def filter_ignored_posts(
    payload: dict[str, Any], ignore_accounts: list[str]
) -> tuple[dict[str, Any], int]:
    """Return a copy of an API payload without ignored-account posts.

    The input payload is never mutated so Bronze keeps the raw response
    while Silver normalizes the filtered copy. Items without post metadata
    (folder ID lists) are never dropped here.
    """
    if not ignore_accounts:
        return payload, 0
    data = payload.get("data")
    wrapped = isinstance(data, dict)
    items = [data] if wrapped else data
    if not isinstance(items, list):
        return payload, 0
    includes = payload.get("includes")
    users = includes.get("users") if isinstance(includes, dict) else None
    authors = {
        str(user.get("id")): user
        for user in users or []
        if isinstance(user, dict) and user.get("id")
    }
    kept: list[Any] = []
    ignored = 0
    for item in items:
        if (
            isinstance(item, dict)
            and item.get("id")
            and account_is_ignored(
                _username_for(item, authors), item.get("author_id"), ignore_accounts
            )
        ):
            ignored += 1
            continue
        kept.append(item)
    if not ignored:
        return payload, 0
    filtered = dict(payload)
    filtered["data"] = kept[0] if wrapped and kept else ([] if wrapped else kept)
    return filtered, ignored


def _default_state_dir() -> Path:
    """Return the directory for machine-local state such as OAuth tokens."""
    root = os.environ.get("XDG_STATE_HOME")
    base = Path(root) if root else Path.home() / ".local" / "state"
    return base / "x-digest"


def _find_project_root() -> Path:
    """Walk up from this file to find the project root with pyproject.toml."""
    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    return Path.cwd()


class Settings(BaseSettings):
    """Configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="XDIGEST_",
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
    )

    vault_path: Path = Field(default_factory=lambda: _find_project_root() / "data")
    x_client_id: str | None = None
    x_client_secret: str | None = None
    x_redirect_uri: str = "http://localhost:8080/callback"
    x_scope: str = DEFAULT_X_SCOPE
    keychain_service: str = "x-digest"
    secrets_vault: str | None = None
    state_dir: Path = Field(default_factory=_default_state_dir)
    max_results_per_page: int = Field(default=100, ge=1, le=100)
    max_retries: int = Field(default=3, ge=0, le=10)
    retry_base_seconds: float = Field(default=1.0, gt=0, le=60)
    api_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    media_max_bytes: int = Field(default=100_000_000, gt=0)
    media_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    ignore_folders: Annotated[list[str], NoDecode] = Field(default_factory=list)
    ignore_accounts: Annotated[list[str], NoDecode] = Field(default_factory=list)
    folder_sync_days: int = Field(default=7, ge=0)
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    log_max_bytes: int = Field(default=5_000_000, gt=0)
    log_backups: int = Field(default=5, ge=0)
    telegram_bot_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("XDIGEST_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"),
    )
    telegram_chat_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("XDIGEST_TELEGRAM_CHAT_ID", "TELEGRAM_USER_ID"),
    )
    telegram_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    llm_base_url: str = DEFAULT_LLM_BASE_URL
    llm_api_key: str | None = None
    llm_model: str = DEFAULT_LLM_MODEL
    llm_reasoning_effort: Literal["xhigh", "high", "medium", "low", "minimal", "none"] = "low"
    llm_max_tokens: int = Field(default=4000, ge=100, le=4000)
    llm_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    health_stuck_run_minutes: int = Field(default=120, ge=5)
    health_max_age_days: int = Field(default=8, ge=1)
    digest_max_posts: int = Field(default=20, ge=1, le=50)
    digest_max_chars_per_post: int = Field(default=800, ge=100, le=4000)
    digest_prompt_max_chars: int = Field(default=12000, ge=2000, le=100000)
    brave_profile: str | None = None
    donsetch_bin: str = "donsetch"
    donsetch_timeout_seconds: float = Field(default=150.0, gt=0, le=600)
    donsetch_deadline_ms: int = Field(default=120000, ge=500, le=600000)
    donsetch_max_chars: int = Field(default=500000, ge=1000, le=500000)
    saved_fetch_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    saved_max_bytes: int = Field(default=25_000_000, gt=0)
    saved_max_attempts: int = Field(default=3, ge=1, le=10)
    saved_fulltext_enabled: bool = True
    imladris_url: str = "http://minipc-linux:8765/mcp"
    imladris_x_token_item: str = "imladris-x-collector"
    imladris_brave_token_item: str = "imladris-brave-collector"

    @field_validator("telegram_bot_token", "telegram_chat_id", "llm_api_key", mode="before")
    @classmethod
    def empty_secret_becomes_missing(cls, value: Any) -> Any:
        """Normalize blank credentials to missing so absence is explicit."""
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("vault_path", mode="after")
    @classmethod
    def normalize_vault_path(cls, value: Path) -> Path:
        """Resolve the vault once so persisted paths are independent of CWD."""
        return value.expanduser().resolve()

    @field_validator("x_scope", mode="before")
    @classmethod
    def use_default_scope_when_empty(cls, value: str | None) -> str:
        """Prevent an empty environment value from creating an invalid request."""
        return value.strip() if isinstance(value, str) and value.strip() else DEFAULT_X_SCOPE

    @field_validator("secrets_vault", mode="before")
    @classmethod
    def blank_vault_disables_pass(cls, value: str | None) -> str | None:
        """Treat an empty vault name as "do not read secrets from Proton Pass"."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("state_dir", mode="after")
    @classmethod
    def normalize_state_dir(cls, value: Path) -> Path:
        """Resolve the state directory once so persisted paths are stable."""
        return value.expanduser().resolve()

    @field_validator("ignore_folders", "ignore_accounts", mode="before")
    @classmethod
    def split_comma_separated_list(cls, value: Any) -> list[str]:
        """Accept a comma-separated list of names or IDs."""
        if value is None:
            return []
        if isinstance(value, str):
            value = value.split(",")
        return [str(item).strip() for item in value if str(item).strip()]

    @property
    def database_path(self) -> Path:
        """Return the Silver and Gold database path."""
        return self.vault_path / "silver.sqlite"

    @property
    def log_path(self) -> Path:
        """Return the structured application log path."""
        return self.vault_path / "logs" / "application.jsonl"

    @property
    def brave_export_path(self) -> Path:
        """Return the reading-list file the Brave extension's host writes."""
        return self.vault_path / "state" / "brave-reading-list.json"

    @property
    def lock_path(self) -> Path:
        """Return the process lock path."""
        return self.vault_path / "run.lock"

    def telegram_enabled(self) -> bool:
        """Return True when Telegram delivery credentials are configured."""
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    def llm_enabled(self) -> bool:
        """Return True when an LLM API key is configured in env or Proton Pass."""
        if self.llm_api_key:
            return True
        if not self.secrets_vault:
            return False
        try:
            return bool(
                credentials.read_field(
                    self.secrets_vault, credentials.OPENROUTER_ITEM, credentials.OPENROUTER_FIELD
                )
            )
        except credentials.CredentialError:
            return False


def load_settings() -> Settings:
    """Load and validate application settings."""
    return Settings()
