import re
from pathlib import Path


def test_admin_route_uses_the_embedded_login_instead_of_nginx_basic_auth():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()
    admin_block = re.search(r"location \^~ /admin/ \{(?P<body>.*?)\n    \}", source, re.DOTALL)

    assert admin_block, "missing /admin/ proxy route"
    assert "auth_basic" not in admin_block.group("body")
    assert "proxy_pass http://127.0.0.1:18181/;" in admin_block.group("body")


def test_every_mcp_uses_a_service_key_url_without_basic_auth_headers():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()
    key_route = re.search(
        r'location ~ "\^/\(\?<mcp_name>\[a-z\]\[a-z0-9-\]\{0,47\}\)/\(\?<mcp_access>\[A-Za-z0-9_-\]\{32\}\)/\(\?<mcp_transport>mcp\|sse\|message\)\$" \{(?P<body>.*?)\n    \}',
        source,
        re.DOTALL,
    )

    assert "location = /grok-search/mcp" not in source
    assert key_route, "missing service-key MCP route"
    assert "auth_basic" not in key_route.group("body")
    assert "proxy_set_header X-MCP-Access-Key $mcp_access;" in key_route.group("body")
    assert "proxy_pass http://127.0.0.1:18181/proxy/$mcp_name/$mcp_transport$is_args$args;" in key_route.group("body")
    assert 'location ~ "^/(?<mcp_name>[a-z][a-z0-9-]{0,47})/(?<mcp_transport>mcp|sse|message)$"' in source
    assert 'auth_basic "MCP Gateway";' in source
    assert "proxy_pass http://127.0.0.1:18181/proxy/$mcp_name/$mcp_transport$is_args$args;" in source


def test_nginx_exposes_only_mcp_and_sse_protocol_paths_for_service_key_urls():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()

    assert "(?<mcp_transport>mcp|sse|message)" in source
    assert "proxy_pass http://127.0.0.1:18181/proxy/$mcp_name/$mcp_transport$is_args$args;" in source


def test_panel_does_not_mount_the_removed_grok_gateway_header_file():
    source = Path("compose.yaml").read_text()

    assert "mcp-grok.upstream.inc" not in source


def test_panel_is_deployed_from_its_ghcr_image_and_main_publishes_it():
    compose = Path("compose.yaml").read_text()
    workflow = Path(".github/workflows/publish-image.yml").read_text()

    assert "build:" not in compose
    assert "image: ghcr.io/zj-zhangcn/mcp-panel:latest" in compose
    assert "packages: write" in workflow
    assert "ghcr.io/zj-zhangcn/mcp-panel:latest" in workflow
    assert "sha-" in workflow
