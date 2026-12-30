# Home network report, 30 December 2026

**Symptoms:** iRacing packet-loss icon, stalling Reddit video and Spotify, downloads that swing from fast to KB/s,
on wired devices too.

**Path:** PC (1 Gbps Ethernet) -> TP-Link router -> AT&T gateway -> AT&T fiber.

## Conclusion

1. **Loss rises steadily with download speed, and starts well below a full line**: about 1% at 100-300 Mbps, 3% at
   500, 9% at full speed. It was 0% when idle. Two passes, one stepping down and one stepping up, agreed.
2. **The packets are lost before the AT&T gateway counts them**: on the fiber, in AT&T's network, or at the gateway's
   incoming port. The router and gateway lost 0 pings at every speed, and the PC received what the gateway passed on.
3. **The MTU fix and IP Passthrough did not change this**, so neither the packet size limit nor double NAT was the cause.
4. **One device filling the line may cut off others.** A wired Sonos dropped out during a load test (one event, exact
   time not recorded).

## Loss by download speed (08:05-08:10, bandwidth control off, IP Passthrough on)

Eight streams, half Google and half CacheFly, 8 seconds per step. Each row combines both passes: about 1,050 internet
pings and 1,340 UDP packets.

| Target Mbps | Actual Mbps (down / up pass) | Router | Gateway | AT&T first hop* | Internet pings | Internet, each pass | UDP |
|---|---|---|---|---|---|---|---|
| Full | 929 / 934 | 0% | 0% | 68.0% | **9.0%** | 12.8% / 5.1% | 5.7% |
| 800 | 656 / 650 | 0% | 0% | 6.6% | **4.8%** | 4.6% / 5.0% | 3.1% |
| 700 | 625 / 613 | 0% | 0% | 5.1% | **3.8%** | 3.2% / 4.4% | 5.2% |
| 600 | 600 / 602 | 0% | 0% | 4.9% | **3.3%** | 3.2% / 3.4% | 2.5% |
| 500 | 501 / 501 | 0% | 0% | 1.7% | **3.4%** | 3.2% / 3.6% | 1.9% |
| 400 | 401 / 401 | 0% | 0% | 3.1% | **2.1%** | 1.7% / 2.5% | 1.5% |
| 300 | 302 / 302 | 0% | 0% | 1.4% | **0.7%** | 0.8% / 0.6% | 1.1% |
| 200 | 201 / 201 | 0% | 0% | 1.1% | **1.2%** | 1.5% / 1.0% | 1.2% |
| 100 | 101 / 101 | 0% | 0% | 0.3% | **0.6%** | 0.4% / 0.8% | 0.7% |
| Idle | 0 / 0 | 0% | 0% | 0% | **0%** | 0% / 0% | 0.1% |

*This hop probably gives pings low priority when busy, so use the internet columns.

The 800 and 700 steps did not reach their targets. Senders slow down when packets are lost, so this may be the loss
itself limiting speed.

**Limit of this test:** capped downloads arrive in short bursts, so a small buffer can overflow even when the average is
low. On 29 December a single smooth download averaged 861 Mbps and lost 0 of 600 pings. That points to
bursts overflowing a small buffer or a rate limiter rather than a line that corrupts packets at random. Real video and game
downloads are bursty too.

## Earlier results, 30 December (after the MTU fix, before IP Passthrough)

| Condition | Router loss | Gateway loss | Internet loss (3 hosts) |
|---|---|---|---|
| Idle, 20 s | 0% | 0% | 0% |
| About 300 Mbps, 12 s | 0% | 0% | 2.5% (one 0.3 s cut-out) |
| About 300 Mbps, repeat, 10 s | 0% | 0% | 0-0.5% |
| Full download, mixed servers (906 Mbps) | 0% | 0% | 7-11% (one 0.3 s cut-out) |
| Full download, CacheFly, two runs | 0% | 0% | 6-11% |
| Full download, Google | 0% | 0% | 1.5-2.5% |
| Full upload (295 Mbps) | 0% | 0% | 0-1.6% |

AT&T's first hop lost 50-92% of pings in the mixed and CacheFly downloads. Hosts beyond it lost far less, so much
of that is probably the hop giving pings low priority. It should not be read as 90% loss.

### Where the packets go

Packets counted at three points during each download:

| Download | Into gateway | Out of gateway | Into PC |
|---|---|---|---|
| Nothing running | 9,803 | 10,233 | 6,728 |
| Google, 300 Mbps | 278,255 | 278,546 | 274,721 |
| CacheFly, full speed | 812,254 | 812,815 | 807,660 |
| Google, full speed | 828,770 | 828,780 | 825,422 |
| CacheFly, full speed | 815,934 | 819,168 | 814,299 |

The gaps of a few thousand are about the size of the gap with nothing running (other devices' traffic). Losing 8%
at home would leave about 65,000 missing. The gateway reported no new errors. It could still be discarding packets
before counting them, so the gateway itself is not fully cleared.

## Compared with 29 December

| | 29 Dec | 30 Dec |
|---|---|---|
| Largest packet past the router | 1400 bytes | **1500 bytes, fixed** |
| Idle loss | 0% | 0% |
| Full-speed loss, CacheFly | 3-5% | 6-11% |
| Full-speed loss, Google | 0.5-4% | 1.5-2.5% |

The MTU fix worked but did not cure the loss under load. One 29 December run lost about 14% with downloads frozen
for 3-8 seconds.

## Router bandwidth control

At first the router's per-device limit had no effect. Once working, it held this PC to about 55 Mbps down and 12 up, but
the router dropped the excess: 6-13% internet loss on download and 3-16% on upload. It is now off.

## Is AT&T at fault?

Likely, but not proven. Around 1-2% loss on a completely full line is normal; 3% at half speed is not. What is left is
AT&T's network, the fiber and its terminal (ONT), the cable from the ONT to the gateway, or the gateway itself.

## Next steps

1. Power-cycle the ONT and gateway, and replace the Ethernet cable between them. Rerun the speed grid.
2. If it is unchanged, open a ticket with AT&T using the grid above. Ask them to check the fiber signal level, ONT errors,
   and the speed profile and buffering on the line, and to replace the gateway.
