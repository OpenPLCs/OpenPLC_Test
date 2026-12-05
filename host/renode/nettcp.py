"""The PC on Renode's virtual switch for the fixture's Ethernet session (T4-10).

The chip's Ethernet reaches no real network: udp_frame_bridge.cs tunnels raw
frames to this process (as it does for T3-11's netpeer.py). Here the peer does
three things the fixture's eth steps (eth-down / eth-up / eth-throughput) need
and Renode cannot:

  * answers ARP for its own address and serves DHCP, so the board's lwIP leases
    an address (Renode has no DHCP server);
  * leases a loopback-range address (127.0.0.50), one that this host can bind
    and dial without a route or admin rights, so PortTool can reach the board's
    TCP server (DECISIONS.md: the executor dials ip= from the frame, tcp auto);
  * runs a small user-space TCP so PortTool's loopback connection to
    127.0.0.50:5000 is relayed, byte for byte, to the board's listener over the
    frame bridge. One connection at a time (the board serves one), in-order
    delivery, cumulative ACKs, a receive window, and retransmission on timeout:
    enough for eth-throughput's zero-loss flood (1024 B packets, 16 KB in
    flight; $PORTTOOL src/ptecho/flood.go).

A second emulated lwIP node is not the peer here on purpose: PortTool must be
the peer (the thing the board talks to), as on a bench. See
$PROD/docs/engineering/HOW-TO-RUN-PORTTOOL-TESTS.md, "Renode 里的工装固件".
"""

import os
import socket
import struct
import sys
import threading
import time

DEBUG = bool(os.environ.get("PT_ETH_DEBUG"))

# The peer's own L2/L3 identity, and the address it hands the board. 127.0.0.50
# is in 127/8, which Windows and Linux both let an unprivileged process bind and
# dial on loopback; 10.x (netpeer.py's) is not bound to any interface here, so
# PortTool could not dial it. The board and the peer share 127.0.0.0/24.
MY_MAC = bytes.fromhex("020000000002")
BCAST_MAC = b"\xff" * 6
MY_IP = socket.inet_aton("127.0.0.1")
GUEST = "127.0.0.50"
GUEST_IP = socket.inet_aton(GUEST)
MASK = socket.inet_aton("255.255.255.0")
BCAST_IP = socket.inet_aton("127.0.0.255")

FIN, SYN, RST, PSH, ACK = 0x01, 0x02, 0x04, 0x08, 0x10
MASK32 = 0xFFFFFFFF


# --- checksums and framing ---------------------------------------------------

def _csum(b):
    if len(b) % 2:
        b += b"\0"
    s = sum(struct.unpack("!%dH" % (len(b) // 2), b))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def _eth(dst, ethertype, payload):
    f = dst + MY_MAC + struct.pack("!H", ethertype) + payload
    return f + b"\0" * max(0, 60 - len(f))


def _ip(src, dst, proto, payload, ident):
    total = 20 + len(payload)
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, ident & 0xFFFF, 0x4000, 64, proto, 0, src, dst)
    hdr = hdr[:10] + struct.pack("!H", _csum(hdr)) + hdr[12:]
    return hdr + payload


def _udp(src, dst, sport, dport, payload):
    udp = struct.pack("!HHHH", sport, dport, 8 + len(payload), 0) + payload
    c = _csum(src + dst + struct.pack("!BBH", 0, 17, len(udp)) + udp) or 0xFFFF
    return udp[:6] + struct.pack("!H", c) + udp[8:]


def _tcp(src, dst, sport, dport, seq, ack, flags, window, payload=b"", opts=b""):
    if len(opts) % 4:
        opts += b"\0" * (4 - len(opts) % 4)
    offset = (5 + len(opts) // 4) << 4
    hdr = struct.pack("!HHIIBBHHH", sport, dport, seq & MASK32, ack & MASK32, offset, flags, window, 0, 0)
    seg = hdr + opts + payload
    c = _csum(src + dst + struct.pack("!BBH", 0, 6, len(seg)) + seg)
    return seg[:16] + struct.pack("!H", c) + seg[18:]


# --- DHCP --------------------------------------------------------------------

def _dhcp_reply(req, msgtype):
    bootp = (struct.pack("!BBBB", 2, 1, 6, 0) + req[4:8] + b"\0\0\x80\x00" + b"\0" * 4 + GUEST_IP + MY_IP
             + b"\0" * 4 + req[28:44] + b"\0" * 192)
    opts = (b"\x63\x82\x53\x63" + bytes([53, 1, msgtype, 54, 4]) + MY_IP + bytes([51, 4]) + struct.pack("!I", 3600)
            + bytes([1, 4]) + MASK + bytes([3, 4]) + MY_IP + bytes([28, 4]) + BCAST_IP + b"\xff")
    payload = bootp + opts
    return _eth(BCAST_MAC, 0x0800, _ip(MY_IP, b"\xff" * 4, 17, _udp(MY_IP, b"\xff" * 4, 67, 68, payload), 0))


def _dhcp_type(payload):
    opts, i = payload[240:], 0
    while i < len(opts) and opts[i] != 255:
        if opts[i] == 0:
            i += 1
            continue
        if opts[i] == 53:
            return opts[i + 2]
        i += 2 + opts[i + 1]
    return None


def _parse_mss(opts):
    i = 0
    while i < len(opts):
        k = opts[i]
        if k == 0:
            break
        if k == 1:
            i += 1
            continue
        if i + 1 >= len(opts):
            break
        length = opts[i + 1]
        if k == 2 and length == 4:
            return struct.unpack("!H", opts[i + 2:i + 4])[0]
        i += length
    return None


# --- one TCP connection to the board -----------------------------------------

class TcpConn(object):
    """The host as TCP client to the board's listener. One connection, in-order
    delivery to the app, a receive window, cumulative ACKs and a retransmit
    timer. Loopback UDP rarely drops or reorders, so the sender is Go-Back-1 and
    the receiver drops out-of-order segments and re-ACKs: slow on loss, correct."""

    RCV_WND = 32768
    MSS = 1460          # what we advertise for the board's segments
    RTO = 0.3

    def __init__(self, peer, board_mac, board_ip, board_port, local_port):
        self.peer = peer
        self.board_mac = board_mac
        self.board_ip = board_ip
        self.board_port = board_port
        self.local_port = local_port
        self.lock = threading.Lock()
        self.state = "SYN_SENT"
        self.iss = 1000
        self.snd_una = self.iss
        self.snd_nxt = self.iss
        self.snd_wnd = 0
        self.send_mss = 536
        self.rcv_nxt = 0
        self.unacked = bytearray()     # sent, not yet ACKed, starting at snd_una
        self.pending = bytearray()     # app bytes not yet put on the wire
        self.last_send = 0.0
        self.ident = 0
        self.last_adv = self.RCV_WND
        self.rx_unconsumed = 0
        self.established = threading.Event()
        self.closed = threading.Event()
        self.rxq = __import__("queue").Queue()

    # -- wire ------------------------------------------------------------------

    def _adv_wnd(self):
        return max(0, self.RCV_WND - self.rx_unconsumed)

    def _send(self, flags, seq, ack, payload=b"", opts=b""):
        self.ident = (self.ident + 1) & 0xFFFF
        self.last_adv = self._adv_wnd()
        seg = _tcp(MY_IP, self.board_ip, self.local_port, self.board_port,
                   seq, ack, flags, self.last_adv, payload, opts)
        self.peer.send_frame(_eth(self.board_mac, 0x0800, _ip(MY_IP, self.board_ip, 6, seg, self.ident)))
        self.last_send = time.monotonic()

    def start(self):
        with self.lock:
            # MSS option, so the board keeps its segments within our frame size.
            self._send(SYN, self.iss, 0, opts=struct.pack("!BBH", 2, 4, self.MSS))

    def _ack(self):
        self._send(ACK, self.snd_nxt, self.rcv_nxt)

    def _flush(self):
        while self.pending:
            inflight = self.snd_nxt - self.snd_una
            usable = self.snd_wnd - inflight
            if usable <= 0:
                break
            n = min(len(self.pending), self.send_mss, usable)
            chunk = bytes(self.pending[:n])
            del self.pending[:n]
            self.unacked += chunk
            seq = self.snd_nxt
            self.snd_nxt += n
            self.peer.n_to_board += n
            self._send(ACK | PSH, seq, self.rcv_nxt, chunk)

    # -- app side --------------------------------------------------------------

    def send(self, data):
        with self.lock:
            if self.state != "ESTAB":
                return
            self.pending += data
            self._flush()

    def read(self, timeout):
        try:
            return self.rxq.get(timeout=timeout)
        except Exception:
            return b""

    def rx_consumed(self, n):
        with self.lock:
            self.rx_unconsumed = max(0, self.rx_unconsumed - n)
            if self._adv_wnd() - self.last_adv >= self.MSS:
                self._ack()      # window opened: tell the board it may send more

    def reset(self):
        with self.lock:
            if self.state not in ("CLOSED",):
                try:
                    self._send(RST | ACK, self.snd_nxt, self.rcv_nxt)
                except OSError:
                    pass
            self.state = "CLOSED"
        self.closed.set()
        self.rxq.put(b"")

    # -- bridge side -----------------------------------------------------------

    def on_segment(self, seq, ack, flags, window, payload, opts):
        with self.lock:
            if flags & RST:
                self.state = "CLOSED"
                self.closed.set()
                self.rxq.put(b"")
                return

            if self.state == "SYN_SENT":
                if (flags & SYN) and (flags & ACK):
                    self.rcv_nxt = (seq + 1) & MASK32
                    self.snd_una = self.iss + 1
                    self.snd_nxt = self.iss + 1
                    self.unacked = bytearray()
                    self.snd_wnd = window
                    mss = _parse_mss(opts)
                    if mss:
                        self.send_mss = min(mss, 1460)
                    self.state = "ESTAB"
                    self._ack()
                    self.established.set()
                return

            if self.state not in ("ESTAB", "CLOSE_WAIT"):
                return

            self.snd_wnd = window
            if flags & ACK:
                acked = (ack - self.snd_una)
                if 0 < acked <= len(self.unacked):
                    del self.unacked[:acked]
                    self.snd_una += acked

            if payload:
                if seq == (self.rcv_nxt & MASK32):
                    self.rcv_nxt = (self.rcv_nxt + len(payload)) & MASK32
                    self.rx_unconsumed += len(payload)
                    self.peer.n_from_board += len(payload)
                    self.rxq.put(bytes(payload))
                    self._ack()
                else:
                    self._ack()      # out of order / already seen: re-ACK

            if flags & FIN and seq == (self.rcv_nxt & MASK32):
                self.rcv_nxt = (self.rcv_nxt + 1) & MASK32
                self.state = "CLOSE_WAIT"
                self._ack()
                self.closed.set()
                self.rxq.put(b"")

            self._flush()

    def tick(self):
        with self.lock:
            now = time.monotonic()
            if self.state == "SYN_SENT" and now - self.last_send > self.RTO:
                self._send(SYN, self.iss, 0, opts=struct.pack("!BBH", 2, 4, self.MSS))
            elif self.state in ("ESTAB", "CLOSE_WAIT") and self.unacked and now - self.last_send > self.RTO:
                n = min(self.send_mss, len(self.unacked))
                self.peer.n_retrans += 1
                self._send(ACK | PSH, self.snd_una, self.rcv_nxt, bytes(self.unacked[:n]))


# --- the peer: bridge thread + TCP relay -------------------------------------

class EthPeer(object):
    """Answers ARP/DHCP on the frame bridge and relays one TCP connection from
    PortTool (loopback 127.0.0.50:<port>) to the board's listener. listen_port
    is the UDP port this binds to receive the board's frames; bridge_port is
    udp_frame_bridge.cs's own listen port, where frames to the board are sent."""

    # Bytes/second we forward to the board. Unpaced, the full-speed loopback
    # flood keeps the Renode ETH interrupts so busy that TIM6 (the HAL tick, the
    # lowest NVIC priority) is starved and HAL_GetTick stops advancing, so the
    # firmware never reaches its 500 ms !eth frame -- the mirror itself keeps
    # running on interrupts, but the session's frames never arrive. A real board
    # at line rate does not stall; the emulated one runs ~7x slower than real, so
    # we pace. Rate is recorded, not judged (DECISIONS.md 178), so this is sound.
    RATE = int(os.environ.get("PT_ETH_RATE", "24000"))

    def __init__(self, listen_port, bridge_port, board_tcp_port=5000):
        self.bridge_addr = ("127.0.0.1", bridge_port)
        self.board_tcp_port = board_tcp_port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", listen_port))
        self.sock.settimeout(0.05)
        self.sendlock = threading.Lock()
        self.stop = threading.Event()
        self.board_mac = None
        self.leased = threading.Event()
        self.conn = None
        self.next_port = 42000
        self.log = []
        self.bridge_thread = None
        self.listener = None
        self.accept_thread = None
        self.n_to_board = 0
        self.n_from_board = 0
        self.n_retrans = 0

    def send_frame(self, data):
        with self.sendlock:
            try:
                self.sock.sendto(data, self.bridge_addr)
            except OSError:
                pass

    def alloc_port(self):
        self.next_port += 1
        return self.next_port

    def start(self):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind((GUEST, self.board_tcp_port))
        self.listener.listen(1)
        self.listener.settimeout(0.3)
        self.bridge_thread = threading.Thread(target=self._bridge_loop, daemon=True)
        self.accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.bridge_thread.start()
        self.accept_thread.start()
        if DEBUG:
            threading.Thread(target=self._debug_loop, daemon=True).start()

    def _debug_loop(self):
        while not self.stop.is_set():
            time.sleep(2)
            c = self.conn
            st = c.state if c else "-"
            extra = ""
            if c:
                extra = " una=%d nxt=%d wnd=%d pend=%d unack=%d rcv=%d" % (
                    c.snd_una, c.snd_nxt, c.snd_wnd, len(c.pending), len(c.unacked), c.rcv_nxt & MASK32)
            sys.stderr.write("[ethdbg] state=%s to_board=%d from_board=%d retr=%d%s\n"
                             % (st, self.n_to_board, self.n_from_board, self.n_retrans, extra))
            sys.stderr.flush()

    def close(self):
        self.stop.set()
        if self.conn is not None:
            self.conn.reset()
        for t in (self.accept_thread, self.bridge_thread):
            if t is not None:
                t.join(3)
        try:
            self.listener.close()
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    # -- bridge: ARP, DHCP, TCP demux -----------------------------------------

    def _bridge_loop(self):
        while not self.stop.is_set():
            c = self.conn
            if c is not None:
                c.tick()
            try:
                f, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except ConnectionResetError:
                # Windows: a prior sendto drew an ICMP port-unreachable (the
                # bridge not up yet, or gone). Not fatal to the socket.
                continue
            except OSError:
                if self.stop.is_set():
                    return
                continue
            self._handle(f)

    def _handle(self, f):
        if len(f) < 14:
            return
        src, ethertype = f[6:12], struct.unpack("!H", f[12:14])[0]
        self.board_mac = src
        if ethertype == 0x0806:
            # Answer only for our own address: staying silent for 127.0.0.50 lets
            # the board's DHCP ARP-probe find no conflict and keep the lease.
            if len(f) >= 42 and struct.unpack("!H", f[20:22])[0] == 1 and f[38:42] == MY_IP:
                arp = struct.pack("!HHBBH", 1, 0x0800, 6, 4, 2) + MY_MAC + MY_IP + src + f[28:32]
                self.send_frame(_eth(src, 0x0806, arp))
            return
        if ethertype != 0x0800 or len(f) < 34:
            return
        ip = f[14:]
        ihl = (ip[0] & 0xF) * 4
        proto = ip[9]
        total = struct.unpack("!H", ip[2:4])[0]
        body = ip[ihl:total] if total >= ihl else ip[ihl:]
        if proto == 17:
            if len(body) < 8:
                return
            dport = struct.unpack("!H", body[2:4])[0]
            payload = body[8:]
            if dport == 67:
                kind = _dhcp_type(payload)
                if kind in (1, 3):      # DISCOVER -> OFFER, REQUEST -> ACK
                    self.send_frame(_dhcp_reply(payload, 2 if kind == 1 else 5))
                    if kind == 3 and not self.leased.is_set():
                        self.leased.set()
                        self.log.append("leased %s" % GUEST)
        elif proto == 6:
            self._tcp_in(ip[ihl:ihl + 4], body)

    def _tcp_in(self, src_ip, seg):
        if len(seg) < 20:
            return
        sport, dport, seq, ack = struct.unpack("!HHII", seg[:12])
        data_off = (seg[12] >> 4) * 4
        flags = seg[13]
        window = struct.unpack("!H", seg[14:16])[0]
        opts = seg[20:data_off]
        payload = seg[data_off:]
        c = self.conn
        if c is not None and dport == c.local_port and sport == c.board_port:
            c.on_segment(seq, ack, flags, window, payload, opts)

    # -- relay: PortTool's loopback socket <-> the board's TCP ----------------

    def _accept_loop(self):
        while not self.stop.is_set():
            try:
                cs, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self._serve(cs)

    def _serve(self, cs):
        if self.board_mac is None:
            # No frame from the board yet: nothing to address a SYN to.
            end = time.monotonic() + 5
            while self.board_mac is None and time.monotonic() < end and not self.stop.is_set():
                time.sleep(0.05)
        if self.board_mac is None:
            cs.close()
            return
        conn = TcpConn(self, self.board_mac, GUEST_IP, self.board_tcp_port, self.alloc_port())
        self.conn = conn
        conn.start()
        if not conn.established.wait(6):
            self.log.append("no SYN-ACK from the board")
            conn.reset()
            self.conn = None
            cs.close()
            return
        self.log.append("tcp up: PortTool <-> board %s:%d" % (GUEST, self.board_tcp_port))
        t_in = threading.Thread(target=self._pump_in, args=(cs, conn), daemon=True)
        t_in.start()
        self._pump_out(cs, conn)
        conn.closed.set()
        try:
            cs.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        t_in.join(2)
        conn.reset()
        self.conn = None
        try:
            cs.close()
        except OSError:
            pass

    def _pump_in(self, cs, conn):
        cs.settimeout(0.3)
        budget, last = 0.0, time.monotonic()
        cap = 4096 if self.RATE else 65536
        while not conn.closed.is_set() and not self.stop.is_set():
            try:
                data = cs.recv(cap)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            if self.RATE:
                now = time.monotonic()
                budget += (now - last) * self.RATE
                last = now
                if budget >= len(data):
                    budget -= len(data)
                else:
                    time.sleep((len(data) - budget) / self.RATE)
                    budget = 0.0
            conn.send(data)
        conn.closed.set()

    def _pump_out(self, cs, conn):
        while not self.stop.is_set():
            data = conn.read(0.3)
            if data:
                try:
                    cs.sendall(data)
                    conn.rx_consumed(len(data))
                except OSError:
                    break
            elif conn.closed.is_set():
                break


def serve(listen_port, bridge_port, board_tcp_port, stop_event):
    """Standalone driver (for a smoke test): run until stop_event is set."""
    peer = EthPeer(listen_port, bridge_port, board_tcp_port)
    peer.start()
    try:
        while not stop_event.is_set():
            time.sleep(0.2)
    finally:
        peer.close()
