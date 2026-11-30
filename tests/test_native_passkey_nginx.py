"""用实际 Nginx 验证官方 RP 元数据不会进入官网回退或暴露相邻配置。"""

import http.client
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time

import pytest

from test_admin_nginx import free_port


@pytest.fixture
def associations(tmp_path):
    """启动仅监听回环的代理，复用仓库精确路由并隔离全部静态文件。"""
    nginx = shutil.which("nginx")
    if not nginx:
        pytest.skip("本机未安装 Nginx")
    source = (Path(__file__).parents[1] / "docker/nginx.conf").read_text()
    blocks = re.findall(r"\t\tlocation = /\.well-known/(?:apple-app-site-association|assetlinks\.json|applinking\.json) \{.*?\n\t\t\}", source, re.S)
    assert len(blocks) == 3
    root = tmp_path / "metadata"
    directory = root / ".well-known"
    directory.mkdir(parents=True)
    routes = "\n".join(block.replace("/home/www/passkeys", str(root)) for block in blocks)
    port = free_port()
    config = tmp_path / "nginx.conf"
    config.write_text(f"""
        daemon off;
        master_process off;
        pid {tmp_path}/nginx.pid;
        error_log stderr;
        events {{ worker_connections 32; }}
        http {{
            access_log off;
            client_body_temp_path {tmp_path}/body;
            proxy_temp_path {tmp_path}/proxy;
            default_type text/html;
            server {{
                listen 127.0.0.1:{port};
                auth_basic "synthetic-private-website";
                auth_basic_user_file {tmp_path}/unused-password-file;
                {routes}
                location / {{ return 200 'website-fallback'; }}
                location ~* \\.(json|js|css)$ {{ return 200 'wrong-static-handler'; }}
            }}
        }}
    """)
    result = subprocess.run([nginx, "-t", "-p", str(tmp_path), "-c", str(config)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    process = subprocess.Popen([nginx, "-p", str(tmp_path), "-c", str(config)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _attempt in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("隔离 Nginx 未启动")
        yield port, directory
    finally:
        process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)


def request(port, path, method="GET"):
    """不带任何账号或网关凭据读取公开关联路径，并完整消费响应。"""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


@pytest.mark.parametrize("filename,payload", [
    ("apple-app-site-association", {"webcredentials": {"apps": ["ABCDE12345.org.example.synthetic"]}}),
    ("assetlinks.json", [{"relation": ["delegate_permission/common.get_login_creds"], "target": {"namespace": "android_app", "package_name": "org.example.synthetic", "sha256_cert_fingerprints": [":".join(["00"] * 32)]}}]),
    ("applinking.json", {"applinking": {"apps": [{"appIdentifier": "synthetic-app"}]}}),
])
def test_real_nginx_serves_public_association_json_and_missing_is_404(associations, filename, payload):
    """三种原样路径均公开返回 JSON，缺失前后均 404，HEAD 可用且不继承 Basic Auth。"""
    port, directory = associations
    path = "/.well-known/" + filename
    status, headers, body = request(port, path)
    assert status == 404 and b"website-fallback" not in body
    assert "Cache-Control" not in headers
    target = directory / filename
    target.write_text(json.dumps(payload))
    status, headers, body = request(port, path)
    assert status == 200 and json.loads(body) == payload
    assert headers["Content-Type"] == "application/json"
    assert headers["Cache-Control"] == "public, max-age=300"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "Location" not in headers and "Set-Cookie" not in headers
    status, headers, body = request(port, path, "HEAD")
    assert status == 200 and body == b""
    assert headers["Content-Type"] == "application/json"
    assert request(port, path, "POST")[0] == 405
    target.unlink()
    assert request(port, path)[0] == 404


def test_association_routes_do_not_publish_adjacent_backend_configuration(associations):
    """专用目录仅为三个精确文件服务，相邻配置不能通过官网的泛路径读取。"""
    port, directory = associations
    marker = "synthetic-backend-settings-not-public"
    (directory / "native-passkey-backend.env").write_text(marker)
    assert marker.encode() not in request(port, "/.well-known/native-passkey-backend.env")[2]
    assert request(port, "/")[2] == b"website-fallback"
