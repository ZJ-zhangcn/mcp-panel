import re
from pathlib import Path


def test_admin_route_uses_the_embedded_login_instead_of_nginx_basic_auth():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()
    admin_block = re.search(r"location \^~ /admin/ \{(?P<body>.*?)\n    \}", source, re.DOTALL)

    assert admin_block, "missing /admin/ proxy route"
    assert "auth_basic" not in admin_block.group("body")
    assert "proxy_pass http://127.0.0.1:18181/;" in admin_block.group("body")


def test_grok_name_uses_the_same_generic_mcp_proxy_route_as_every_service():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()

    assert "location = /grok-search/mcp" not in source
    assert 'location ~ "^/(?<mcp_name>[a-z][a-z0-9-]{0,47})/mcp$"' in source
    assert "proxy_pass http://127.0.0.1:18181/proxy/$mcp_name/mcp$is_args$args;" in source


def test_panel_does_not_mount_the_removed_grok_gateway_header_file():
    source = Path("compose.yaml").read_text()

    assert "mcp-grok.upstream.inc" not in source
