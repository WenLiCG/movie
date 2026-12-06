"""Private Caddy authorization upstream. Port 8098 is never published to the host."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from integration import APIError, Client


def cookie_header(client, service):
    pattern = r'(?:SID|QBT_SID_[0-9]+)' if service == 'qb' else r'[a-zA-Z0-9]+Auth(?:C[0-9]+)?'
    pairs = [c.name + '=' + c.value for c in client.cookies
             if not c.is_expired() and re.fullmatch(pattern, c.name) and
             re.fullmatch(r'[A-Za-z0-9._~+/=%!-]+', c.value or '')]
    if not pairs:
        raise ValueError('原生服务未签发登录会话')
    return '; '.join(pairs)


def exchange(app, service):
    if service == 'qb':
        return cookie_header(app.qb(timeout=8), service)
    config = app.config()
    if service == 'openlist':
        token = config.get('openlist_token', '')
        if not re.fullmatch(r'[!-~]+', token):
            raise ValueError('OpenList 尚未配置')
        return token
    # Arr authenticates its HTML using its Forms cookie, even when an API key is valid.
    client = Client(app.origins[service])
    client.timeout = 8
    try:
        client.request('POST', '/login', form={'username': config['qb_username'],
            'password': config['qb_password'], 'rememberMe': 'off'})
    except APIError as e:
        if e.status != 302:
            raise
    return cookie_header(client, service)


def same_site(headers):
    """Validate the original browser request, including WebSocket upgrade origins."""
    host = headers.get('Host', '').lower()
    method = headers.get('X-Forwarded-Method', 'GET')
    origin = headers.get('Origin') or headers.get('Referer')
    if headers.get('Sec-Fetch-Site') in ('same-site', 'cross-site'):
        return False
    if not origin:
        return method in ('GET', 'HEAD', 'OPTIONS')
    parsed = urlsplit(origin)
    return parsed.scheme in ('http', 'https') and parsed.netloc.lower() == host


class NativeHandler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        pass

    def send(self, status, body=b'', headers=()):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        try:
            if self.client_address[0] not in socket.gethostbyname_ex('gateway')[2]:
                return self.send(403)
            match = re.fullmatch(r'/(authorize|initialize)/(prowlarr|sonarr|openlist|qb)', urlsplit(self.path).path)
            if not match:
                return self.send(404)
            operation, service = match.groups()
            if not same_site(self.headers):
                return self.send(403)
            cookie = re.fullmatch(r'cinema=([A-Za-z0-9_-]+)', self.headers.get('Cookie', ''))
            app = self.server.app
            session = app.authenticate(cookie[1] if cookie else '')
            if operation == 'initialize' and service not in ('prowlarr', 'sonarr'):
                return self.send(404)
            # One exchange per service/session. Native credentials disappear with the Emby session.
            with self.server.exchange_locks[service]:
                cache = session.setdefault('native_sessions', {})
                deadline, credential = cache.get(service, (0, ''))
                if deadline <= time.monotonic():
                    try:
                        credential = exchange(app, service)
                    except (OSError, KeyError, ValueError):
                        # Do not repeat a failed Forms login for every page asset.
                        cache[service] = (time.monotonic() + 30, '')
                        raise
                    cache[service] = (time.monotonic() + 300, credential)
                if not credential:
                    return self.send(503)
                path = urlsplit(self.headers.get('X-Forwarded-Uri', '')).path.rstrip('/').lower()
                if path.endswith('/logout'):
                    cache.pop(service, None)
            if operation == 'initialize':
                # Both native frontends load their permanent API key from this bootstrap response.
                # Their AJAX and SignalR requests already pass through this authenticated gateway.
                client = Client(app.origins[service])
                client.timeout = 8
                client.opener.addheaders = [('Cookie', credential)]
                payload = client.json('GET', '/initialize.json')
                payload['apiKey'] = ''
                return self.send(200, json.dumps(payload).encode(), [('Content-Type', 'application/json')])
            headers = [('X-Cinema-Native', credential)]
            if service in ('prowlarr', 'sonarr'):
                headers.append(('X-Cinema-Native-Api', app.client(service).key))
            self.send(204, headers=headers)
        except PermissionError:
            self.send(302, headers=[('Location', '/discover/')])
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            # Upstream errors may contain private credentials. Deny on failure or Emby outage.
            self.send(503)


def start_native_auth(app):
    server = ThreadingHTTPServer(('0.0.0.0', 8098), NativeHandler)
    server.app = app
    server.exchange_locks = {name: threading.Lock() for name in ('prowlarr', 'sonarr', 'qb', 'openlist')}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
