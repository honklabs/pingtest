"""Offline checks: python -m unittest   (fakes only, no internet traffic)"""
import struct
import unittest

import nettest as n
import nettest_mac as mac

HOPS = ["router", "gateway", "isp", "net:A", "net:B", "net:C"]


def stats(loss):
    return n.ping_stats([(0, None if (i * 37 % 200) < loss * 2 else 5, bool(i % 2)) for i in range(200)])


def findings(losses, phase="idle", **extra):
    clean = {h: stats(0) for h in HOPS}
    d = dict(ping={"idle": clean, "download": clean, "upload": clean}, udp={}, nic_delta={}, nic_total={}, link_drops=[],
             adapter=dict(speed="1 Gbps", dns=[]), gateway_delta={}, connects={}, many=dict(count=120, failed=0, slow=0),
             dns={}, mtu={h: 1500 for h in HOPS if h != "isp"}, single=[], multi=[], retrans_pct=0)
    d["ping"][phase] = {h: stats(x) for h, x in zip(HOPS, losses)}
    d.update(extra)
    return " | ".join(x[1] + " / " + x[3] for x in n.diagnose(d))


class Diagnosis(unittest.TestCase):
    def test_location(self):
        self.assertEqual(findings([0] * 6), "")
        self.assertEqual(findings([0, 0, 60, 0, 0, 0]), "")   # a hop that ignores pings is not a fault
        self.assertIn("this PC and your router", findings([5] * 6))
        self.assertIn("your router and the AT&T gateway", findings([0, 5, 5, 5, 5, 5]))
        self.assertIn("just past the AT&T gateway", findings([0, 0, 5, 5, 5, 5]))
        self.assertIn("deeper in AT&T", findings([0, 0, 0, 5, 5, 5]))

    def test_packet_count(self):
        loss = [0, 0, 5, 5, 5, 5]
        for counts, want in (((800000, 800100, 797000), "before your AT&T gateway"),
                             ((800000, 760000, 759000), "inside the AT&T gateway"),
                             ((800000, 800000, 700000), "Fewer packets reached")):
            k = dict(zip(("gateway_in", "gateway_out", "pc_in"), counts))
            self.assertIn(want, findings(loss, "download", packets=k))

    def test_wifi_advice(self):
        text = findings([5] * 6, adapter=dict(speed="unknown speed", dns=[], wifi=True))
        self.assertIn("Wi-Fi itself is the first suspect", text)

    def test_outages(self):
        cut = {h: [(i / 10, None if 5 <= i / 10 < 7 else 5, False) for i in range(200)] for h in HOPS[3:]}
        self.assertEqual(n.find_outages(cut), [(5.0, 2.0)])


class Grid(unittest.TestCase):
    def test_table(self):
        run = lambda cap, loss: dict(cap=cap, mbps=cap or 900, udp_lost=1, udp_sent=100,
                                     ping={h: stats(loss if h.startswith("net:") else 0) for h in HOPS})
        rows = n.grid_table([run(None, 10), run(500, 3), run(500, 5), run(None, 6)], HOPS)
        self.assertIn("| Full | 900 / 900 | 0.0% | 0.0% | 0.0% | 8.0% | 10.0% / 6.0% | 1.0% |", rows)
        self.assertIn("| 500 | 500 / 500 | 0.0% | 0.0% | 0.0% | 4.0% | 3.0% / 5.0% | 1.0% |", rows)
        self.assertEqual(len(rows), 4)
        self.assertNotIn("gateway", n.grid_table([run(500, 3)], ["router", "net:A"])[0])


class MacParsing(unittest.TestCase):
    def test_echo(self):
        pkt = mac.build_echo(7, 9, 33)
        self.assertEqual(mac.checksum(pkt), 0)
        reply = struct.pack(">BBHHH", 0, 0, 0, 7, 9) + b"n" * 33
        self.assertTrue(mac.is_our_reply(b"\x45" + b"\0" * 19 + reply, 7, 9))
        self.assertTrue(mac.is_our_reply(reply, 7, 9))
        self.assertFalse(mac.is_our_reply(reply, 7, 8))
        self.assertFalse(mac.is_our_reply(pkt, 7, 9))   # our own request

    def test_ping_output(self):
        self.assertEqual(mac.parse_ping("64 bytes from 1.1.1.1: icmp_seq=0 ttl=57 time=12.345 ms"), (0, "1.1.1.1", 12.345))
        self.assertEqual(mac.parse_ping("36 bytes from 192.168.0.1: Time to live exceeded\nVr HL"), (11013, "192.168.0.1", 0.0))
        self.assertEqual(mac.parse_ping("ping: sendto: Message too long\nRequest timeout"), (None, None, None))

    def test_system_output(self):
        self.assertEqual(mac.parse_route("   route to: default\n    gateway: 192.168.0.1\n  interface: en0\n"), ("192.168.0.1", "en0"))
        ports = "Hardware Port: Ethernet\nDevice: en10\n\nHardware Port: Wi-Fi\nDevice: en1\n"
        self.assertEqual(mac.parse_port_name(ports, "en1"), "Wi-Fi")
        self.assertEqual(mac.parse_speed("media: autoselect (1000baseT <full-duplex>)"), "1 Gbps")
        self.assertEqual(mac.parse_speed("media: autoselect (2500Base-T <full-duplex>)"), "2.5 Gbps")
        self.assertEqual(mac.parse_speed("media: autoselect (10Gbase-T <full-duplex>)"), "10 Gbps")
        self.assertEqual(mac.parse_speed("media: autoselect"), "unknown speed")
        nic = ("Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll\n"
               "en0 1500 <Link#11> aa:bb:cc:dd:ee:ff 1000 3 9999 500 1 8888 0\n")
        self.assertEqual(mac.parse_nic(nic), dict(ReceivedUnicastPackets=1000, ReceivedPacketErrors=3, OutboundPacketErrors=1))
        self.assertEqual(mac.parse_tcp("tcp:\n\t900 packets sent\n\t\t12 data packets (3400 bytes) retransmitted"), dict(out=900, retrans=12))


if __name__ == "__main__":
    unittest.main()
