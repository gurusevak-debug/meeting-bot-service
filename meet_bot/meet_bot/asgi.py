"""
ASGI config for meet_bot project.

Routes plain HTTP to Django as usual, and websocket connections to our Channels consumers
(bots/routing.py) — this is what lets the SAME app serve both the JSON API and the live-view
/ talk-in websockets, on one domain (see task.md P6).
"""

import os

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'meet_bot.settings')

import django

django.setup()

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from django.core.asgi import get_asgi_application

from bots.routing import websocket_urlpatterns

application = ProtocolTypeRouter({
    "http": get_asgi_application(),
    "websocket": AuthMiddlewareStack(URLRouter(websocket_urlpatterns)),
})
