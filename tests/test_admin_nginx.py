"""通过实际 Nginx 验证管理、推送路径及资源不落入官网回退或缓存。"""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time

import pytest


def free_port() -> int:
    """从操作系统取得一个用于隔离代理验证的空闲本机端口。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class EchoBackend(BaseHTTPRequestHandler):
    """回显原始路径与测试请求头，验证私有入口的代理和防缓存边界。"""

    def do_GET(self):
        """模拟成功或鉴权拒绝响应，并回显代理收到的认证与来源信息。"""
        self.send_response(401 if self.path.endswith("/unauthorized") else 200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Cache-Control", "public, max-age=900")
        self.send_header("X-Echo-Authorization", self.headers.get("Authorization", ""))
        self.send_header("X-Echo-Forwarded-For", self.headers.get("X-Forwarded-For", ""))
        self.send_header("X-Echo-Real-IP", self.headers.get("X-Real-IP", ""))
        self.end_headers()
        self.wfile.write(self.path.encode())

    def log_message(self, *_):
        """测试中不输出每个代理请求的访问日志。"""


@pytest.mark.parametrize("prefix", ["admin", "push", "knowledge", "recognize/mapping"])
def test_real_nginx_preserves_private_routes(tmp_path, prefix):
    """使用仓库原样 location，实测私有路径、静态资源、认证头和错误防缓存。"""
    nginx = shutil.which("nginx")
    if not nginx:
        pytest.skip("本机未安装 Nginx")
    source = (Path(__file__).parents[1] / "docker/nginx.conf").read_text()
    route_pattern = (
        r"\t\tlocation (?:= /knowledge|\^~ /knowledge/(?!v1/agent/)) \{.*?\n\t\t\}"
        if prefix == "knowledge" else
        rf"\t\tlocation (?:= /{prefix}|\^~ /{prefix}/) \{{.*?\n\t\t\}}"
    )
    blocks = re.findall(route_pattern, source, re.S)
    if prefix == "knowledge":
        agent_block = re.findall(r"\t\tlocation \^~ /knowledge/v1/agent/ \{.*?\n\t\t\}", source, re.S)
        assert len(agent_block) == 1 and 'proxy_set_header Authorization "";' in agent_block[0]
        blocks.extend(agent_block)
    assert len(blocks) == (1 if prefix == "recognize/mapping" else 3 if prefix == "knowledge" else 2)
    if prefix == "recognize/mapping":
        assert "proxy_connect_timeout 1s;" in blocks[0]
        assert "proxy_read_timeout 2s;" in blocks[0]
    backend = ThreadingHTTPServer(("127.0.0.1", 0), EchoBackend)
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    port = free_port()
    config = tmp_path / "nginx.conf"
    realip = tmp_path / "cloudflare-realip.conf"
    realip.write_text((Path(__file__).parents[1] / "docker/cloudflare-realip.conf").read_text())
    blocks = [block.replace('/etc/nginx/cloudflare-realip.conf', str(realip)) for block in blocks]
    config.write_text(f'''
        daemon off;
        master_process off;
        pid {tmp_path}/nginx.pid;
        error_log stderr;
        events {{ worker_connections 32; }}
        http {{
            access_log off;
            client_body_temp_path {tmp_path}/body;
            proxy_temp_path {tmp_path}/proxy;
            upstream moviepilot_server {{ server 127.0.0.1:{backend.server_port}; }}
            server {{
                listen 127.0.0.1:{port};
                {''.join(blocks)}
                location / {{ return 200 'website'; }}
                location ~* \\.(js|css|png)$ {{ return 200 'wrong-static-cache'; }}
            }}
        }}
    ''')
    validation = subprocess.run([nginx, "-t", "-p", str(tmp_path), "-c", str(config)], capture_output=True, text=True)
    assert validation.returncode == 0, validation.stderr
    process = subprocess.Popen([nginx, "-p", str(tmp_path), "-c", str(config)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for attempt in range(50):
            try:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                connection.request("GET", "/")
                response = connection.getresponse()
                assert response.read() == b"website"
                connection.close()
                break
            except (ConnectionRefusedError, OSError):
                time.sleep(0.05)
        else:
            pytest.fail("隔离 Nginx 未启动")
        suffixes = ("?check=1", "?case=/unauthorized") if prefix == "recognize/mapping" else (
            "/", "/users", "/api/auth/me?check=1", "/assets/main.js", "/logo.png", "/app/worker.js",
            "/v1/agent/search", "/unauthorized",
        )
        for suffix in suffixes:
            path = f"/{prefix}{suffix}"
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            connection.request("GET", path, headers={
                "Authorization": "Bearer test-private-credential", "X-Forwarded-For": "198.51.100.23",
            })
            response = connection.getresponse()
            assert response.status == (401 if suffix.endswith("/unauthorized") else 200)
            assert response.read().decode() == path
            assert response.getheader("Cache-Control") == "no-store"
            expected_authorization = "" if prefix == "knowledge" and suffix.startswith("/v1/agent/") else "Bearer test-private-credential"
            assert response.getheader("X-Echo-Authorization") == expected_authorization
            if prefix in {"push", "knowledge"}:
                assert response.getheader("X-Echo-Forwarded-For") == "127.0.0.1"
            connection.close()
        if prefix == "knowledge":
            for route in ("/knowledge/v1/search", "/knowledge/v1/agent/search"):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                connection.request("POST", route, body=b"x" * 8193)
                response = connection.getresponse()
                assert response.status == 413 and response.getheader("Cache-Control") == "no-store"
                response.read()
                connection.close()
        if prefix == "recognize/mapping":
            return
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        connection.request("GET", f"/{prefix}")
        response = connection.getresponse()
        assert response.status == 308 and response.getheader("Location").endswith(f"/{prefix}/")
        response.read()
        connection.close()
    finally:
        process.terminate()
        process.communicate(timeout=5)
        backend.shutdown()
        backend.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("trusted", [False, True])
@pytest.mark.parametrize("claimed", ["198.51.100.23", "2001:db8::23", ""])
def test_knowledge_nginx_restores_only_trusted_proxy_addresses(tmp_path, trusted, claimed):
    """真实代理只采纳受信连接的 CF 地址，直连伪造或缺少该头时保持实际连接地址。"""
    nginx = shutil.which("nginx")
    if not nginx:
        pytest.skip("本机未安装 Nginx")
    source = (Path(__file__).parents[1] / "docker/nginx.conf").read_text()
    routes = re.findall(r"\t\tlocation \^~ /knowledge/(?:v1/agent/)? \{.*?\n\t\t\}", source, re.S)
    assert len(routes) == 2
    realip = tmp_path / "cloudflare-realip.conf"
    realip.write_text(("set_real_ip_from 127.0.0.1;\n" if trusted else "") +
                      (Path(__file__).parents[1] / "docker/cloudflare-realip.conf").read_text())
    routes = [route.replace('/etc/nginx/cloudflare-realip.conf', str(realip)) for route in routes]
    backend = ThreadingHTTPServer(("127.0.0.1", 0), EchoBackend)
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    port = free_port()
    config = tmp_path / "nginx.conf"
    config.write_text(f'''
        daemon off;
        master_process off;
        pid {tmp_path}/nginx.pid;
        error_log stderr;
        events {{ worker_connections 32; }}
        http {{
            access_log off;
            client_body_temp_path {tmp_path}/body;
            proxy_temp_path {tmp_path}/proxy;
            upstream moviepilot_server {{ server 127.0.0.1:{backend.server_port}; }}
            server {{ listen 127.0.0.1:{port}; {''.join(routes)} }}
        }}
    ''')
    result = subprocess.run([nginx, "-t", "-p", str(tmp_path), "-c", str(config)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    process = subprocess.Popen([nginx, "-p", str(tmp_path), "-c", str(config)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _attempt in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("隔离 Nginx 未启动")
        for path in ("/knowledge/v1/agent/search", "/knowledge/v1/search"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            connection.request("GET", path, headers={"CF-Connecting-IP": claimed, "X-Real-IP": "203.0.113.88",
                                                     "X-Forwarded-For": "203.0.113.99"})
            response = connection.getresponse()
            assert response.status == 200
            response.read()
            expected = claimed if trusted and claimed else "127.0.0.1"
            assert response.getheader("X-Echo-Real-IP") == expected
            assert response.getheader("X-Echo-Forwarded-For") == expected
            connection.close()
    finally:
        process.terminate()
        process.communicate(timeout=5)
        backend.shutdown()
        backend.server_close()
        thread.join(timeout=2)


def test_recognize_share_nginx_splits_limits_and_caches_get_and_post(tmp_path):
    """共享识别按 GET/POST 独立限流与缓存，相同 POST 命中缓存，变更载荷穿透更新。"""
    nginx = shutil.which("nginx")
    if not nginx:
        pytest.skip("本机未安装 Nginx")
    source = (Path(__file__).parents[1] / "docker/nginx.conf").read_text()
    blocks = re.findall(r"\t\tlocation = /recognize/share \{.*?\n\t\t\}", source, re.S)
    assert len(blocks) == 1
    assert "limit_req zone=recognize_share_get burst=20 nodelay;" in blocks[0]
    assert "limit_req zone=recognize_share_post burst=15 nodelay;" in blocks[0]
    assert "limit_req zone=recognize_share_post_global burst=300 nodelay;" in blocks[0]
    assert "limit_req_status 429;" in blocks[0]
    assert "limit_req_log_level warn;" in blocks[0]
    assert "client_max_body_size 8k;" in blocks[0]
    assert "client_body_buffer_size 8k;" in blocks[0]
    assert "proxy_cache_methods GET HEAD POST;" in blocks[0]
    assert "proxy_cache_min_uses 1;" in blocks[0]
    assert "http_503" in blocks[0]

    # 从仓库 nginx.conf 提取 recognize_share 专用 map 声明，确保真实配置可被 Nginx 解析。
    map_blocks = re.findall(r"\tmap \$request_method \$recognize_share_[a-z_]+ \{.*?\n\t\}", source, re.S)
    assert len(map_blocks) == 5

    realip = tmp_path / "cloudflare-realip.conf"
    realip.write_text("set_real_ip_from 127.0.0.1;\n" +
                      (Path(__file__).parents[1] / "docker/cloudflare-realip.conf").read_text())
    # 在隔离测试中将 burst 缩为 1，便于在 1 秒内稳定触发 429 并验证分桶隔离。
    route = (
        blocks[0]
        .replace('/etc/nginx/cloudflare-realip.conf', str(realip))
        .replace("burst=20 nodelay", "burst=1 nodelay")
        .replace("burst=15 nodelay", "burst=1 nodelay")
        .replace("burst=300 nodelay", "burst=20 nodelay")
    )

    hits = {"GET": 0, "POST": 0}
    hits_lock = threading.Lock()

    class CountingRecognizeBackend(BaseHTTPRequestHandler):
        """统计实际穿透代理抵达后端的 GET/POST 次数，用于验证缓存命中与纠错穿透。"""

        def do_GET(self):
            with hits_lock:
                hits["GET"] += 1
                seq = hits["GET"]
            body = f'{{"code":0,"seq":{seq}}}'.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = self.rfile.read(length)
            with hits_lock:
                hits["POST"] += 1
                seq = hits["POST"]
            body = f'{{"code":0,"seq":{seq},"len":{len(payload)}}}'.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            """测试中不输出每个代理请求的访问日志。"""

    backend = ThreadingHTTPServer(("127.0.0.1", 0), CountingRecognizeBackend)
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    port = free_port()
    config = tmp_path / "nginx.conf"
    config.write_text(f'''
        daemon off;
        master_process off;
        pid {tmp_path}/nginx.pid;
        error_log stderr;
        events {{ worker_connections 32; }}
        http {{
            access_log off;
            client_body_temp_path {tmp_path}/body;
            proxy_temp_path {tmp_path}/proxy;
            proxy_cache_path {tmp_path}/cache_get levels=1:2 keys_zone=recognize_cache:1m max_size=10m inactive=10m;
            proxy_cache_path {tmp_path}/cache_post levels=1:2 keys_zone=recognize_post_cache:1m max_size=10m inactive=10m;
            {''.join(map_blocks)}
            limit_req_zone $recognize_share_get_client zone=recognize_share_get:10m rate=1r/s;
            limit_req_zone $recognize_share_post_client zone=recognize_share_post:10m rate=1r/s;
            limit_req_zone $recognize_share_post_global zone=recognize_share_post_global:1m rate=100r/s;
            upstream moviepilot_server {{ server 127.0.0.1:{backend.server_port}; }}
            server {{ listen 127.0.0.1:{port}; {route} }}
        }}
    ''')
    validation = subprocess.run([nginx, "-t", "-p", str(tmp_path), "-c", str(config)],
                                 capture_output=True, text=True)
    assert validation.returncode == 0, validation.stderr
    process = subprocess.Popen([nginx, "-p", str(tmp_path), "-c", str(config)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for _attempt in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("隔离 Nginx 未启动")

        def send(method: str, path: str, address: str, body: bytes | None = None) -> tuple[int, bytes]:
            """向隔离代理发送请求并返回状态码与响应体。"""
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            headers = {"CF-Connecting-IP": address}
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, response.read()
            finally:
                connection.close()

        # 1) GET 白名单缓存键忽略参数顺序与垃圾参数，仅穿透一次后端。
        status, b1 = send("GET", "/recognize/share?keyword=TestShow&type=tv&junk=1", "198.51.100.10")
        assert status == 200
        status, b2 = send("GET", "/recognize/share?type=tv&keyword=TestShow&junk=2", "198.51.100.11")
        assert status == 200 and b2 == b1
        assert hits["GET"] == 1

        # 2) 相同 POST 请求体命中独立的 POST 缓存区，不重复打到后端；变更 media_id 则穿透更新。
        payload_a = b'{"keyword":"TestShow","type":"tv","media_source":"themoviedb","media_id":"101"}'
        payload_b = b'{"keyword":"TestShow","type":"tv","media_source":"themoviedb","media_id":"202"}'
        status, p1 = send("POST", "/recognize/share", "198.51.100.20", payload_a)
        assert status == 200
        status, p2 = send("POST", "/recognize/share", "198.51.100.21", payload_a)
        assert status == 200 and p2 == p1
        assert hits["POST"] == 1
        status, p3 = send("POST", "/recognize/share", "198.51.100.22", payload_b)
        assert status == 200 and p3 != p1
        assert hits["POST"] == 2

        # 3) GET 与 POST 分桶独立限流：同一 IP 耗尽 GET 突发后吃 429，不影响 POST 桶。
        assert send("GET", "/recognize/share?keyword=Lim1&type=tv", "198.51.100.30")[0] == 200
        assert send("GET", "/recognize/share?keyword=Lim2&type=tv", "198.51.100.30")[0] == 200
        assert send("GET", "/recognize/share?keyword=Lim3&type=tv", "198.51.100.30")[0] == 429
        assert send("POST", "/recognize/share", "198.51.100.30", payload_a)[0] == 200
    finally:
        process.terminate()
        process.communicate(timeout=5)
        backend.shutdown()
        backend.server_close()
        thread.join(timeout=2)
