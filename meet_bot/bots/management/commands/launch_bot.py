import logging

from django.core.management.base import BaseCommand

from bots.bot_controller.bot_controller import BotController, elect_and_create_bot

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Launch a bot that joins a Google Meet and records its transcript."

    def add_arguments(self, parser):
        parser.add_argument("--url", required=True, help="Google Meet URL")
        parser.add_argument("--name", default="Meet Bot", help="Bot display name")
        parser.add_argument("--max-seconds", type=int, default=3600,
                            help="Safety limit on how long the bot stays in the meeting")

    def handle(self, *args, **options):
        bot = elect_and_create_bot(options["url"], options["name"])
        self.stdout.write(
            f"Created {bot.role} bot {bot.object_id} for meeting {bot.meeting.object_id}"
        )
        BotController(bot.id, max_seconds=options["max_seconds"]).run()
        self.stdout.write(
            f"Bot {bot.object_id} finished. Transcript: "
            f"/api/meetings/{bot.meeting.object_id}/transcript/"
        )