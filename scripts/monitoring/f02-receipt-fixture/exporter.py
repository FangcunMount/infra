"""Serve the exact synthetic snapshots already exported by the QS Go collector."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SNAPSHOTS = Path('/test/snapshots')
CASES = {
    1: 'empty', 2: 'complete', 3: 'mixed_pending', 4: 'mixed_zero',
    5: 'late_query_failure', 6: 'complete', 7: None, 8: 'mixed_zero',
}
phase = 1


class Metrics(BaseHTTPRequestHandler):
    def do_POST(self):
        global phase
        token = self.path.removeprefix('/')
        if token in {str(key) for key in CASES}:
            phase = int(token)
            self.send_response(204)
            self.end_headers()
        else:
            self.send_error(404)

    def do_GET(self):
        if self.path != '/metrics':
            self.send_error(404)
            return
        case = CASES[phase]
        if case is None:
            self.send_error(503)
            return
        data = (SNAPSHOTS / (case + '.prom')).read_bytes() + f'fixture_phase {phase}\n'.encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; version=0.0.4')
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == '__main__':
    HTTPServer(('0.0.0.0', 8080), Metrics).serve_forever()
