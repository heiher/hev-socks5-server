"""TCP relay edge cases: closes, half-closes, resets, backpressure and
cleanup, in both directions.  Most cases use the script target (see
targets.h_script): the far end runs a list of steps and reports what it
received through the ctrl port, so each side's view can be checked."""
import concurrent.futures as cf
import os
import socket
import threading
import time

from hevtest import client
from hevtest.case import ServerTestCase

K = 1024
M = 1024 * K
EMPTY = client.digest(b"")

# Sizes around what the socket buffers hold on the way to the target with
# small_buffers() (a few hundred KiB): below, all of it is buffered when
# both sides close; above, the relay is still moving data then.  Sweep
# across them, in parallel.
SWEEP = list(range(64 * K, 1536 * K + 1, 32 * K))


class TcpRelayTest(ServerTestCase):

    # --- helpers -------------------------------------------------------
    def script(self, token, steps, host=None, timeout=10.0):
        return client.script(self.proxy, host or self.t4, self.bed.P_SCRIPT,
                             token, steps, timeout)

    def result(self, token, timeout=10.0):
        return client.script_result(self.proxy, self.t4, self.bed.P_CTRL,
                                    token, timeout)

    def small_buffers(self):
        """Small socket buffers everywhere, so that a slow reader backs data
        up to the relay instead of the kernel."""
        for side in ("client", "server", "remote"):
            for key, val in (("net.ipv4.tcp_wmem", "4096 16384 16384"),
                             ("net.ipv4.tcp_rmem", "4096 65536 65536")):
                old = self.bed.sysctl(side, key, val)
                self.require(old is not None, "cannot set " + key)
                self.addCleanup(self.bed.sysctl, side, key, old)

    def parallel(self, fn, args, workers=64):
        with cf.ThreadPoolExecutor(workers) as ex:
            return list(ex.map(fn, args))

    def cpu(self, srv):
        return self.bed.proc_stats(srv.pid).get("cpu_s", 0.0)

    def assert_alive(self, srv):
        self.assertTrue(srv.proc.alive(), "server died (exit %s):\n%s"
                        % (srv.proc.popen.returncode, srv.log()))
        s = self.connect(self.t4, self.bed.P_ECHO)
        try:
            self.assertTrue(client.tcp_echo(s, 100000))
        finally:
            s.close()

    def pipelined(self, host, port, data=b"", fin=False, timeout=10.0):
        """Greeting, request and ``data`` (and with ``fin`` the FIN) in one
        go, before the server has answered anything."""
        s = client.tcp_connect(self.proxy[0], self.proxy[1], timeout)
        s.sendall(client.greeting() + bytes([5, client.CMD_CONNECT, 0]) +
                  client.pack_addr(host, port) + data)
        if fin:
            s.shutdown(socket.SHUT_WR)
        return s

    @staticmethod
    def read_replies(s):
        if client.recv_exact(s, 2) != b"\x05\x00":
            raise client.ProtoError("bad method reply")
        rep, _, _ = client.read_reply(s)
        if rep != client.REP_OK:
            raise client.ReplyError(rep)

    @staticmethod
    def _upload(s, n):
        try:
            s.sendall(b"\0" * n)
        except OSError:
            pass

    # --- the far end closes --------------------------------------------
    def test_server_close_after_send(self):
        # the data before the target's FIN arrives in full, then EOF
        self.server()
        for host in (self.t4, self.t6):
            for n in (1, 100000, 8 * M):
                with self.subTest(host=host, n=n):
                    tok = client.new_token()
                    s = self.script(tok, ["send:%d" % n], host)
                    try:
                        data, how = client.recv_all(s)
                    finally:
                        s.close()
                    self.assertEqual(how, "eof")
                    self.assertEqual(client.digest(data),
                                     client.digest(client.pattern(tok, n)))

    def test_server_half_close_then_upload(self):
        # target -> client is closed first, client -> target goes on
        self.server()
        for host in (self.t4, self.t6):
            with self.subTest(host=host):
                tok = client.new_token()
                s = self.script(tok, ["send:1000", "shutwr", "read"], host)
                try:
                    data, how = client.recv_all(s)
                    self.assertEqual((len(data), how), (1000, "eof"))
                    up = client.pattern(tok + 1, 16 * M)
                    s.sendall(up)
                    s.shutdown(socket.SHUT_WR)
                    self.assertEqual(client.recv_all(s), (b"", "eof"))
                finally:
                    s.close()
                self.assertEqual(self.result(tok), client.digest(up))

    def test_client_half_close_then_large_response(self):
        # client -> target is closed first, a large reply still arrives
        self.server()
        for host in (self.t4, self.t6):
            with self.subTest(host=host):
                tok = client.new_token()
                s = self.script(tok, ["read", "send:%d" % (16 * M)], host)
                try:
                    up = client.pattern(tok + 1, 1 * M)
                    s.sendall(up)
                    s.shutdown(socket.SHUT_WR)
                    data, how = client.recv_all(s)
                finally:
                    s.close()
                self.assertEqual(how, "eof")
                self.assertEqual(client.digest(data),
                                 client.digest(client.pattern(tok, 16 * M)))
                self.assertEqual(self.result(tok), client.digest(up))

    # --- both sides closed while data is still on its way --------------
    def test_both_closed_upload_pending_client_fin_first(self):
        # Client FIN first, then the target's: the client's connection is
        # fully closed while the target has not taken the upload yet.  None
        # of it may be lost (hev-socks5-tunnel lost it before 504b66f).
        self.small_buffers()
        srv = self.server()

        def one(n):
            tok = client.new_token()
            s = self.script(tok, ["sleep:1", "shutwr", "sleep:1", "read"],
                            timeout=20.0)
            try:
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                client.recv_all(s)
            finally:
                s.close()
            return n, self.result(tok, 20.0), client.digest(
                client.pattern(tok, n))

        bad = [(n, got) for n, got, want in self.parallel(one, SWEEP)
               if got != want]
        self.assertEqual(bad, [], "uploads lost after both sides closed")
        self.assert_alive(srv)

    def test_both_closed_upload_pending_server_fin_first(self):
        # Target FIN first, then the client's, while the upload is still
        # queued.
        self.small_buffers()
        srv = self.server()

        def one(n):
            tok = client.new_token()
            s = self.script(tok, ["shutwr", "sleep:2", "read"], timeout=20.0)
            try:
                self.assertEqual(client.recv_all(s), (b"", "eof"))
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                client.recv_all(s)
            finally:
                s.close()
            return n, self.result(tok, 20.0), client.digest(
                client.pattern(tok, n))

        bad = [(n, got) for n, got, want in self.parallel(one, SWEEP)
               if got != want]
        self.assertEqual(bad, [], "uploads lost after both sides closed")
        self.assert_alive(srv)

    def test_both_closed_download_pending(self):
        # The reply is still queued towards a client that is not reading
        # when both FINs have been sent, in either order.
        self.small_buffers()
        srv = self.server()

        def one(arg):
            n, client_first = arg
            tok = client.new_token()
            s = self.script(tok, ["send:%d" % n, "shutwr", "read"],
                            timeout=20.0)
            try:
                if client_first:
                    s.shutdown(socket.SHUT_WR)
                time.sleep(1.5)
                if not client_first:
                    s.shutdown(socket.SHUT_WR)
                data, how = client.recv_all(s)
            finally:
                s.close()
            ok = (how == "eof" and client.digest(data) ==
                  client.digest(client.pattern(tok, n)))
            return arg, ok, self.result(tok, 20.0)

        args = [(n, f) for n in SWEEP[::2] for f in (True, False)]
        out = self.parallel(one, args)
        self.assertEqual([a for a, ok, _ in out if not ok], [],
                         "replies lost after both sides closed")
        self.assertEqual([a for a, _, r in out if r != EMPTY], [])
        self.assert_alive(srv)

    def test_simultaneous_close(self):
        # both ends send and close at the same time
        srv = self.server()

        def one(n):
            tok = client.new_token()
            s = self.script(tok, ["send:%d" % n, "shutwr", "read"])
            try:
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                data, how = client.recv_all(s)
            finally:
                s.close()
            want = client.digest(client.pattern(tok, n))
            return (how == "eof" and client.digest(data) == want and
                    self.result(tok) == want)

        sizes = [0, 1, 1000, 100000] * 50
        self.assertTrue(all(self.parallel(one, sizes)))
        self.assert_alive(srv)

    # --- resets ----------------------------------------------------------
    def test_server_reset(self):
        # an RST from the target ends the client's connection, with or
        # without data before it, while the client is still uploading
        srv = self.server()
        for steps in (["send:%d" % M, "rst"], ["rst"], ["readn:1000", "rst"]):
            with self.subTest(steps=steps):
                tok = client.new_token()
                s = self.script(tok, steps)
                up = threading.Thread(target=self._upload, args=(s, 64 * M))
                up.start()
                try:
                    data, how = client.recv_all(s)
                finally:
                    up.join()
                    s.close()
                self.assertIn(how, ("eof", "ConnectionResetError"))
                self.assertLessEqual(len(data), M)
        self.assert_alive(srv)

    def test_client_reset_reaches_server(self):
        # an RST from the client closes the connection to the target
        # promptly, whether the target is reading or sending
        srv = self.server()
        for steps in (["read"], ["flood"]):
            with self.subTest(steps=steps):
                tok = client.new_token()
                s = self.script(tok, steps)
                if steps == ["read"]:
                    s.sendall(b"x" * (256 * K))
                else:
                    client.recv_exact(s, 256 * K)
                client.reset(s)
                self.assertNotEqual(self.result(tok, 5.0), "PENDING",
                                    "the target never saw the reset")
        self.assert_alive(srv)

    # --- before the connection to the target is ready ----------------------
    def test_data_and_fin_before_upstream_ready(self):
        # data and FIN pipelined behind the request, sent before the
        # server has replied or even connected to the target, are kept
        srv = self.server()
        sizes = [0, 1, 1000, 64 * K, 512 * K] * 40
        hosts = [self.t4, self.t6]

        def one(i):
            data = os.urandom(sizes[i])
            s = self.pipelined(hosts[i % 2], self.bed.P_DIGEST, data,
                               fin=True)
            try:
                self.read_replies(s)
                return client.read_line(s) == client.digest(data)
            finally:
                s.close()

        self.assertTrue(all(self.parallel(one, range(len(sizes)))))
        self.assert_alive(srv)

    def test_close_before_upstream_ready(self):
        # the client leaves right after its request: while the server
        # connects, or waits for a target that never answers
        srv = self.server()

        def one(i):
            host = self.bed.blackhole if i % 4 == 3 else self.t4
            port = self.bed.P_DROP if i % 4 == 3 else self.bed.P_ECHO
            s = self.pipelined(host, port, b"x" * 1000 if i % 2 else b"")
            if i % 3 == 0:
                client.reset(s)
            else:
                s.close()

        self.parallel(one, range(300))
        self.assert_alive(srv)

    # --- protocol shapes ---------------------------------------------------
    def test_server_speaks_first(self):
        self.server()
        for host in (self.t4, self.t6):
            with self.subTest(host=host):
                s = self.connect(host, self.bed.P_BANNER)
                try:
                    self.assertEqual(client.recv_exact(s, 131072),
                                     client.pattern(8, 131072))
                    s.sendall(b"y" * 1000)
                    self.assertEqual(client.recv_exact(s, 1000), b"y" * 1000)
                finally:
                    s.close()

    def test_empty_connection(self):
        self.server()
        # client closes without sending anything
        s = self.connect(self.t4, self.bed.P_COUNT)
        try:
            s.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv_all(s), (b"0\n", "eof"))
        finally:
            s.close()
        # target closes without sending anything
        tok = client.new_token()
        s = self.script(tok, [])
        try:
            self.assertEqual(client.recv_all(s), (b"", "eof"))
        finally:
            s.close()

    # --- flow control ----------------------------------------------------
    def test_slow_client_reader(self):
        # the client stops reading for longer than the idle release: the
        # zero window holds, the server does not spin, nothing is lost
        srv = self.server()
        n = 32 * M
        tok = client.new_token()
        s = self.script(tok, ["send:%d" % n], timeout=20.0)
        try:
            head = client.recv_exact(s, M)
            c0 = self.cpu(srv)
            time.sleep(3.0)
            spent = self.cpu(srv) - c0
            rest, how = client.recv_all(s)
        finally:
            s.close()
        self.assertEqual(how, "eof")
        self.assertEqual(client.digest(head + rest),
                         client.digest(client.pattern(tok, n)))
        self.assertLess(spent, 0.3, "server busy while the client stalls")

    def test_slow_server_reader(self):
        # the target stops reading: the upload waits without spinning and
        # arrives in full
        srv = self.server()
        tok = client.new_token()
        up = client.pattern(tok, 32 * M)
        s = self.script(tok, ["sleep:3", "read"], timeout=20.0)
        try:
            def writer():
                s.sendall(up)
                s.shutdown(socket.SHUT_WR)

            t = threading.Thread(target=writer)
            t.start()
            time.sleep(0.5)
            c0 = self.cpu(srv)
            time.sleep(2.0)
            spent = self.cpu(srv) - c0
            t.join(20.0)
            self.assertEqual(self.result(tok, 20.0), client.digest(up))
        finally:
            s.close()
        self.assertLess(spent, 0.3, "server busy while the target stalls")

    # --- cleanup ---------------------------------------------------------
    def test_no_fd_leak_on_any_close_path(self):
        # every way a session ends gives both of its sockets back
        srv = self.server()
        pid = srv.pid

        def one(i):
            kind = i % 9
            try:
                if kind == 0:
                    s = self.connect(self.t4, self.bed.P_ECHO)
                    client.tcp_echo(s, 10000)
                    s.close()
                elif kind == 1:
                    s = self.connect(self.t4, self.bed.P_SINK)
                    s.sendall(b"x" * 100000)
                    client.reset(s)
                elif kind == 2:
                    s = self.script(client.new_token(), ["send:1000", "rst"])
                    client.recv_all(s)
                    s.close()
                elif kind == 3:
                    s = self.connect(self.t4, self.bed.P_DIGEST)
                    client.tcp_upload_digest(s, 1000)
                    s.close()
                elif kind == 4:
                    s = self.script(client.new_token(),
                                    ["send:1000", "shutwr", "read"])
                    client.recv_all(s)
                    s.sendall(b"z" * 1000)
                    s.close()
                elif kind == 5:
                    self.connect(self.t4, self.bed.P_CLOSED).close()
                elif kind == 6:
                    self.connect(self.t4, self.bed.P_ECHO).close()
                elif kind == 7:
                    s = self.connect(self.t4, self.bed.P_SOURCE)
                    client.recv_exact(s, 100000)
                    s.close()
                else:
                    s = client.tcp_connect(*self.proxy)
                    s.sendall(b"\x05\x01")          # handshake cut short
                    s.close()
            except OSError:
                pass

        self.parallel(one, range(18))           # warm up
        time.sleep(1.0)
        base = self.bed.fd_count(pid)
        self.parallel(one, range(450))
        self.assertTrue(client.wait_for(
            lambda: self.bed.fd_count(pid) <= base, 15.0),
            "fds: %d before, %d after" % (base, self.bed.fd_count(pid)))
        self.assert_alive(srv)

    # --- slow ------------------------------------------------------------
    def test_session_outlives_closed_client(self):
        # Both FINs are exchanged with the client, and its connection goes
        # through TIME-WAIT (2 MSL), while the upload still waits for the
        # target: it must still arrive (the same case used a freed pcb in
        # hev-socks5-tunnel).  Takes over two minutes: HEVTEST_SLOW=1.
        self.require(os.environ.get("HEVTEST_SLOW"),
                     "slow (130 s), set HEVTEST_SLOW=1")
        self.small_buffers()
        srv = self.server()

        def one(n):
            tok = client.new_token()
            # A segment dropped while the target stalls is retransmitted
            # after a backed-off RTO, up to 120 s after the stall: wait so
            # long, a slow one is not a lost one.
            s = self.script(tok, ["shutwr", "sleep:130", "read"],
                            timeout=400.0)
            # Keep the socket open until the data has arrived: the kernel
            # gives up on the unsent data of a closed socket that faces a
            # zero window for long (tcp_orphan_retries) and resets it.
            try:
                client.recv_all(s)
                s.sendall(client.pattern(tok, n))
                s.shutdown(socket.SHUT_WR)
                client.recv_all(s)
                got = self.result(tok, 400.0)
            except OSError as e:        # the ctrl port is behind the server
                got = "ctrl: %s" % type(e).__name__
            finally:
                s.close()
            return n, got, client.digest(client.pattern(tok, n))

        out = self.parallel(one, SWEEP[:16])
        self.assert_alive(srv)
        self.assertEqual([(n, g) for n, g, w in out if g != w], [])
