"""
ASGI entry point for school project.
Supports HTTP + WebSocket via Daphne.
"""
import os

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import AllowedHostsOriginValidator
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "school.settings")

django_asgi_app = get_asgi_application()

from students.routing import websocket_urlpatterns

application = ProtocolTypeRouter({
    "http": django_asgi_app,
    # Origin validation first: without it any site on the internet can open a
    # WebSocket to this host from a victim's browser (cross-site WebSocket
    # hijacking) and listen to progress events. AllowedHostsOriginValidator
    # checks the Origin header against ALLOWED_HOSTS, which in development is
    # '*' and therefore never gets in the way.
    "websocket": AllowedHostsOriginValidator(
        AuthMiddlewareStack(
            URLRouter(websocket_urlpatterns)
        )
    ),
})
