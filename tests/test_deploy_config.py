import re
from pathlib import Path


def test_admin_route_uses_the_embedded_login_instead_of_nginx_basic_auth():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()
    admin_block = re.search(r"location \^~ /admin/ \{(?P<body>.*?)\n    \}", source, re.DOTALL)

    assert admin_block, "missing /admin/ proxy route"
    assert "auth_basic" not in admin_block.group("body")
    assert "proxy_pass http://127.0.0.1:18181/;" in admin_block.group("body")


def test_grok_mcp_route_uses_the_panel_proxy_instead_of_a_separate_host_port():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()
    grok_block = re.search(r"location = /grok-search/mcp \{(?P<body>.*?)\n    \}", source, re.DOTALL)

    assert grok_block, "missing Grok MCP route"
    assert "proxy_pass http://127.0.0.1:18181/proxy/grok-search/mcp;" in grok_block.group("body")
    assert ":18180" not in grok_block.group("body")


def test_panel_mounts_grok_gateway_headers_read_only_for_builtin_verification():
    source = Path("compose.yaml").read_text()

    assert "/root/nginx/conf.d/mcp-grok.upstream.inc:/etc/mcp-panel/grok-upstream.conf:ro" in source
