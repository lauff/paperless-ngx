"""URLs of the Windows agent, mounted under ``/api/sources/agent/``."""

from django.urls import path
from rest_framework.routers import SimpleRouter

from sources_windows_agent.views import AgentDeviceViewSet
from sources_windows_agent.views import AgentShareViewSet
from sources_windows_agent.views import PairingCodeViewSet
from sources_windows_agent.views import PairView

router = SimpleRouter()
router.register("pairing-codes", PairingCodeViewSet, basename="agent-pairing-code")
router.register("devices", AgentDeviceViewSet, basename="agent-device")
router.register("shares", AgentShareViewSet, basename="agent-share")

urlpatterns = [
    path("pair/", PairView.as_view(), name="agent-pair"),
    *router.urls,
]
