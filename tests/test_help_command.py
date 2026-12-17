import unittest
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock, patch
from core.bot import MeshHub
from core.module_manager import ModuleAPI


class TestHelpCommandAndMonitoredChannels(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

    def tearDown(self):
        self.loop.close()

    def _make_bot(self, help_channels=None, meshwars_enabled=False, autoresponce_enabled=False):
        with patch.object(MeshHub, 'load_and_validate_config'), \
             patch.object(MeshHub, 'setup_logging'):
            bot = MeshHub()
            core_cfg = {"rateLimiting": {"perUserRateLimitSeconds": 30.0}}
            if help_channels is not None:
                core_cfg["helpChannels"] = help_channels

            bot.config = {
                "core": core_cfg,
                "modules": {
                    "net_bot": {
                        "enabled": True,
                        "channel": "#net",
                        "day_of_week": "Tuesday",
                        "time": "19:00",
                        "duration": 2,
                        "keyword": "#checkin",
                    },
                    "weather_bot": {
                        "enabled": True,
                        "channels": {"alerts": "#wx", "weather": "#wx"},
                    },
                    "meshwars_bot": {
                        "enabled": meshwars_enabled,
                        "channel": "#meshwars",
                        "day_of_week": "Saturday",
                        "time": "18:00",
                        "duration": 6,
                        "checkin_keyword": "!checkin",
                    },
                    "autoresponce": {
                        "enabled": autoresponce_enabled,
                        "channels": ["#test"],
                    },
                    "template": {"enabled": True, "logChannel": 0},
                },
            }

            net_inst = SimpleNamespace(
                channel="#net",
                keyword="#checkin",
                day_of_week="Tuesday",
                time="19:00",
                duration=2.0,
                is_active=False,
                checkins=[],
            )
            wx_inst = SimpleNamespace(channel_names={"alerts": "#wx", "weather": "#wx"})
            modules = {
                "net_bot": net_inst,
                "weather_bot": wx_inst,
                "template": SimpleNamespace(),
            }
            mod_chans = {
                "net_bot": {"#net", 1, "1"},
                "weather_bot": {"#wx", 2, "2"},
                "template": set(),
            }
            if meshwars_enabled:
                modules["meshwars_bot"] = SimpleNamespace(
                    channel="#meshwars",
                    checkin_keyword="!checkin",
                    day_of_week="Saturday",
                    time="18:00",
                    duration=6.0,
                    is_active=True,
                    checkins=["Alice", "Bob"],
                )
                mod_chans["meshwars_bot"] = {"#meshwars", 4, "4"}
            if autoresponce_enabled:
                modules["autoresponce"] = SimpleNamespace(channels=["#test"])
                mod_chans["autoresponce"] = {"#test", 5, "5"}

            bot.module_manager.modules = modules
            bot.module_manager.module_channels = mod_chans

            bot.connection_manager.mc = MagicMock()
            bot.connection_manager.mc.self_info = {"name": "MyBot"}
            bot.connection_manager.mc.channels = [
                {"channel_idx": 0, "channel_name": "primary"},
                {"channel_idx": 1, "channel_name": "#net"},
                {"channel_idx": 2, "channel_name": "#wx"},
                {"channel_idx": 3, "channel_name": "#random"},
                {"channel_idx": 4, "channel_name": "#meshwars"},
                {"channel_idx": 5, "channel_name": "#test"},
                {"channel_idx": 6, "channel_name": "#bot"},
            ]
            bot.connection_manager.execute = AsyncMock(return_value={"ok": True})
            return bot

    def test_channel_specific_help_and_dm_summary(self):
        bot = self._make_bot(meshwars_enabled=True, autoresponce_enabled=True)

        # 1. #wx (slot 2) -> weather-only help
        handled = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Bob", "!help", "#wx")
        )
        self.assertTrue(handled)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertEqual(cmd[0], "chan")
        self.assertEqual(cmd[1], "#wx")
        self.assertIn("Wx Help:", cmd[2])
        self.assertIn("!now", cmd[2])
        self.assertIn("!wind", cmd[2])
        self.assertNotIn("#checkin", cmd[2])
        self.assertTrue(len(cmd[2].encode("utf-8")) <= 135)

        # 2. #net (slot 1) -> net-only help
        bot.connection_manager.execute.reset_mock()
        handled = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!help", 1)
        )
        self.assertTrue(handled)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertEqual(cmd[0], "chan")
        self.assertEqual(cmd[1], "1")
        self.assertIn("Net Help:", cmd[2])
        self.assertIn("#checkin", cmd[2])
        self.assertIn("!net", cmd[2])
        self.assertNotIn("wx <zip>", cmd[2].lower())
        self.assertTrue(len(cmd[2].encode("utf-8")) <= 135)

        # 3. #meshwars (slot 4) -> meshwars-only help
        bot.connection_manager.execute.reset_mock()
        handled = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Dave", "!help", 4)
        )
        self.assertTrue(handled)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertIn("MeshWars Help:", cmd[2])
        self.assertIn("!meshwars", cmd[2])
        self.assertTrue(len(cmd[2].encode("utf-8")) <= 135)

        # 4. #test (slot 5) -> autoresponce-only help
        bot.connection_manager.execute.reset_mock()
        handled = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Eve", "!help", 5)
        )
        self.assertTrue(handled)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertIn("Test Help:", cmd[2])
        self.assertTrue(len(cmd[2].encode("utf-8")) <= 135)

        # 5. Direct message (channel=None) -> full bot summary
        bot.connection_manager.execute.reset_mock()
        handled = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Carol", "!help", None)
        )
        self.assertTrue(handled)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertEqual(cmd[0], "msg")
        self.assertEqual(cmd[1], "Carol")
        self.assertIn("MeshHub Bot:", cmd[2])
        self.assertIn("#checkin (Net)", cmd[2])
        self.assertIn("wx <zip> (Wx)", cmd[2])
        self.assertTrue(len(cmd[2].encode("utf-8")) <= 135)

    def test_net_and_meshwars_status_commands(self):
        bot = self._make_bot(meshwars_enabled=True)

        # 1. !net when inactive on monitored channel #net
        handled = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!net", 1)
        )
        self.assertTrue(handled)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertEqual(cmd[0], "chan")
        self.assertEqual(cmd[1], "1")
        self.assertIn("Net (#net): Inactive.", cmd[2])
        self.assertIn("Tuesday 19:00 (2h)", cmd[2])
        self.assertTrue(len(cmd[2].encode("utf-8")) <= 135)

        # 2. !meshwars when active on monitored channel #meshwars
        bot.connection_manager.execute.reset_mock()
        handled = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Bob", "!meshwars", 4)
        )
        self.assertTrue(handled)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertIn("MeshWars (#meshwars): ACTIVE! 2 checked in.", cmd[2])
        self.assertTrue(len(cmd[2].encode("utf-8")) <= 135)

        # 3. !net ignored on Public channel 0 and unmonitored #random
        bot.connection_manager.execute.reset_mock()
        self.assertFalse(
            self.loop.run_until_complete(
                bot.command_dispatcher.handle_message("Carol", "!net", 0)
            )
        )
        self.assertFalse(
            self.loop.run_until_complete(
                bot.command_dispatcher.handle_message("Carol", "!meshwars", "#random")
            )
        )
        bot.connection_manager.execute.assert_not_called()

        # 4. Rate limit on !net
        self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!net", 1)
        )
        bot.connection_manager.execute.assert_not_called()

    def test_help_channels_config_override(self):
        bot = self._make_bot(help_channels=["#bot"])

        self.assertIn("#bot", bot.get_monitored_channels())
        self.assertTrue(bot.is_help_channel("#bot"))
        self.assertTrue(bot.is_help_channel(6))
        self.assertFalse(bot.is_help_channel("#wx"))
        self.assertFalse(bot.is_help_channel(0))

        # !help on #wx is ignored when helpChannels is restricted to #bot
        handled_wx = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!help", "#wx")
        )
        self.assertFalse(handled_wx)
        bot.connection_manager.execute.assert_not_called()

        # !help on #bot succeeds with full summary
        handled_bot = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!help", "#bot")
        )
        self.assertTrue(handled_bot)
        cmd = bot.connection_manager.execute.call_args[0][0]
        self.assertEqual(cmd[0], "chan")
        self.assertEqual(cmd[1], "#bot")
        self.assertIn("MeshHub Bot:", cmd[2])

        # !help via DM still works
        bot.connection_manager.execute.reset_mock()
        handled_dm = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Bob", "!help", None)
        )
        self.assertTrue(handled_dm)

    def test_help_ignored_on_public_and_unmonitored_channels(self):
        bot = self._make_bot()

        # Public channel 0 (even with template.logChannel: 0)
        handled_pub = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!help", 0)
        )
        self.assertFalse(handled_pub)

        # Unmonitored slot 3 (#random) and unmonitored name "#random"
        handled_idx = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Bob", "!help", 3)
        )
        self.assertFalse(handled_idx)

        handled_name = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Carol", "!help", "#random")
        )
        self.assertFalse(handled_name)

        bot.connection_manager.execute.assert_not_called()

    def test_help_ignores_self_and_rate_limits(self):
        bot = self._make_bot()

        # Self-loop guard
        handled_self = self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("MyBot", "!help", 1)
        )
        self.assertFalse(handled_self)
        bot.connection_manager.execute.assert_not_called()

        # Per-user cooldown
        self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!help", 1)
        )
        self.loop.run_until_complete(
            bot.command_dispatcher.handle_message("Alice", "!help", 1)
        )
        self.assertEqual(bot.connection_manager.execute.call_count, 1)

    def test_matches_channel_fails_closed_when_cache_populated(self):
        bot = self._make_bot()
        api = ModuleAPI("weather_bot", bot)
        api.request_channel = AsyncMock(return_value=2)

        # Channel 0 is Public, target is #wx (slot 2) -> must return False without calling request_channel
        matched_pub = self.loop.run_until_complete(api.matches_channel(0, "#wx"))
        self.assertFalse(matched_pub)
        api.request_channel.assert_not_called()

        # Channel 2 is #wx -> must return True
        matched_wx = self.loop.run_until_complete(api.matches_channel(2, "#wx"))
        self.assertTrue(matched_wx)
        api.request_channel.assert_not_called()


if __name__ == "__main__":
    unittest.main()
