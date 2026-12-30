"""
nettest - find out WHERE a flaky home connection is dropping or stalling traffic.

  python nettest.py                 full diagnosis, about 90 seconds
  python nettest.py --grid          loss at each download speed, about 3 minutes
  python nettest.py --watch 60      watch for 60 minutes (run while racing/streaming)

Path tested:  this PC -> your router -> AT&T gateway -> AT&T network -> internet

Windows and macOS (use python3 there). Standard library only, no admin rights needed. Reports go to ./reports.
A full run moves a lot of data (up to roughly 2-3 GB on a gigabit line).
"""
import argparse
import concurrent.futures as cf
import ctypes as C
import datetime as dt
import http.client
import ipaddress
import json
import os
import random
import re
import socket
import ssl
import statistics
import struct
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "nettest/1.0", "Accept-Encoding": "identity"}
TRACE_TARGET = "1.1.1.1"
ENDPOINTS = {"Cloudflare": "1.1.1.1", "Google": "8.8.8.8", "Quad9": "9.9.9.9"}
STUN = {"Cloudflare": ("stun.cloudflare.com", 3478), "Google": ("stun.l.google.com", 19302)}
SITES = ["www.reddit.com", "v.redd.it", "www.iracing.com", "members-ng.iracing.com",
         "open.spotify.com", "audio-fa.scdn.co", "www.google.com", "www.cloudflare.com"]
DOWNLOADS = {
    "Cloudflare": "https://speed.cloudflare.com/__down?bytes=50000000",
    "CacheFly": "http://cachefly.cachefly.net/100mb.test",
    "Google": "https://dl.google.com/dl/android/studio/install/3.4.1.0/android-studio-ide-183.5522156-windows.exe",
    "Hetzner-VA": "https://ash-speed.hetzner.com/100MB.bin",
    "OVH-US": "https://proof.ovh.us/files/100Mb.dat",
}

_log_lines = []
_print_lock = threading.Lock()


def say(text=""):
    with _print_lock:
        print(text, flush=True)
        _log_lines.append(text)


# ---------------------------------------------------------------- ICMP (Windows API)
class IPOpt(C.Structure):
    _fields_ = [("Ttl", C.c_ubyte), ("Tos", C.c_ubyte), ("Flags", C.c_ubyte),
                ("OptionsSize", C.c_ubyte), ("OptionsData", C.c_void_p)]


class EchoReply(C.Structure):
    _fields_ = [("Address", C.c_uint32), ("Status", C.c_uint32), ("Rtt", C.c_uint32),
                ("DataSize", C.c_ushort), ("Reserved", C.c_ushort),
                ("Data", C.c_void_p), ("Options", IPOpt)]


WINDOWS, MAC = sys.platform == "win32", sys.platform == "darwin"
_icmp = C.WinDLL("iphlpapi", use_last_error=True) if WINDOWS else None
if WINDOWS:
    _icmp.IcmpCreateFile.restype = C.c_void_p
    _icmp.IcmpCloseHandle.argtypes = [C.c_void_p]
    _icmp.IcmpSendEcho.argtypes = [C.c_void_p, C.c_uint32, C.c_char_p, C.c_ushort,
                                   C.c_void_p, C.c_void_p, C.c_uint32, C.c_uint32]
    _icmp.IcmpSendEcho.restype = C.c_uint32
OK, TTL_EXPIRED = 0, 11013


def ping(ip, ttl=128, size=32, timeout=900, df=False):
    """Return (status, responder_ip, rtt_ms). status None = no reply."""
    handle = _icmp.IcmpCreateFile()
    try:
        opt = IPOpt(ttl, 0, 2 if df else 0, 0, None)
        buf = C.create_string_buffer(C.sizeof(EchoReply) + size + 64)
        dest = struct.unpack("<I", socket.inet_aton(ip))[0]
        n = _icmp.IcmpSendEcho(handle, dest, b"n" * size, size, C.byref(opt), buf, len(buf), timeout)
        if not n:
            return None, None, None
        r = EchoReply.from_buffer(buf)
        return r.Status, socket.inet_ntoa(struct.pack("<I", r.Address)), r.Rtt
    finally:
        _icmp.IcmpCloseHandle(handle)


class Pinger:
    """Pings every target at a fixed rate; slow replies never lower the rate."""

    def __init__(self, targets, big, rate=10, on_result=None):
        self.targets, self.big, self.rate, self.on_result = targets, big, rate, on_result
        self.results = {name: [] for name in targets}   # (time, rtt or None, is_big)
        self.stop = threading.Event()
        self.threads = [threading.Thread(target=self._run, args=(n, i), daemon=True)
                        for n in targets for i in range(rate)]

    def _run(self, name, slot):
        ip, ttl = self.targets[name]
        due = time.perf_counter() + slot / self.rate
        while not self.stop.wait(max(0, due - time.perf_counter())):
            # Alternate small and full-size: marginal cables damage big packets first. "Full-size"
            # must fit the measured path limit, or an MTU limit looks like random packet loss.
            is_big = bool(int(due) % 2)
            sent_at = time.time()
            status, _, rtt = ping(ip, ttl, self.big if is_big else 32)
            good = status == OK or (ttl < 128 and status == TTL_EXPIRED)
            item = (sent_at, rtt if good else None, is_big)
            self.results[name].append(item)
            if self.on_result:
                self.on_result(name, item)
            due = max(due + 1, time.perf_counter() - 1)

    def __enter__(self):
        for t in self.threads:
            t.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        for t in self.threads:
            t.join(2)

    def summary(self):
        return {n: ping_stats(r) for n, r in self.results.items()}


def find_outages(results):
    """Moments when EVERY internet host went silent together: [(start, seconds)]."""
    probes = sorted((r[0], r[1] is not None, n) for n, rs in results.items() if n.startswith("net:") for r in rs)
    out, run = [], []
    for t, ok, name in probes + [(probes[-1][0], True, "")] if probes else []:
        if not ok:
            run.append((t, name))
            continue
        if run and t - run[0][0] >= 0.3 and len({n for _, n in run}) >= 2:
            out.append((run[0][0], round(t - run[0][0], 2)))
        run = []
    return out


def ping_stats(results):
    rtts = sorted(r[1] for r in results if r[1] is not None)
    sent, lost = len(results), len(results) - len(rtts)
    by_size = {k: sum(r[1] is None for r in results if len(r) > 2 and r[2] == b)
               for k, b in (("lost_small", False), ("lost_big", True))}
    if not rtts:
        return dict(sent=sent, lost=lost, loss=100.0 if sent else 0.0, avg=None, p95=None, max=None, **by_size)
    return dict(sent=sent, lost=lost, loss=100 * lost / sent, avg=statistics.mean(rtts),
                p95=rtts[min(len(rtts) - 1, int(.95 * len(rtts)))], max=rtts[-1], **by_size)


# ---------------------------------------------------------------- local machine / gateway
def powershell(script, timeout=40):
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, text=True, timeout=timeout, errors="replace")
    return p.stdout.strip()


def ps_json(script):
    try:
        data = json.loads(powershell(script) or "[]")
        return data if isinstance(data, list) else [data]
    except Exception:
        return []


def adapter_info():
    got = ps_json(
        "$r=Get-NetRoute -DestinationPrefix 0.0.0.0/0 | Sort-Object {$_.RouteMetric+$_.ifMetric} | Select-Object -First 1;"
        "$a=Get-NetAdapter -InterfaceIndex $r.ifIndex;"
        "[pscustomobject]@{router=$r.NextHop;name=$a.Name;desc=$a.InterfaceDescription;speed=$a.LinkSpeed;"
        "media=$a.MediaType;driver=$a.DriverVersion;driverDate=$a.DriverDate;"
        "dns=@((Get-DnsClientServerAddress -InterfaceIndex $r.ifIndex -AddressFamily IPv4).ServerAddresses)} | ConvertTo-Json")
    if not got:
        sys.exit("No default route found - this PC has no active network connection.")
    return got[0]


def link_drops():
    """Ethernet link-down events in 14 days, ignoring those next to a boot, shutdown or resume."""
    return ps_json(
        "$s=(Get-Date).AddDays(-14);"
        "$e=Get-WinEvent -FilterHashtable @{LogName='System';StartTime=$s} -ErrorAction SilentlyContinue;"
        "$b=@($e|?{$_.ProviderName -match 'Kernel-General|Kernel-Power|Power-Troubleshooter' -and $_.Id -in 12,13,1,42,107,506,507}|%{$_.TimeCreated});"
        "$d=@($e|?{$_.ProviderName -match '^(e\\d|rt|igc|aq)' -and $_.Id -in 27,4,10400 -and $_.Message -match 'disconnect|down|reset'}|"
        "?{$t=$_.TimeCreated; -not ($b|?{[math]::Abs(($_-$t).TotalSeconds) -lt 90})}|%{$_.TimeCreated.ToString('yyyy-MM-dd HH:mm:ss')});"
        "ConvertTo-Json @($d)")


def nic_counters(name):
    got = ps_json(f"Get-NetAdapterStatistics -Name '{name}' | Select-Object ReceivedPacketErrors,"
                  "ReceivedDiscardedPackets,OutboundPacketErrors,OutboundDiscardedPackets,"
                  "ReceivedUnicastPackets | ConvertTo-Json")
    return {k: int(v or 0) for k, v in got[0].items()} if got else {}


def gateway_counters(ip):
    """AT&T gateways publish error counters on their status pages without a login."""
    out = {}
    for side, page in (("fiber side", "broadbandstatistics"), ("LAN side", "lanstatistics")):
        try:
            html = urllib.request.urlopen(f"http://{ip}/cgi-bin/{page}.ha", timeout=6).read().decode("utf8", "replace")
        except Exception:
            continue
        section = ""
        for m in re.finditer(r"<h2[^>]*>(.*?)</h2>|<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
            if m.group(1) is not None:
                section = re.sub(r"<[^>]+>|\s+", " ", m.group(1)).strip()
                continue
            cells = [re.sub(r"<[^>]+>|&nbsp;|\s+", " ", c).strip()
                     for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", m.group(2), re.S | re.I)]
            if len(cells) > 1 and re.search(r"error|drop|discard|collision", cells[0], re.I):
                nums = [int(c) for c in cells[1:] if c.isdigit()]
                if nums:
                    out[f"{side} / {section} / {cells[0]}"] = sum(nums)
    return out


class _TcpStats(C.Structure):
    _fields_ = [(n, C.c_uint32) for n in
                "algo rtomin rtomax maxconn active passive fails resets estab insegs outsegs retrans inerrs outrsts conns".split()]


def tcp_counters():
    s = _TcpStats()
    _icmp.GetTcpStatistics(C.byref(s))
    return {"out": s.outsegs, "retrans": s.retrans}


if MAC:
    from nettest_mac import adapter_info, link_drops, nic_counters, ping, tcp_counters  # noqa: F811


def path_packets(gateway, nic):
    """Packets that entered the gateway from AT&T, left it for the router, and reached this PC."""
    def page(name, marker):
        try:
            html = urllib.request.urlopen(f"http://{gateway}/cgi-bin/{name}.ha", timeout=8).read().decode("utf8", "replace")
        except Exception:
            return ""
        return html.split(marker, 1)[1] if marker in html else ""   # headings recur in the help text

    def first_row(html, label):
        m = re.search(r"<t[hd][^>]*>\s*" + label + r"\s*</t[hd]>(.*?)</tr>", html, re.S | re.I)
        nums = re.findall(r"<td[^>]*>\s*(\d+)\s*</td>", m.group(1), re.I) if m else []
        return sum(map(int, nums)) if nums else None
    with cf.ThreadPoolExecutor(3) as ex:
        wan = ex.submit(page, "broadbandstatistics", "Ethernet Status")
        lan = ex.submit(page, "lanstatistics", "LAN Ethernet Statistics Table")
        pc = ex.submit(nic_counters, nic)
        return dict(gateway_in=first_row(wan.result(), "Receive Packets"),
                    gateway_out=first_row(lan.result(), "Transmit Packets"),
                    pc_in=pc.result().get("ReceivedUnicastPackets"))


def discover_path(router):
    """Fast parallel traceroute. Returns [(ttl, ip)] and the named targets to ping."""
    def probe(ttl):
        for _ in range(3):
            st, ip, _rtt = ping(TRACE_TARGET, ttl)
            if ip:
                return ttl, ip, st
        return ttl, None, None
    with cf.ThreadPoolExecutor(16) as ex:
        hops = list(ex.map(probe, range(1, 17)))
    path = []
    for ttl, ip, st in hops:
        path.append((ttl, ip))
        if st == OK:
            break

    def target(ttl, ip):
        # Prefer a direct ping; if the hop ignores those, use an expiring packet instead.
        direct = sum(ping(ip)[0] == OK for _ in range(3))
        return (ip, 128) if direct == 3 else (TRACE_TARGET, ttl)

    targets = {"router": (router, 128)}
    gateway = None
    for ttl, ip in path:
        if not ip or ip == router or ip == TRACE_TARGET:
            continue
        addr = ipaddress.ip_address(ip)
        if ttl == 2 and addr.is_private:
            gateway = ip
            targets["gateway"] = (ip, 128)
        elif addr.is_global:
            targets["isp"] = target(ttl, ip)
            break
    targets.update({f"net:{n}": (ip, 128) for n, ip in ENDPOINTS.items()})
    return path, targets, gateway


# ---------------------------------------------------------------- light tests (run together)
MTU_STEPS = (1500, 1492, 1480, 1472, 1460, 1440, 1420, 1400, 1380, 1360, 1300, 1200)


def test_mtu(targets):
    """Largest unfragmented packet that reaches each hop."""
    names = [n for n in targets if n != "isp"]

    def fits(job):
        name, size = job
        return any(ping(targets[name][0], size=size - 28, df=True, timeout=600)[0] == OK for _ in range(3))
    jobs = [(n, m) for n in names for m in MTU_STEPS]
    with cf.ThreadPoolExecutor(20) as ex:
        good = [job for job, ok in zip(jobs, ex.map(fits, jobs)) if ok]
    return {n: max((m for name, m in good if name == n), default=None) for n in names}


def big_payload(mtu):
    return min([v for v in mtu.values() if v] or [1200]) - 28


def dns_query(server, name, timeout=2.0):
    qid = random.randrange(65536)
    q = struct.pack(">HHHHHH", qid, 0x100, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0" + struct.pack(">HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        t = time.perf_counter()
        try:
            s.sendto(q, (server, 53))
            while True:
                if s.recv(2048)[:2] == q[:2]:
                    return (time.perf_counter() - t) * 1000
        except OSError:
            return None


def test_dns(servers, seconds):
    def one(server):
        end, res, i = time.time() + seconds, [], 0
        while time.time() < end:
            res.append((0, dns_query(server, SITES[i % len(SITES)])))
            i += 1
            time.sleep(0.25)
        return ping_stats(res)
    with cf.ThreadPoolExecutor(len(servers)) as ex:
        return dict(zip(servers, ex.map(one, servers)))


def test_udp_flows(seconds, flows=24, per_sec=2):
    """
    UDP echo (STUN) over many separate flows. Racing traffic is UDP, and ISPs pin each
    flow to one of several parallel links: one bad link kills SOME flows, not all of them.
    """
    def server(item):
        label, (host, port) = item
        try:
            addr = (socket.gethostbyname(host), port)
        except OSError:
            return label, None
        socks = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(flows)]
        for s in socks:
            s.bind(("", 0))
            s.settimeout(0.2)
        pending, rtts = [dict() for _ in socks], [[] for _ in socks]
        sent, done = [0] * flows, threading.Event()

        def receiver(i):
            while not done.is_set():
                try:
                    data = socks[i].recv(2048)
                except OSError:
                    continue
                t0 = pending[i].pop(data[8:20], None)
                if t0:
                    rtts[i].append((time.perf_counter() - t0) * 1000)
        rx = [threading.Thread(target=receiver, args=(i,), daemon=True) for i in range(flows)]
        for t in rx:
            t.start()
        start, k, total = time.perf_counter(), 0, int(seconds * per_sec * flows)
        while k < total:
            i, tid = k % flows, os.urandom(12)
            pending[i][tid] = time.perf_counter()
            try:
                socks[i].sendto(struct.pack(">HHI", 1, 0, 0x2112A442) + tid, addr)
            except OSError:
                pass
            sent[i] += 1
            k += 1
            time.sleep(max(0, start + k / (per_sec * flows) - time.perf_counter()))
        time.sleep(1.5)
        done.set()
        for t in rx:
            t.join(1)
        for s in socks:
            s.close()
        per_flow = [100 * (1 - len(rtts[i]) / sent[i]) for i in range(flows)]
        every = [r for flow in rtts for r in flow]
        lost = sum(sent) - len(every)
        return label, dict(sent=sum(sent), lost=lost, loss=100 * lost / sum(sent),
                           jitter=statistics.pstdev(every) if len(every) > 1 else None,
                           bad_flows=sum(p >= 15 for p in per_flow), flows=flows,
                           flow_loss=[round(p, 1) for p in per_flow])
    with cf.ThreadPoolExecutor(len(STUN)) as ex:
        return {k: v for k, v in ex.map(server, STUN.items()) if v}


def connect_time(ip, port=443, timeout=5):
    t = time.perf_counter()
    try:
        socket.create_connection((ip, port), timeout).close()
        return (time.perf_counter() - t) * 1000
    except OSError:
        return None


def test_connects(seconds):
    """New TCP connections to the sites you use. ~1000 ms+ means the first packet was lost."""
    def site(host):
        try:
            ip = socket.gethostbyname(host)
        except OSError:
            return dict(sent=0, failed=0, slow=0, avg=None, dns_failed=True)
        times, end = [], time.time() + seconds
        while time.time() < end:
            times.append(connect_time(ip))
            time.sleep(0.5)
        good = [t for t in times if t is not None]
        return dict(sent=len(times), failed=len(times) - len(good), slow=sum(t > 900 for t in good),
                    avg=statistics.mean(good) if good else None, dns_failed=False)
    with cf.ThreadPoolExecutor(len(SITES)) as ex:
        return dict(zip(SITES, ex.map(site, SITES)))


def test_many_connections(count=120):
    """Hold many connections open at once, as a busy household does (router session limits)."""
    ips = []
    for host in ("www.google.com", "www.cloudflare.com", "www.reddit.com", "www.microsoft.com"):
        try:
            ips.append(socket.gethostbyname(host))
        except OSError:
            pass
    if not ips:
        return dict(count=0, failed=0, slow=0)

    def one(i):
        t = time.perf_counter()
        try:
            return socket.create_connection((ips[i % len(ips)], 443), 5), (time.perf_counter() - t) * 1000
        except OSError:
            return None, None
    with cf.ThreadPoolExecutor(count) as ex:
        res = list(ex.map(one, range(count)))
    for s, _ in res:
        if s:
            s.close()
    return dict(count=count, failed=sum(s is None for s, _ in res), slow=sum((t or 0) > 900 for _, t in res))


# ---------------------------------------------------------------- throughput
def download(label, seconds, max_bytes=None, cap_mbps=None):
    """longest_stall = gap inside a transfer; longest_wait = delay before a response starts."""
    total, stall, wait, active, error = 0, 0.0, 0.0, 0.0, None
    start = time.perf_counter()
    deadline, buf = start + seconds, bytearray(1 << 18)
    headers = {**UA, "Range": f"bytes=0-{max_bytes - 1}"} if max_bytes else UA
    while time.perf_counter() < deadline and not error:
        asked, last = time.perf_counter(), None
        try:
            with urllib.request.urlopen(urllib.request.Request(DOWNLOADS[label], headers=headers), timeout=5) as r:
                began = last = time.perf_counter()
                wait = max(wait, last - asked)
                while last < deadline and not (max_bytes and total >= max_bytes):
                    n = r.readinto(buf)
                    now = time.perf_counter()
                    stall = max(stall, now - last)
                    last = now
                    total += n
                    if not n:
                        break
                    if cap_mbps:   # reading slowly makes the sender slow down
                        time.sleep(max(0, total * 8 / 1e6 / cap_mbps - (time.perf_counter() - start)))
                        last = time.perf_counter()
                active += last - began
        except Exception as e:
            now = time.perf_counter()
            error = f"{type(e).__name__}: {e}"
            if last is None:
                wait = max(wait, now - asked)
            else:
                stall, active = max(stall, now - last), active + now - began
        if max_bytes:
            break
    refused = bool(error) and "429" in error   # the server limits repeat tests; not a network fault
    return dict(server=label, mbps=total * 8 / 1e6 / active if active else 0.0, bytes=total, refused=refused,
                longest_stall=stall, longest_wait=wait, error=error)


def upload(seconds):
    total, began, error = 0, time.perf_counter(), None
    deadline, block, size = began + seconds, os.urandom(1 << 16), 25_000_000
    try:
        while time.perf_counter() < deadline:
            conn = http.client.HTTPSConnection("speed.cloudflare.com", timeout=5, context=ssl.create_default_context())
            conn.request("POST", "/__up", headers={**UA, "Content-Length": str(size)})
            sent = 0
            while sent < size and time.perf_counter() < deadline:
                part = block[:size - sent]
                conn.send(part)
                sent += len(part)
                total += len(part)
            if sent >= size:
                conn.getresponse().read()
            conn.close()
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
    return dict(server="Cloudflare", mbps=total * 8 / 1e6 / (time.perf_counter() - began), error=error)


def parallel_streams(fn, args_list):
    with cf.ThreadPoolExecutor(len(args_list)) as ex:
        return list(ex.map(lambda a: fn(*a), args_list))


# ---------------------------------------------------------------- diagnosis
NAMES = {"router": "your router", "gateway": "AT&T gateway", "isp": "AT&T first hop"}


def pretty(name):
    return NAMES.get(name) or name.replace("net:", "") + " (internet)"


def lossy(stat, pct=1.0):
    return bool(stat) and stat["lost"] >= 2 and stat["loss"] >= pct


def locate_loss(stats, pct=1.0):
    """First segment where loss starts AND carries on to the internet. None = no loss."""
    nets = [v for k, v in stats.items() if k.startswith("net:")]
    bad = sum(lossy(v, pct) for v in nets)
    if lossy(stats.get("router"), pct) and bad:
        return "lan"
    if bad < 2:
        return "one-endpoint" if bad else None
    if lossy(stats.get("gateway"), pct):
        return "router-gateway"
    if lossy(stats.get("isp"), pct):
        return "isp-access"
    return "isp-core"


WHERE = {
    "lan": ("between this PC and your router",
            "Swap the PC's Ethernet cable and use a different router port. If it persists, the router or PC network card is suspect."),
    "router-gateway": ("between your router and the AT&T gateway",
                       "Swap the cable from the router's WAN port to the gateway, try another gateway port, and update/reboot the router."),
    "isp-access": ("just past the AT&T gateway (the gateway itself, the fiber, or AT&T's first hop)",
                   "Your router and cables are clean up to the gateway. Reboot the gateway/ONT, then give AT&T this report."),
    "isp-core": ("deeper in AT&T's network or its connections to the internet",
                 "Your home and the first AT&T hop are clean. Give AT&T this report; a VPN that avoids the path is a workaround."),
}


def diagnose(d):
    """Return list of (severity, title, evidence, action); severity 3=cause 2=likely 1=note."""
    f = []
    phases = d["ping"]
    for phase, label in (("idle", "while idle"), ("medium", "at only a third of line speed"), ("download", "during heavy download"), ("upload", "during heavy upload")):
        stats = phases.get(phase, {})
        full = phase in ("download", "upload")
        where = locate_loss(stats, 3.0 if full else 1.0)   # a full line always drops a little
        cuts = d.get("outages", {}).get(phase, [])
        if cuts:
            near = "router" if lossy(stats["router"], 3) else "gateway" if lossy(stats.get("gateway"), 3) else None
            f.append((2 if full else 3, f"The whole internet went silent {label}",
                      f"{len(cuts)} time(s), longest {max(c[1] for c in cuts):.1f}s; "
                      + (f"{pretty(near)} also lost pings" if near else "your router and gateway kept answering"),
                      "Total cut-outs like this freeze video, music and iRacing together. "
                      + ("Look at the home side first." if near else "The fault is in the gateway, the fiber, or AT&T.")))
        ev = ", ".join(f"{pretty(n)} {s['loss']:.1f}%" for n, s in stats.items())
        small = sum(s["lost_small"] for s in stats.values())
        big = sum(s["lost_big"] for s in stats.values())
        if where in WHERE and big > 20 and small < big * .05:
            f.append((2, f"Only full-size packets are lost {label}: {WHERE[where][0]}", ev,
                      "Small packets are fine, so this is a size limit or a marginal cable, not general loss."))
        elif where in WHERE:
            place, action = WHERE[where]
            f.append((2 if full else 3, f"Packet loss {label}: {place}", ev, action))
        elif where == "one-endpoint":
            f.append((1, f"Loss {label} to only one internet host (probably that host, not you)", ev, "None."))

    k = d.get("packets") or {}
    nets = [v["loss"] for n, v in phases.get("download", {}).items() if n.startswith("net:")]
    if len(k) == 3 and k["gateway_in"] > 50000 and nets and statistics.median(nets) >= 2:
        inside, after = (100 * (1 - k[b] / k[a]) for a, b in (("gateway_in", "gateway_out"), ("gateway_out", "pc_in")))
        ev = f"{k['gateway_in']:,} into gateway, {k['gateway_out']:,} out, {k['pc_in']:,} reached this computer"
        if inside < 0.7 and after < 0.7:
            f.append((2, "The loss under load happens before your AT&T gateway", ev,
                      "Your router, cables and computer passed on what arrived. The loss is on the fiber or in AT&T's network."))
        elif inside >= 0.7:
            f.append((2, "Packets are disappearing inside the AT&T gateway", ev, "Reboot the gateway; if it repeats, ask AT&T to replace it."))
        else:
            f.append((1, "Fewer packets reached this computer than left the gateway", ev,
                      "Either other devices were using the line, or the router is dropping packets. Repeat with other devices idle."))

    udp = d["udp"]
    for label, u in udp.items():
        if 2 <= u["bad_flows"] < u["flows"] * .75:
            others_bad = any(o["bad_flows"] >= 2 for k, o in udp.items() if k != label)
            f.append((3 if others_bad else 2, f"Some connections are bad while others are perfect ({label})",
                      f"{u['bad_flows']} of {u['flows']} UDP flows lost 15%+ of packets; the rest did not",
                      "Matches 'sometimes fast, sometimes KBPS'. Typical of one faulty link in a bundle inside the ISP. Give AT&T this report."))
    if len(udp) > 1 and all(u["loss"] >= 1 and u["lost"] >= 5 for u in udp.values()):
        f.append((2, "UDP packet loss (the kind of traffic iRacing uses)",
                  ", ".join(f"{k} {u['loss']:.1f}%" for k, u in udp.items()), "See where the ping loss starts, above."))

    idle = phases.get("idle", {})
    for phase in ("download", "upload"):
        stats = phases.get(phase, {})
        rise = {n: s["p95"] - idle[n]["p95"] for n, s in stats.items()
                if s["p95"] is not None and idle.get(n, {}).get("p95") is not None}
        nets = [v for k, v in rise.items() if k.startswith("net:")]
        if nets and statistics.median(nets) >= 40:
            first = next((n for n in ("router", "gateway", "isp") if rise.get(n, 0) >= 30), None)
            f.append((2, f"Latency balloons during heavy {phase} (bufferbloat)",
                      ", ".join(f"{pretty(n)} +{v:.0f} ms" for n, v in rise.items()),
                      "Turn on QoS/SQM on the router and cap it about 10% under line speed."
                      + (f" The delay first shows at {pretty(first)}." if first else "")))

    nic = d["nic_delta"]
    errs = nic.get("ReceivedPacketErrors", 0) + nic.get("OutboundPacketErrors", 0)
    if errs:
        f.append((3 if errs >= 20 else 2, "This PC's network card logged damaged packets during the test",
                  f"{errs} errors in {nic.get('ReceivedUnicastPackets', 0):,} packets received",
                  "Replace the PC's Ethernet cable first, then try another router port, then update the network driver."))
    elif d["nic_total"].get("ReceivedPacketErrors", 0):
        f.append((1, "This PC's network card has older receive errors, none during this test",
                  f"{d['nic_total']['ReceivedPacketErrors']} since boot", "Worth a cable swap if errors keep growing."))
    if d["link_drops"]:
        f.append((3 if len(d["link_drops"]) > 2 else 2, "The Ethernet link dropped outside of reboots/sleep",
                  f"{len(d['link_drops'])} times in 14 days, latest {d['link_drops'][0]}",
                  "Replace the cable, try another router port, update the network driver."))
    speed = d["adapter"].get("speed", "")
    if re.match(r"(10|100) Mbps", speed):
        f.append((3, f"Ethernet link is only running at {speed}", "Expected 1 Gbps or more", "Replace the cable."))
    for k, v in d["gateway_delta"].items():
        if v:
            f.append((2, "AT&T gateway counted new errors or drops during the test", f"{k}: +{v}",
                      "LAN side points to the router-gateway cable; fiber side points to AT&T."))

    for host, c in d["connects"].items():
        c["host"] = host
    bad = [c for c in d["connects"].values() if c["failed"] + c["slow"] >= 2 or c["dns_failed"]]
    if bad:
        f.append((3 if len(bad) > 2 else 2, "New connections stall or fail",
                  "; ".join(f"{c['host']}: {c['failed']} failed, {c['slow']} slow of {c['sent']}" for c in bad),
                  "Matches videos and Spotify hanging before they start."))
    m = d["many"]
    if m["failed"] + m["slow"] > m["count"] * .05:
        f.append((2, "Trouble when many connections open at once",
                  f"{m['failed']} failed and {m['slow']} slow of {m['count']}",
                  "Points to a router or gateway session limit: reboot both, update router firmware, turn off its DoS protection to test."))
    configured = d["adapter"]["dns"]
    bad_dns = [(s, r) for s, r in d["dns"].items() if s in configured and lossy(r, 3)]
    if bad_dns:
        f.append((2, "DNS lookups are timing out", ", ".join(f"{s} {r['loss']:.0f}% lost" for s, r in bad_dns),
                  "If ping loss is also reported, fix that first. Otherwise change DNS servers."))
    mtu = d["mtu"]
    nets = [v for k, v in mtu.items() if k.startswith("net:") and v]
    if nets and max(nets) < 1492:
        at_router = mtu.get("router") == 1500 and (mtu.get("gateway") or 1500) < 1492
        f.append((2, f"Packets over {max(nets)} bytes cannot get through" + (" your router's internet port" if at_router else ""),
                  ", ".join(f"{pretty(n)} {v}" for n, v in mtu.items()),
                  ("In the router's internet/WAN settings set MTU to 1500 and check no VPN client is on. " if at_router else "Check the WAN MTU. ")
                  + "This can stall some apps, but on its own does not explain problems that come and go."))

    single = [s for s in d["single"] if s["bytes"]]
    if single:
        best = max(s["mbps"] for s in single)
        slow = [s for s in single if s["mbps"] < best * .05 or s["mbps"] < 5]
        if slow:
            f.append((3 if len(slow) > 1 else 2, "Some downloads crawl while others are fast",
                      ", ".join(f"{s['server']} {s['mbps']:.1f} Mbps" for s in single),
                      "One slow server can be that server; several slow ones point to loss on the path."))
    for rows, label, sev in ((d["single"], "with nothing else running", 3), (d["multi"], "while the line was full", 1)):
        stalled = [s for s in rows if s["longest_stall"] >= 1]
        if stalled:
            f.append((sev if len(stalled) > 1 else min(sev, 2), f"Downloads froze mid-transfer {label}",
                      ", ".join(f"{s['server']} {s['longest_stall']:.1f}s" for s in stalled),
                      "The same stall you see in video." if sev > 1 else "Streams compete when the line is full, so this alone is weak evidence."))
    waited = [s for s in d["single"] if s["longest_wait"] >= 2]
    if waited:
        f.append((2 if len(waited) > 1 else 1, "Slow to start a download",
                  ", ".join(f"{s['server']} {s['longest_wait']:.1f}s" for s in waited),
                  "If it is only one server, it may be that server limiting repeat requests."))
    if d["retrans_pct"] > 3:
        f.append((2, "This PC had to resend a lot of data during upload", f"{d['retrans_pct']:.1f}% of packets",
                  "Packets are being lost in the upload direction."))
    if d["adapter"].get("wifi"):
        f = [(s, t, e, a.replace("Swap the PC's Ethernet cable and use a different router port. If it persists, the router or PC network card is suspect.",
                                 "This Mac is on Wi-Fi, so the Wi-Fi itself is the first suspect. Plug in Ethernet and test again."))
             for s, t, e, a in f]
        f.append((1, "This computer is on Wi-Fi", "Loss to your router here can be Wi-Fi alone",
                  "Compare with a wired computer before blaming anything past the router."))
    return sorted(f, key=lambda x: -x[0])


# ---------------------------------------------------------------- output
def table(stats):
    say(f"   {'':<24}{'sent':>6}{'lost':>6}{'loss':>8}{'avg':>8}{'p95':>8}{'max':>8}  (ms)")
    for n, s in stats.items():
        ms = [f"{s[k]:.0f}" if s[k] is not None else "-" for k in ("avg", "p95", "max")]
        say(f"   {pretty(n):<24}{s['sent']:>6}{s['lost']:>6}{s['loss']:>7.1f}%{ms[0]:>8}{ms[1]:>8}{ms[2]:>8}")


def show_outages(outages):
    for start, secs in outages:
        say(f"   ** whole internet silent for {secs:.1f}s at {dt.datetime.fromtimestamp(start):%H:%M:%S}")


def show_streams(rows):
    for s in rows:
        say(f"   {s['server']:<14}{s['mbps']:>8.1f} Mbps   longest freeze {s['longest_stall'] * 1000:.0f} ms, "
            f"wait to start {s['longest_wait'] * 1000:.0f} ms{'   ' + s['error'] if s['error'] else ''}")


def save(kind, data):
    folder = os.path.join(HERE, "reports")
    os.makedirs(folder, exist_ok=True)
    base = os.path.join(folder, f"{kind}-{dt.datetime.now():%Y%m%d-%H%M%S}")
    with open(base + ".json", "w", encoding="utf8") as fh:
        json.dump(data, fh, indent=1, default=str)
    with open(base + ".txt", "w", encoding="utf8") as fh:
        fh.write("\n".join(_log_lines))
    print(f"\nSaved {base}.txt and .json")


# ---------------------------------------------------------------- modes
def load_tests(d, targets, big):
    say("\n[3] One download at a time, a fresh connection to each server (4s each)")
    d["single"] = [download(n, 4) for n in DOWNLOADS]
    show_streams(d["single"])

    say("\n[4a] Medium download, capped near 300 Mbps (12s): a healthy line loses nothing here")
    with Pinger(targets, big) as p:
        d["medium"] = parallel_streams(download, [("Google", 12, None, 150)] * 2)
    d["ping"]["medium"], d["outages"]["medium"] = p.summary(), find_outages(p.results)
    show_streams(d["medium"])
    table(d["ping"]["medium"])
    show_outages(d["outages"]["medium"])

    say("\n[4b] Heavy download, 8 streams, while pinging every hop (12s)")
    # Several companies' servers on purpose: a single one can hide loss that a mix reveals.
    mix = ["Google"] * 2 + ["CacheFly"] * 3 + ["Hetzner-VA", "OVH-US", "Cloudflare"]
    count_at = d["gateway"] or d["adapter"]["router"]
    before = path_packets(count_at, d["adapter"]["name"])
    with Pinger(targets, big) as p:
        d["multi"] = parallel_streams(download, [(n, 12) for n in mix])
    time.sleep(3)   # let the gateway's counters catch up
    after = path_packets(count_at, d["adapter"]["name"])
    d["packets"] = {k: after[k] - before[k] for k in after if after[k] is not None and before[k] is not None}
    d["ping"]["download"], d["outages"]["download"] = p.summary(), find_outages(p.results)
    show_streams(d["multi"])
    say(f"   Total {sum(s['bytes'] for s in d['multi']) * 8 / 1e6 / 12:.0f} Mbps averaged over the test")
    table(d["ping"]["download"])
    show_outages(d["outages"]["download"])
    if len(d["packets"]) == 3:
        k = d["packets"]
        say(f"   Packet count: {k['gateway_in']:,} into gateway -> {k['gateway_out']:,} out of gateway -> {k['pc_in']:,} into this computer")

    say("\n[5] Heavy upload, 4 streams, while pinging every hop (10s)")
    tcp0 = tcp_counters()
    with Pinger(targets, big) as p:
        d["up"] = parallel_streams(upload, [(10,)] * 4)
    tcp1 = tcp_counters()
    d["ping"]["upload"], d["outages"]["upload"] = p.summary(), find_outages(p.results)
    d["retrans_pct"] = 100 * (tcp1["retrans"] - tcp0["retrans"]) / max(1, tcp1["out"] - tcp0["out"])
    say(f"   Total {sum(s['mbps'] for s in d['up']):.0f} Mbps, {d['retrans_pct']:.2f}% of packets resent")
    for s in d["up"]:
        if s["error"]:
            say(f"   stream error: {s['error']}")
    table(d["ping"]["upload"])
    show_outages(d["outages"]["upload"])


def full_run():
    d, t0 = {"started": dt.datetime.now().isoformat()}, time.time()
    say(f"NETWORK DIAGNOSIS  {dt.datetime.now():%Y-%m-%d %H:%M}\n")
    ex = cf.ThreadPoolExecutor(8)
    drops = ex.submit(link_drops)
    d["adapter"] = a = adapter_info() or sys.exit("No default route found - not connected.")
    path, targets, gateway = discover_path(a["router"])
    d["path"], d["targets"], d["gateway"] = path, targets, gateway
    say(f"[1] Your setup\n   {a['desc']} at {a['speed']}, driver {a['driver']}")
    say("   Path: this PC -> " + " -> ".join(ip or "?" for _, ip in path))
    if gateway:
        say(f"   Double NAT: your router sits behind the gateway at {gateway} (fine in itself)")
    note_if_direct(a["router"], gateway, a["name"])
    nic0, gw0 = ex.submit(nic_counters, a["name"]), ex.submit(gateway_counters, gateway or a["router"])
    nic0, gw0 = nic0.result(), gw0.result()

    d["mtu"] = test_mtu(targets)
    big = big_payload(d["mtu"])
    say(f"   Largest packet: " + ", ".join(f"{pretty(k)} {v}" for k, v in d["mtu"].items()))
    if WINDOWS and "iracingsim" in subprocess.run(["tasklist"], capture_output=True, text=True, errors="replace").stdout.lower():
        say("   WARNING: iRacing is running. The heavy tests will disturb a race.")

    say("\n[2] Idle: ping every hop, UDP, DNS and new connections together (20s)")
    d["ping"] = {}
    dns_servers = list(dict.fromkeys(a["dns"] + [a["router"], "8.8.8.8"]))
    with Pinger(targets, big) as p:
        jobs = {"udp": ex.submit(test_udp_flows, 20), "dns": ex.submit(test_dns, dns_servers, 20),
                "connects": ex.submit(test_connects, 20)}
        for k, j in jobs.items():
            d[k] = j.result()
    d["ping"]["idle"], d["outages"] = p.summary(), {"idle": find_outages(p.results)}
    table(d["ping"]["idle"])
    show_outages(d["outages"]["idle"])
    for k, u in d["udp"].items():
        say(f"   UDP to {k}: {u['loss']:.1f}% lost of {u['sent']}, {u['bad_flows']}/{u['flows']} bad flows, jitter {u['jitter'] or 0:.1f} ms")
    for s, r in d["dns"].items():
        say(f"   DNS {s}: {r['lost']} of {r['sent']} timed out, avg {r['avg'] or 0:.0f} ms")
    for h, c in d["connects"].items():
        say(f"   Connect {h}: {c['failed']} failed, {c['slow']} slow of {c['sent']}, avg {c['avg'] or 0:.0f} ms")

    d["single"], d["multi"], d["up"], d["retrans_pct"], d["packets"] = [], [], [], 0, {}
    load_tests(d, targets, big)

    say("\n[6] Many connections at once, then error counters")
    d["many"] = test_many_connections()
    say(f"   {d['many']['count']} connections: {d['many']['failed']} failed, {d['many']['slow']} slow")
    nic1, gw1 = ex.submit(nic_counters, a["name"]), ex.submit(gateway_counters, gateway or a["router"])
    nic1, gw1 = nic1.result(), gw1.result()
    d["nic_total"], d["gateway_total"] = nic1, gw1
    d["nic_delta"] = {k: v - nic0.get(k, v) for k, v in nic1.items()}
    d["gateway_delta"] = {k: v - gw0.get(k, v) for k, v in gw1.items()}
    say(f"   PC network card: +{d['nic_delta'].get('ReceivedPacketErrors', 0)} receive errors during test, "
        f"{nic1.get('ReceivedPacketErrors', 0)} since boot")
    if gw1:
        say(f"   AT&T gateway: +{sum(d['gateway_delta'].values())} errors/drops during test, "
            f"{sum(gw1.values())} since its last restart")
    else:
        say("   AT&T gateway counters: not available")
    try:
        d["link_drops"] = drops.result(timeout=40)
    except Exception:
        d["link_drops"] = []
        say("   Event log check did not finish")

    d["findings"] = diagnose(d)
    say("\n" + "=" * 72 + "\nVERDICT")
    if not any(s >= 2 for s, *_ in d["findings"]):
        say(" No fault caught in this run. The problem comes and goes, so leave this running\n"
            " while you race or stream:  python nettest.py --watch 60  (python3 on a Mac)")
    for sev, title, ev, action in d["findings"]:
        say(f"\n [{ {3: 'PROBLEM', 2: 'LIKELY', 1: 'NOTE'}[sev] }] {title}\n    Evidence: {ev}\n    Do: {action}")
    say(f"\nFinished in {time.time() - t0:.0f}s")
    save("diagnosis", d)


GRID_STEPS = (0, None, 800, 700, 600, 500, 400, 300, 200, 100)   # Mbps; None = no cap
GRID_SECONDS = 8


def note_if_direct(router, gateway, nic):
    """Plugged straight into the AT&T gateway? Then the first hop is the gateway, not a router."""
    if not gateway and path_packets(router, nic)["gateway_in"] is not None:
        NAMES["router"] = "AT&T gateway"
        say("   Plugged straight into the AT&T gateway: read 'your router' anywhere below as the gateway.")


def pooled_loss(runs, names):
    rows = [x["ping"][n] for x in runs for n in names if n in x["ping"]]
    return 100 * sum(x["lost"] for x in rows) / max(1, sum(x["sent"] for x in rows)) if rows else None


def grid_table(runs, targets):
    nets = [n for n in targets if n.startswith("net:")]
    hops = [n for n in ("router", "gateway", "isp") if n in targets]
    pct = lambda v: "-" if v is None else f"{v:.1f}%"
    head = ["Target Mbps", "Actual Mbps"] + [pretty(h) for h in hops] + ["Internet", "Internet, each pass", "UDP"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for cap in GRID_STEPS[1:] + GRID_STEPS[:1]:
        rs = [x for x in runs if x["cap"] == cap]
        if not rs:
            continue
        lost, sent = sum(x["udp_lost"] for x in rs), sum(x["udp_sent"] for x in rs)
        cells = ["Full" if cap is None else "Idle" if cap == 0 else str(cap), " / ".join(f"{x['mbps']:.0f}" for x in rs)]
        cells += [pct(pooled_loss(rs, [h])) for h in hops] + [pct(pooled_loss(rs, nets))]
        cells += [" / ".join(pct(pooled_loss([x], nets)) for x in rs), pct(100 * lost / sent if sent else None)]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def grid():
    """Same servers, streams and timing on every computer, so results can be compared."""
    a = adapter_info() or sys.exit("No default route found - not connected.")
    path, targets, gateway = discover_path(a["router"])
    say(f"LOSS BY DOWNLOAD SPEED  {dt.datetime.now():%Y-%m-%d %H:%M}\n   {a['desc']} at {a['speed']}")
    say("   Path: this computer -> " + " -> ".join(ip or "?" for _, ip in path))
    note_if_direct(a["router"], gateway, a["name"])
    if a.get("wifi"):
        say("   WARNING: this is Wi-Fi. Its own loss will be mixed into these results; use Ethernet.")
    if re.match(r"(10|100) Mbps", a["speed"]):
        say("   WARNING: this network adapter is too slow for the faster steps.")
    big, count_at, runs = big_payload(test_mtu(targets)), gateway or a["router"], []
    order = GRID_STEPS + GRID_STEPS[::-1]
    say(f"   {len(order)} steps, down then back up. Other devices may cut out.\n")
    try:
        for cap in order:
            before = path_packets(count_at, a["name"])
            with Pinger(targets, big, rate=20) as p, cf.ThreadPoolExecutor(1) as ex:
                udp = ex.submit(test_udp_flows, GRID_SECONDS - 1)
                if cap == 0:
                    time.sleep(GRID_SECONDS)
                    rows = []
                else:
                    rows = parallel_streams(download, [(n, GRID_SECONDS, None, cap and cap / 8)
                                                       for n in ["Google", "CacheFly"] * 4])
                udp = udp.result().values()
            after = path_packets(count_at, a["name"])
            x = dict(cap=cap, time=dt.datetime.now().isoformat(), ping=p.summary(), outages=find_outages(p.results),
                     mbps=sum(q["bytes"] for q in rows) * 8 / 1e6 / GRID_SECONDS,
                     udp_lost=sum(u["lost"] for u in udp), udp_sent=sum(u["sent"] for u in udp),
                     packets={k: after[k] - before[k] for k in after if None not in (after[k], before[k])},
                     errors=[q["error"] for q in rows if q["error"]])
            runs.append(x)
            nets = [n for n in targets if n.startswith("net:")]
            name = "full" if cap is None else "idle" if cap == 0 else str(cap)
            say(f"   {name:>5}: {x['mbps']:4.0f} Mbps, internet loss {pooled_loss([x], nets):.1f}%"
                + (f"   ({len(x['errors'])} downloads had errors)" if x["errors"] else ""))
            show_outages(x["outages"])
            time.sleep(1)
    except KeyboardInterrupt:
        say("   Stopped early; table covers the steps that finished.")
    if runs:
        say("\n" + "\n".join(grid_table(runs, targets)))
        save("grid", dict(adapter=a, path=path, runs=runs))


def watch(minutes):
    a = adapter_info() or sys.exit("No default route found - not connected.")
    path, targets, gateway = discover_path(a["router"])
    say(f"WATCHING for {minutes:g} min, started {dt.datetime.now():%Y-%m-%d %H:%M}. Ctrl+C stops early and still reports.")
    say("Path: this PC -> " + " -> ".join(ip or "?" for _, ip in path))
    big = big_payload(test_mtu(targets))
    nic0, gw0 = nic_counters(a["name"]), gateway_counters(gateway or a["router"])
    lock, window, events = threading.Lock(), {n: [] for n in targets}, []
    totals = {n: [0, 0] for n in targets}

    def record(name, item):
        with lock:
            window[name].append(item)
            totals[name][0] += 1
            totals[name][1] += item[1] is None
    end, began = time.time() + minutes * 60, time.time()
    app_events, stop = [], threading.Event()

    def note(text):
        app_events.append(dict(time=dt.datetime.now().isoformat(), detail=text))
        say(f" {dt.datetime.now():%H:%M:%S}  {text}")

    def app_probe():
        """What apps feel: a new connection every 2s and a 2 MB download every minute."""
        i = 0
        while not stop.wait(2):
            host = SITES[i % len(SITES)]
            try:
                ms = connect_time(socket.gethostbyname(host))
                if ms is None or ms > 900:
                    note(f"CONNECT {host} " + ("failed" if ms is None else f"took {ms:.0f} ms"))
            except OSError:
                note(f"DNS lookup failed for {host}")
            if i % 30 == 0:
                s = download(list(DOWNLOADS)[i // 30 % len(DOWNLOADS)], 15, 2_000_000)
                if not s["refused"] and (s["error"] or s["mbps"] < 5 or s["longest_stall"] >= 1):
                    note(f"DOWNLOAD {s['server']} {s['mbps']:.1f} Mbps, froze {s['longest_stall']:.1f}s {s['error'] or ''}")
            i += 1
    threading.Thread(target=app_probe, daemon=True).start()
    try:
        with Pinger(targets, big, rate=5, on_result=record):
            while time.time() < end:
                time.sleep(min(10, max(0.1, end - time.time())))
                with lock:
                    snap = {n: ping_stats(r) for n, r in window.items()}
                    for r in window.values():
                        r.clear()
                where = locate_loss(snap)
                if where in WHERE:
                    detail = ", ".join(f"{pretty(n)} {s['loss']:.0f}%" for n, s in snap.items())
                    events.append(dict(time=dt.datetime.now().isoformat(), where=where, detail=detail))
                    say(f" {dt.datetime.now():%H:%M:%S}  LOSS {WHERE[where][0]}  [{detail}]")
    except KeyboardInterrupt:
        pass
    stop.set()
    nic1, gw1 = nic_counters(a["name"]), gateway_counters(gateway or a["router"])
    say(f"\nSUMMARY after {(time.time() - began) / 60:.0f} min")
    for n, (sent, lost) in totals.items():
        say(f"   {pretty(n):<24}{lost} lost of {sent} ({100 * lost / max(1, sent):.2f}%)")
    nic_new = nic1.get("ReceivedPacketErrors", 0) - nic0.get("ReceivedPacketErrors", 0)
    say(f"   PC network card: +{nic_new} receive errors")
    for k, v in gw1.items():
        if v - gw0.get(k, v):
            say(f"   AT&T gateway, {k}: +{v - gw0[k]}")
    if events:
        counts = {w: sum(e["where"] == w for e in events) for w in WHERE}
        top = max(counts, key=counts.get)
        say(f"\nVERDICT: {len(events)} bad 10-second periods; {counts[top]} of them {WHERE[top][0]}.\n   Do: {WHERE[top][1]}")
    else:
        say("\nVERDICT: no sustained packet loss seen while watching.")
    if app_events:
        say(f"   {len(app_events)} slow or failed connections/downloads (listed above)"
            + ("." if events else " without matching packet loss: suspect specific servers, DNS or a router session problem."))
    save("watch", dict(events=events, app_events=app_events, totals=totals, nic_new_errors=nic_new, path=path))


if __name__ == "__main__":
    if not (WINDOWS or MAC):
        sys.exit("nettest supports Windows and macOS only.")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--watch", type=float, metavar="MINUTES", help="log loss over time instead of the full test")
    ap.add_argument("--grid", action="store_true", help="measure loss at each download speed")
    opts = ap.parse_args()
    if opts.grid:
        grid()
    elif opts.watch:
        watch(opts.watch)
    else:
        full_run()
