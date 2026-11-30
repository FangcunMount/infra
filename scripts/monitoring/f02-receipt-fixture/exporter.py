"""Synthetic measurements for the isolated Grafana coverage replay."""
from http.server import BaseHTTPRequestHandler, HTTPServer

phase = 1
prefix = "qs_server_ai_mq_"


class Metrics(BaseHTTPRequestHandler):
    def do_POST(self):
        global phase
        if self.path in ("/2", "/3", "/4", "/5", "/6"):
            phase = int(self.path[1:])
            self.send_response(204)
            self.end_headers()
        else:
            self.send_error(404)

    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        if phase == 5:
            self.send_error(503)
            return
        samples = {"fixture_phase": phase, prefix + "observation_available": 0}
        if phase != 4:
            samples[prefix + "unverified_transaction_anchors"] = 51
        if phase in (2, 3, 6):
            samples[prefix + "verified_anchor_commands"] = 7
            samples[prefix + "verified_anchor_awaiting_command_receipts"] = 2 if phase == 3 else 0
        data = "".join(f"{k} {v}\n" for k, v in samples.items()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 8080), Metrics).serve_forever()
