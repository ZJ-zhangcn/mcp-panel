import re
from pathlib import Path


def test_admin_route_uses_the_embedded_login_instead_of_nginx_basic_auth():
    source = Path("deploy/mcp.942645.xyz.conf").read_text()
    admin_block = re.search(r"location \^~ /admin/ \{(?P<body>.*?)\n    \}", source, re.DOTALL)

    assert admin_block, "missing /admin/ proxy route"
    assert "auth_basic" not in admin_block.group("body")
    assert "proxy_pass http://127.0.0.1:18181/;" in admin_block.group("body")
