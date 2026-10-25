"""LiveKit voice bridge: lets a can_speak bot speak through the Cygnus LiveKit voice agent.

meeting audio (Chrome -> null sink meet_out_<id>) --parec--> LiveKit room "meet-<id>"
agent reply tracks --pacat--> vmic_<id> (the bot's virtual mic, see bots/live/audio_inject.py)

Modules:
  levels.py  - RMS/peak meters (numpy only)
  pulse.py   - pactl helpers, NullSink, ManagedProcesses (no Django)
  tokens.py  - LiveKit token minting (no Django)
  config.py  - BridgeConfig built from Django settings + validation
  bridge.py  - LiveKitBridge: asyncio on its own daemon thread

levels/pulse/tokens are deliberately Django-free: scripts/livekit_smoketest imports them.
Keep this __init__ free of imports so that stays possible.
"""
