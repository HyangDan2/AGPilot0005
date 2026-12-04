"""Direct BYOK through CDXPilot0007 using the same AGCore wire and streaming port.

The local adapter owns provider configuration in memory. AGCore holds only its
independent development access token, and never receives the upstream API key.
"""
from urllib.parse import urlsplit
from app.gateway.client import AIGatewayClient


class ProviderAdapterClient(AIGatewayClient):
    def __init__(self, base_url, token):
        parsed=urlsplit(base_url)
        if parsed.scheme!='http' or parsed.hostname not in ('127.0.0.1','localhost','::1') or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('','/'):
            raise ValueError('provider_adapter_must_use_loopback')
        if not token:
            raise ValueError('provider_adapter_token_required')
        super().__init__(base_url=base_url,socket_path='__no_provider_adapter_socket__',token=token,route='provider-adapter')

    def _get_transport(self):
        return None
