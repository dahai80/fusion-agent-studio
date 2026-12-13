"""Built-in tools for agent execution."""

import logging

logger = logging.getLogger(__name__)

from .artifact_fc_tools import (
    ArtifactContextBudgetTool,
    ArtifactCreateSnapshotTool,
    ArtifactCreateTool,
    ArtifactGetSourceTool,
    ArtifactListAllTool,
    ArtifactLoadTool,
    ArtifactPatchTool,
    ArtifactUpdateTool,
)
from .base import BaseTool, ToolResult
from .browser_tools import BROWSER_CONFIG_PATH, BrowserTool, browser_available
from .code_tools import CodeExecuteTool, CodeSandboxTool
from .computer_use_tools import (
    ClipboardTool,
    KeyboardTool,
    MouseTool,
    ScreenCaptureTool,
)
from .cowork_tools import COWORK_URL_ENV, CoworkWorkflowRunTool, cowork_available
from .data_tools import Base64Tool, CsvParseTool, JsonParseTool
from .db_tools import AnnotationNode, SqliteQueryTool
from .file_tools import (
    FileDeleteTool,
    FileEditTool,
    FileGlobTool,
    FileGrepTool,
    FileListTool,
    FileReadTool,
    FileWriteTool,
)
from .git_tools import GitTool
from .http_tools import HttpRequestTool
from .mcp_tool import MCPRegistry, MCPTool
from .plan_tools import EXIT_PLAN_MODE_SENTINEL, ExitPlanModeTool
from .registry import ToolRegistry
from .task_tools import TaskListTool, TaskOutputTool, TaskStopTool
from .terminal_tools import TerminalTool
from .text_tools import TextProcessTool, TextSearchTool
from .todo_tools import TodoReadTool, TodoWriteTool
from .utility_tools import DateTimeTool, HashTool, PathOpsTool, UuidTool, ZipTool

__all__ = [
    "AnnotationNode",
    "ArtifactContextBudgetTool",
    "ArtifactCreateSnapshotTool",
    "ArtifactCreateTool",
    "ArtifactGetSourceTool",
    "ArtifactListAllTool",
    "ArtifactLoadTool",
    "ArtifactPatchTool",
    "ArtifactUpdateTool",
    "Base64Tool",
    "BaseTool",
    "BrowserTool",
    "ClipboardTool",
    "CodeExecuteTool",
    "CodeSandboxTool",
    "CoworkWorkflowRunTool",
    "COWORK_URL_ENV",
    "cowork_available",
    "CsvParseTool",
    "DateTimeTool",
    "EXIT_PLAN_MODE_SENTINEL",
    "ExitPlanModeTool",
    "FileDeleteTool",
    "FileEditTool",
    "FileGlobTool",
    "FileGrepTool",
    "FileListTool",
    "FileReadTool",
    "FileWriteTool",
    "GitTool",
    "HashTool",
    "HttpRequestTool",
    "JsonParseTool",
    "KeyboardTool",
    "MCPRegistry",
    "MCPTool",
    "MouseTool",
    "PathOpsTool",
    "ScreenCaptureTool",
    "SqliteQueryTool",
    "TerminalTool",
    "TaskListTool",
    "TaskOutputTool",
    "TaskStopTool",
    "TodoReadTool",
    "TodoWriteTool",
    "TextProcessTool",
    "TextSearchTool",
    "ToolRegistry",
    "ToolResult",
    "UuidTool",
    "ZipTool",
]


def create_default_registry() -> ToolRegistry:
    """Create a ToolRegistry with all built-in tools registered (38 tools)."""
    registry = ToolRegistry()
    registry.register(FileReadTool())
    registry.register(FileWriteTool())
    registry.register(FileEditTool())
    registry.register(FileDeleteTool())
    registry.register(FileListTool())
    registry.register(FileGrepTool())
    registry.register(FileGlobTool())
    registry.register(TerminalTool())
    # Background task handles — pair with TerminalTool(background=true).
    registry.register(TaskOutputTool())
    registry.register(TaskStopTool())
    registry.register(TaskListTool())
    # Plan-step checklist for the main agent loop (compaction-surviving).
    registry.register(TodoWriteTool())
    registry.register(TodoReadTool())
    registry.register(GitTool())
    registry.register(TextProcessTool())
    registry.register(TextSearchTool())
    registry.register(HttpRequestTool())
    registry.register(CodeExecuteTool())
    registry.register(CodeSandboxTool())
    registry.register(JsonParseTool())
    registry.register(CsvParseTool())
    registry.register(Base64Tool())
    registry.register(DateTimeTool())
    registry.register(UuidTool())
    registry.register(HashTool())
    registry.register(PathOpsTool())
    registry.register(ZipTool())
    registry.register(SqliteQueryTool())
    registry.register(AnnotationNode())
    registry.register(ScreenCaptureTool())
    registry.register(MouseTool())
    registry.register(KeyboardTool())
    registry.register(ClipboardTool())
    registry.register(ArtifactGetSourceTool())
    registry.register(ArtifactCreateTool())
    registry.register(ArtifactUpdateTool())
    registry.register(ArtifactCreateSnapshotTool())
    registry.register(ArtifactListAllTool())
    registry.register(ArtifactPatchTool())
    registry.register(ArtifactLoadTool())
    registry.register(ArtifactContextBudgetTool())
    registry.register(ExitPlanModeTool())
    # #402: cowork workflow runs as tool steps — always registered, degrades
    # gracefully at call time when the cowork web API is unreachable.
    registry.register(CoworkWorkflowRunTool())
    logger.info("create_default_registry registered CoworkWorkflowRunTool (issue #402)")
    if browser_available():
        registry.register(BrowserTool())
        logger.info("create_default_registry registered BrowserTool (issue #234)")
    else:
        registry.failed_plugins["browser"] = (
            f"fusion-browser config not found: {BROWSER_CONFIG_PATH} (issue #234)"
        )
        logger.warning("create_default_registry skipped BrowserTool: config not found (issue #234)")
    from .plugin_manager import PluginManager

    _pm = PluginManager(registry)
    _pm.load_all()
    if _pm.loaded_count:
        logger.info("create_default_registry loaded %d plugin tools", _pm.loaded_count)
    if _pm.failed_plugins:
        registry.failed_plugins.update(_pm.failed_plugins)
    return registry
