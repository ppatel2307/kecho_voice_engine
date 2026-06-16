#!/usr/bin/env python3
"""Tiny static server for the dashboard.

The dashboard opens fine by double-clicking dashboard.html (file://). Use this only if
your browser blocks the local `runs/dashboard_data.js` refresh under file:// — then:

    python serve.py          # serves this folder at http://127.0.0.1:8753/dashboard.html
"""
import http.server
import os
import socketserver

PORT = int(os.environ.get("PORT", "8753"))
# __file__ is absolute when launched as `python /abs/serve.py`, so this needs no getcwd().
os.chdir(os.path.dirname(os.path.abspath(__file__)))
socketserver.TCPServer.allow_reuse_address = True

with socketserver.TCPServer(("127.0.0.1", PORT), http.server.SimpleHTTPRequestHandler) as httpd:
    print("Serving the Kecho dashboard at http://127.0.0.1:%d/dashboard.html" % PORT)
    httpd.serve_forever()
