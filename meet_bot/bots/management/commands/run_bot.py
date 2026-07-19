import logging

from django.core.management.base import BaseCommand

from bots.bot_controller.bot_controller import BotController

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run the bot controller for an EXISTING bot id (used by the join API)."

    def add_arguments(self, parser):
        parser.add_argument("--bot-id", type=int, required=True)
        parser.add_argument("--max-seconds", type=int, default=3600)

    def handle(self, *args, **options):
        BotController(options["bot_id"], max_seconds=options["max_seconds"]).run()