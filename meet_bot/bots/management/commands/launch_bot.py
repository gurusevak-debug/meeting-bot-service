import logging
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from bots.bot_controller.bot_controller import (
    BotController,
    SpeakingBotConflict,
    elect_and_create_bot,
)
from bots.livekit_bridge.config import voice_config_problems

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Launch a bot that joins a Google Meet and records its transcript."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--url", required=True, help="Google Meet URL")
        parser.add_argument("--name", default="Meet Bot", help="Bot display name")
        parser.add_argument("--max-seconds", type=int, default=3600,
                            help="Safety limit on how long the bot stays in the meeting")
        parser.add_argument("--can-speak", action="store_true",
                            help="Speak through the Cygnus LiveKit agent (needs voice config)")

    def handle(self, *args: Any, **options: Any) -> None:
        can_speak: bool = options["can_speak"]
        if can_speak:
            self._check_voice_config()
        try:
            bot = elect_and_create_bot(options["url"], options["name"], can_speak=can_speak)
        except SpeakingBotConflict as exc:
            # Rejected before any row or Chrome exists (Req 3.4).
            raise CommandError(
                f"Meeting already has a live speaking bot: {exc.existing_object_id}"
            ) from exc
        self.stdout.write(
            f"Created {bot.role} bot {bot.object_id} for meeting {bot.meeting.object_id}"
        )
        BotController(bot.id, max_seconds=options["max_seconds"]).run()
        self.stdout.write(
            f"Bot {bot.object_id} finished. Transcript: "
            f"/api/meetings/{bot.meeting.object_id}/transcript/"
        )

    def _check_voice_config(self) -> None:
        """Refuse a speaking bot with bad voice config before creating anything (Req 4.6, 8.7).

        Problem lines name the setting and reason only, never the value.
        """
        problems = voice_config_problems()
        if not problems:
            return
        lines = [f"{p.setting}: {p.reason}" for p in problems]
        logger.error("Voice config invalid, refusing --can-speak: %s", "; ".join(lines))
        raise CommandError("Voice config invalid:\n" + "\n".join(lines))
