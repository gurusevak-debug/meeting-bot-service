import logging
import signal
from types import FrameType

from django.core.management.base import BaseCommand

from bots.bot_controller.bot_controller import BotController

logger = logging.getLogger(__name__)


def _raise_keyboard_interrupt(signum: int, frame: FrameType | None) -> None:
    """SIGTERM -> KeyboardInterrupt, so a terminated bot gets the same clean cleanup as
    Ctrl+C and ends with end reason `stopped` (design §2.6)."""
    logger.info("Received signal %s; stopping the bot", signum)
    raise KeyboardInterrupt


def install_sigterm_handler() -> None:
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)


class Command(BaseCommand):
    help = "Run the bot controller for an EXISTING bot id (used by the join API)."

    def add_arguments(self, parser):
        parser.add_argument("--bot-id", type=int, required=True)
        parser.add_argument("--max-seconds", type=int, default=3600)

    def handle(self, *args, **options):
        install_sigterm_handler()
        BotController(options["bot_id"], max_seconds=options["max_seconds"]).run()
