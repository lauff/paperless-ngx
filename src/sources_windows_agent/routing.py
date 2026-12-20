"""WebSocket routes of the Windows agent (added to ``paperless.urls``)."""

from django.urls import path

from sources_windows_agent.consumer import AgentConsumer

websocket_urlpatterns = [
    path("ws/sources/agent/", AgentConsumer.as_asgi()),
]
