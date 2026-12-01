#!/usr/bin/env python3
import hashlib
import http.server
import json
import signal
import sys


class ReusableThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


class StreamingUploadHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send_json(200, {"status": "ok"})

    def do_POST(self):
        if self.headers.get("Expect", "").lower() == "100-continue":
            self.send_response_only(100)
            self.end_headers()
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(411, {"error": "missing content-length"})
            return
        remaining = int(raw_len)
        total = 0
        digest = hashlib.sha256()
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                self._send_json(400, {"error": "unexpected eof", "bytes": total})
                return
            digest.update(chunk)
            total += len(chunk)
            remaining -= len(chunk)
        self._send_json(200, {"bytes": total, "sha256": digest.hexdigest()})


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    srv = ReusableThreadingHTTPServer(("0.0.0.0", port), StreamingUploadHandler)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(f"HTTP1_RECEIVER_READY port={port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
