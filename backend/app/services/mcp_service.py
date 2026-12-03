"""Service for managing MCP server configurations."""
import asyncio
import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import MCPServerCache
from app.models.schemas import (
    MCPServer,
    MCPServerCreate,
    MCPServerUpdate,
    MCPTool,
    MCPResource,
    MCPPrompt,
    MCPPromptArgument,
    MCPServerApprovalSettings,
    MCPServerApprovalMode,
)
from app.services.credentials_service import CredentialsService
from app.utils.file_utils import read_json_file, write_json_file
from app.utils.path_utils import (
    get_claude_user_config_file,
    get_claude_user_settings_file,
    get_installed_plugins_file,
    get_managed_mcp_config_file,
    get_project_mcp_config_file,
    get_user_home,
)


class MCPConfigConflict(ValueError):
    """The selected server or masked value cannot be resolved safely."""


class MCPService:
    """Service for managing MCP server configurations."""

    _MASKED = "***MASKED***"
    _SENSITIVE_PATTERNS = ("key", "token", "secret", "password")

    @classmethod
    def _mask_sensitive_values(
        cls, values: Optional[Dict[str, str]], *, headers: bool = False,
    ) -> Optional[Dict[str, str]]:
        if values is None:
            return None
        names = {"authorization", "cookie"} if headers else set()
        patterns = cls._SENSITIVE_PATTERNS if headers else (*cls._SENSITIVE_PATTERNS, "credential")
        return {
            key: cls._MASKED if key.lower() in names or any(pattern in key.lower() for pattern in patterns) else value
            for key, value in values.items()
        }

    @classmethod
    def _restore_masked_values(
        cls, supplied: Dict[str, str], stored: Dict[str, str], *, headers: bool,
    ) -> Dict[str, str]:
        resolved = {}
        for key, value in supplied.items():
            if value != cls._MASKED:
                resolved[key] = value
            elif key in stored:
                resolved[key] = stored[key]
            elif headers:
                matches = [stored_value for stored_key, stored_value in stored.items()
                           if stored_key.lower() == key.lower()]
                if len(matches) > 1:
                    raise MCPConfigConflict("ambiguous_mcp_header")
                if matches:
                    resolved[key] = matches[0]
        return resolved

    def _create_mcp_server(
        self, name: str, config: Dict[str, Any], scope: str
    ) -> MCPServer:
        """Create an MCPServer instance from configuration."""
        return MCPServer(
            name=name,
            type=config.get("type", "stdio"),
            scope=scope,
            command=config.get("command"),
            args=config.get("args"),
            url=config.get("url"),
            headers=self._mask_sensitive_values(config.get("headers"), headers=True),
            env=self._mask_sensitive_values(config.get("env")),
        )

    @staticmethod
    def _user_mcp_locations(
        config: Dict[str, Any], project_path: Optional[str],
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """Return the global and selected project entries in the user config."""
        project = (config.get("projects") or {}).get(project_path) or {}
        return config.get("mcpServers") or {}, project.get("mcpServers") or {}

    def _read_user_mcp_config(self) -> Dict[str, Any]:
        config = read_json_file(get_claude_user_config_file()) or {}
        global_servers, _ = self._user_mcp_locations(config, None)
        return global_servers

    @staticmethod
    def _read_project_mcp_config(project_path: Optional[str] = None) -> Dict[str, Any]:
        """Read MCP configuration from project-level .mcp.json."""
        project_config_path = get_project_mcp_config_file(project_path)
        config = read_json_file(project_config_path)

        if not config or "mcpServers" not in config:
            return {}

        return config.get("mcpServers", {})

    @staticmethod
    def _read_plugin_mcp_servers() -> List[Dict[str, Any]]:
        """
        Read MCP servers from installed plugins.

        Plugins can define MCP servers in:
        1. .mcp.json file in the plugin root
        2. .claude-plugin/plugin.json under the "mcpServers" key

        The server names are prefixed with 'plugin:{plugin_name}:{server_name}'.

        Returns:
            List of MCP server configurations with metadata
        """
        installed_plugins_path = get_installed_plugins_file()
        installed_plugins = read_json_file(installed_plugins_path)

        if not installed_plugins or "plugins" not in installed_plugins:
            return []

        plugin_servers = []
        plugins_data = installed_plugins.get("plugins", {})

        for plugin_key, installations in plugins_data.items():
            # plugin_key format: "{plugin_name}@{marketplace}"
            if "@" not in plugin_key:
                continue

            plugin_name, marketplace = plugin_key.rsplit("@", 1)

            # Get the first (usually only) installation
            if not installations or not isinstance(installations, list):
                continue

            installation = installations[0]
            install_path = installation.get("installPath")

            if not install_path:
                continue

            install_path = Path(install_path)
            mcp_servers = {}

            # Try .mcp.json first (legacy format)
            plugin_mcp_path = install_path / ".mcp.json"
            plugin_mcp_config = read_json_file(plugin_mcp_path)
            if plugin_mcp_config and isinstance(plugin_mcp_config, dict):
                # .mcp.json may have {"mcpServers": {...}} or be a flat dict of servers
                if "mcpServers" in plugin_mcp_config and isinstance(plugin_mcp_config["mcpServers"], dict):
                    mcp_servers.update(plugin_mcp_config["mcpServers"])
                else:
                    mcp_servers.update(plugin_mcp_config)

            # Also check .claude-plugin/plugin.json for mcpServers
            plugin_json_path = install_path / ".claude-plugin" / "plugin.json"
            plugin_json = read_json_file(plugin_json_path)
            if plugin_json and "mcpServers" in plugin_json:
                mcp_servers_value = plugin_json["mcpServers"]
                if isinstance(mcp_servers_value, dict):
                    mcp_servers.update(mcp_servers_value)
                elif isinstance(mcp_servers_value, str):
                    # String is a relative path to another JSON file (e.g. "./.mcp.json")
                    ref_path = (plugin_json_path.parent / mcp_servers_value).resolve()
                    # Ensure the resolved path stays within the plugin install directory
                    if not str(ref_path).startswith(str(install_path.resolve()) + "/"):
                        continue
                    ref_data = read_json_file(ref_path)
                    if ref_data and isinstance(ref_data, dict):
                        if "mcpServers" in ref_data and isinstance(ref_data["mcpServers"], dict):
                            mcp_servers.update(ref_data["mcpServers"])

            if not mcp_servers:
                continue

            # Each key in mcp_servers is a server definition
            for server_name, server_config in mcp_servers.items():
                # Prefix with plugin identifier to match Claude Code's format
                # Format: plugin:{plugin_name}:{server_name}
                prefixed_name = f"plugin:{plugin_name}:{server_name}"
                plugin_servers.append({
                    "name": prefixed_name,
                    "config": server_config,
                    "plugin_name": plugin_name,
                    "marketplace": marketplace,
                })

        return plugin_servers

    @staticmethod
    def _read_managed_mcp_config() -> Dict[str, Any]:
        """
        Read MCP configuration from managed config file (read-only).
        
        This file is typically managed by enterprise/system admins and
        cannot be modified by users. Servers from this file are always
        enabled and marked with scope="managed".
        
        Returns:
            Dict of MCP server configurations
        """
        managed_config_path = get_managed_mcp_config_file()
        config = read_json_file(managed_config_path)
        
        if not config or "mcpServers" not in config:
            return {}
        
        return config.get("mcpServers", {})

    @staticmethod
    async def _write_user_mcp_config(servers: Dict[str, Any]) -> bool:
        """Write MCP configuration to user-level ~/.claude.json."""
        user_config_path = get_claude_user_config_file()
        config = read_json_file(user_config_path) or {}

        config["mcpServers"] = servers
        return await write_json_file(user_config_path, config)

    @staticmethod
    async def _write_project_mcp_config(
        servers: Dict[str, Any], project_path: Optional[str] = None
    ) -> bool:
        """Write MCP configuration to project-level .mcp.json."""
        project_config_path = get_project_mcp_config_file(project_path)
        config = read_json_file(project_config_path) or {}

        config["mcpServers"] = servers
        return await write_json_file(project_config_path, config)

    @staticmethod
    def _compute_config_hash(server_config: Dict[str, Any]) -> str:
        """Compute hash of server configuration for cache invalidation."""
        config_str = json.dumps(server_config, sort_keys=True)
        return hashlib.md5(config_str.encode()).hexdigest()

    @staticmethod
    def _cache_scope(scope: str) -> str:
        """The cache key for a scope. The user scope of another user's home has a key of its own (#969).

        The controller's own home keeps the plain "user" key, so an existing single-user cache stays valid.
        """
        if scope != "user":
            return scope
        home = get_user_home()
        return "user" if home == Path.home() else f"user:{home}"

    async def get_cached_server_info(
        self, name: str, scope: str, db: AsyncSession
    ) -> Optional[MCPServerCache]:
        """Retrieve cached data for a server."""
        result = await db.execute(
            select(MCPServerCache).where(
                MCPServerCache.server_name == name,
                MCPServerCache.server_scope == self._cache_scope(scope),
            )
        )
        return result.scalar_one_or_none()

    # Max items to cache per list (tools, resources, prompts)
    MAX_CACHED_ITEMS = 200

    async def update_server_cache(
        self,
        name: str,
        scope: str,
        test_result: Dict[str, Any],
        config_hash: str,
        db: AsyncSession,
    ) -> None:
        """Update or create cache entry after testing."""
        cache_entry = await self.get_cached_server_info(name, scope, db)

        tools_list = test_result.get("tools") or []
        resources_list = test_result.get("resources") or []
        prompts_list = test_result.get("prompts") or []
        is_success = test_result.get("success", False)
        now = datetime.utcnow()

        # Prepare common cache data
        cache_data = {
            "is_connected": is_success,
            "last_tested_at": now,
            "last_error": None if is_success else test_result.get("message"),
            "mcp_server_name": test_result.get("server_name"),
            "mcp_server_version": test_result.get("server_version"),
            "tools": tools_list[:self.MAX_CACHED_ITEMS],
            "tool_count": test_result.get("tool_count", len(tools_list)),
            "resources": resources_list[:self.MAX_CACHED_ITEMS],
            "prompts": prompts_list[:self.MAX_CACHED_ITEMS],
            "resource_count": test_result.get("resource_count", len(resources_list)),
            "prompt_count": test_result.get("prompt_count", len(prompts_list)),
            "capabilities": test_result.get("capabilities"),
            "cached_at": now,
            "config_hash": config_hash,
        }

        if cache_entry:
            for key, value in cache_data.items():
                setattr(cache_entry, key, value)
        else:
            cache_entry = MCPServerCache(
                server_name=name,
                server_scope=self._cache_scope(scope),
                **cache_data,
            )
            db.add(cache_entry)

        await db.commit()

    async def invalidate_cache(
        self, name: str, scope: str, db: AsyncSession
    ) -> None:
        """Clear cache for a specific server."""
        cache_entry = await self.get_cached_server_info(name, scope, db)
        if cache_entry:
            await db.delete(cache_entry)
            await db.commit()

    async def list_servers(
        self, project_path: Optional[str] = None, db: Optional[AsyncSession] = None
    ) -> List[MCPServer]:
        """
        List all MCP servers from user, project, plugin, and managed scopes.

        Args:
            project_path: Optional path to project directory
            db: Optional database session for cache lookup

        Returns:
            List of MCPServer objects with cached data merged
        """
        servers = []
        disabled_servers = self.get_disabled_servers()

        # Read managed servers (admin-enforced, read-only)
        managed_servers = self._read_managed_mcp_config()
        for name, config in managed_servers.items():
            server = self._create_mcp_server(name, config, "managed")
            server.source = "enterprise"  # Mark source for UI
            servers.append(server)

        # Read user-level servers (including project-specific from ~/.claude.json)
        user_config = read_json_file(get_claude_user_config_file()) or {}
        global_servers, scoped_servers = self._user_mcp_locations(user_config, project_path)
        for name, config in (global_servers | scoped_servers).items():
            server = self._create_mcp_server(name, config, "user")
            server.source = "project" if name in scoped_servers else None
            servers.append(server)

        # Read project-level servers
        project_servers = self._read_project_mcp_config(project_path)
        for name, config in project_servers.items():
            servers.append(self._create_mcp_server(name, config, "project"))

        # Read plugin-provided servers
        plugin_servers = self._read_plugin_mcp_servers()
        for plugin_server in plugin_servers:
            server = self._create_mcp_server(
                plugin_server["name"], plugin_server["config"], "plugin"
            )
            server.source = plugin_server.get("plugin_name")
            servers.append(server)

        # Merge disabled state from settings
        for server in servers:
            server.disabled = server.name in disabled_servers

        # Merge cached data if database session is provided
        if db:
            for server in servers:
                cache_entry = await self.get_cached_server_info(server.name, server.scope, db)
                if cache_entry:
                    server.is_connected = cache_entry.is_connected
                    server.last_tested_at = cache_entry.last_tested_at.isoformat() if cache_entry.last_tested_at else None
                    server.last_error = cache_entry.last_error
                    server.mcp_server_name = cache_entry.mcp_server_name
                    server.mcp_server_version = cache_entry.mcp_server_version
                    server.tool_count = cache_entry.tool_count
                    server.resource_count = cache_entry.resource_count
                    server.prompt_count = cache_entry.prompt_count
                    server.capabilities = cache_entry.capabilities
                    # Convert tools from JSON to MCPTool objects
                    if cache_entry.tools:
                        server.tools = [MCPTool(**tool) for tool in cache_entry.tools]
                    if cache_entry.resources:
                        server.resources = [MCPResource(**r) for r in cache_entry.resources]
                    if cache_entry.prompts:
                        server.prompts = [MCPPrompt(**p) for p in cache_entry.prompts]

        return servers

    def _get_server_config(
        self, name: str, scope: str, project_path: Optional[str] = None,
    ) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Read raw scoped configuration and its display source."""
        if scope == "managed":
            return self._read_managed_mcp_config().get(name), "enterprise"
        if scope == "user":
            config = read_json_file(get_claude_user_config_file()) or {}
            global_servers, scoped_servers = self._user_mcp_locations(config, project_path)
            if name in scoped_servers:
                return scoped_servers[name], "project"
            return global_servers.get(name), None
        if scope == "project":
            return self._read_project_mcp_config(project_path).get(name), None
        if scope == "plugin":
            for plugin_server in self._read_plugin_mcp_servers():
                if plugin_server["name"] == name:
                    return plugin_server["config"], plugin_server.get("plugin_name")
        return None, None

    async def get_server(
        self, name: str, scope: str, project_path: Optional[str] = None,
    ) -> Optional[MCPServer]:
        """Get a server with its sensitive configuration masked for display."""
        config, source = self._get_server_config(name, scope, project_path)
        if config is None:
            return None
        server = self._create_mcp_server(name, config, scope)
        server.source = source
        return server

    async def add_server(
        self, server: MCPServerCreate, project_path: Optional[str] = None
    ) -> MCPServer:
        """
        Add a new MCP server to the appropriate config file.

        Args:
            server: MCP server configuration to add
            project_path: Optional path to project directory

        Returns:
            Created MCPServer object
        """
        # Build config from server fields, excluding None values
        config = {"type": server.type}
        for field in ("command", "args", "url", "headers", "env"):
            value = getattr(server, field)
            if value:
                config[field] = value

        # Read, update, and write config
        if server.scope == "user":
            servers = self._read_user_mcp_config()
            servers[server.name] = config
            await self._write_user_mcp_config(servers)
        else:
            servers = self._read_project_mcp_config(project_path)
            servers[server.name] = config
            await self._write_project_mcp_config(servers, project_path)

        return self._create_mcp_server(server.name, config, server.scope)

    async def update_server(
        self,
        name: str,
        server: MCPServerUpdate,
        scope: str,
        project_path: Optional[str] = None,
        *,
        config_origin: Optional[str] = None,
    ) -> Optional[MCPServer]:
        """
        Update an existing MCP server configuration.

        Args:
            name: Server name
            server: Updated server configuration
            scope: Server scope ("user" or "project")
            project_path: Optional path to project directory
            config_origin: The displayed user config location, when supplied by the editor

        Returns:
            Updated MCPServer object or None if not found
        """
        source = None
        if scope == "user":
            config_path = get_claude_user_config_file()
            document = read_json_file(config_path) or {}
            global_servers, scoped_servers = self._user_mcp_locations(document, project_path)
            source = "project" if name in scoped_servers else None
            if config_origin is not None and config_origin != (source or "global"):
                raise MCPConfigConflict("mcp_server_origin_changed")
            servers = scoped_servers if source else global_servers
        else:
            if config_origin is not None:
                raise MCPConfigConflict("mcp_server_origin_changed")
            servers = self._read_project_mcp_config(project_path)

        if name not in servers:
            return None

        # Update config with non-None values
        config = servers[name].copy()
        for field in ("type", "command", "args", "url", "headers", "env"):
            value = getattr(server, field)
            if value is not None:
                if field in ("headers", "env"):
                    value = self._restore_masked_values(value, config.get(field) or {}, headers=field == "headers")
                config[field] = value

        servers[name] = config

        # Write updated config
        if scope == "user":
            await write_json_file(config_path, document)
        else:
            await self._write_project_mcp_config(servers, project_path)

        updated = self._create_mcp_server(name, config, scope)
        updated.source = source
        return updated

    async def remove_server(
        self, name: str, scope: str, project_path: Optional[str] = None,
        *, config_origin: Optional[str] = None,
    ) -> bool:
        """Remove one entry. User scope also accepts the UI's project-local origin."""
        if scope not in ("user", "project", "local"):
            raise ValueError("Server scope must be 'user', 'project', or 'local'")
        if config_origin not in (None, "global", "project"):
            raise ValueError("Configuration origin must be 'global' or 'project'")
        if scope != "user" and config_origin == "global":
            raise MCPConfigConflict("The global MCP origin belongs to user scope")
        if (scope != "user" or config_origin == "project") and not project_path:
            raise ValueError("project_path is required for a project or local MCP origin")

        if scope == "project":
            config_path = get_project_mcp_config_file(project_path)
            document = read_json_file(config_path) or {}
            servers = document.get("mcpServers") or {}
        else:
            config_path = get_claude_user_config_file()
            document = read_json_file(config_path) or {}
            global_servers, local_servers = self._user_mcp_locations(document, project_path)
            if scope == "local" or config_origin == "project":
                servers = local_servers
            elif config_origin == "global":
                servers = global_servers
            elif project_path:
                if name in global_servers and name in local_servers:
                    raise MCPConfigConflict("MCP server origin is ambiguous. Specify config_origin=global or project.")
                servers = local_servers if name in local_servers else global_servers
            else:
                projects = document.get("projects") or {}
                if any(name in (entry.get("mcpServers") or {}) for entry in projects.values()
                       if isinstance(entry, dict)):
                    raise MCPConfigConflict("Specify config_origin and the project_path for a project-local MCP server.")
                servers = global_servers

        if name not in servers:
            return False

        del servers[name]
        if not await write_json_file(config_path, document):
            raise OSError("Could not write MCP configuration")
        return True

    async def test_connection(
        self, name: str, scope: str, project_path: Optional[str] = None, db: Optional[AsyncSession] = None
    ) -> Dict[str, Any]:
        """
        Test connection to an MCP server.

        Args:
            name: Server name
            scope: Server scope ("user" or "project")
            project_path: Optional path to project directory
            db: Optional database session for caching results

        Returns:
            Dictionary with success status and message
        """
        config, _ = self._get_server_config(name, scope, project_path)
        if config is None:
            return {"success": False, "message": f"Server '{name}' not found"}

        server_type = config.get("type", "stdio")
        command = config.get("command")
        args = config.get("args")
        url = config.get("url")

        # Test based on type
        if server_type == "stdio":
            # Check if command exists
            if not command:
                return {"success": False, "message": "No command specified for stdio server"}

            # First check if command exists
            command_path = shutil.which(command)
            if not command_path:
                return {
                    "success": False,
                    "message": f"Command '{command}' not found in PATH",
                }

            # Try to actually start the MCP server and send initialize
            process = None
            try:
                cmd = [command] + (args or [])
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

                # Send MCP initialize request
                init_request = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "albiex-synth-city-test", "version": "1.0.0"},
                    },
                }
                request_str = json.dumps(init_request)
                is_npx = command == "npx"

                # For npx commands, wait for server to be ready by monitoring stderr
                if is_npx:
                    for _ in range(60):  # up to 30 seconds
                        await asyncio.sleep(0.5)
                        if process.returncode is not None:
                            stderr_data = await process.stderr.read(4096)
                            error_output = stderr_data.decode().strip() if stderr_data else "Process exited"
                            return {
                                "success": False,
                                "message": f"Server failed: {error_output[:300]}",
                            }
                        try:
                            stderr = await asyncio.wait_for(process.stderr.read(4096), timeout=0.3)
                            if stderr and b"running on stdio" in stderr.lower() or b"server" in stderr.lower():
                                break
                        except asyncio.TimeoutError:
                            pass
                    await asyncio.sleep(0.5)  # Small delay after ready

                # Send request as raw JSON with newline (many MCP servers use this format)
                raw_message = request_str + "\n"
                process.stdin.write(raw_message.encode())
                await process.stdin.drain()

                # Give process time to respond or fail
                await asyncio.sleep(0.5)

                # Check if process already exited with error
                if process.returncode is not None:
                    stderr_data = await process.stderr.read(4096)
                    stdout_data = await process.stdout.read(4096)
                    error_output = stderr_data.decode().strip() if stderr_data else ""
                    if not error_output:
                        error_output = stdout_data.decode().strip() if stdout_data else "Process exited"
                    return {
                        "success": False,
                        "message": f"Server failed: {error_output[:300]}",
                    }

                # Read response - try raw JSON first (newline-delimited), then Content-Length format
                read_timeout = 30.0
                try:
                    response_line = await asyncio.wait_for(
                        process.stdout.readline(), timeout=read_timeout
                    )
                    if not response_line:
                        stderr_data = await process.stderr.read(4096)
                        stderr_str = stderr_data.decode().strip() if stderr_data else "No output"
                        return {
                            "success": False,
                            "message": f"Server closed without response: {stderr_str[:300]}",
                        }

                    response_str = response_line.decode().strip()

                    # Check if it's Content-Length header (LSP format) or raw JSON
                    if response_str.startswith("Content-Length:"):
                        content_length = int(response_str.split(":")[1].strip())
                        await asyncio.wait_for(process.stdout.readline(), timeout=5.0)  # blank line
                        json_data = await asyncio.wait_for(
                            process.stdout.readexactly(content_length), timeout=5.0
                        )
                        response = json.loads(json_data.decode())
                    else:
                        # Raw JSON format
                        response = json.loads(response_str)
                    if "result" in response:
                        server_info = response.get("result", {}).get("serverInfo", {})
                        server_name = server_info.get("name", "unknown")
                        server_version = server_info.get("version")
                        capabilities = response.get("result", {}).get("capabilities", {})

                        # Helper to send a JSON-RPC request and read response
                        async def _send_jsonrpc(method: str, req_id: int, timeout_s: float = 10.0):
                            request = {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "method": method,
                                "params": {},
                            }
                            msg = json.dumps(request) + "\n"
                            process.stdin.write(msg.encode())
                            await process.stdin.drain()

                            resp_line = await asyncio.wait_for(
                                process.stdout.readline(), timeout=timeout_s
                            )
                            if not resp_line:
                                return None
                            resp_str = resp_line.decode().strip()
                            if resp_str.startswith("Content-Length:"):
                                cl = int(resp_str.split(":")[1].strip())
                                await process.stdout.readline()  # blank line
                                json_data = await process.stdout.readexactly(cl)
                                return json.loads(json_data.decode())
                            return json.loads(resp_str)

                        # Fetch tools list
                        tools = []
                        tool_count = 0
                        try:
                            tools_response = await _send_jsonrpc("tools/list", 2, 10.0)
                            if tools_response and "result" in tools_response:
                                tools_list = tools_response["result"].get("tools", [])
                                tool_count = len(tools_list)
                                for tool in tools_list[:self.MAX_CACHED_ITEMS]:
                                    tools.append({
                                        "name": tool.get("name", "unknown"),
                                        "description": tool.get("description"),
                                        "inputSchema": tool.get("inputSchema"),
                                    })
                        except Exception:
                            pass  # Tools fetch failed, but init succeeded

                        # Fetch resources list (only if server advertises support)
                        resources = []
                        resource_count = 0
                        if capabilities.get("resources"):
                            try:
                                res_response = await _send_jsonrpc("resources/list", 3, 5.0)
                                if res_response and "result" in res_response:
                                    res_list = res_response["result"].get("resources", [])
                                    resource_count = len(res_list)
                                    for r in res_list[:self.MAX_CACHED_ITEMS]:
                                        resources.append({
                                            "uri": r.get("uri", ""),
                                            "name": r.get("name", ""),
                                            "description": r.get("description"),
                                            "mimeType": r.get("mimeType"),
                                        })
                            except Exception:
                                pass  # Resources fetch failed

                        # Fetch prompts list (only if server advertises support)
                        prompts = []
                        prompt_count = 0
                        if capabilities.get("prompts"):
                            try:
                                prompts_response = await _send_jsonrpc("prompts/list", 4, 5.0)
                                if prompts_response and "result" in prompts_response:
                                    prompts_list = prompts_response["result"].get("prompts", [])
                                    prompt_count = len(prompts_list)
                                    for p in prompts_list[:self.MAX_CACHED_ITEMS]:
                                        arguments = None
                                        if p.get("arguments"):
                                            arguments = [
                                                {
                                                    "name": a.get("name", ""),
                                                    "description": a.get("description"),
                                                    "required": a.get("required"),
                                                }
                                                for a in p["arguments"]
                                            ]
                                        prompts.append({
                                            "name": p.get("name", ""),
                                            "description": p.get("description"),
                                            "arguments": arguments,
                                        })
                            except Exception:
                                pass  # Prompts fetch failed

                        result = {
                            "success": True,
                            "message": f"MCP server '{server_name}' initialized successfully",
                            "server_name": server_name,
                            "server_version": server_version,
                            "tools": tools if tools else None,
                            "tool_count": tool_count,
                            "resources": resources if resources else None,
                            "resource_count": resource_count,
                            "prompts": prompts if prompts else None,
                            "prompt_count": prompt_count,
                            "capabilities": capabilities if capabilities else None,
                        }

                        # Cache the result if database session is provided
                        if db:
                            config_dict = {
                                "type": server_type,
                                "command": command,
                                "args": args,
                                "url": url,
                            }
                            config_hash = self._compute_config_hash(config_dict)
                            await self.update_server_cache(name, scope, result, config_hash, db)

                        return result
                    elif "error" in response:
                        error_msg = response["error"].get("message", "Unknown error")
                        return {"success": False, "message": f"MCP error: {error_msg}"}

                    return {
                        "success": True,
                        "message": f"Server responded (command: {command})",
                    }

                except asyncio.TimeoutError:
                    # Check if process exited with error
                    if process.returncode is not None:
                        stderr_data = await process.stderr.read(1024)
                        stderr_str = stderr_data.decode().strip() if stderr_data else "Unknown error"
                        return {
                            "success": False,
                            "message": f"Server exited: {stderr_str[:200]}",
                        }
                    return {
                        "success": False,
                        "message": "Server did not respond within timeout",
                    }
                except json.JSONDecodeError as e:
                    return {
                        "success": False,
                        "message": f"Invalid JSON response: {str(e)}",
                    }

            except FileNotFoundError:
                return {
                    "success": False,
                    "message": f"Command '{command}' not found",
                }
            except Exception as e:
                return {
                    "success": False,
                    "message": f"Failed to start server: {str(e)}",
                }
            finally:
                # Always clean up the process
                if process and process.returncode is None:
                    try:
                        process.terminate()
                        await asyncio.wait_for(process.wait(), timeout=2.0)
                    except Exception:
                        process.kill()

        elif server_type == "http":
            # MCP Streamable HTTP: POST JSON-RPC to the server URL
            if not url:
                return {"success": False, "message": "No URL specified for http server"}

            try:
                # Include stored OAuth token if available
                headers = {
                    **(config.get("headers") or {}),
                    "Accept": "application/json, text/event-stream",
                }
                creds_svc = CredentialsService()
                token = creds_svc.get_mcp_token(name, url)
                if token:
                    headers["Authorization"] = f"Bearer {token}"

                async with httpx.AsyncClient(timeout=30.0) as client:
                    # Send MCP initialize
                    init_request = {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "albiex-synth-city-test", "version": "1.0.0"},
                        },
                    }
                    response = await client.post(
                        url, json=init_request, headers=headers,
                        follow_redirects=True, timeout=10.0,
                    )

                    # Capture session ID for subsequent requests
                    session_id = response.headers.get("mcp-session-id")
                    if session_id:
                        headers["mcp-session-id"] = session_id

                    if response.status_code >= 400:
                        return {
                            "success": False,
                            "message": f"HTTP server returned error status {response.status_code}",
                        }

                    resp_data = response.json()
                    if "error" in resp_data:
                        error_msg = resp_data["error"].get("message", "Unknown error")
                        return {"success": False, "message": f"MCP error: {error_msg}"}

                    if "result" not in resp_data:
                        return {
                            "success": True,
                            "message": f"Server responded (status {response.status_code})",
                        }

                    server_info = resp_data["result"].get("serverInfo", {})
                    server_name_val = server_info.get("name", "unknown")
                    server_version = server_info.get("version")
                    capabilities = resp_data["result"].get("capabilities", {})

                    # Helper to send JSON-RPC over HTTP
                    async def _http_jsonrpc(method: str, req_id: int, timeout_s: float = 10.0):
                        req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": {}}
                        r = await client.post(
                            url, json=req, headers=headers,
                            follow_redirects=True, timeout=timeout_s,
                        )
                        if r.status_code < 400:
                            return r.json()
                        return None

                    # Fetch tools
                    tools = []
                    tool_count = 0
                    try:
                        tools_resp = await _http_jsonrpc("tools/list", 2, 10.0)
                        if tools_resp and "result" in tools_resp:
                            tools_list = tools_resp["result"].get("tools", [])
                            tool_count = len(tools_list)
                            for t in tools_list[:self.MAX_CACHED_ITEMS]:
                                tools.append({
                                    "name": t.get("name", "unknown"),
                                    "description": t.get("description"),
                                    "inputSchema": t.get("inputSchema"),
                                })
                    except Exception:
                        pass

                    # Fetch resources
                    resources = []
                    resource_count = 0
                    if capabilities.get("resources"):
                        try:
                            res_resp = await _http_jsonrpc("resources/list", 3, 5.0)
                            if res_resp and "result" in res_resp:
                                res_list = res_resp["result"].get("resources", [])
                                resource_count = len(res_list)
                                for r in res_list[:self.MAX_CACHED_ITEMS]:
                                    resources.append({
                                        "uri": r.get("uri", ""),
                                        "name": r.get("name", ""),
                                        "description": r.get("description"),
                                        "mimeType": r.get("mimeType"),
                                    })
                        except Exception:
                            pass

                    # Fetch prompts
                    prompts = []
                    prompt_count = 0
                    if capabilities.get("prompts"):
                        try:
                            prompts_resp = await _http_jsonrpc("prompts/list", 4, 5.0)
                            if prompts_resp and "result" in prompts_resp:
                                prompts_list = prompts_resp["result"].get("prompts", [])
                                prompt_count = len(prompts_list)
                                for p in prompts_list[:self.MAX_CACHED_ITEMS]:
                                    arguments = None
                                    if p.get("arguments"):
                                        arguments = [
                                            {
                                                "name": a.get("name", ""),
                                                "description": a.get("description"),
                                                "required": a.get("required"),
                                            }
                                            for a in p["arguments"]
                                        ]
                                    prompts.append({
                                        "name": p.get("name", ""),
                                        "description": p.get("description"),
                                        "arguments": arguments,
                                    })
                        except Exception:
                            pass

                    result = {
                        "success": True,
                        "message": f"MCP server '{server_name_val}' initialized successfully",
                        "server_name": server_name_val,
                        "server_version": server_version,
                        "tools": tools if tools else None,
                        "tool_count": tool_count,
                        "resources": resources if resources else None,
                        "resource_count": resource_count,
                        "prompts": prompts if prompts else None,
                        "prompt_count": prompt_count,
                        "capabilities": capabilities if capabilities else None,
                    }

                    # Cache the result
                    if db:
                        config_dict = {"type": server_type, "url": url}
                        config_hash = self._compute_config_hash(config_dict)
                        await self.update_server_cache(name, scope, result, config_hash, db)

                    return result

            except httpx.TimeoutException:
                return {"success": False, "message": "Connection timeout"}
            except httpx.RequestError as e:
                return {"success": False, "message": f"Request error: {str(e)}"}
            except Exception as e:
                return {"success": False, "message": f"Unexpected error: {str(e)}"}

        elif server_type == "sse":
            # Test SSE (Server-Sent Events) connection
            if not url:
                return {"success": False, "message": "No URL specified for SSE server"}

            try:
                # Include stored OAuth token if available
                creds_svc = CredentialsService()
                token = creds_svc.get_mcp_token(name, url)

                async with httpx.AsyncClient(timeout=10.0) as client:
                    # SSE servers should respond to GET with text/event-stream
                    # First try a HEAD request to check availability
                    headers = {**(config.get("headers") or {}), "Accept": "text/event-stream"}
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                    response = await client.get(
                        url,
                        headers=headers,
                        follow_redirects=True,
                        timeout=5.0,
                    )
                    
                    content_type = response.headers.get("content-type", "")
                    
                    if response.status_code < 400:
                        if "text/event-stream" in content_type:
                            return {
                                "success": True,
                                "message": f"SSE server connected (status {response.status_code})",
                            }
                        else:
                            return {
                                "success": True,
                                "message": f"Server responded (status {response.status_code}, type: {content_type})",
                            }
                    else:
                        return {
                            "success": False,
                            "message": f"SSE server returned error status {response.status_code}",
                        }
            except httpx.TimeoutException:
                return {"success": False, "message": "Connection timeout"}
            except httpx.RequestError as e:
                return {"success": False, "message": f"Request error: {str(e)}"}
            except Exception as e:
                return {"success": False, "message": f"Unexpected error: {str(e)}"}

        else:
            return {"success": False, "message": f"Unknown server type: {server_type}"}

    def get_approval_settings(self) -> MCPServerApprovalSettings:
        """
        Get MCP server approval settings from user settings.

        These settings control automatic tool approval for MCP servers.

        Returns:
            MCPServerApprovalSettings object
        """
        settings_path = get_claude_user_settings_file()
        config = read_json_file(settings_path)

        if not config:
            return MCPServerApprovalSettings()

        mcp_settings = config.get("mcpServerApproval", {})
        default_mode = mcp_settings.get("defaultMode", "ask-every-time")
        server_overrides = []

        for server_name, mode in mcp_settings.get("serverOverrides", {}).items():
            server_overrides.append(
                MCPServerApprovalMode(server_name=server_name, mode=mode)
            )

        return MCPServerApprovalSettings(
            default_mode=default_mode,
            server_overrides=server_overrides,
        )

    async def update_approval_settings(
        self, settings: MCPServerApprovalSettings
    ) -> MCPServerApprovalSettings:
        """
        Update MCP server approval settings.

        Args:
            settings: New approval settings

        Returns:
            Updated MCPServerApprovalSettings object
        """
        settings_path = get_claude_user_settings_file()
        config = read_json_file(settings_path) or {}

        # Build the mcpServerApproval structure
        mcp_approval = {
            "defaultMode": settings.default_mode,
            "serverOverrides": {
                override.server_name: override.mode
                for override in settings.server_overrides
            },
        }

        config["mcpServerApproval"] = mcp_approval
        await write_json_file(settings_path, config)

        return settings

    def get_disabled_servers(self) -> set:
        """Get the set of disabled MCP server names from settings."""
        settings_path = get_claude_user_settings_file()
        config = read_json_file(settings_path)
        if not config:
            return set()
        return set(config.get("disabledMcpServers", []))

    async def toggle_server(self, name: str, disabled: bool) -> bool:
        """
        Toggle an MCP server's disabled state in settings.

        Args:
            name: Server name
            disabled: Whether to disable the server

        Returns:
            True if successful
        """
        settings_path = get_claude_user_settings_file()
        config = read_json_file(settings_path) or {}

        disabled_list = set(config.get("disabledMcpServers", []))

        if disabled:
            disabled_list.add(name)
        else:
            disabled_list.discard(name)

        config["disabledMcpServers"] = sorted(disabled_list)
        return await write_json_file(settings_path, config)
