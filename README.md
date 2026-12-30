# pingtest

Finds **where** a flaky home connection drops or stalls traffic:
this computer -> your router -> AT&T gateway -> AT&T network -> internet.

Python 3.9+, nothing to install, no admin rights.

| | Windows | Mac |
|---|---|---|
| Full diagnosis (about 90 s) | `python nettest.py` | `python3 nettest.py` |
| Watch for 2 hours | `python nettest.py --watch 120` | `caffeinate -i python3 nettest.py --watch 120` |
| Offline self-tests | `python -m unittest` | `python3 -m unittest` |

- The full diagnosis fills the connection and moves a few GB. **Other devices may cut out while it runs.**
- Watch mode uses little data. Ctrl+C stops it early and still prints a summary.
- Results are saved in `reports/`, which is not committed.

## Mac setup

```
xcode-select --install          # only if python3 or git is missing
gh repo clone honklabs/pingtest # or: git clone https://github.com/honklabs/pingtest.git
cd pingtest
python3 nettest.py
```

- Use Ethernet if you can. On Wi-Fi, loss to the router may just be the Wi-Fi.
- Turn off any VPN and iCloud Private Relay first; they change the path being tested.
- If every download shows a certificate error, you have the python.org Python: run
  `Install Certificates.command` from its folder in Applications.
- Link drop history is not available on a Mac. Mac support has offline tests but has not yet been run on a real Mac.

See [REPORT.md](REPORT.md) for the findings so far.
