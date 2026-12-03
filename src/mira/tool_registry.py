"""Register model tools and dispatch calls through one validated entry point."""

import copy
import json
from dataclasses import dataclass
from typing import Callable

from .models import MiraError


@dataclass(frozen=True)
class RegisteredTool:
    """Pair one model-visible definition with its local implementation."""

    definition: dict
    handler: Callable
    channels: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    enabled: Callable[[], bool] | None = None

    @property
    def name(self):
        return self.definition["function"]["name"]

    def available(self, turn):
        return ((not self.channels or turn["source"].split(":", 1)[0] in self.channels)
                and (self.enabled is None or self.enabled()))


class ToolRegistry:
    """Expose available tools and execute only tools registered for this turn."""

    def __init__(self, tools=()):
        self._tools = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool):
        if tool.name in self._tools:
            raise ValueError("duplicate tool: " + tool.name)
        self._tools[tool.name] = tool

    def definitions(self, turn):
        return [tool.definition for tool in self._tools.values() if tool.available(turn)]

    def capabilities(self, turn):
        return {capability for tool in self._tools.values() if tool.available(turn)
                for capability in tool.capabilities}

    @staticmethod
    def compact_assistant(assistant):
        """Avoid replaying oversized tool arguments on every later model call."""
        compact = copy.deepcopy(assistant)
        for call in compact.get("tool_calls") or []:
            arguments = call.get("function", {}).get("arguments", "")
            if isinstance(arguments, str) and len(arguments) > 2000:
                call["function"]["arguments"] = json.dumps({
                    "omitted": True, "argument_chars": len(arguments),
                })
        return compact

    def execute(self, turn, call):
        try:
            name = call["function"]["name"]
            tool = self._tools.get(name)
            if tool is None or not tool.available(turn):
                raise MiraError("unknown_tool")
            arguments = json.loads(call["function"]["arguments"])
            if not isinstance(arguments, dict):
                raise MiraError("invalid_tool_arguments")
            return tool.handler(turn, arguments)
        except (KeyError, ValueError, TypeError):
            return {"error": "invalid_tool_arguments"}
        except MiraError as exc:
            return {"error": exc.code}
