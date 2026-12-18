"""Create a request-local Plane client for the authenticated token."""

from app.config import Settings, Token
from app.plane.client import PlaneClient


def client_for_token(settings: Settings, token: Token) -> PlaneClient:
    upstream = settings.upstream_for(token)
    return PlaneClient(
        settings,
        api_key=upstream.plane_key.get_secret_value(),
        client_label=token.name,
        upstream_label=token.upstream_name,
    )
