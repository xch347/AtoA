from .agy_cli import Agy
from .ark_cli import ArkSub
from .claude_cli import Claude
from .codex_cli import Codex
from .mock import Mock

from .openai_api import OpenAIAPI

ADAPTERS = {"codex": Codex, "agy": Agy, "ark": ArkSub, "claude": Claude, "api": OpenAIAPI, "mock": Mock}
