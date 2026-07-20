"""
Signed, expiring access tokens for the live-view and talk-in URLs.

Why: these URLs are meant to be shared (pasted into a browser), so we can't put a login
form in front of them. Instead we sign a token that says "this bot, until this time" using
Django's cryptographic signing (backed by SECRET_KEY). Anyone can SEE the token, but nobody
can FORGE one or edit the expiry without invalidating the signature.
"""

from django.core import signing

# A "salt" scopes this signer to one purpose, so a token made for live-view can't be reused
_SIGNER_SALT = "bots.live_talk_access"

DEFAULT_MAX_AGE_SECONDS = 60 * 60      # signed url will be present for 1 hour

def make_access_token(bot_object_id: str) -> str:
    """Create a signed token that proves 'this link was issued for this bot, recently'."""
    return signing.dumps({"bot": bot_object_id}, salt=_SIGNER_SALT)

def verify_access_token(token: str, bot_object_id: str, max_age: int = DEFAULT_MAX_AGE_SECONDS) -> bool:
    """
    Return True only if `token` is a genuine, unexpired token for THIS bot.

    Three ways this can fail, all returning False (never raise on bad input):
      - the signature doesn't match (tampered or made with a different SECRET_KEY)
      - the token is older than `max_age` seconds (expired)
      - the token was issued for a DIFFERENT bot id
    """
    try:
        data = signing.loads(token, salt=_SIGNER_SALT, max_age=max_age)
    except signing.BadSignature:
        return False
    
    return data.get("bot") == bot_object_id