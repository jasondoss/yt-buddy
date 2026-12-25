"""⏰ Waking the media center: Wake-on-LAN "magic packets", and an optional helper for when it's on another network.

A sleeping computer has no IP address to talk to; its network card just listens for a packet holding its own MAC
address sixteen times. Those go out as broadcasts, and routers don't pass broadcasts from one network (VLAN) to the
next. So when YT Buddy and the media center aren't neighbors, it can also poke a webhook (Home Assistant, Node-RED…)
on something that is, and that sends the packet from there.
"""

import ipaddress
import logging
import re
import socket
from typing import Optional
from urllib.parse import urlparse

log = logging.getLogger("ytbuddy")


def magic(mac: str) -> bytes:
    raw = re.sub(r"[^0-9A-Fa-f]", "", mac or "")
    if len(raw) != 12:
        raise ValueError(f"Not a MAC address: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(raw) * 16


def network(net: dict) -> Optional[ipaddress.IPv4Network]:
    try:
        return ipaddress.ip_network(f"{net['ip']}/{net['mask']}", strict=False)
    except (KeyError, TypeError, ValueError):
        return None


def my_ip(target: str) -> Optional[str]:
    """Our own address on the way to target (nothing is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((target, 9))
            return s.getsockname()[0]
    except OSError:
        return None


def neighbors(net: Optional[dict]) -> Optional[bool]:
    """Are we on the media center's own network (so a broadcast reaches it)? None = can't tell."""
    n = network(net or {})
    me = my_ip(net["ip"]) if n else None
    return ipaddress.ip_address(me) in n if n and me else None


def send(net: dict) -> list[str]:
    """One round of magic packets, everywhere that could reach it. Returns where they went."""
    pkt = magic(net.get("mac", ""))
    n = network(net)
    targets = ["255.255.255.255"] + ([str(n.broadcast_address)] if n else []) + ([net["ip"]] if net.get("ip") else [])
    sent = []
    for ip in dict.fromkeys(targets):
        for port in (9, 7):
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    s.settimeout(1)
                    s.sendto(pkt, (ip, port))
                sent.append(f"{ip}:{port}")
            except OSError as e:
                log.info("Wake-up packet to %s:%s didn't go: %s", ip, port, e)
    return sent


def clean_url(url: str) -> str:
    """A helper webhook address, tidied, or ValueError."""
    url = (url or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url):
        url = "http://" + url
    p = urlparse(url)
    if not p.hostname or p.path in ("", "/"):
        raise ValueError("That needs the whole webhook address, like http://<home assistant>:8123/api/webhook/<name>")
    return url
