"""macOS versions of the system-specific parts of nettest.py. No sudo needed."""
import os
import re
import socket
import struct
import subprocess
import time

OK, TTL_EXPIRED = 0, 11013


def run(*cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace").stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


# ---------------------------------------------------------------- ping
def checksum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f">{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def build_echo(ident, seq, size):
    head = struct.pack(">BBHHH", 8, 0, 0, ident, seq)
    body = b"n" * size
    return struct.pack(">BBHHH", 8, 0, checksum(head + body), ident, seq) + body


def is_our_reply(packet, ident, seq):
    """macOS hands over the IP header too; skip it if present."""
    if packet and packet[0] >> 4 == 4:
        packet = packet[(packet[0] & 15) * 4:]
    return len(packet) >= 8 and packet[0] == 0 and struct.unpack(">HH", packet[4:8]) == (ident, seq)


def parse_ping(text):
    """Output of /sbin/ping -c 1 -> (status, responder, rtt)."""
    m = re.search(r"bytes from ([\d.]+): icmp_seq=\d+ ttl=\d+ time=([\d.]+)", text)
    if m:
        return OK, m.group(1), float(m.group(2))
    m = re.search(r"bytes from ([\d.]+): Time to live exceeded", text)
    if m:
        return TTL_EXPIRED, m.group(1), 0.0
    return None, None, None


def ping(ip, ttl=128, size=32, timeout=900, df=False):
    if df or ttl < 128:   # needs options that only the system ping reliably offers
        cmd = ["/sbin/ping", "-n", "-c", "1", "-W", str(timeout), "-t", "2", "-s", str(size)]
        cmd += ["-D"] if df else []
        cmd += ["-m", str(ttl)] if ttl < 128 else []
        return parse_ping(run(*cmd, ip, timeout=4))
    ident, seq = struct.unpack(">HH", os.urandom(4))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP) as s:
        start = time.perf_counter()
        try:
            s.sendto(build_echo(ident, seq, size), (ip, 0))
            while True:
                left = timeout / 1000 - (time.perf_counter() - start)
                if left <= 0:
                    return None, None, None
                s.settimeout(left)
                packet, addr = s.recvfrom(4096)
                if is_our_reply(packet, ident, seq):
                    return OK, addr[0], (time.perf_counter() - start) * 1000
        except OSError:
            return None, None, None


# ---------------------------------------------------------------- system information
def parse_route(text):
    gw = re.search(r"gateway: ([\d.]+)", text)
    dev = re.search(r"interface: (\S+)", text)
    return (gw.group(1), dev.group(1)) if gw and dev else None


def parse_port_name(text, dev):
    m = re.search(r"Hardware Port: (.+)\nDevice: " + re.escape(dev) + r"\b", text)
    return m.group(1) if m else dev


def parse_speed(ifconfig):
    m = re.search(r"media:.*?\((\d+(?:\.\d+)?)(G?)base", ifconfig, re.I)
    if not m:
        return "unknown speed"
    n = float(m.group(1)) * (1000 if m.group(2) else 1)
    return f"{n / 1000:g} Gbps" if n >= 1000 else f"{n:g} Mbps"


def adapter_info():
    route = parse_route(run("/sbin/route", "-n", "get", "default"))
    if not route:
        return None
    router, dev = route
    port = parse_port_name(run("/usr/sbin/networksetup", "-listallhardwareports"), dev)
    dns = re.findall(r"nameserver\[\d+\] : (\d+\.\d+\.\d+\.\d+)", run("/usr/sbin/scutil", "--dns"))
    return dict(router=router, name=dev, desc=f"{port} ({dev})", speed=parse_speed(run("/sbin/ifconfig", dev)),
                driver="macOS", dns=list(dict.fromkeys(dns)), wifi="wi-fi" in port.lower())


def link_drops():
    return []   # macOS keeps no simple log of these


def parse_nic(text):
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 10 and f[2].startswith("<Link#"):
            # ... Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
            return dict(ReceivedUnicastPackets=int(f[-7]), ReceivedPacketErrors=int(f[-6]),
                        OutboundPacketErrors=int(f[-3]))
    return {}


def nic_counters(name):
    return parse_nic(run("/usr/sbin/netstat", "-n", "-b", "-I", name))


def parse_tcp(text):
    sent = re.search(r"(\d+) packets? sent", text)
    again = re.search(r"(\d+) data packets? \(\d+ bytes?\) retransmitted", text)
    return {"out": int(sent.group(1)) if sent else 0, "retrans": int(again.group(1)) if again else 0}


def tcp_counters():
    return parse_tcp(run("/usr/sbin/netstat", "-s", "-p", "tcp"))
