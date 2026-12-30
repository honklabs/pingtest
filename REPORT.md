# Home network report, 30 December 2026

**Symptoms:** iRacing packet-loss icon, stalling Reddit video and Spotify, downloads that swing from fast to KB/s,
on wired devices too.

**Path:** PC (1 Gbps Ethernet) -> TP-Link router -> AT&T gateway -> AT&T fiber.

## Conclusion

1. **When the line is full, packets are lost before they reach the AT&T gateway**, on the fiber or in AT&T's
   network. The router, cables and PC pass on what arrives.
2. **One device filling the line may be enough to cut off others.** A wired Sonos player dropped out during the
   30 December load tests. That is one event and its exact time was not recorded, so it is a strong hint, not proof.
3. **The router's per-device limit (50 Mbps down / 10 up) is not being applied to this PC**, so nothing prevents this.
4. **Light use has tested clean in every run.** Stalls while the line is quiet would be a separate fault, not yet caught.

## Results, 30 December (after the MTU fix)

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

## Is AT&T at fault?

Not proven. Losing 1-2% on a completely full line is normal. Losing 6-11% is high, and the loss seen once at only
300 Mbps would matter more if it repeats.

## Next steps

1. **Get the router limit working**, then rerun `nettest.py`. Single downloads should show about 50 Mbps.
   A whole-line limit of about 800 Mbps down is a better long-term setting than 50 Mbps per device.
2. **Play the Sonos during a test with the limit working.** If it no longer cuts out, a full line was the cause.
3. **Check the 2-hour watch result.** Loss there while the line is quiet is the strongest evidence for AT&T.
4. **If loss continues with the limit working,** restart the gateway, then ask AT&T to check the fiber signal level
   and errors and show them the packet counts above.
