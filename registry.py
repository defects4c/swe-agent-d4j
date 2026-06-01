import json
import os
from pathlib import Path
from typing import Any, List, Optional, Tuple, Union


def _default_env_file() -> str:
    """Resolve the default env file path from environment variables.

    Priority:
    1. $SWE_AGENT_ENV_FILE  (set per-instance by run_d4j.py)
    2. $SWE_AGENT_STATE_DIR/.swe-agent-env
    3. $ROOT/.swe_state/.swe-agent-env
    4. /tmp/swe-agent-state/.swe-agent-env
    """
    ef = os.environ.get("SWE_AGENT_ENV_FILE", "")
    if ef:
        return ef
    sd = os.environ.get("SWE_AGENT_STATE_DIR", "")
    if sd:
        return os.path.join(sd, ".swe-agent-env")
    root = os.environ.get("ROOT", "")
    if root:
        return os.path.join(root, ".swe_state", ".swe-agent-env")
    return "/tmp/swe-agent-state/.swe-agent-env"


class EnvRegistry:
    """Read and write variables into a file. This is used to persist state between tool
    calls without using environment variables (which are problematic because you cannot
    set them in a subprocess).

    The file location is resolved from environment variables (see _default_env_file)
    so that each SWE-agent instance gets its own registry — no cross-instance collisions.
    """

    def __init__(self, env_file: Optional[Path] = None):
        self._env_file = env_file

    @property
    def env_file(self) -> Path:
        if self._env_file is None:
            env_file = Path(_default_env_file())
        else:
            env_file = self._env_file
        env_file.parent.mkdir(parents=True, exist_ok=True)
        if not env_file.exists():
            env_file.write_text("{}")
        return env_file

    def __getitem__(self, key: str) -> str:
        return json.loads(self.env_file.read_text())[key]

    def get(self, key: str, default_value: Any = None, fallback_to_env: bool = True) -> Any:
        """Get a value from registry:

        Args:
            key: The key to get the value for.
            default_value: The default value to return if the key is not found in the registry.
            fallback_to_env: If True, fallback to environment variables if the key is not found in the registry.
                If there's no environment variable, return the default value.
        """
        if fallback_to_env and key in os.environ:
            default_value = os.environ[key]
        try:
            return json.loads(self.env_file.read_text()).get(key, default_value)
        except (json.JSONDecodeError, OSError):
            return default_value

    def get_if_none(self, value: Any, key: str, default_value: Any = None) -> Any:
        if value is not None:
            return value
        return self.get(key, default_value)

    def __setitem__(self, key: str, value: Any):
        try:
            env = json.loads(self.env_file.read_text())
        except (json.JSONDecodeError, OSError):
            env = {}
        env[key] = value
        self.env_file.write_text(json.dumps(env))


registry = EnvRegistry()
