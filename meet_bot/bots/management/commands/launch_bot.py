import argparse
import logging
from typing import Any

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError, CommandParser

from bots.bot_controller.bot_controller import BotController
from bots.livekit_bridge.config import voice_config_problems
from bots.services.join import JoinRequest, SpeakingBotConflict, join_meeting

logger = logging.getLogger(__name__)


def _code_list(value: str) -> tuple[str, ...]:
    """'en, HI' -> ('en', 'hi'): comma-separated ISO 639-1 codes."""
    return tuple(dict.fromkeys(code.strip().lower() for code in value.split(",") if code.strip()))


class Command(BaseCommand):
    help = "Launch a bot that joins a Google Meet and records its transcript."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--url", required=True, help="Google Meet URL")
        parser.add_argument("--name", default="Meet Bot", help="Bot display name")
        parser.add_argument("--max-seconds", type=int, default=3600,
                            help="Safety limit on how long the bot stays in the meeting")
        parser.add_argument("--can-speak", action="store_true",
                            help="Speak through the Cygnus LiveKit agent (needs voice config)")
        # Occurrence options (post-meeting-llm-transcript Req 17.1).
        parser.add_argument("--title", default="", help="Occurrence title (max 200 chars)")
        parser.add_argument("--post-process", action=argparse.BooleanOptionalAction,
                            default=None,
                            help="Make a final transcript after the meeting "
                                 "(default: TRANSCRIPT_ENABLED)")
        parser.add_argument("--translate-to", type=_code_list, default=(),
                            help="Comma-separated languages to translate the transcript into")
        parser.add_argument("--language-hints", type=_code_list, default=(),
                            help="Comma-separated languages spoken in the meeting")
        parser.add_argument("--callback-url", default="",
                            help="URL to call when the final transcript is ready")

    def handle(self, *args: Any, **options: Any) -> None:
        can_speak: bool = options["can_speak"]
        if len(options["title"]) > 200:
            raise CommandError("--title: at most 200 characters")
        if can_speak:
            self._check_voice_config()
        request = JoinRequest(
            meeting_url=options["url"], name=options["name"],
            max_seconds=options["max_seconds"], can_speak=can_speak, title=options["title"],
            post_process=options["post_process"], translate_to=options["translate_to"],
            language_hints=options["language_hints"], callback_url=options["callback_url"],
        )
        try:
            result = join_meeting(request)
        except SpeakingBotConflict as exc:
            # Rejected before any row or Chrome exists (Req 3.4).
            raise CommandError(
                f"Meeting already has a live speaking bot: {exc.existing_object_id}"
            ) from exc
        except ValidationError as exc:
            details = ([f"{field}: {' '.join(msgs)}" for field, msgs in exc.message_dict.items()]
                       if hasattr(exc, "error_dict") else exc.messages)
            raise CommandError("; ".join(details)) from exc
        bot, meeting = result.bot, result.meeting
        self.stdout.write(
            f"Created {bot.role} bot {bot.object_id} for meeting {meeting.object_id} "
            f"({result.outcome}, #{meeting.occurrence_index} on {meeting.occurrence_date})"
        )
        for warning in result.warnings:
            self.stderr.write(f"Warning: {warning}")
        # join_meeting has committed, so the controller (and its threads) see the rows.
        BotController(bot.id, max_seconds=options["max_seconds"]).run()
        self.stdout.write(
            f"Bot {bot.object_id} finished. Transcript: "
            f"/api/meetings/{meeting.object_id}/transcript/"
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
