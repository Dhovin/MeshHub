import re
import logging

logger = logging.getLogger("CommandDispatcher")
MAX_LORA_MSG_LEN = 135


def clamp_lora_message(text: str, max_len: int = MAX_LORA_MSG_LEN) -> str:
    """Clamps any message to at most max_len characters/bytes."""
    if len(text.encode("utf-8")) <= max_len:
        return text
    # Safely truncate
    truncated = text[:max_len - 3] + "..."
    while len(truncated.encode("utf-8")) > max_len and len(truncated) > 3:
        truncated = truncated[:-4] + "..."
    return truncated


class CommandDispatcher:
    def __init__(self, bot):
        self.bot = bot

    def _is_module_enabled(self, module_name: str) -> bool:
        mm = getattr(self.bot, "module_manager", None)
        if not mm:
            return False
        if hasattr(mm, "is_enabled") and callable(mm.is_enabled):
            return bool(mm.is_enabled(module_name))
        return module_name in getattr(mm, "modules", {})

    def _get_module_instance_and_cfg(self, module_name: str):
        mm = getattr(self.bot, "module_manager", None)
        modules = getattr(mm, "modules", None) if mm else None
        inst = modules.get(module_name) if isinstance(modules, dict) else None
        cfg_all = getattr(self.bot, "config", None)
        mod_cfg = {}
        if isinstance(cfg_all, dict):
            mod_cfg = cfg_all.get("modules", {}).get(module_name, {}) or {}
        return inst, mod_cfg

    def _feature_label(self, module_name: str):
        if module_name == "net_bot":
            return "#checkin (Net)"
        if module_name == "meshwars_bot":
            return "!checkin (MeshWars)"
        if module_name == "weather_bot":
            return "wx <zip> (Wx)"
        if module_name == "autoresponce":
            return "test (Auto-reply)"
        return None

    def build_help_message(self, channel=None) -> str:
        """Constructs a single concise help message (channel-specific when on a module channel) <= 135 bytes."""
        if channel is not None and channel != "dm" and hasattr(self.bot, "get_modules_for_channel"):
            matched = self.bot.get_modules_for_channel(channel)
            if isinstance(matched, list) and len(matched) > 0:
                enabled_matched = [m for m in matched if self._is_module_enabled(m)]
                if len(enabled_matched) == 1:
                    mod = enabled_matched[0]
                    inst, mod_cfg = self._get_module_instance_and_cfg(mod)
                    if mod == "weather_bot":
                        return clamp_lora_message(
                            "Wx Help: <ZIP> or wx <ZIP> (3-day), !now [ZIP], !wind [ZIP], DM: subscribe <ZIP>/unsub.",
                            MAX_LORA_MSG_LEN,
                        )
                    if mod == "net_bot":
                        kw = getattr(inst, "keyword", None) if inst is not None else None
                        if not kw:
                            kw = mod_cfg.get("keyword", "#checkin")
                        return clamp_lora_message(
                            f"Net Help: {kw} (check in during net), !net (status/schedule), !help.",
                            MAX_LORA_MSG_LEN,
                        )
                    if mod == "meshwars_bot":
                        kw = getattr(inst, "checkin_keyword", None) if inst is not None else None
                        if not kw:
                            kw = mod_cfg.get("checkin_keyword", "!checkin")
                        return clamp_lora_message(
                            f"MeshWars Help: {kw} (check in during net), !meshwars (status/schedule), !help.",
                            MAX_LORA_MSG_LEN,
                        )
                    if mod == "autoresponce":
                        return clamp_lora_message(
                            "Test Help: send 'test' for ACK/path reply, !help.",
                            MAX_LORA_MSG_LEN,
                        )
                elif len(enabled_matched) > 1:
                    features = [lbl for m in enabled_matched if (lbl := self._feature_label(m))]
                    if features:
                        return clamp_lora_message(
                            f"MeshHub Bot: {', '.join(features)}. !help for cmds.",
                            MAX_LORA_MSG_LEN,
                        )

        features = []
        for mod_name in ("net_bot", "meshwars_bot", "weather_bot", "autoresponce"):
            if self._is_module_enabled(mod_name):
                lbl = self._feature_label(mod_name)
                if lbl:
                    features.append(lbl)

        if not features:
            features = ["!help (cmds)", "Bot active"]

        body = ", ".join(features)
        msg = f"MeshHub Bot: {body}. !help for cmds."
        return clamp_lora_message(msg, MAX_LORA_MSG_LEN)

    def build_net_status(self, module_name: str) -> str:
        """Build a concise single-frame status/schedule message for net_bot or meshwars_bot."""
        inst, mod_cfg = self._get_module_instance_and_cfg(module_name)

        if module_name == "net_bot":
            label = "Net"
            default_ch = "#net"
            default_kw = "#checkin"
            default_dow = "Tuesday"
            default_time = "19:00"
            default_dur = 2.0
            kw_attr = "keyword"
        else:
            label = "MeshWars"
            default_ch = "#meshwars"
            default_kw = "!checkin"
            default_dow = "Saturday"
            default_time = "18:00"
            default_dur = 6.0
            kw_attr = "checkin_keyword"

        ch = (getattr(inst, "channel", None) if inst is not None else None) or mod_cfg.get("channel", default_ch)
        kw = (getattr(inst, kw_attr, None) if inst is not None else None) or mod_cfg.get(kw_attr, default_kw)
        dow = (getattr(inst, "day_of_week", None) if inst is not None else None) or mod_cfg.get("day_of_week", default_dow)
        t = (getattr(inst, "time", None) if inst is not None else None) or mod_cfg.get("time", default_time)
        dur = getattr(inst, "duration", None) if inst is not None else None
        if dur is None:
            dur = mod_cfg.get("duration", mod_cfg.get("duration_hours", default_dur))

        try:
            dur_f = float(dur)
            dur_str = str(int(dur_f)) if dur_f.is_integer() else f"{dur_f:g}"
        except (ValueError, TypeError):
            dur_str = str(dur)

        is_active = bool(getattr(inst, "is_active", False)) if inst is not None else False
        checkins = getattr(inst, "checkins", []) if inst is not None else []
        count = len(checkins) if isinstance(checkins, (list, set, tuple)) else 0

        if is_active:
            msg = f"{label} ({ch}): ACTIVE! {count} checked in. Send {kw} to join."
        else:
            msg = f"{label} ({ch}): Inactive. Next: {dow} {t} ({dur_str}h). Keyword: {kw}."
        return clamp_lora_message(msg, MAX_LORA_MSG_LEN)

    async def handle_message(self, sender: str, text: str, channel, packet_meta: dict = None) -> bool:
        """
        Inspects message for recognized bot commands (e.g. !help, !net, !meshwars).
        Returns True if handled, False otherwise.
        """
        if not text or not sender:
            return False

        if hasattr(self.bot, "is_self") and callable(self.bot.is_self) and self.bot.is_self(sender) is True:
            return False

        clean = re.sub(r'^[A-Za-z0-9_.-]+:\s+', '', text).strip()
        cmd = clean.split()[0].lower() if clean else ""

        if cmd == "!help":
            if channel is not None and channel != "dm":
                if hasattr(self.bot, "is_monitored_channel") and not self.bot.is_monitored_channel(channel):
                    logger.debug(f"Ignoring !help from '{sender}' on unmonitored channel '{channel}'.")
                    return False
                if hasattr(self.bot, "is_help_channel") and self.bot.is_help_channel(channel) is False:
                    logger.debug(f"Ignoring !help from '{sender}' on non-help channel '{channel}'.")
                    return False

            # Airtime protection: per-user cooldown check
            if hasattr(self.bot, "can_send_user") and not self.bot.can_send_user(sender):
                logger.info(f"Rate-limited !help query from '{sender}'.")
                return True

            if hasattr(self.bot, "record_user_send"):
                self.bot.record_user_send(sender)

            help_msg = self.build_help_message(channel=channel)
            logger.info(f"Sending !help reply to '{sender}' (len={len(help_msg)}): {help_msg}")
            await self.bot.send_reply(sender=sender, channel=channel, text=help_msg)
            return True

        if cmd in ("!net", "!meshwars"):
            target_mod = "net_bot" if cmd == "!net" else "meshwars_bot"
            if not self._is_module_enabled(target_mod):
                return False

            if channel is not None and channel != "dm":
                if hasattr(self.bot, "is_monitored_channel") and not self.bot.is_monitored_channel(channel):
                    logger.debug(f"Ignoring {cmd} from '{sender}' on unmonitored channel '{channel}'.")
                    return False

            if hasattr(self.bot, "can_send_user") and not self.bot.can_send_user(sender):
                logger.info(f"Rate-limited {cmd} query from '{sender}'.")
                return True

            if hasattr(self.bot, "record_user_send"):
                self.bot.record_user_send(sender)

            status_msg = self.build_net_status(target_mod)
            logger.info(f"Sending {cmd} status reply to '{sender}' (len={len(status_msg)}): {status_msg}")
            await self.bot.send_reply(sender=sender, channel=channel, text=status_msg)
            return True

        return False
