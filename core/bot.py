import os
import sys
import json
import logging
import asyncio
import signal
from core.validator import validate as validate_schema
from core.event_bus import EventBus
from core.state_cache import StateCache
from core.scheduler import Scheduler
from core.connection_manager import ConnectionManager
from core.module_manager import ModuleManager
from core.command_dispatcher import CommandDispatcher, clamp_lora_message
from core.rate_limiter import PerUserRateLimiter

logger = logging.getLogger("MeshHub")

class SafeStreamWrapper:
    def __init__(self, stream):
        self.stream = stream
        self.encoding = getattr(stream, 'encoding', 'utf-8')

    def write(self, data):
        try:
            self.stream.write(data)
        except UnicodeEncodeError:
            try:
                encoding = self.encoding or 'ascii'
                safe_data = data.encode(encoding, errors='replace').decode(encoding)
                self.stream.write(safe_data)
            except Exception:
                self.stream.write(data.encode('ascii', errors='replace').decode('ascii'))

    def flush(self):
        if hasattr(self.stream, 'flush'):
            self.stream.flush()

class MeshHub:
    def __init__(self, config_path="config/config.json", schema_path="config/schema.json", modules_dir="modules"):
        self.config_path = config_path
        self.schema_path = schema_path
        self.modules_dir = modules_dir
        self.config = {}
        self.event_bus = EventBus()
        self.state_cache = StateCache()
        self.scheduler = Scheduler()
        self.connection_manager = ConnectionManager(self)
        self.module_manager = ModuleManager(self)
        self.rate_limiter = PerUserRateLimiter(30.0)
        self.command_dispatcher = CommandDispatcher(self)
        self.last_channel_sync = None
        self._startup_sync_complete = False
        self.loop = None
        self.shutdown_event = None
        self._shutting_down = False
        self.ipc_server = None
        self.timezone = "UTC"

        self.event_bus.subscribe("message", self._on_message_dispatch)
        self.event_bus.subscribe("connect", self._on_connect_resync)

    def is_self(self, sender: str) -> bool:
        if not sender or not self.connection_manager or not getattr(self.connection_manager, "mc", None):
            return False
        mc = self.connection_manager.mc
        self_info = getattr(mc, "self_info", None)
        if isinstance(self_info, dict):
            self_name = self_info.get("name")
            return bool(self_name and sender == self_name)
        return False

    def can_send_user(self, user: str) -> bool:
        return self.rate_limiter.can_send(user)

    def record_user_send(self, user: str):
        self.rate_limiter.record_send(user)

    async def send_reply(self, sender: str, channel, text: str):
        """Send a reply to a channel or DM, with 135-character clamping."""
        clamped = clamp_lora_message(text, 135)
        if channel is None or channel == "dm":
            return await self.connection_manager.execute(["msg", sender, clamped])
        return await self.connection_manager.execute(["chan", str(channel), clamped])

    async def _on_message_dispatch(self, data):
        sender = data.get("sender")
        text = data.get("text", "")
        channel = data.get("channel")
        if sender and text and not self.is_self(sender):
            await self.command_dispatcher.handle_message(sender, text, channel, data)

    def load_and_validate_config(self):
        """Load config.json and validate it against schema.json."""
        if not os.path.exists(self.config_path):
            raise FileNotFoundError(f"Configuration file not found: {self.config_path}")
        with open(self.config_path, 'r') as f:
            self.config = json.load(f)

        if not os.path.exists(self.schema_path):
            raise FileNotFoundError(f"Schema file not found: {self.schema_path}")
        with open(self.schema_path, 'r') as f:
            schema = json.load(f)

        errors = validate_schema(schema, self.config)
        if errors:
            raise ValueError("Configuration schema validation failed:\n- " + "\n- ".join(errors))

        core_cfg = self.config.get("core", {}) if isinstance(self.config, dict) else {}
        rl_sec = core_cfg.get("rateLimiting", {}).get("perUserRateLimitSeconds")
        if rl_sec is None:
            rl_sec = core_cfg.get("perUserRateLimitSeconds", 30.0)
        try:
            self.rate_limiter.seconds = max(0.0, float(rl_sec))
        except (ValueError, TypeError):
            self.rate_limiter.seconds = 30.0

    def setup_logging(self):
        """Set up standard framework-wide logging."""
        # Reconfigure stdout/stderr encoding on Windows to prevent UnicodeEncodeError with emojis
        if sys.platform == "win32":
            try:
                sys.stdout.reconfigure(encoding='utf-8')
                sys.stderr.reconfigure(encoding='utf-8')
            except Exception:
                pass

        log_dir = os.path.dirname(self.config_path)
        log_file = os.path.join(log_dir, "meshhub.log")
        
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        
        # Clear existing handlers configured by external libraries
        for h in list(root.handlers):
            root.removeHandler(h)
            
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        
        # Add stdout stream handler
        sh = logging.StreamHandler(SafeStreamWrapper(sys.stdout))
        sh.setFormatter(formatter)
        root.addHandler(sh)
        
        # Add persistent file handler
        try:
            fh = logging.FileHandler(log_file, encoding='utf-8')
            fh.setFormatter(formatter)
            root.addHandler(fh)
        except Exception as e:
            print(f"Warning: Could not create log file handler: {e}", file=sys.stderr)

    def run(self):
        """Main non-async entry point for the daemon."""
        self.setup_logging()
        try:
            self.load_and_validate_config()
        except Exception as e:
            logger.error(f"Configuration load/validation failure: {e}", exc_info=True)
            return False

        self.loop = asyncio.get_event_loop()
        self.shutdown_event = asyncio.Event()

        # Write PID file
        pid_file = os.path.join(os.path.dirname(self.config_path), "meshhub.pid")
        try:
            with open(pid_file, 'w') as f:
                f.write(str(os.getpid()))
        except Exception as e:
            logger.warning(f"Could not create PID file '{pid_file}': {e}")

        self._setup_signals()

        try:
            self.loop.run_until_complete(self.main())
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt caught, stopping...")
            if not self._shutting_down:
                self.loop.run_until_complete(self.shutdown())
        except Exception as e:
            logger.critical(f"Unhandled exception in event loop: {e}", exc_info=True)
        finally:
            self.loop.close()
        return True

    def _setup_signals(self):
        """Register graceful shutdown handlers for OS signals."""
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                self.loop.add_signal_handler(sig, lambda: self.loop.call_soon_threadsafe(self.shutdown_event.set))
        except NotImplementedError:
            # Fallback for Windows where add_signal_handler is not implemented
            def handle_sig(sig, frame=None):
                logger.info(f"Signal {sig} received, setting shutdown event.")
                self.loop.call_soon_threadsafe(self.shutdown_event.set)
            
            signal.signal(signal.SIGINT, handle_sig)
            signal.signal(signal.SIGTERM, handle_sig)

    async def resolve_timezone(self):
        cfg_tz = self.config.get("core", {}).get("timezone", "auto")
        if cfg_tz == "auto" or not cfg_tz:
            try:
                def fetch_ip_tz():
                    import urllib.request
                    try:
                        req = urllib.request.Request(
                            "https://ipapi.co/timezone/",
                            headers={"User-Agent": "MeshHub/1.0"}
                        )
                        with urllib.request.urlopen(req, timeout=5) as response:
                            return response.read().decode('utf-8').strip()
                    except Exception:
                        return None
                detected = await asyncio.get_event_loop().run_in_executor(None, fetch_ip_tz)
                if detected:
                    from zoneinfo import ZoneInfo
                    try:
                        ZoneInfo(detected)
                        self.timezone = detected
                        logger.info(f"Automatically detected local timezone: {self.timezone}")
                        return
                    except Exception:
                        pass
            except Exception as e:
                logger.debug(f"Failed to auto-detect timezone: {e}")
                
            # Fallback to system default
            import datetime
            system_tz = datetime.datetime.now().astimezone().tzinfo
            if system_tz:
                self.timezone = str(system_tz)
            else:
                self.timezone = "UTC"
            logger.info(f"Using system default timezone: {self.timezone}")
        else:
            from zoneinfo import ZoneInfo
            try:
                ZoneInfo(cfg_tz)
                self.timezone = cfg_tz
                logger.info(f"Using configured timezone: {self.timezone}")
            except Exception:
                logger.warning(f"Configured timezone '{cfg_tz}' is invalid. Falling back to UTC.")
                self.timezone = "UTC"

    async def main(self):
        logger.info("Starting MeshHub Central Hub...")
        
        # Resolve timezone
        await self.resolve_timezone()
        self.scheduler.timezone = self.timezone
        
        # 1. Connect to hardware node
        try:
            await self.connection_manager.connect()
        except Exception as e:
            logger.critical(f"Failed to connect to companion node: {e}", exc_info=True)
            self.shutdown_event.set()
            await self.shutdown()
            return

        # 2. Start Scheduler tick loop
        self.scheduler.start()

        # 3. Load modules
        await self.module_manager.load_modules(self.modules_dir)
        
        # 3.5. Synchronize channels between app and node on startup
        try:
            await self.sync_channels()
        except Exception as e:
            logger.error(f"Error during startup channel synchronization: {e}", exc_info=True)
        self._startup_sync_complete = True

        # 4. Start modules
        await self.module_manager.start_modules()

        # 4.5. Start IPC Server
        await self.start_ipc_server()

        # 5. Schedule periodic time synchronization
        sync_cron = self.config.get("core", {}).get("timeSyncInterval", "0 0 * * *")
        self.scheduler.schedule(sync_cron, self.connection_manager.sync_time, name="core_time_sync")

        # Schedule periodic telemetry synchronization (every 5 minutes)
        self.scheduler.schedule("*/5 * * * *", self.connection_manager.sync_telemetry, name="core_telemetry_sync")

        logger.info("MeshHub started successfully and running modules.")
        
        # Wait until shutdown event is set (by signal handler or connect failure)
        await self.shutdown_event.wait()
        logger.info(f"shutdown_event.wait() completed! Event state: {self.shutdown_event.is_set()}")
        await self.shutdown()

    async def shutdown(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.info("Initiating graceful shutdown...")
        
        # 0. Stop IPC server
        if self.ipc_server:
            logger.info("Stopping IPC server...")
            try:
                self.ipc_server.close()
                await self.ipc_server.wait_closed()
            except Exception as e:
                logger.error(f"Error stopping IPC server: {e}", exc_info=True)

        # 1. Stop all active modules (10s timeout enforced internally)
        await self.module_manager.stop_modules()

        # 2. Stop scheduler background tasks
        self.scheduler.stop()

        # 3. Disconnect connection manager
        await self.connection_manager.disconnect()

        # Remove PID lockfile
        pid_file = os.path.join(os.path.dirname(self.config_path), "meshhub.pid")
        legacy_pid_file = os.path.join(os.path.dirname(self.config_path), "meshbot.pid")
        for pf in (pid_file, legacy_pid_file):
            if os.path.exists(pf):
                try:
                    os.remove(pf)
                except Exception as e:
                    logger.warning(f"Could not remove PID file '{pf}': {e}")

        logger.info("Graceful shutdown sequence complete.")

    async def start_ipc_server(self):
        ipc_port = self.config.get("core", {}).get("ipcPort", 5002)
        try:
            self.ipc_server = await asyncio.start_server(
                self.handle_ipc_client, '127.0.0.1', ipc_port
            )
            logger.info(f"IPC Server started on 127.0.0.1:{ipc_port}")
        except Exception as e:
            logger.error(f"Failed to start IPC Server on port {ipc_port}: {e}", exc_info=True)

    async def handle_ipc_client(self, reader, writer):
        try:
            data = await reader.read(4096)
            if not data:
                return
            
            try:
                msg = json.loads(data.decode('utf-8'))
            except Exception as e:
                writer.write(json.dumps({"error": f"Invalid JSON payload: {e}"}).encode('utf-8'))
                await writer.drain()
                return

            if not isinstance(msg, dict) or "command" not in msg:
                writer.write(json.dumps({"error": "Missing 'command' field"}).encode('utf-8'))
                await writer.drain()
                return
            
            cmds = msg["command"]
            logger.info(f"IPC executing command on behalf of client: {cmds}")
            res = await self.connection_manager.execute(cmds)
            
            writer.write(json.dumps(res).encode('utf-8'))
            await writer.drain()
        except Exception as e:
            logger.error(f"Error handling IPC client: {e}", exc_info=True)
            try:
                writer.write(json.dumps({"error": str(e)}).encode('utf-8'))
                await writer.drain()
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    def _collect_configured_channels(self, include_log_channels: bool = True):
        """Collect configured channel names/indices from loaded modules and config."""
        collected = set()
        loaded_modules = getattr(self.module_manager, 'modules', {}) if hasattr(self, 'module_manager') and self.module_manager else {}

        def _add_val(val):
            if isinstance(val, (str, int)) and not isinstance(val, bool):
                collected.add(val)

        def _add_container(val):
            if isinstance(val, dict):
                for c in val.values():
                    _add_val(c)
            elif isinstance(val, (list, set, tuple)):
                for c in val:
                    _add_val(c)
            else:
                _add_val(val)

        if hasattr(self, 'module_manager') and self.module_manager:
            for mod_name, ch_set in getattr(self.module_manager, 'module_channels', {}).items():
                if not include_log_channels and loaded_modules and mod_name not in loaded_modules:
                    continue
                for ch in ch_set:
                    _add_val(ch)

            for mod_name, instance in loaded_modules.items():
                if hasattr(instance, 'channel'):
                    _add_val(getattr(instance, 'channel'))
                if hasattr(instance, 'channels'):
                    _add_container(getattr(instance, 'channels'))
                if hasattr(instance, 'channel_names'):
                    _add_container(getattr(instance, 'channel_names'))
                inst_cfg = getattr(instance, 'config', {}) or {}
                if isinstance(inst_cfg, dict):
                    if "channel" in inst_cfg:
                        _add_val(inst_cfg["channel"])
                    if "channels" in inst_cfg:
                        _add_container(inst_cfg["channels"])

        allowed_keys = (
            ("channel", "channels", "logchannel", "weatherchannel", "alertschannel", "alertchannel")
            if include_log_channels
            else ("channel", "channels", "weatherchannel", "alertschannel", "alertchannel")
        )
        modules_cfg = self.config.get("modules", {}) if hasattr(self, 'config') and self.config else {}
        for mod_name, mod_cfg in modules_cfg.items():
            if not isinstance(mod_cfg, dict):
                continue
            if not mod_cfg.get("enabled", True):
                continue
            for k, v in mod_cfg.items():
                if v is not None and k.lower() in allowed_keys:
                    _add_container(v)

        for hc in self.get_help_channels():
            _add_val(hc)

        return collected

    def get_help_channels(self) -> list:
        core_cfg = self.config.get("core", {}) if isinstance(getattr(self, "config", None), dict) else {}
        raw = core_cfg.get("helpChannels")
        if not isinstance(raw, (list, tuple, set)):
            return []
        result = []
        for c in raw:
            if isinstance(c, (str, int)) and not isinstance(c, bool):
                if isinstance(c, str) and not c.strip():
                    continue
                result.append(c)
        return result

    async def _on_connect_resync(self, data=None):
        if not self._startup_sync_complete:
            return
        logger.info("Node reconnected; re-verifying monitored channels on node...")
        try:
            await self.sync_channels()
        except Exception as e:
            logger.error(f"Error during reconnect channel verification: {e}", exc_info=True)

    def get_used_channels(self):
        """
        Determine what channels are being used by the application's enabled modules and configuration.
        Returns a set containing channel names or indices.
        """
        return self._collect_configured_channels(include_log_channels=True)

    def get_monitored_channels(self):
        """
        Determine channels that enabled modules actively monitor for commands/messages.
        Excludes log-only channels such as logChannel.
        """
        return self._collect_configured_channels(include_log_channels=False)

    def _channel_matches_set(self, channel, target_set) -> bool:
        if channel is None or channel == "dm" or not target_set:
            return False

        channels_cache = []
        if self.connection_manager and getattr(self.connection_manager, 'mc', None):
            raw_cache = getattr(self.connection_manager.mc, 'channels', None)
            if isinstance(raw_cache, list):
                channels_cache = raw_cache

        if isinstance(channel, int) or (isinstance(channel, str) and channel.strip().isdigit()):
            ch_idx = int(channel)
            if ch_idx in target_set or str(ch_idx) in target_set:
                return True
            for ch in channels_cache:
                if ch and ch.get("channel_idx") == ch_idx:
                    ch_name = str(ch.get("channel_name", "")).strip()
                    if ch_name:
                        ch_norm = ch_name.lower().lstrip("#")
                        for u in target_set:
                            if isinstance(u, str) and not u.strip().isdigit():
                                if u.strip().lower().lstrip("#") == ch_norm:
                                    return True
            return False

        ch_norm = str(channel).strip().lower().lstrip("#")
        if not ch_norm:
            return False
        for u in target_set:
            if isinstance(u, str) and not u.strip().isdigit():
                if u.strip().lower().lstrip("#") == ch_norm:
                    return True
        for ch in channels_cache:
            if ch:
                ch_name = str(ch.get("channel_name", "")).strip().lower().lstrip("#")
                if ch_name == ch_norm:
                    idx = ch.get("channel_idx")
                    if idx in target_set or str(idx) in target_set:
                        return True
        return False

    def is_monitored_channel(self, channel) -> bool:
        """Return True only if channel (index or name) is configured to be monitored."""
        return self._channel_matches_set(channel, self.get_monitored_channels())

    def is_help_channel(self, channel) -> bool:
        """Return True if !help is permitted on channel (helpChannels override or all monitored channels)."""
        if channel is None or channel == "dm":
            return False
        help_chans = self.get_help_channels()
        if help_chans:
            return self._channel_matches_set(channel, set(help_chans))
        return self.is_monitored_channel(channel)

    def get_modules_for_channel(self, channel) -> list:
        """Return list of enabled module names whose configured channels match `channel`."""
        if channel is None or channel == "dm":
            return []
        per_mod = {}
        loaded_modules = getattr(self.module_manager, 'modules', {}) if hasattr(self, 'module_manager') and self.module_manager else {}

        def _add_mod_val(mod, val):
            if isinstance(val, (str, int)) and not isinstance(val, bool):
                per_mod.setdefault(mod, set()).add(val)

        def _add_mod_container(mod, val):
            if isinstance(val, dict):
                for c in val.values():
                    _add_mod_val(mod, c)
            elif isinstance(val, (list, set, tuple)):
                for c in val:
                    _add_mod_val(mod, c)
            else:
                _add_mod_val(mod, val)

        if hasattr(self, 'module_manager') and self.module_manager:
            for mod_name, ch_set in getattr(self.module_manager, 'module_channels', {}).items():
                if loaded_modules and mod_name not in loaded_modules:
                    continue
                for ch in ch_set:
                    _add_mod_val(mod_name, ch)

            for mod_name, instance in loaded_modules.items():
                if hasattr(instance, 'channel'):
                    _add_mod_val(mod_name, getattr(instance, 'channel'))
                if hasattr(instance, 'channels'):
                    _add_mod_container(mod_name, getattr(instance, 'channels'))
                if hasattr(instance, 'channel_names'):
                    _add_mod_container(mod_name, getattr(instance, 'channel_names'))
                inst_cfg = getattr(instance, 'config', {}) or {}
                if isinstance(inst_cfg, dict):
                    if "channel" in inst_cfg:
                        _add_mod_val(mod_name, inst_cfg["channel"])
                    if "channels" in inst_cfg:
                        _add_mod_container(mod_name, inst_cfg["channels"])

        modules_cfg = self.config.get("modules", {}) if hasattr(self, 'config') and self.config else {}
        for mod_name, mod_cfg in modules_cfg.items():
            if not isinstance(mod_cfg, dict):
                continue
            if not mod_cfg.get("enabled", True):
                continue
            for k, v in mod_cfg.items():
                if v is not None and k.lower() in ("channel", "channels", "weatherchannel", "alertschannel", "alertchannel"):
                    _add_mod_container(mod_name, v)

        matched = []
        for mod_name, ch_set in per_mod.items():
            if self._channel_matches_set(channel, ch_set):
                matched.append(mod_name)
        return matched

    async def sync_channels(self):
        """
        Synchronize channels on node startup:
        - Identify what channels are being used by the app and what channels are on the node.
        - If a '#' channel is on the node that is not used, remove it.
        - If a '#' channel is used but not on the node, add it.
        - Always leave the public channel (channel index 0).
        - Verify all monitored channels exist on the node (retrying once if missing).
        """
        if not self.connection_manager or not self.connection_manager.isConnected:
            logger.warning("Node not connected; skipping channel synchronization.")
            self.last_channel_sync = {"ok": False, "verified": [], "missing": [], "added": [], "removed": []}
            return self.last_channel_sync

        used_channels = self.get_used_channels()
        logger.info(f"Startup channel sync: channels used by app: {list(used_channels)}")

        # Fetch channels currently on the node
        node_channels = await self.connection_manager.execute("channels")
        if not isinstance(node_channels, list):
            logger.error(f"Startup channel sync: failed to fetch channels from node: {node_channels}")
            self.last_channel_sync = {"ok": False, "verified": [], "missing": [], "added": [], "removed": []}
            return self.last_channel_sync

        logger.info(
            f"Startup channel sync: channels on node: "
            f"{[{'idx': c.get('channel_idx'), 'name': c.get('channel_name')} for c in node_channels]}"
        )

        def is_channel_used_by_app(idx, name):
            name_clean = name.strip().lower()
            name_no_hash = name_clean.lstrip("#")
            for u in used_channels:
                if u is None:
                    continue
                if isinstance(u, int) and u == idx:
                    return True
                if isinstance(u, str):
                    if u.isdigit() and int(u) == idx:
                        return True
                    u_clean = u.strip().lower()
                    u_no_hash = u_clean.lstrip("#")
                    if u_clean == name_clean or (u_no_hash and u_no_hash == name_no_hash):
                        return True
            return False

        removed = []
        added = []
        had_add_error = False

        # 1. Remove '#' channels on the node that are not used by the app
        for ch in list(node_channels):
            idx = ch.get("channel_idx")
            name = str(ch.get("channel_name", "")).strip()

            # Always leave the public channel (channel 0)
            if idx == 0:
                continue
            if name.lower() in ("public", "primary"):
                continue

            # Only '#' channels are removed if unused
            if not name.startswith("#"):
                continue

            if not is_channel_used_by_app(idx, name):
                logger.info(f"Startup channel sync: removing unused '#' channel '{name}' at slot {idx}")
                res = await self.connection_manager.execute(["remove_channel", str(idx)])
                if isinstance(res, dict) and "error" in res:
                    logger.error(f"Startup channel sync: failed to remove channel slot {idx} ('{name}'): {res['error']}")
                else:
                    logger.info(f"Startup channel sync: removed channel slot {idx} ('{name}')")
                    ch["channel_name"] = ""
                    ch["channel_secret"] = 16 * "00"
                    removed.append({"channel": name, "channel_idx": idx})

        # 2. Add '#' channels that are used by the app but not on the node
        # Distinct list of '#' channels used by the app
        used_hash_channels = []
        for u in used_channels:
            if u is None:
                continue
            # Public channel 0 / "public" / "primary" is left alone
            if u == 0 or str(u).strip() in ("0", "public", "primary", "none", "None", ""):
                continue
            # Numeric integer index is not a channel name
            if isinstance(u, int) or (isinstance(u, str) and u.strip().isdigit()):
                continue

            # Normalize channel to start with '#'
            u_str = str(u).strip()
            hash_name = u_str if u_str.startswith("#") else f"#{u_str}"

            if not any(hash_name.lower() == existing.lower() for existing in used_hash_channels):
                used_hash_channels.append(hash_name)

        for hash_ch in used_hash_channels:
            # Check if hash_ch already exists on the node
            exists_on_node = False
            for ch in node_channels:
                ch_name = str(ch.get("channel_name", "")).strip()
                if not ch_name:
                    continue
                if ch_name.lower() == hash_ch.lower() or ch_name.lstrip("#").lower() == hash_ch.lstrip("#").lower():
                    exists_on_node = True
                    break

            if not exists_on_node:
                # Find the first available empty slot (never slot 0)
                empty_slot = None
                for ch in node_channels:
                    if ch.get("channel_idx") != 0 and not str(ch.get("channel_name", "")).strip():
                        empty_slot = ch.get("channel_idx")
                        break

                if empty_slot is None:
                    existing_indices = [ch.get("channel_idx", 0) for ch in node_channels if ch]
                    available = [i for i in range(1, 8) if i not in existing_indices]
                    empty_slot = available[0] if available else (max(existing_indices) + 1 if existing_indices else 1)

                logger.info(f"Startup channel sync: adding '#' channel '{hash_ch}' to node at slot {empty_slot}")
                res = await self.connection_manager.execute(["set_channel", str(empty_slot), hash_ch])
                if isinstance(res, dict) and "error" in res:
                    logger.error(f"Startup channel sync: failed to add channel '{hash_ch}' at slot {empty_slot}: {res['error']}")
                    had_add_error = True
                else:
                    logger.info(f"Startup channel sync: added channel '{hash_ch}' at slot {empty_slot}")
                    added.append({"channel": hash_ch, "channel_idx": empty_slot})
                    # Update local tracking of node channels
                    updated = False
                    for ch in node_channels:
                        if ch.get("channel_idx") == empty_slot:
                            ch["channel_name"] = hash_ch
                            updated = True
                            break
                    if not updated:
                        node_channels.append({"channel_idx": empty_slot, "channel_name": hash_ch})

        # 3. Verify all monitored channels are configured on the node
        if added or removed or had_add_error:
            refreshed = await self.connection_manager.execute("channels")
            if isinstance(refreshed, list):
                node_channels = refreshed

        monitored_channels = self.get_monitored_channels()
        expected_hash_channels = []
        expected_numeric_indices = []
        for u in monitored_channels:
            if u is None:
                continue
            if u == 0 or str(u).strip().lower() in ("0", "public", "primary", "none", ""):
                continue
            if isinstance(u, int) or (isinstance(u, str) and u.strip().isdigit()):
                idx_val = int(u)
                if idx_val not in expected_numeric_indices:
                    expected_numeric_indices.append(idx_val)
                continue
            u_str = str(u).strip()
            hash_name = u_str if u_str.startswith("#") else f"#{u_str}"
            if not any(hash_name.lower() == existing.lower() for existing in expected_hash_channels):
                expected_hash_channels.append(hash_name)

        def find_channel_slot(target_hash):
            target_norm = target_hash.lstrip("#").lower()
            for ch in node_channels:
                ch_name = str(ch.get("channel_name", "")).strip()
                if ch_name and (ch_name.lower() == target_hash.lower() or ch_name.lstrip("#").lower() == target_norm):
                    return ch.get("channel_idx")
            return None

        retried = False
        for hash_ch in expected_hash_channels:
            if find_channel_slot(hash_ch) is None:
                empty_slot = None
                for ch in node_channels:
                    if ch.get("channel_idx") != 0 and not str(ch.get("channel_name", "")).strip():
                        empty_slot = ch.get("channel_idx")
                        break
                if empty_slot is None:
                    existing_indices = [ch.get("channel_idx", 0) for ch in node_channels if ch]
                    available = [i for i in range(1, 8) if i not in existing_indices]
                    empty_slot = available[0] if available else (max(existing_indices) + 1 if existing_indices else 1)
                logger.warning(f"Startup channel verification: '{hash_ch}' missing from node, retrying set_channel at slot {empty_slot}")
                res = await self.connection_manager.execute(["set_channel", str(empty_slot), hash_ch])
                if not (isinstance(res, dict) and "error" in res):
                    retried = True
                    updated = False
                    for ch in node_channels:
                        if ch.get("channel_idx") == empty_slot:
                            ch["channel_name"] = hash_ch
                            updated = True
                            break
                    if not updated:
                        node_channels.append({"channel_idx": empty_slot, "channel_name": hash_ch})

        if retried:
            refreshed = await self.connection_manager.execute("channels")
            if isinstance(refreshed, list):
                node_channels = refreshed

        verified = []
        missing = []
        for hash_ch in expected_hash_channels:
            slot = find_channel_slot(hash_ch)
            if slot is not None:
                verified.append({"channel": hash_ch, "channel_idx": slot})
                if hasattr(self, 'module_manager') and self.module_manager:
                    target_norm = hash_ch.lstrip("#").lower()
                    for mod_name in self.module_manager.modules:
                        mod_chans = self.module_manager.module_channels.get(mod_name, set())
                        if any(str(c).strip().lower().lstrip("#") == target_norm for c in mod_chans):
                            mod_chans.add(slot)
                            mod_chans.add(str(slot))
            else:
                missing.append(hash_ch)

        for num_idx in expected_numeric_indices:
            found_num = any(ch and ch.get("channel_idx") == num_idx for ch in node_channels)
            if found_num:
                verified.append({"channel": str(num_idx), "channel_idx": num_idx})
            else:
                missing.append(str(num_idx))

        if getattr(self.connection_manager, 'mc', None) is not None:
            self.connection_manager.mc.channels = node_channels

        self.last_channel_sync = {
            "ok": len(missing) == 0,
            "verified": verified,
            "missing": missing,
            "added": added,
            "removed": removed,
        }
        if missing:
            logger.error(f"Startup channel verification FAILED: missing monitored channel(s) on node: {missing}")
        else:
            logger.info(f"Startup channel verification PASSED: {verified}")
        return self.last_channel_sync

# Backward-compatibility alias
MeshBot = MeshHub
