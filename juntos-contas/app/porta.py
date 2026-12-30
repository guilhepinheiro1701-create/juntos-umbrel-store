"""Asks the house's router to let other peers call in: UPnP, then NAT-PMP.

    porta.py <port> <folder>

A torrent client nobody can call only ever meets the people whose own routers
are open, and in a small swarm that is often nobody. The port leads to
TorrServer's BitTorrent side and to nothing else. It is asked for two hours at
a time and renewed, so it closes by itself once the app is gone. What came of it goes to
<folder>/estado.json, for the server to tell.

state: open     the router did it
       shared   it did, but its own address is not on the internet (CGNAT)
       refused  there is a router that takes such requests and said no
       closed   nothing answered: UPnP is off, or the port is opened by hand
"""
import ipaddress
import json
import os
import re
import signal
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LEASE = 7200
EVERY = 1500
KINDS = ("urn:schemas-upnp-org:device:InternetGatewayDevice:1", "urn:schemas-upnp-org:device:InternetGatewayDevice:2",
         "urn:schemas-upnp-org:service:WANIPConnection:1", "urn:schemas-upnp-org:service:WANIPConnection:2")
# The router is on this very network: no proxy, and it does not send anybody elsewhere.
class Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


near = urllib.request.build_opener(urllib.request.ProxyHandler({}), Stay)


def at_home(host):
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def routers(wait=3.0, group=("239.255.255.250", 1900)):
    """The description addresses of whoever says it is a gateway."""
    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        for _ in range(2):
            for kind in KINDS:
                s.sendto(f'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nMX: 2\r\nST: {kind}\r\n\r\n'.encode(), group)
        until = time.monotonic() + wait
        while (left := until - time.monotonic()) > 0:
            s.settimeout(left)
            try:
                data, who = s.recvfrom(4096)
            except OSError:
                break
            m = re.search(rb"(?im)^location:\s*(http://\S+)", data)
            url = m and m.group(1).decode("latin-1")
            # Only what is in the house, and only the one that answered.
            if url and urllib.parse.urlsplit(url).hostname == who[0] and at_home(who[0]) and url not in found:
                found.append(url)
    return found[:4]


def control(url):
    """Where the router takes orders about its connection: (address, service)."""
    with near.open(url, timeout=5) as r:
        text = r.read(1 << 18).decode("utf-8", "replace")
    for block in re.findall(r"<service>(.*?)</service>", text, re.S | re.I):
        kind = re.search(r"<serviceType>\s*(urn:schemas-upnp-org:service:WAN(?:IP|PPP)Connection:\d)\s*<", block, re.I)
        path = re.search(r"<controlURL>\s*([^<\s]+)\s*<", block, re.I)
        if kind and path:
            full = urllib.parse.urljoin(url, path.group(1))
            if urllib.parse.urlsplit(full).hostname == urllib.parse.urlsplit(url).hostname:
                yield full, kind.group(1)


def order(where, name, args=()):
    """One order to the router; its answer, or the number of its error."""
    url, kind = where
    body = "".join(f"<{k}>{v}</{k}>" for k, v in args)
    data = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{name} xmlns:u="{kind}">{body}</u:{name}></s:Body></s:Envelope>').encode()
    req = urllib.request.Request(url, data, {"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{kind}#{name}"'})
    try:
        with near.open(req, timeout=8) as r:
            return r.read(1 << 16).decode("utf-8", "replace"), 0
    except urllib.error.HTTPError as e:
        m = re.search(r"<errorCode>\s*(\d+)", e.read(1 << 16).decode("utf-8", "replace"))
        return "", int(m.group(1)) if m else e.code


def me_to(host):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, 9))
        return s.getsockname()[0]


def outer(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    return "open" if ip.is_global else "shared"


def upnp(port, group=("239.255.255.250", 1900)):
    """(state, how to undo it)"""
    said_no = 0
    for url in routers(group=group):
        try:
            places = list(control(url))
            me = me_to(urllib.parse.urlsplit(url).hostname)
        except (OSError, ValueError):
            continue
        for where in places:
            done = 0
            for proto in ("TCP", "UDP"):
                args = [("NewRemoteHost", ""), ("NewExternalPort", port), ("NewProtocol", proto), ("NewInternalPort", port),
                        ("NewInternalClient", me), ("NewEnabled", 1), ("NewPortMappingDescription", "juntos"), ("NewLeaseDuration", LEASE)]
                try:
                    _, error = order(where, "AddPortMapping", args)
                    if error == 725:   # this one only knows how to open for good
                        _, error = order(where, "AddPortMapping", args[:-1] + [("NewLeaseDuration", 0)])
                except (OSError, ValueError):
                    error = -1
                done += not error
                said_no = said_no or error
            if done:
                try:
                    text, _ = order(where, "GetExternalIPAddress")
                except (OSError, ValueError):
                    text = ""
                m = re.search(r"<NewExternalIPAddress>\s*([\d.]+)", text)
                return (m and outer(m.group(1))) or "open", 0, lambda: [order(where, "DeletePortMapping", [("NewRemoteHost", ""), ("NewExternalPort", port), ("NewProtocol", p)]) for p in ("TCP", "UDP")]
    return ("refused" if said_no else "closed"), said_no, None


def gateway():
    with open("/proc/net/route", encoding="ascii") as f:
        for line in f:
            p = line.split()
            if len(p) > 3 and p[1] == "00000000" and int(p[3], 16) & 2:
                return socket.inet_ntoa(struct.pack("<I", int(p[2], 16)))
    return None


def natpmp(port, host, where=5351, lease=LEASE):
    """The older and smaller way of asking the same."""
    def ask(data, size):
        for wait in (0.5, 1, 2):
            s.settimeout(wait)
            s.send(data)
            try:
                got = s.recv(64)
            except OSError:
                continue
            if len(got) >= size and got[1] == data[1] + 128:
                return got if got[2:4] == b"\0\0" else None
        return None
    if not host or not at_home(host):
        return "closed"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((host, where))
        ip = ask(b"\0\0", 12)
        if not ip:
            return "closed"
        done = [bool(got) and struct.unpack(">H", got[10:12])[0] == port
                for got in (ask(struct.pack(">BBHHHI", 0, op, 0, port, port, lease), 16) for op in (2, 1))]
        return outer(socket.inet_ntoa(ip[8:12])) if any(done) else "refused"


def once(port):
    state, error, undo = upnp(port)
    if state in ("closed", "refused"):
        host = gateway()
        other = natpmp(port, host)
        if other in ("open", "shared"):
            return other, 0, lambda: natpmp(port, host, lease=0)
    return state, error, undo


def main():
    port, folder = int(sys.argv[1]), sys.argv[2]
    undo = None

    def leave(*_):
        if undo:
            try:
                undo()
            except (OSError, ValueError):
                pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, leave)
    last = None
    while True:
        try:
            state, error, undo = once(port)
        except (OSError, ValueError) as exc:
            state, error, undo = "closed", repr(exc), None
        if state != last:
            print(f"porta {port}: {state} {error or ''}", flush=True)
            last = state
        part = os.path.join(folder, "estado.tmp")
        with open(part, "w", encoding="utf-8") as f:
            json.dump({"state": state, "error": error, "port": port, "at": time.time()}, f)
        os.replace(part, os.path.join(folder, "estado.json"))
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
