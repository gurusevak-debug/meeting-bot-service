"""
One-time sign-in for the bot's Google account (signed-in mode).

Opens a normal Chrome window (NOT driven by Selenium: Google refuses sign-in from an
automated browser) on your own screen, using the profile in MEETBOT_CHROME_PROFILE_DIR.
Sign in to the bot's Google account there, then close the window. Every bot started
afterwards reuses that profile and joins Meet signed in.

    venv/bin/python meet_bot/manage.py meetbot_login
"""
import os
import shutil
import subprocess

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Open Chrome with the bot's profile so you can sign in to its Google account once."

    def add_arguments(self, parser):
        parser.add_argument("--profile-dir", default=os.environ.get("MEETBOT_CHROME_PROFILE_DIR", ""),
                            help="Chrome profile directory (default: env MEETBOT_CHROME_PROFILE_DIR)")

    def handle(self, *args, **options):
        profile_dir = os.path.expanduser((options["profile_dir"] or "").strip())
        if not profile_dir:
            raise CommandError("Set MEETBOT_CHROME_PROFILE_DIR in .env (or pass --profile-dir).")
        chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
        if not chrome:
            raise CommandError("google-chrome not found on PATH.")
        os.makedirs(profile_dir, exist_ok=True)
        self.stdout.write(f"Opening Chrome with profile {profile_dir}.\n"
                          "Sign in to the BOT's Google account, open https://meet.google.com once "
                          "to confirm, then close the Chrome window.")
        subprocess.run([chrome, f"--user-data-dir={profile_dir}", "--profile-directory=Default",
                        "--no-first-run", "--no-default-browser-check",
                        "https://accounts.google.com/"], check=False)
        self.stdout.write(self.style.SUCCESS("Chrome closed. Bots will now join signed in."))
