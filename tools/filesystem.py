"""
Filesystem Tools — read, write, list, search files.
"""

import os
import fnmatch
import config
from core.tool_result_projection import body_budget
from core.tool_file_paging import fit_file_page, UNAVAILABLE_PAGE

from core.project_context import resolve_project_path

def register_filesystem_tools(registry, project_state=None):
    """project_state (CODING-02B-A): an optional core.project_context.
    ProjectContextState, threaded in from the owning LuminaAgent. None
    (default — every pre-CODING-02B-A caller, including every existing
    direct test that builds a bare ToolRegistry) preserves legacy behavior
    exactly: relative paths resolve however they always did, against the
    process's own cwd."""

    def read_file(path: str, start: int = 0, max_bytes: int = 32000) -> str:
        """Read a file and return its contents."""
        path = resolve_project_path(path, project_state)
        if not os.path.exists(path):
            return f"[Error: file not found: {path}]"
        if not os.path.isfile(path):
            return f"[Error: not a file: {path}]"
        if type(start) is not int or start < 0 or type(max_bytes) is not int or max_bytes <= 0:
            return "[Error: start must be a nonnegative byte offset and max_bytes a positive byte count.]"
        budget = body_budget(config.TOOL_RESULT_MAX_CHARS)
        if budget == 0:
            return UNAVAILABLE_PAGE
        try:
            # Never read more than a display page can consume. UTF-8 uses
            # at most four bytes per character; allow a decoder lookahead.
            with open(path, 'rb') as f:
                size = os.fstat(f.fileno()).st_size
                f.seek(start)
                chunk = f.read(min(max_bytes, 4 * budget + 4))
            return fit_file_page(
                path, size, start, chunk, budget,
                requested_end=len(chunk) == max_bytes,
            )
        except Exception as e:
            return f"[Error reading {path}: {e}]"

    def write_file(path: str, content: str, mode: str = "overwrite") -> str:
        """Write content to a file. mode: overwrite or append."""
        path = resolve_project_path(path, project_state)
        try:
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            write_mode = 'a' if mode == 'append' else 'w'
            with open(path, write_mode, encoding='utf-8') as f:
                f.write(content)
            size = os.path.getsize(path)
            return f"[Written: {path} | {size} bytes | mode: {mode}]"
        except Exception as e:
            return f"[Error writing {path}: {e}]"

    def list_dir(path: str = ".", show_hidden: bool = False) -> str:
        """List contents of a directory."""
        path = resolve_project_path(path, project_state)
        if not os.path.exists(path):
            return f"[Error: path not found: {path}]"
        if not os.path.isdir(path):
            return f"[Error: not a directory: {path}]"
        try:
            entries = os.listdir(path)
            if not show_hidden:
                entries = [e for e in entries if not e.startswith('.')]
            entries.sort()
            lines = [f"[directory: {os.path.abspath(path)}]"]
            for entry in entries:
                full = os.path.join(path, entry)
                if os.path.isdir(full):
                    lines.append(f"  📁 {entry}/")
                else:
                    size = os.path.getsize(full)
                    lines.append(f"  📄 {entry} ({size} bytes)")
            lines.append(f"\n{len(entries)} items")
            return '\n'.join(lines)
        except Exception as e:
            return f"[Error listing {path}: {e}]"

    def search_files(path: str = ".", pattern: str = "*", content: str = "") -> str:
        """Search for files by name pattern and optionally by content."""
        path = resolve_project_path(path, project_state)
        if not os.path.exists(path):
            return f"[Error: path not found: {path}]"
        matches = []
        try:
            for root, dirs, files in os.walk(path):
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                for filename in fnmatch.filter(files, pattern):
                    filepath = os.path.join(root, filename)
                    if content:
                        try:
                            with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
                                if content.lower() in f.read().lower():
                                    matches.append(filepath)
                        except Exception:
                            pass
                    else:
                        matches.append(filepath)
            if not matches:
                return f"[No files found matching '{pattern}'" + (f" containing '{content}'" if content else "") + "]"
            result = f"[Found {len(matches)} file(s)]\n"
            result += '\n'.join(matches[:50])
            if len(matches) > 50:
                result += f"\n... and {len(matches)-50} more"
            return result
        except Exception as e:
            return f"[Error searching {path}: {e}]"

    registry.register(
            name="read_file",
            fn=read_file,
            description="Read a bounded file page. start/max_bytes are bytes. Use the returned next_byte as start for continuation; delivered_bytes and EOF describe the actual displayed page. UTF-8 replacement decoding preserves CRLF.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to read. Supports ~ expansion."},
                    "start": {"type": "integer", "description": "Nonnegative byte offset. Default 0; use the previous page next_byte."},
                    "max_bytes": {"type": "integer", "description": "Positive maximum bytes to read. Default 32000; the displayed page also fits the live character budget."}
                },
                "required": ["path"]
            }
        )

    registry.register(
            name="write_file",
            fn=write_file,
            description="Write content to a file on disk.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path to write."},
                    "content": {"type": "string", "description": "Content to write."},
                    "mode": {"type": "string", "description": "overwrite or append. Default overwrite."}
                },
                "required": ["path", "content"]
            }
        )

    registry.register(
            name="list_dir",
            fn=list_dir,
            description="List contents of a directory.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path. Default current dir."},
                    "show_hidden": {"type": "boolean", "description": "Include hidden files. Default false."}
                },
                "required": []
            }
        )

    registry.register(
            name="search_files",
            fn=search_files,
            description="Search for files by name pattern and optionally by content string.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Root directory to search. Default current dir."},
                    "pattern": {"type": "string", "description": "Filename glob pattern e.g. '*.py'. Default '*'."},
                    "content": {"type": "string", "description": "Optional string to search for inside files."}
                },
                "required": []
            }
        )