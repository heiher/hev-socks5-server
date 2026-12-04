"""Connection setup rate, authentication cost and per-session memory."""
import socket
import struct
import time

from hevtest import benchlib as bl
from hevtest import client

# Longer than the idle period after which a session releases its stack.
IDLE_WAIT = 2.5


def conn_rate(bed, host, secs, workers, **kw):
    end = time.time() + secs

    pool = bed.P_ECHO_POOL

    def one(i):
        n = 0
        while time.time() < end:
            # every closed session leaves a TIME_WAIT socket behind on the
            # server side: spread them over several destination ports
            s = client.connect(bed.proxy, host, pool[(i + n) % len(pool)],
                               timeout=10, **kw)
            s.sendall(b"x")
            s.recv(1)
            # RST instead of FIN: no TIME_WAIT piles up on the client
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                         struct.pack("ii", 1, 0))
            s.close()
            n += 1
        return n

    t0 = time.time()
    total = sum(bl.run_threads(workers, one))
    return total / (time.time() - t0)


def run(bed, rep, args):
    rep.group("tcp sessions")
    # request/response handshake vs everything in one segment, and with
    # username/password authentication
    variants = [("default", {}, {}),
                ("pipeline", {"pipeline": True}, {}),
                ("auth", {"user": "u", "pw": "p"},
                 {"auth": {"username": "u", "password": "p"}})]
    for name, kw, over in variants:
        with bl.running(bed, **over) as (proc, smp):
            for workers in (1, 16):
                smp.start()
                rate = conn_rate(bed, bed.target4, args.duration, workers,
                                 **kw)
                st = smp.stop()
                rep.add("tcp sessions",
                        "connections/s x%d (%s)" % (workers, name),
                        rate, "conn/s")
                rep.add("tcp sessions",
                        "server cpu x%d (%s)" % (workers, name),
                        st["cpu_pct"], "%")

    # multi-worker scaling of the connection rate
    with bl.running(bed, main={"workers": 4}) as (proc, smp):
        smp.start()
        rate = conn_rate(bed, bed.target4, args.duration, 16)
        st = smp.stop()
        rep.add("tcp sessions", "connections/s x16 (4 workers)", rate,
                "conn/s")
        rep.add("tcp sessions", "server cpu x16 (4 workers)", st["cpu_pct"],
                "%")

    idle_rss(bed, rep, "tcp sessions", tcp_open, tcp_confirm)
    # a UDP session is opened by an association, relayed in both modes
    for mode in ("udp", "tcp"):
        group = "udp-in-%s sessions" % mode
        rep.group(group)
        idle_rss(bed, rep, group, udp_open, udp_confirm, mode=mode)


def tcp_open(bed):
    s = client.connect(bed.proxy, bed.target4, bed.P_ECHO, timeout=15)
    s.sendall(b"x")
    return s


def tcp_confirm(bed, s):
    s.recv(1)


def udp_open(bed, mode):
    u = client.UdpSession(bed.proxy, mode=mode, timeout=15)
    u.sendto(b"x", bed.target4, bed.P_ECHO)
    return u


def udp_confirm(bed, u):
    # a datagram may be dropped in a burst of new sessions: resend it
    for _ in range(5):
        try:
            u.recvfrom(0.2)
            return
        except TimeoutError:
            u.sendto(b"x", bed.target4, bed.P_ECHO)
    raise TimeoutError("no reply from udp session")


def idle_rss(bed, rep, group, open_one, confirm, **kw):
    # idle sessions are opened in batches and each batch is confirmed before
    # the next one, so a slow machine cannot overrun the setup path.
    with bl.running(bed, misc={"limit-nofile": 65535}) as (proc, smp):
        base = bed.proc_stats(proc.pid).get("rss_kb", 0)
        n, batch = 1000, 100
        socks = []
        try:
            while len(socks) < n:
                new = []
                for _ in range(batch):
                    new.append(open_one(bed, **kw))
                socks += new
                for s in new:
                    confirm(bed, s)
            held = bed.proc_stats(proc.pid).get("rss_kb", 0)
            # an idle session releases its stack after 1 s
            time.sleep(IDLE_WAIT)
            idle = bed.proc_stats(proc.pid).get("rss_kb", 0)
        except OSError as e:
            print("  %d of %d sessions established before: %s" %
                  (len(socks), n, e))
            print("  --- server log ---\n" + proc.log()[-2000:])
            held = bed.proc_stats(proc.pid).get("rss_kb", 0)
            idle = None
        finally:
            count = len(socks)
            for s in socks:
                s.close()
        rep.add(group, "rss idle", base / 1024.0, "MiB")
        rep.add(group, "rss with %d sessions" % count, held / 1024.0, "MiB")
        if count:
            rep.add(group, "rss per session", (held - base) / float(count),
                    "KiB")
        if count and idle is not None:
            rep.add(group, "rss per idle session (after %gs)" % IDLE_WAIT,
                    (idle - base) / float(count), "KiB")
