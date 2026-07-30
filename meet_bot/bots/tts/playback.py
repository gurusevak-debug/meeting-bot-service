import subprocess
from bots.live.audio_inject import AudioInjector


def play_wav_into_meeting(audio_injector: AudioInjector, wav_bytes: bytes) -> None:
    """Play WAV bytes into the meeting via the bot's EXISTING talk-in sink.

    Reuses the null-sink AudioInjector already created (self.sink_name) — the same sink
    manual talk-in plays into and Chrome captures. `paplay` auto-detects the WAV format.
    """
    subprocess.run(
        ["paplay", f"--device={audio_injector.sink_name}"],
        input=wav_bytes,
        check=True,
    )