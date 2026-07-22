from django.urls import re_path

from .consumers import LiveViewConsumer, TalkConsumer

websocket_urlpatterns = [
    re_path(r"^ws/bots/(?P<object_id>[^/]+)/live/$", LiveViewConsumer.as_asgi()),
    re_path(r"^ws/bots/(?P<object_id>[^/]+)/talk/$", TalkConsumer.as_asgi())
]