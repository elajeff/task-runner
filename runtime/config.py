"""Read provider and runtime settings from environment variables and .env."""

from dataclasses import dataclass
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import dotenv_values


PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROVIDER_SETTINGS: dict[str, dict[str, Any]] = {
    "gemini": {
        "label": "Google Gemini",
        "model_key": "GEMINI_MODEL",
        "model_default": "gemini-3.8-flash",
        "api_key_key": "GEMINI_API_KEY",
        "base_url_key": None,
        "base_url_default": "",
        "json_mode_key": None,
    },
    "openai": {
        "label": "OpenAI",
        "model_key": "OPENAI_MODEL",
        "model_default": "gpt-5.6-sol",
        "api_key_key": "OPENAI_API_KEY",
        "base_url_key": None,
        "base_url_default": "",
        "json_mode_key": None,
    },
    "anthropic": {
        "label": "Anthropic Claude",
        "model_key": "ANTHROPIC_MODEL",
        "model_default": "claude-sonnet-5",
        "api_key_key": "ANTHROPIC_API_KEY",
        "base_url_key": None,
        "base_url_default": "",
        "json_mode_key": None,
    },
    "ollama": {
        "label": "Ollama (local model)",
        "model_key": "OLLAMA_MODEL",
        "model_default": "qwen3:4b",
        "api_key_key": None,
        "base_url_key": "OLLAMA_BASE_URL",
        "base_url_default": "http://localhost:11434",
        "json_mode_key": None,
    },
    "openai_compatible": {
        "label": "OpenAI-compatible API",
        "model_key": "COMPAT_MODEL",
        "model_default": "",
        "api_key_key": "COMPAT_API_KEY",
        "base_url_key": "COMPAT_BASE_URL",
        "base_url_default": "http://localhost:1234/v1",
        "json_mode_key": "COMPAT_JSON_MODE",
    },
}


def app_data_root() -> Path:
    """Return the writable app data folder: LocalAppData when packaged, the project otherwise."""
    if getattr(sys, "frozen", False):
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
        return (base / "task-runner").resolve()
    return PROJECT_ROOT


def env_file_path() -> Path:
    return app_data_root() / ".env"


@dataclass(frozen=True)
class Config:
    provider: str
    model: str
    api_key: str | None
    base_url: str | None
    workspace: Path
    database: Path
    max_steps: int
    json_mode: bool = True

    @classmethod
    def from_environment(cls) -> "Config":
        data_root = app_data_root()
        stored = dotenv_values(data_root / ".env")
        # API keys stay out of os.environ, so one removed from .env doesn't linger.
        for name, value in stored.items():
            if value is not None and not name.endswith("_API_KEY"):
                os.environ.setdefault(name, value)

        def read_api_key(name: str) -> str | None:
            # A key typed in the app is used before one set in Windows.
            return stored.get(name) or os.getenv(name)

        provider = os.getenv("AGENT_PROVIDER", "gemini").strip().lower()
        settings = PROVIDER_SETTINGS.get(provider)
        if settings is None:
            raise ValueError(
                "AGENT_PROVIDER must be gemini, ollama, openai, anthropic, or openai_compatible."
            )
        model = os.getenv(settings["model_key"], settings["model_default"]).strip()
        key_name = settings["api_key_key"]
        api_key = (read_api_key(key_name) or None) if key_name else None
        url_name = settings["base_url_key"]
        base_url = os.getenv(url_name, settings["base_url_default"]).strip() if url_name else None
        json_name = settings["json_mode_key"]
        json_mode = _read_bool(json_name, default=True) if json_name else True

        workspace = _project_path(os.getenv("AGENT_WORKSPACE", "workspace"), data_root)
        database = _project_path(os.getenv("AGENT_DATABASE", "data/runtime.db"), data_root)
        try:
            max_steps = int(os.getenv("AGENT_MAX_STEPS", "8"))
        except ValueError as exc:
            raise ValueError("AGENT_MAX_STEPS must be a whole number between 1 and 50.") from exc
        if max_steps < 1 or max_steps > 50:
            raise ValueError("AGENT_MAX_STEPS must be between 1 and 50.")

        return cls(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            workspace=workspace,
            database=database,
            max_steps=max_steps,
            json_mode=json_mode,
        )


def _read_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false.")


def _project_path(value: str, root: Path | None = None) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (root or app_data_root()) / path
    return path.resolve()
