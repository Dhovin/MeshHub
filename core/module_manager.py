import os
import sys
import logging
import asyncio
import importlib.util
import contextvars
from core.validator import validate as validate_schema
from core.template_engine import extract_template_fields, format_template
from core.rate_limiter import PerUserRateLimiter, ChannelRateLimiter

logger = logging.getLogger("ModuleManager")

active_module_var = contextvars.ContextVar("active_module", default=None)

class ModuleAPI:
    def __init__(self, module_name, bot):
        self.module_name = module_name
        self.bot = bot
        # Ensure allowed channels registry is initialized for this module
        self.bot.module_manager.module_channels.setdefault(self.module_name, set())

    def subscribe(self, event_name, callback):
        """Subscribe to an event on the central Event Bus, wrapping it to run in the module's context."""
        if asyncio.iscoroutinefunction(callback):
            async def wrapped_async(*args, **kwargs):
                token = active_module_var.set(self.module_name)
                try:
                    return await callback(*args, **kwargs)
                finally:
                    active_module_var.reset(token)
            return self.bot.event_bus.subscribe(event_name, wrapped_async)
        else:
            def wrapped_sync(*args, **kwargs):
                token = active_module_var.set(self.module_name)
                try:
                    return callback(*args, **kwargs)
                finally:
                    active_module_var.reset(token)
            return self.bot.event_bus.subscribe(event_name, wrapped_sync)

    async def send(self, command_string):
        """
        Execute a command directly on the connected hardware node.
        Sanitizes commands to prevent multi-line injection.
        """
        sanitized = self._sanitize_command(command_string)
        return await self.bot.connection_manager.execute(sanitized)

    def get_state(self):
        """Retrieve a read-only deep-copied snapshot of the state cache."""
        return self.bot.state_cache.get_state()

    def schedule_task(self, cron_expression, callback, timezone=None):
        """Schedule a task on the central task scheduler, wrapping it to run in the module's context."""
        if timezone is None:
            # Check if the module instance has a 'timezone' attribute
            module_instance = self.bot.module_manager.modules.get(self.module_name)
            if module_instance and hasattr(module_instance, 'timezone'):
                timezone = getattr(module_instance, 'timezone')

        if asyncio.iscoroutinefunction(callback):
            async def wrapped_async(*args, **kwargs):
                token = active_module_var.set(self.module_name)
                try:
                    return await callback(*args, **kwargs)
                finally:
                    active_module_var.reset(token)
            return self.bot.scheduler.schedule(cron_expression, wrapped_async, self.module_name, timezone=timezone)
        else:
            def wrapped_sync(*args, **kwargs):
                token = active_module_var.set(self.module_name)
                try:
                    return callback(*args, **kwargs)
                finally:
                    active_module_var.reset(token)
            return self.bot.scheduler.schedule(cron_expression, wrapped_sync, self.module_name, timezone=timezone)

    def declare_channels(self, channels):
        """
        Declare the channels the module wants to use.
        Accepts a channel name (string), index (integer), or a list/set/tuple of them.
        """
        if not isinstance(channels, (list, set, tuple)):
            channels = [channels]
        
        allowed = self.bot.module_manager.module_channels.setdefault(self.module_name, set())
        for ch in channels:
            if ch is not None:
                allowed.add(ch)
                # If it's a string representation of an int, add it as int too
                if isinstance(ch, str) and ch.isdigit():
                    allowed.add(int(ch))
                elif isinstance(ch, int):
                    allowed.add(str(ch))
                elif isinstance(ch, str):
                    clean = ch.strip().lower()
                    allowed.add(clean)
                    no_hash = clean.lstrip("#")
                    allowed.add(no_hash)
                    allowed.add(f"#{no_hash}")
        logger.info(f"Module '{self.module_name}' declared allowed channels: {list(allowed)}")

    async def request_channel(self, channel_name):
        """
        Request a channel by name. If it does not exist on the node,
        automatically add/create it. Returns the channel index, or None on failure.
        """
        # If it's already an integer index
        if isinstance(channel_name, int):
            self.declare_channels(channel_name)
            return channel_name
        if isinstance(channel_name, str) and channel_name.strip().isdigit():
            idx = int(channel_name.strip())
            self.declare_channels(idx)
            return idx

        if not channel_name:
            return None

        self.declare_channels(channel_name)

        # Ensure connection
        if not self.bot.connection_manager.isConnected or not self.bot.connection_manager.mc:
            logger.warning(f"Device not connected. Cannot request channel '{channel_name}'.")
            return None
            
        # 1. Fetch channel list
        channels = await self.bot.connection_manager.execute("channels")
        if not isinstance(channels, list):
            logger.error(f"Failed to fetch channels list: {channels}")
            return None
            
        # 2. Check if the channel already exists
        clean_target = str(channel_name).strip().lower().lstrip("#")
        for ch in channels:
            if ch:
                ch_name = str(ch.get("channel_name", "")).strip().lower().lstrip("#")
                if ch_name == clean_target or ch.get("channel_name") == channel_name:
                    idx = ch.get("channel_idx", 0)
                    self.declare_channels(idx)
                    return idx
                
        # 3. Channel does not exist, find first empty channel slot
        empty_idx = None
        for ch in channels:
            if ch and ch.get("channel_name") == "" and ch.get("channel_idx", 0) != 0:
                empty_idx = ch.get("channel_idx")
                break
                
        if empty_idx is None:
            existing_indices = [ch.get("channel_idx", 0) for ch in channels if ch]
            empty_idx = max(existing_indices) + 1 if existing_indices else 1
            
        # 4. Add/set the channel at the empty slot index
        logger.info(f"Channel '{channel_name}' requested by module '{self.module_name}' does not exist. Adding it at index {empty_idx}...")
        res = await self.bot.connection_manager.execute(["set_channel", str(empty_idx), channel_name])
        if isinstance(res, dict) and "error" in res:
            logger.error(f"Failed to create channel '{channel_name}': {res['error']}")
            return None
            
        logger.info(f"Successfully added channel '{channel_name}' at index {empty_idx}")
        self.declare_channels(empty_idx)
        return empty_idx

    def _sanitize_command(self, cmd):
        if not isinstance(cmd, str):
            raise ValueError("Command must be a string")
        clean_cmd = cmd.strip()
        if '\n' in clean_cmd or '\r' in clean_cmd:
            raise ValueError("Command injection attempt detected: newlines are not allowed.")
        return clean_cmd

    def is_self(self, sender):
        """Check if the sender name matches the connected node's display name to prevent self-loops."""
        if not self.bot.connection_manager or not self.bot.connection_manager.mc:
            return False
        mc = self.bot.connection_manager.mc
        if mc and mc.self_info:
            self_name = mc.self_info.get("name")
            return bool(self_name and sender == self_name)
        return False

    async def matches_channel(self, channel, target_channel_name):
        """Verify if the given channel index or name matches the target channel name."""
        if target_channel_name is None or channel is None:
            return False

        # Handle numeric target channel indices directly
        if isinstance(target_channel_name, int) or (isinstance(target_channel_name, str) and target_channel_name.strip().isdigit()):
            target_idx = int(target_channel_name)
            if isinstance(channel, int):
                return channel == target_idx
            if isinstance(channel, str) and channel.strip().isdigit():
                return int(channel.strip()) == target_idx
            channels_cache = None
            if self.bot.connection_manager and self.bot.connection_manager.mc:
                channels_cache = getattr(self.bot.connection_manager.mc, 'channels', None)
            if isinstance(channels_cache, list):
                clean_channel = str(channel).strip().lower().lstrip('#')
                for ch in channels_cache:
                    if ch and ch.get("channel_idx") == target_idx:
                        ch_name = str(ch.get("channel_name", "")).strip().lower().lstrip('#')
                        if ch_name and ch_name == clean_channel:
                            return True
            return False

        # Fast-path 1: If incoming channel is a string, compare normalized names directly
        if isinstance(channel, str) and not channel.strip().isdigit():
            clean_target = str(target_channel_name).strip().lower().lstrip('#')
            clean_channel = channel.strip().lower().lstrip('#')
            return clean_channel == clean_target

        # Fast-path 2: If we have cached channels on connection_manager.mc, match in-memory
        if self.bot.connection_manager and self.bot.connection_manager.mc:
            channels_cache = getattr(self.bot.connection_manager.mc, 'channels', None)
            if isinstance(channels_cache, list) and len(channels_cache) > 0:
                clean_target = str(target_channel_name).strip().lower().lstrip('#')
                for ch in channels_cache:
                    if ch:
                        ch_name = str(ch.get("channel_name", "")).strip().lower().lstrip('#')
                        if ch_name == clean_target or ch.get("channel_name") == target_channel_name:
                            idx = ch.get("channel_idx", 0)
                            if isinstance(channel, int) and channel == idx:
                                return True
                            if isinstance(channel, str) and channel.strip().isdigit() and int(channel.strip()) == idx:
                                return True
                return False

        # Fallback to request_channel only when channels cache is unavailable
        idx = await self.request_channel(target_channel_name)
        if idx is None:
            return False
        if isinstance(channel, int) and channel == idx:
            return True
        if isinstance(channel, str):
            if channel.strip().isdigit() and int(channel.strip()) == idx:
                return True
            clean_target = str(target_channel_name).strip().lower().lstrip('#')
            clean_channel = channel.strip().lower().lstrip('#')
            return clean_channel == clean_target
        return False

    def format_template(self, template: str, message_data: dict = None, extra_fields: dict = None) -> str:
        """Format a response string substituting placeholders like {sender}, {snr}, {rssi}, {path}, {hops}."""
        state = self.bot.state_cache.get_state() if self.bot.state_cache else {}
        tz = getattr(self.bot, "timezone", "UTC")
        fields = extract_template_fields(message_data or {}, tz, state)
        if extra_fields:
            fields.update(extra_fields)
        return format_template(template, fields)

    def can_send_user(self, user_key: str) -> bool:
        """Check if sending to user is permitted under per-user rate limiting."""
        return self.bot.module_manager.user_limiter.can_send(user_key)

    def record_user_send(self, user_key: str):
        """Record transmission to user to update per-user cooldown."""
        self.bot.module_manager.user_limiter.record_send(user_key)

    def time_until_user_send(self, user_key: str) -> float:
        """Remaining cooldown seconds before next message to this user is permitted."""
        return self.bot.module_manager.user_limiter.time_until_next(user_key)

    def can_send_channel(self, channel) -> bool:
        """Check if sending to channel is permitted under channel rate limiting."""
        return self.bot.module_manager.channel_limiter.can_send(channel)

    def record_channel_send(self, channel):
        """Record transmission to channel to update channel cooldown."""
        self.bot.module_manager.channel_limiter.record_send(channel)

    def time_until_channel_send(self, channel) -> float:
        """Remaining cooldown seconds before next message to this channel is permitted."""
        return self.bot.module_manager.channel_limiter.time_until_next(channel)

class ModuleManager:
    def __init__(self, bot):
        self.bot = bot
        self.modules = {}
        self.module_channels = {}
        
        # Initialize central rate limiters
        cfg = getattr(bot, "config", {}) or {}
        rl_cfg = cfg.get("core", {}).get("rateLimiting", {})
        user_sec = rl_cfg.get("perUserRateLimitSeconds", 30.0)
        chan_limits = rl_cfg.get("channelLimits", {})
        
        self.user_limiter = PerUserRateLimiter(user_sec)
        self.channel_limiter = ChannelRateLimiter(chan_limits)

    def is_enabled(self, module_name: str) -> bool:
        if module_name in self.modules:
            return True
        if not self.modules:
            cfg = (getattr(self.bot, "config", {}) or {}).get("modules", {}).get(module_name)
            if isinstance(cfg, dict):
                return bool(cfg.get("enabled", False))
        return False

    async def load_modules(self, modules_dir):
        """
        Scans modules_dir, imports modules dynamically, and runs schema validation.
        Protects against directory traversal.
        """
        resolved_base = os.path.abspath(modules_dir)

        if not os.path.exists(resolved_base):
            logger.warning(f"Modules directory not found: {resolved_base}")
            return

        for file in os.listdir(resolved_base):
            if not file.endswith('.py') or file == '__init__.py':
                continue

            full_path = os.path.abspath(os.path.join(resolved_base, file))

            # Directory traversal protection:
            if not full_path.startswith(resolved_base):
                logger.error(f"Traversal attempt blocked: {file}")
                continue

            module_name = os.path.splitext(file)[0]
            try:
                # Dynamic import
                spec = importlib.util.spec_from_file_location(module_name, full_path)
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)

                class_name = ''.join(x.title() for x in module_name.split('_'))
                ModuleClass = getattr(module, class_name, None)
                if not ModuleClass:
                    ModuleClass = getattr(module, 'Module', None)

                if not ModuleClass:
                    logger.error(f"Module class not found in {file}. Expected name '{class_name}' or 'Module'.")
                    continue

                instance = ModuleClass()
                
                # Validate shape
                self._validate_module_shape(instance, file)

                # Get and validate configuration block
                module_config = self._get_and_validate_config(instance)

                # Skip loading if disabled in configuration
                if not module_config.get("enabled", False):
                    logger.info(f"Skipping disabled module: {instance.name}")
                    continue

                # Inject API
                api = ModuleAPI(instance.name, self.bot)

                # Initialize
                logger.info(f"Initializing module: {instance.name}")
                token = active_module_var.set(instance.name)
                try:
                    init_hook = instance.init(api, module_config)
                    if asyncio.iscoroutine(init_hook):
                        await init_hook
                finally:
                    active_module_var.reset(token)

                self.modules[instance.name] = instance
            except Exception as e:
                logger.error(f"Failed to load module {file}: {e}", exc_info=True)

    async def start_modules(self):
        """Starts all successfully loaded modules."""
        for name, instance in self.modules.items():
            try:
                logger.info(f"Starting module: {name}")
                token = active_module_var.set(name)
                try:
                    start_hook = instance.start()
                    if asyncio.iscoroutine(start_hook):
                        await start_hook
                finally:
                    active_module_var.reset(token)
            except Exception as e:
                logger.error(f"Error starting module '{name}': {e}", exc_info=True)

    async def stop_modules(self):
        """Stops all active modules, enforcing a 10-second timeout."""
        logger.info("Stopping active modules...")
        stop_tasks = {}

        for name, instance in self.modules.items():
            logger.info(f"Stopping module: {name}")
            token = active_module_var.set(name)
            try:
                stop_hook = instance.stop()
                if asyncio.iscoroutine(stop_hook):
                    stop_tasks[name] = asyncio.create_task(stop_hook)
            except Exception as e:
                logger.error(f"Error invoking stop hook for module '{name}': {e}", exc_info=True)
            finally:
                active_module_var.reset(token)

        if stop_tasks:
            try:
                # Await all stop hooks with a strict 10s timeout
                names = list(stop_tasks.keys())
                tasks = list(stop_tasks.values())
                results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10.0)
                for module_name, res in zip(names, results):
                    if isinstance(res, Exception):
                        logger.error(f"Error during graceful stop of module '{module_name}': {res}", exc_info=res)
            except asyncio.TimeoutError:
                logger.warning("Graceful stop of modules timed out (10s limit).")
            except Exception as e:
                logger.error(f"Error gathering module stop hooks: {e}", exc_info=True)

        logger.info("All modules stopped.")

    def is_channel_allowed(self, module_name, channel_id):
        """
        Checks if the given module is allowed to access the channel (index or name).
        """
        allowed = self.module_channels.get(module_name)
        if allowed is None:
            return False
            
        if channel_id in allowed:
            return True
            
        # Attempt to map string/int representations
        if isinstance(channel_id, int):
            if str(channel_id) in allowed:
                return True
        elif isinstance(channel_id, str):
            if channel_id.isdigit() and int(channel_id) in allowed:
                return True
            clean = channel_id.strip().lower()
            if clean in allowed or clean.lstrip("#") in allowed or f"#{clean.lstrip('#')}" in allowed:
                return True
                
        # Resolve via connection_manager channels cache
        channels_cache = []
        if self.bot.connection_manager and self.bot.connection_manager.mc:
            channels_cache = getattr(self.bot.connection_manager.mc, 'channels', []) or []
            
        if isinstance(channel_id, str) and not channel_id.isdigit():
            # channel_id is a name
            target_norm = channel_id.strip().lower().lstrip("#")
            for ch in channels_cache:
                if ch:
                    ch_name = str(ch.get("channel_name", "")).strip().lower().lstrip("#")
                    if ch_name == target_norm:
                        idx = ch.get("channel_idx")
                        if idx in allowed or str(idx) in allowed:
                            return True
        else:
            # channel_id is an index
            try:
                idx = int(channel_id)
                for ch in channels_cache:
                    if ch and ch.get("channel_idx") == idx:
                        name = ch.get("channel_name")
                        if name in allowed:
                            return True
                        if isinstance(name, str):
                            name_norm = name.strip().lower().lstrip("#")
                            if name_norm in allowed or f"#{name_norm}" in allowed:
                                return True
            except (ValueError, TypeError):
                pass
                
        return False

    def _validate_module_shape(self, instance, file_name):
        if not hasattr(instance, 'name') or not instance.name:
            raise ValueError(f"Module in {file_name} must have a non-empty 'name' attribute.")

        required_hooks = ['init', 'start', 'stop']
        for hook in required_hooks:
            if not hasattr(instance, hook) or not callable(getattr(instance, hook)):
                raise ValueError(f"Module '{instance.name}' is missing required hook: '{hook}()'.")

    def _get_and_validate_config(self, instance):
        config = self.bot.config or {}
        modules_config = config.get("modules", {})
        module_config = modules_config.get(instance.name, {})

        if hasattr(instance, 'config_schema') and instance.config_schema:
            errors = validate_schema(instance.config_schema, module_config, instance.name)
            if errors:
                raise ValueError(f"Configuration validation failed for module '{instance.name}':\n- " + "\n- ".join(errors))

        return module_config

