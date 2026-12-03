"""serve.py - a tiny web server for the Pocket Swap web app.

Run it with:   python serve.py          (or double-click start.bat / ./start.sh)
Then open:     http://localhost:8080    on this computer
          or   http://<this computer's LAN address>:8080 in the MetaMask app
               browser on a phone that is on the SAME Wi-Fi.

It only hands out the files in this folder. It has no secrets, keeps no
data, and never sees your wallet keys. Python 3.8+ standard library only.
"""

import functools
import http.server
import os
import socket
import sys

PORT = int(os.environ.get("PORT", "8080"))
HERE = os.path.dirname(os.path.abspath(__file__))

# Only these kinds of files are served (no .py, no hidden files).
ALLOWED_ENDINGS = (".html", ".js", ".css", ".txt", ".md", ".png", ".ico", ".svg")


def lan_addresses():
    """Find this computer's address(es) on the local network, for the phone."""
    found = set()
    try:
        # Opening a UDP "connection" sends nothing; it just makes the OS pick
        # the network card it would use, so we can read its address.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        found.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(a for a in found if not a.startswith("127."))


class Handler(http.server.SimpleHTTPRequestHandler):
    """Serves the app files, with a few safety headers, and nothing else."""

    def end_headers(self):
        """Add safety headers to every reply."""
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_head(self):
        """Refuse anything that is not one of the app's own file types."""
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        name = path.rsplit("/", 1)[-1]
        if path.endswith("/"):
            pass  # folder -> index.html, handled by the parent class
        elif name.startswith(".") or not name.lower().endswith(ALLOWED_ENDINGS):
            self.send_error(404, "Not found")
            return None
        return super().send_head()

    def list_directory(self, path):
        """Never show a folder listing."""
        self.send_error(404, "Not found")
        return None

    def log_message(self, fmt, *args):
        """Print one short line per request."""
        sys.stdout.write("  " + (fmt % args) + "\n")


def main():
    """Start the server and print the addresses to open."""
    handler = functools.partial(Handler, directory=HERE)
    try:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), handler)
    except OSError as err:
        print("Could not start on port %d (%s). Is it already running? Try: PORT=8081" % (PORT, err))
        sys.exit(1)
    print("Pocket Swap is running. Press Ctrl+C to stop.\n")
    print("  On this computer:  http://localhost:%d" % PORT)
    for ip in lan_addresses():
        print("  On your phone (same Wi-Fi), type this in the MetaMask app's browser:")
        print("                     http://%s:%d" % (ip, PORT))
    print("\n  Away from home? See README.md -> 'Use it anywhere' (free HTTPS hosting).\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
