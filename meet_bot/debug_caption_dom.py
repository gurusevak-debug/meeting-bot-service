"""One-off debug script for G1: dumps the real caption region's HTML so we can
fix CAPTION_ROW_SELECTOR / CAPTION_SPEAKER_SELECTOR / CAPTION_TEXT_SELECTOR.
Run manually, join a real meeting, have two people speak, then check the output file.
"""
import sys
import time

sys.path.insert(0, "meet_bot")
import django
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "meet_bot.settings")
django.setup()

from bots.google_meet.google_meet_adapter import GoogleMeetAdapter, CAPTION_REGION_SELECTOR

MEETING_URL = "https://meet.google.com/iga-jyad-ffq"

adapter = GoogleMeetAdapter(MEETING_URL, "DOM Debug Bot")
adapter.start()
adapter.join()
adapter.enable_captions()

print("Bot joined. Have people speak now. Dumping caption HTML every 5s for 60s...")
for i in range(12):
    time.sleep(5)
    region = adapter._find(CAPTION_REGION_SELECTOR)
    if region is None:
        print(f"[{i}] no caption region found yet")
        continue
    html = region.get_attribute("outerHTML")
    with open(f"/tmp/caption_dump_{i}.html", "w") as f:
        f.write(html)
    print(f"[{i}] dumped {len(html)} chars to /tmp/caption_dump_{i}.html")

input("Press Enter to close the bot...")
adapter.leave()