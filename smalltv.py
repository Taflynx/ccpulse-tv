#!/usr/bin/env python3
"""ccpulse-tv: drive a GeekMagic SmallTV-PRO from your server.

  smalltv.py info              device model, firmware, free flash
  smalltv.py setup             render + upload animations and boot screen, configure the album
  smalltv.py usage             render the Claude usage screen and push it      (cron: every 10 min)
  smalltv.py clock             render the clock + weather screen and push it   (cron: every minute)
  smalltv.py ls                list images on the device
  smalltv.py upload FILE...    upload files to the album
  smalltv.py rm NAME...        delete images from the device
  smalltv.py cron              print crontab lines for this checkout

Settings come from env vars or ./config.env (see config.example.env).
"""
import json, os, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, uuid

HERE = os.path.dirname(os.path.abspath(__file__))


def load_config():
    p = os.path.join(HERE, "config.env")
    if os.path.exists(p):
        for line in open(p):
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_config()
sys.path.insert(0, HERE)
HOST = os.environ.get("SMALLTV_HOST", "")
INTERVAL = os.environ.get("SMALLTV_INTERVAL", "20")  # seconds per album item
GIF_LOOP = os.environ.get("SMALLTV_GIF_LOOP", "3")   # times each GIF plays


def base():
    if not HOST:
        sys.exit("Set SMALLTV_HOST (env or config.env) to your device's IP.")
    return f"http://{HOST}"


def get(path, timeout=10):
    with urllib.request.urlopen(base() + path, timeout=timeout) as r:
        return r.read().decode(errors="replace")


def upload(path, name=None):
    """POST /doUpload?dir=/image/ (multipart field 'file'). Same name overwrites."""
    name = name or os.path.basename(path)
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + open(path, "rb").read() + \
        f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(base() + "/doUpload?dir=/image/", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        if r.status != 200:
            raise RuntimeError(f"upload {name}: HTTP {r.status}")


def ls():
    import re
    return re.findall(r"href='/image//([^']+)'", get("/filelist?dir=/image/"))


def rm(name):
    # firmware answers "Failed" even when the delete succeeded, so check the listing instead
    get("/delete?file=" + urllib.parse.quote("/image//" + name, safe=""))
    return name not in ls()


def cmd_info():
    print(get("/v.json"), get("/space.json"), get("/.sys/app.json"), sep="\n")


def cmd_setup():
    import boot, clawd
    out = os.path.join(HERE, "out")
    os.makedirs(out, exist_ok=True)
    for name, fn in clawd.ANIMS.items():
        frames, ms = fn()
        clawd.save_gif(frames, ms, os.path.join(out, name + ".gif"))
    clawd.save_gif(boot.frames(), 90, os.path.join(out, "boot.gif"))
    for f in sorted(os.listdir(out)):
        if f.endswith(".gif"):
            upload(os.path.join(out, f))
            print("uploaded", f)
    cmd_usage()
    cmd_clock()
    get(f"/set?i_i={INTERVAL}&gif_loop={GIF_LOOP}&autoplay=1")
    get("/set?theme=3")  # 4.Picture = start-up app (applies after reboot)
    print("album: autoplay every", INTERVAL, "s; start-up app set to Picture (reboot or pick it on the device)")


SCAN_STATE = os.path.expanduser("~/.cache/ccpulse-tv/last-scan")
SCAN_EVERY = 30 * 60  # seconds between subnet scans while the device is missing


def _local_subnets():
    """/24 prefixes of this machine's physical LAN interfaces (skips docker, VPN and loopback)."""
    import ipaddress, subprocess
    out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True).stdout
    nets = []
    for line in out.splitlines():
        parts = line.split()
        dev, cidr = parts[1], parts[3]
        if dev == "lo" or dev.startswith(("docker", "br-", "veth", "tailscale", "wg", "tun")):
            continue
        ip = ipaddress.ip_interface(cidr)
        if ip.ip.is_private:
            nets.append(ipaddress.ip_network(f"{ip.ip}/24", strict=False))
    return nets


def find_device():
    """Scan the local /24 networks for a GeekMagic display; returns its IP or None."""
    from concurrent.futures import ThreadPoolExecutor

    def probe(ip):
        try:
            with urllib.request.urlopen(f"http://{ip}/v.json", timeout=1.5) as r:
                return ip if "GeekMagic" in r.read(200).decode(errors="replace") else None
        except Exception:
            return None
    for net in _local_subnets():
        with ThreadPoolExecutor(64) as ex:
            for hit in ex.map(probe, (str(h) for h in net.hosts())):
                if hit:
                    return hit
    return None


def _remember_host(ip):
    """Write the newly found address into config.env so the next run uses it directly."""
    global HOST
    HOST = ip
    p = os.path.join(HERE, "config.env")
    lines = open(p).read().splitlines() if os.path.exists(p) else []
    lines = [l for l in lines if not l.strip().startswith("SMALLTV_HOST=")] + [f"SMALLTV_HOST={ip}"]
    open(p, "w").write("\n".join(lines) + "\n")


def _may_scan():
    try:
        if time.time() - os.path.getmtime(SCAN_STATE) < SCAN_EVERY:
            return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(SCAN_STATE), exist_ok=True)
    open(SCAN_STATE, "w").close()
    return True


def _log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def _push(render, name):
    with tempfile.TemporaryDirectory() as t:
        p = os.path.join(t, name)
        render(p)
        try:
            upload(p)
            return
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            old = HOST
        # the device may have a new DHCP address: look for it (rate-limited), then retry once
        if _may_scan():
            ip = find_device()
            if ip and ip != old:
                _remember_host(ip)
                upload(p)
                _log(f"{name}: device moved {old} -> {ip}; config.env updated, upload ok")
                return
            _log(f"{name}: device {old} unreachable ({reason}); not found on {', '.join(map(str, _local_subnets())) or 'any LAN'}")
        else:
            _log(f"{name}: device {old} unreachable ({reason})")
        sys.exit(1)


def cmd_usage():
    import usage_screen
    _push(lambda p: usage_screen.render(usage_screen.load(), p), "claude_usage.jpg")


def cmd_clock():
    import clock_screen
    _push(clock_screen.render, "clock.jpg")


def cmd_cron():
    py = sys.executable
    me = os.path.join(HERE, "smalltv.py")
    log = os.path.join(HERE, "push.log")
    print(f"*/10 * * * * {py} {me} usage >> {log} 2>&1")
    print(f"* * * * * {py} {me} clock >> {log} 2>&1")


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return
    c, rest = argv[0], argv[1:]
    if c == "info":
        cmd_info()
    elif c == "setup":
        cmd_setup()
    elif c == "usage":
        cmd_usage()
    elif c == "clock":
        cmd_clock()
    elif c == "ls":
        print("\n".join(ls()))
    elif c == "upload":
        for f in rest:
            upload(f)
            print("uploaded", f)
    elif c == "rm":
        for n in rest:
            print(n, "deleted" if rm(n) else "NOT deleted")
    elif c == "cron":
        cmd_cron()
    else:
        sys.exit(f"unknown command {c!r}; see --help")


if __name__ == "__main__":
    main(sys.argv[1:])
