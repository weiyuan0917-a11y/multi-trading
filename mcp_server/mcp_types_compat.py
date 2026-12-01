"""Small MCP type fallback for environments with a broken optional MCP SDK import.

The project also exposes a JSON-RPC/NDJSON transport of its own, so the core
tool registry can remain usable when importing ``mcp.types`` fails because of
an incompatible third-party package.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any


class _Model:
    def model_dump(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def dict(self) -> dict[str, Any]:
        return self.model_dump()


class Tool(_Model):
    def __init__(self, *, name: str, description: str = "", inputSchema: dict[str, Any] | None = None, **kwargs: Any):
        self.name = name
        self.description = description
        self.inputSchema = inputSchema or {"type": "object", "properties": {}, "required": []}
        self.__dict__.update(kwargs)


class TextContent(_Model):
    def __init__(self, *, type: str = "text", text: str = "", **kwargs: Any):
        self.type = type
        self.text = text
        self.__dict__.update(kwargs)


class ImageContent(_Model):
    def __init__(self, *, type: str = "image", data: str = "", mimeType: str = "", **kwargs: Any):
        self.type = type
        self.data = data
        self.mimeType = mimeType
        self.__dict__.update(kwargs)


class EmbeddedResource(_Model):
    def __init__(self, *, type: str = "resource", resource: Any = None, **kwargs: Any):
        self.type = type
        self.resource = resource
        self.__dict__.update(kwargs)


types = SimpleNamespace(
    Tool=Tool,
    TextContent=TextContent,
    ImageContent=ImageContent,
    EmbeddedResource=EmbeddedResource,
)

