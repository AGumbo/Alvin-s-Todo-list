"""Alvin's ToDo List online: the start file for cPanel's "Setup Python App" (Passenger).

cPanel settings:  Application startup file = passenger_wsgi.py   Application Entry point = application
Your tasks are kept in the folder todo-data in your home folder (not in public_html), so nobody
can download them from the web.
"""
import io, os, sys, time
from http.client import HTTPMessage
from urllib.parse import quote

os.environ["TZ"] = os.environ.get("TODO_TZ", "Africa/Nairobi")   # the hosting server may be in another time zone; days and reminders follow Nairobi
time.tzset()
os.environ["TODO_WEB"] = "1"
os.environ.setdefault("TODO_DATA_DIR", os.path.join(os.path.expanduser("~"), "todo-data"))
os.makedirs(os.environ["TODO_DATA_DIR"], mode=0o700, exist_ok=True)

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path: sys.path.insert(0, HERE)
import app as todo   # noqa: E402

todo.web_start()

HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade", "proxy-connection", "te", "trailer"}


def application(environ, start_response):
    """Hand each web request to the app's own request handler and pass its answer back."""
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = environ.get("REQUEST_URI") or (quote(environ.get("PATH_INFO", "/")) + ("?" + environ["QUERY_STRING"] if environ.get("QUERY_STRING") else ""))
    try: n = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError: n = 0
    body = environ["wsgi.input"].read(n) if n > 0 else b""

    headers = HTTPMessage()
    for k, v in environ.items():
        if k.startswith("HTTP_"): headers[k[5:].replace("_", "-").title()] = v
    if environ.get("CONTENT_TYPE"): headers["Content-Type"] = environ["CONTENT_TYPE"]
    headers["Content-Length"] = str(len(body))

    h = todo.H.__new__(todo.H)   # the app's handler, without a network socket of its own
    h.rfile, h.wfile, h.headers = io.BytesIO(body), io.BytesIO(), headers
    h.command, h.path, h.request_version = method, path, "HTTP/1.1"
    h.requestline = "%s %s HTTP/1.1" % (method, path)
    h.client_address = (environ.get("REMOTE_ADDR", ""), 0)
    h.close_connection, h.server = True, None

    fn = getattr(h, "do_" + method, None)
    if fn is None:
        start_response("405 Method Not Allowed", [("Content-Type", "text/plain")]); return [b"Method not allowed"]
    try: fn()
    except Exception as e:
        print("Request error:", method, path, repr(e), file=sys.stderr)
        start_response("500 Internal Server Error", [("Content-Type", "application/json")]); return [b'{"error": "Something went wrong on the server."}']

    raw = h.wfile.getvalue()
    head, _, out = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = lines[0].split(" ", 1)[1] if lines and " " in lines[0] else "200 OK"
    hdrs = [tuple(x.split(": ", 1)) for x in lines[1:] if ": " in x]
    hdrs = [(k, v) for k, v in hdrs if k.lower() not in HOP and k.lower() not in ("server", "date")]
    hdrs += [("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "same-origin"), ("X-Frame-Options", "DENY"),
             ("Cache-Control", "no-store")]
    start_response(status, hdrs)
    return [out]
