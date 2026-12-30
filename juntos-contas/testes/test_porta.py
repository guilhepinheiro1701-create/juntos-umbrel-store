"""Asking the router for a port: porta.py against make-believe routers.

    python3 testes/test_porta.py
"""
import http.server
import os
import re
import socket
import struct
import sys
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import porta  # noqa: E402

DESC = """<root><device><serviceList><service><serviceType>urn:schemas-upnp-org:service:Layer3Forwarding:1</serviceType><controlURL>/l3</controlURL></service>
<service><serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType><controlURL>/ctl/ip</controlURL></service></serviceList></device></root>"""


class Router(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.answer(200, DESC)

    def do_POST(self):
        body, name = self.rfile.read(int(self.headers["Content-Length"])).decode(), self.headers["SOAPAction"].strip('"').split("#")[1]
        s = self.server
        s.orders.append((self.path, name, dict(re.findall(r"<(New\w+)>([^<]*)<", body))))
        if name == "GetExternalIPAddress":
            return self.answer(200, f"<NewExternalIPAddress>{s.ip}</NewExternalIPAddress>")
        if name == "AddPortMapping" and (s.error == 718 or s.error == 725 and s.orders[-1][2]["NewLeaseDuration"] != "0"):
            return self.answer(500, f"<errorCode>{s.error}</errorCode>")
        self.answer(200, "<ok/>")

    def answer(self, code, text):
        self.send_response(code)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())


class Door(unittest.TestCase):
    def router(self, ip="8.8.4.4", error=0, where=None):
        web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Router)
        web.orders, web.ip, web.error = [], ip, error
        threading.Thread(target=web.serve_forever, daemon=True).start()
        ssdp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ssdp.bind(("127.0.0.1", 0))

        def hear():
            while True:
                try:
                    _, who = ssdp.recvfrom(2048)
                    ssdp.sendto(f"HTTP/1.1 200 OK\r\nLocation: {where or f'http://127.0.0.1:{web.server_port}/d.xml'}\r\n\r\n".encode(), who)
                except OSError:
                    return
        threading.Thread(target=hear, daemon=True).start()
        self.addCleanup(ssdp.close)
        self.addCleanup(web.shutdown)
        return web, ssdp.getsockname()

    def test_opens_both(self):
        web, at = self.router()
        state, error, undo = porta.upnp(51897, at)
        self.assertEqual((state, error), ("open", 0))
        adds = [o for o in web.orders if o[1] == "AddPortMapping"]
        self.assertEqual([(o[0], o[2]["NewProtocol"], o[2]["NewExternalPort"], o[2]["NewInternalPort"], o[2]["NewInternalClient"]) for o in adds],
                         [("/ctl/ip", p, "51897", "51897", "127.0.0.1") for p in ("TCP", "UDP")])
        undo()
        self.assertEqual([o[1] for o in web.orders[-2:]], ["DeletePortMapping"] * 2)

    def test_only_for_good(self):
        web, at = self.router(error=725)
        self.assertEqual(porta.upnp(51897, at)[0], "open")

    def test_behind_the_providers_nat(self):
        for ip in ("100.72.1.9", "10.0.0.7", "192.168.1.2"):
            self.assertEqual(porta.upnp(51897, self.router(ip=ip)[1])[0], "shared")

    def test_says_no(self):
        self.assertEqual(porta.upnp(51897, self.router(error=718)[1])[:2], ("refused", 718))

    def test_never_leaves_the_house(self):
        for where in ("http://203.0.113.9/d.xml", "http://roteador.exemplo.com/d.xml", "http://127.0.0.2/d.xml"):
            self.assertEqual(porta.routers(0.5, self.router(where=where)[1]), [])

    def test_natpmp(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        self.addCleanup(s.close)
        seen = []

        def serve():
            while True:
                try:
                    d, who = s.recvfrom(64)
                except OSError:
                    return
                if d == b"\0\0":
                    s.sendto(struct.pack(">BBHI", 0, 128, 0, 1) + bytes([8, 8, 4, 4]), who)
                else:
                    _, op, _, inner, wanted, lease = struct.unpack(">BBHHHI", d)
                    seen.append((op, inner, wanted, lease))
                    s.sendto(struct.pack(">BBHIHHI", 0, 128 + op, 0, 1, inner, wanted, lease), who)
        threading.Thread(target=serve, daemon=True).start()
        self.assertEqual(porta.natpmp(51897, "127.0.0.1", s.getsockname()[1]), "open")
        self.assertEqual(seen, [(2, 51897, 51897, 7200), (1, 51897, 51897, 7200)])
        self.assertEqual(porta.natpmp(51897, "8.8.8.8"), "closed")


if __name__ == "__main__":
    unittest.main()
