"""Target services that live on the far side of the server (stdlib only).

Runs inside the remote environment.  TCP listens on ``::`` (dual
stack) so the same service answers IPv4 and IPv6.

  TCP 7001 echo           UDP 7001 echo
  TCP 7030-7061 echo      (a pool: spreads TIME_WAIT sockets over 4-tuples)
  TCP 7002 sink           UDP 7002 sink  (counted, see ctrl)
  TCP 7003 source         UDP 7003 source  ("SRC <size> <seconds>\\n")
  TCP 7004 digest  (read to EOF, answer "<bytes> <sha256>\\n")
  TCP 7005 count   (read to EOF, answer "<bytes>\\n")
  TCP 7008 script  ("<token> <step>,<step>...\\n", see h_script)
  TCP 7009 banner  (sends pattern(8, 131072) at once, then echo)
  UDP 7006 reflect (remember the sender, answer from UDP 7007 to it)
  TCP/UDP 7010 whoami (answer with the peer address the target sees)
  TCP 7021 hello   (send "hello", close)
  TCP 7022 rst     (accept, reset)
  TCP 7100 ctrl    ("udp-sink\\n" -> "<bytes> <packets>\\n", then resets;
                    "result <token> [secs]\\n" -> outcome of a script)
"""
import hashlib
import random
import socket
import struct
import sys
import threading
import time

BUF = 256 * 1024
ADDRS = sys.argv[1:]        # addresses the UDP services answer from
stats = {"bytes": 0, "pkts": 0}
stats_lock = threading.Lock()
results = {}
results_cv = threading.Condition()


def pattern(seed, n):
    """The bytes both sides agree on for a given seed (see client.pattern)."""
    return random.Random(seed).randbytes(n)


def peer_ip(addr):
    ip = addr[0].split("%")[0]
    return ip[7:] if ip.startswith("::ffff:") else ip


def tcp_listener(port, handler):
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    s.bind(("::", port))
    s.listen(4096)

    def loop():
        while True:
            try:
                c, a = s.accept()
            except OSError:
                return
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=run, args=(c, a), daemon=True).start()

    def run(c, a):
        try:
            handler(c, a)
        except OSError:
            pass
        finally:
            c.close()

    threading.Thread(target=loop, daemon=True).start()


def udp_listener(port, handler):
    """One socket per target address, so replies carry the address the
    client sent to (a wildcard socket would answer from the route's
    source address)."""
    for addr in ADDRS:
        fam = socket.AF_INET6 if ":" in addr else socket.AF_INET
        s = socket.socket(fam, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        s.bind((addr, port))
        threading.Thread(target=handler, args=(s,), daemon=True).start()


def h_echo(c, a):
    while True:
        d = c.recv(BUF)
        if not d:
            return
        c.sendall(d)


def h_sink(c, a):
    buf = bytearray(BUF)
    while c.recv_into(buf):
        pass


def h_source(c, a):
    d = b"\x5a" * BUF
    while True:
        c.sendall(d)


def h_digest(c, a):
    h = hashlib.sha256()
    n = 0
    buf = bytearray(BUF)
    mv = memoryview(buf)
    while True:
        r = c.recv_into(buf)
        if not r:
            break
        n += r
        h.update(mv[:r])
    c.sendall(("%d %s\n" % (n, h.hexdigest())).encode())


def h_count(c, a):
    n = 0
    buf = bytearray(BUF)
    while True:
        r = c.recv_into(buf)
        if not r:
            break
        n += r
    c.sendall(("%d\n" % n).encode())


def h_whoami(c, a):
    c.sendall((peer_ip(a) + "\n").encode())
    c.shutdown(socket.SHUT_WR)
    while c.recv(64):
        pass


def h_hello(c, a):
    c.sendall(b"hello")


def h_rst(c, a):
    c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                 struct.pack("ii", 1, 0))


def _read_line(c):
    """Read the header byte by byte, nothing after the newline."""
    line = b""
    while not line.endswith(b"\n"):
        d = c.recv(1)
        if not d:
            break
        line += d
    return line.decode().strip()


def h_script(c, a):
    """Run a script of steps, separated by commas, on the connection.

      sleep:<s>       pause, without reading
      send:<n>        send pattern(token, n)
      flood           send until the peer is gone
      readn:<n>       read exactly n bytes
      read            read to EOF, outputs "<bytes> <sha256>"
      shutwr          shutdown(SHUT_WR)
      rst             close with an RST (SO_LINGER 0)

    The outputs, joined by spaces, become the result of the token, which
    the ctrl port reports.  An error ends the script with "ERR <what>"."""
    token = None
    out = []
    try:
        hdr = _read_line(c).split(None, 1)
        token = hdr[0]
        steps = hdr[1].split(",") if len(hdr) > 1 else []
        for step in steps:
            op, _, arg = step.partition(":")
            if op == "sleep":
                time.sleep(float(arg))
            elif op == "send":
                c.sendall(pattern(int(token), int(arg)))
            elif op == "flood":
                d = b"\x5a" * BUF
                while True:
                    c.sendall(d)
            elif op == "readn":
                n = int(arg)
                while n > 0:
                    d = c.recv(min(n, BUF))
                    if not d:
                        raise ConnectionError("short read")
                    n -= len(d)
            elif op == "read":
                h = hashlib.sha256()
                n = 0
                buf = bytearray(BUF)
                mv = memoryview(buf)
                while True:
                    r = c.recv_into(buf)
                    if not r:
                        break
                    n += r
                    h.update(mv[:r])
                out.append("%d %s" % (n, h.hexdigest()))
            elif op == "shutwr":
                c.shutdown(socket.SHUT_WR)
            elif op == "rst":
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                             struct.pack("ii", 1, 0))
                c.close()
                break
            else:
                raise ValueError("bad step " + step)
    except (OSError, ValueError, IndexError) as e:
        out.append("ERR %s" % type(e).__name__)
    finally:
        if token is not None:
            with results_cv:
                results[token] = " ".join(out)
                results_cv.notify_all()


def h_banner(c, a):
    c.sendall(pattern(8, 131072))
    h_echo(c, a)


def h_ctrl(c, a):
    f = c.makefile("rwb")
    for line in f:
        cmd = line.strip().decode()
        if cmd.startswith("result "):
            arg = cmd.split()
            secs = float(arg[2]) if len(arg) > 2 else 10.0
            with results_cv:
                results_cv.wait_for(lambda: arg[1] in results, secs)
                out = results.pop(arg[1], "PENDING")
            f.write(out.encode() + b"\n")
        elif cmd == "udp-sink":
            with stats_lock:
                out = "%d %d\n" % (stats["bytes"], stats["pkts"])
                stats["bytes"] = stats["pkts"] = 0
            f.write(out.encode())
        else:
            f.write(b"ERR\n")
        f.flush()


def u_echo(s):
    while True:
        d, a = s.recvfrom(65535)
        s.sendto(d, a)


def u_sink(s):
    while True:
        d, _ = s.recvfrom(65535)
        with stats_lock:
            stats["bytes"] += len(d)
            stats["pkts"] += 1


def u_source(s):
    while True:
        d, a = s.recvfrom(65535)
        try:
            _, size, secs = d.split()
            size, secs = int(size), float(secs)
        except ValueError:
            continue
        threading.Thread(target=blast, args=(s, a, size, secs),
                         daemon=True).start()


def u_reflect(s):
    out = socket.socket(s.family, socket.SOCK_DGRAM)
    out.bind((s.getsockname()[0], 7007))
    while True:
        d, a = s.recvfrom(65535)
        out.sendto(d, a)


def u_whoami(s):
    while True:
        d, a = s.recvfrom(65535)
        s.sendto(peer_ip(a).encode(), a)


def blast(s, addr, size, secs):
    pkt = b"\xa5" * size
    end = time.time() + secs
    n = 0
    while True:
        if n % 128 == 0 and time.time() >= end:
            break
        try:
            s.sendto(pkt, addr)
        except OSError:
            time.sleep(0.0005)
        n += 1


def main():
    tcp_listener(7001, h_echo)
    for port in range(7030, 7062):
        tcp_listener(port, h_echo)
    tcp_listener(7002, h_sink)
    tcp_listener(7003, h_source)
    tcp_listener(7004, h_digest)
    tcp_listener(7005, h_count)
    tcp_listener(7008, h_script)
    tcp_listener(7009, h_banner)
    tcp_listener(7010, h_whoami)
    tcp_listener(7021, h_hello)
    tcp_listener(7022, h_rst)
    tcp_listener(7100, h_ctrl)
    udp_listener(7001, u_echo)
    udp_listener(7002, u_sink)
    udp_listener(7003, u_source)
    udp_listener(7006, u_reflect)
    udp_listener(7010, u_whoami)
    print("READY", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
