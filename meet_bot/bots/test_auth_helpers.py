"""
Shared test helper for authenticated API calls.

Any test that hits an endpoint protected by TokenAuthentication (see P4) should call
authenticate(self.client) in its setUp(), instead of repeating the same three lines everywhere.
"""

from django.contrib.auth.models import User
from rest_framework.authtoken.models import Token


def authenticate(client) -> str:
    """Create a test user + token and attach it to `client`. Returns the token key."""
    user = User.objects.create_user(username="test-client", password="x")
    token = Token.objects.create(user=user)
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return token.key
