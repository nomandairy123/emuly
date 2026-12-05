import socket, select
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

class Proxy(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def _relay(self, a, b):
        a.setblocking(False)
        b.setblocking(False)
        socks = [a, b]
        try:
            while True:
                r, _, _ = select.select(socks, [], [], 120)
                if not r:
                    return
                for s in r:
                    try:
                        data = s.recv(65536)
                    except OSError:
                        return
                    if not data:
                        return
                    (b if s is a else a).sendall(data)
        except OSError:
            return
        finally:
            for s in (a, b):
                try:
                    s.close()
                except OSError:
                    pass
    def do_CONNECT(self):
        host, _, port = self.path.rpartition(':')
        try:
            upstream = socket.create_connection((host, int(port or 443)), timeout=15)
        except Exception as e:
            self.send_error(502, 'connect failed: %s' % e)
            return
        self.connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
        self._relay(self.connection, upstream)
    def _forward(self):
        u = urlsplit(self.path)
        host, port = u.hostname, u.port or 80
        if not host:
            self.send_error(400, 'no host in request')
            return
        path = u.path or '/'
        if u.query:
            path += '?' + u.query
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length) if length else b''
        try:
            upstream = socket.create_connection((host, port), timeout=15)
        except Exception as e:
            self.send_error(502, 'connect failed: %s' % e)
            return
        lines = ['%s %s HTTP/1.1' % (self.command, path)]
        for k, v in self.headers.items():
            if k.lower() not in ('proxy-connection', 'connection', 'content-length'):
                lines.append('%s: %s' % (k, v))
        if length:
            lines.append('Content-Length: %d' % length)
        lines.append('Connection: close')
        upstream.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1') + body)
        resp = bytearray()
        try:
            while True:
                chunk = upstream.recv(65536)
                if not chunk:
                    break
                resp += chunk
        except OSError:
            pass
        upstream.close()
        self.wfile.write(bytes(resp))
    do_GET = _forward
    do_POST = _forward
    do_PUT = _forward
    do_DELETE = _forward
    do_HEAD = _forward
    do_OPTIONS = _forward
    do_PATCH = _forward

if __name__ == '__main__':
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer(('127.0.0.1', 8080), Proxy).serve_forever()
