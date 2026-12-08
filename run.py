#!/usr/bin/env python3
import argparse
import os
import threading
import webbrowser

from medflow.server import serve

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="MedFlow - medicine supply intelligence")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="discard saved simulation state")
    a = ap.parse_args()
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "state.json")
    if a.fresh and os.path.exists(path):
        os.remove(path)
    httpd, _ = serve(a.host, a.port, path)
    url = "http://%s:%d" % (a.host, a.port)
    print("MedFlow is running at %s  (Ctrl+C to stop)" % url)
    if not a.no_browser and os.environ.get("RENDER") != "true":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")