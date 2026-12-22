import json, os, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
SOURCES = {
 "deepseek": "https://deepseek-trader-production.up.railway.app/status",
 "grid": "https://grid-trader-production.up.railway.app/status",
 "nfi": "https://mason-nfi-dashboard.vercel.app/api/status",
 "okx": "https://www.okx.com/api/v5/market/tickers?instType=SWAP",
}
HTML = open(os.path.join(os.path.dirname(__file__), "index.html"), "rb").read()
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/proxy":
            src = parse_qs(u.query).get("src", [""])[0]
            url = SOURCES.get(src)
            if not url: return self.send_json(400, {"error": "unknown src"})
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "strategy-workbench/1.0"})
                data = json.load(urllib.request.urlopen(req, timeout=15))
                if src == "okx" and isinstance(data.get("data"), list):
                    rows = [{"s": d["instId"].replace("-USDT-SWAP",""), "last": float(d["last"]),
                             "open24h": float(d["open24h"]), "vol": float(d["volCcy24h"])}
                            for d in data["data"] if d["instId"].endswith("-USDT-SWAP")]
                    return self.send_json(200, {"rows": rows})
                if src == "nfi":
                    for k in ("whitelist","locks","show_config","daily"): data.pop(k, None)
                return self.send_json(200, data)
            except Exception as e:
                return self.send_json(502, {"error": str(e)})
        if u.path in ("/", "/index.html", "/workbench.html"):
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Cache-Control","no-store"); self.end_headers(); self.wfile.write(HTML); return
        self.send_response(404); self.end_headers()
    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type","application/json")
        self.send_header("Access-Control-Allow-Origin","*"); self.send_header("Cache-Control","no-store")
        self.end_headers(); self.wfile.write(body)
ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "3000"))), H).serve_forever()
