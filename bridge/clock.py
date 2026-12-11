"""Sample times from the sample count, live.

Packets arrive in bursts (USB and Bluetooth delays of 5-30 ms, sometimes more). The armband samples at a fixed
rate, so sample k is given the time  t(k) = a + k / rate  on the receiving machine's clock, where the line is the
lower envelope of arrival time against k: the least-delayed packets. The recorder fits the same line offline over
a whole take (bridge/recorder.py).

k counts lost samples too. Losses are found two ways:
- EMG comes on four characteristics in turn (turns=4). A skipped turn is an exact count of lost packets, modulo 4;
  the arrival time decides how many whole rounds of 4 were lost as well.
- IMU has no counter: a packet that arrives later than the envelope by more than the usual spread of delays counts
  as following lost packets. A loss missed that way shows up afterwards (every packet then arrives a period late)
  and is added then, with the LATE_FIX flag.
A packet identical to the one before it (same bytes, same turn) is a repeat: it is dropped and counted.
"""
import collections
import math

import numpy as np

FLAG_LOST = 1      # samples were lost just before this one (the sequence number jumps)
FLAG_LATE_FIX = 2  # the clock corrected its count after the fact (see above)
FLAG_WARMUP = 4    # the rate is not fitted yet (first seconds after a (re)connection)
FLAG_REPEAT = 8    # a repeated packet was dropped just before this one


class StreamClock:
    TOL = 0.5  # packets: how much earlier than the envelope a packet may arrive before it means a miscount

    def __init__(self, rate, per_packet=1, turns=None, block_s=1.0, fit_s=60.0, min_blocks=5,
                 spread_window_s=10.0, max_rate_dev=0.01):
        self.rate0 = float(rate)
        self.period0 = 1.0 / self.rate0
        self.pp = per_packet
        self.turns = turns
        self.block_s, self.fit_s, self.min_blocks = block_s, fit_s, min_blocks
        self.max_rate_dev = max_rate_dev
        self.pkt_period0 = self.pp * self.period0
        self.resid = collections.deque(maxlen=max(50, int(spread_window_s * self.rate0 / self.pp)))
        # counters
        self.received = 0      # samples received
        self.lost = 0          # samples lost (in the count)
        self.repeats = 0       # packets dropped as repeats
        self.late_fixes = 0
        self.next_k = None
        self._resync = False
        self._reset_model()

    # --- model: t(k) = a + (period0 + b) * k
    def _reset_model(self):
        self.a = None
        self.b = 0.0
        self.blocks = collections.deque()          # (k_mean, e_min), e = t - k * period0
        self._blk = None                           # [t_start, e_min, k_sum, n]
        self.fitted = False
        self.last_turn = None
        self.last_payload = None
        self._gap = None                           # [k at gap, min residual since, t of gap]
        self._jump = None                          # [k, samples counted lost, packets since]
        self._held = []                            # (t, k) of packets since an unconfirmed jump
        self._last_t = None
        self.resid.clear()

    @property
    def rate(self):
        return 1.0 / (self.period0 + self.b)

    def t_of(self, k):
        return self.a + (self.period0 + self.b) * k

    def spread(self):
        """Usual extra delay, in packets: the 99th percentile of recent residuals (at least 1 packet)."""
        if len(self.resid) < 50:
            return 6.0 if self.turns else 3.0
        r = sorted(self.resid)
        return max(1.0, r[int(0.99 * (len(r) - 1))])

    def typical(self):
        """Typical extra delay, in packets: the median of recent residuals."""
        if len(self.resid) < 20:
            return 0.5
        r = sorted(self.resid)
        return r[len(r) // 2]

    def resync(self):
        """Call after a reconnection: the next packet is placed by its arrival time, and the model is refitted."""
        self._resync = True

    # --- one packet
    def packet(self, t, turn=None, payload=None):
        """Place a packet that arrived at time t. Returns (k, flags, times of its samples), or None for a repeat."""
        flags = 0
        if (payload is not None and payload == self.last_payload
                and (self.turns is None or turn == self.last_turn)):
            self.repeats += 1
            self._pending = getattr(self, "_pending", 0) | FLAG_REPEAT
            return None
        flags |= getattr(self, "_pending", 0)
        self._pending = 0

        if self.next_k is None:                      # first packet ever
            k = 0
            self.a = t
        elif self._resync or self.a is None:         # after a reconnection: place by time, refit
            k_est = (t - self.a) / (self.period0 + self.b) if self.a is not None else self.next_k
            k = max(self.next_k, int(math.floor(k_est - self.spread() * self.pp)))
            if self.turns and self.last_turn is not None and turn is not None:
                k += ((turn - (self.last_turn + 1)) % self.turns) * self.pp
                k = max(k, self.next_k)
            b = self.b
            self._reset_model()
            self.b = b
            self.a = t - (self.period0 + self.b) * k
            self._resync = False
        else:
            r = (t - self.t_of(self.next_k)) / self.pkt_period0   # packets late against the envelope
            allow, tol = self.spread(), self.TOL
            # Attribute more lost packets only while the packet would otherwise be later than usual by over a
            # packet, and would not then arrive before the envelope.
            if self.turns is not None and turn is not None and self.last_turn is not None:
                d = (turn - (self.last_turn + 1)) % self.turns   # exact, modulo the number of turns
                j = 0
                while r - d - self.turns * j > allow + 1 and r - d - self.turns * (j + 1) >= -tol:
                    j += 1
                n = d + self.turns * j
                by_time = self.turns * j
            else:
                # no counter: take the packets of delay beyond the usual as lost, provisionally. If they were a
                # stall instead, the packets that follow arrive too early for that count, and it is taken back.
                n = max(0, int(math.floor(r - self.typical() + 0.25)))
                by_time = n
            k = self.next_k + n * self.pp
            if by_time:
                self._jump = [k, by_time * self.pp, 0]   # the part of the loss inferred from time only
            if self._last_t is not None and t - self._last_t > 1.6 * self.pkt_period0 and self._gap is None:
                self._gap = [k, math.inf, t]

        if self.next_k is not None and k > self.next_k:
            self.lost += k - self.next_k
            flags |= FLAG_LOST

        # residual of this packet against the model (in packets)
        res = (t - self.t_of(k)) / self.pkt_period0
        if self._jump is not None:
            if res < -self.TOL:
                # earlier than the envelope allows, soon after losses were inferred from time: (some of) that was a
                # delay, not losses. Count back as much as needed. The few samples sent since had sequence
                # numbers too high; this one is flagged LATE_FIX and repeats one of their numbers.
                unit = self.turns or 1
                need = unit * int(math.ceil((-res - self.TOL) / unit))
                back = min(self._jump[1] // self.pp, need) * self.pp
                if back:
                    k -= back
                    self.lost = max(0, self.lost - back)
                    self.late_fixes += 1
                    flags |= FLAG_LATE_FIX
                    self._held = [(tt, kk - back) for tt, kk in self._held]
                    self._jump[1] -= back
                    res = (t - self.t_of(k)) / self.pkt_period0
                if self._jump[1] <= 0:
                    self._jump = None
            if self._jump is not None:
                self._jump[2] += 1
                if self._jump[2] >= 16:
                    self._jump = None
        if self._jump is None:
            for tt, kk in self._held:
                self._feed(tt, kk)
            self._held = []
            res = self._feed(t, k)
        else:
            self._held.append((t, k))       # not used for the model until the jump is confirmed

        # a loss missed at a gap: every packet since then arrives at least a packet late
        if self._gap is not None and self._jump is None:
            g = self._gap
            g[1] = min(g[1], res)
            if t - g[2] >= 1.0:
                self._gap = None
                if g[1] >= 0.75:
                    n = int(math.floor(g[1] + 0.5))
                    if self.turns:
                        n = self.turns * int(math.floor(n / self.turns + 0.5))
                    if n > 0:
                        self._shift(g[0], n * self.pp)
                        k += n * self.pp
                        flags |= FLAG_LATE_FIX

        self.next_k = k + self.pp
        self.last_turn = turn
        self.last_payload = payload
        self._last_t = t
        self.received += self.pp
        if not self.fitted:
            flags |= FLAG_WARMUP

        # the envelope pins a packet's earliest arrival to its first sample k; the packet is sent after its last
        # sample, so the last one gets that time and the earlier ones a period before each (as the recorder's fit)
        return k, flags, [self.t_of(k + j - (self.pp - 1)) for j in range(self.pp)]

    def _feed(self, t, k):
        """Use a settled packet for the model: lower the envelope if it came earlier, keep its residual."""
        res = (t - self.t_of(k)) / self.pkt_period0
        if res < 0:
            self.a += res * self.pkt_period0
            res = 0.0
        self.resid.append(res)
        self._block(t, k)
        return res

    def _shift(self, k_from, n):
        """A loss of n samples was missed at k_from: move the count on."""
        self.lost += n
        self.late_fixes += 1
        self.blocks = collections.deque((km + n, e - n * self.period0) if km >= k_from else (km, e)
                                        for km, e in self.blocks)
        if self._blk is not None:
            self._blk = None

    def _block(self, t, k):
        e = t - k * self.period0
        if self._blk is None:
            self._blk = [t, e, k, 1]
            return
        blk = self._blk
        blk[1] = min(blk[1], e)
        blk[2] += k
        blk[3] += 1
        if t - blk[0] < self.block_s:
            return
        self.blocks.append((blk[2] / blk[3], blk[1]))
        self._blk = None
        horizon = self.fit_s * self.rate0
        while self.blocks and self.blocks[-1][0] - self.blocks[0][0] > horizon:
            self.blocks.popleft()
        self._fit()

    def _fit(self):
        if len(self.blocks) < self.min_blocks:
            return
        km = np.array([b[0] for b in self.blocks])
        em = np.array([b[1] for b in self.blocks])
        c1, c0 = np.polyfit(km - km[-1], em, 1)
        res = em - (c0 + c1 * (km - km[-1]))
        mad = np.median(np.abs(res - np.median(res))) + 1e-5
        keep = np.abs(res - np.median(res)) <= 3 * mad
        if keep.sum() >= self.min_blocks:
            c1, c0 = np.polyfit(km[keep] - km[-1], em[keep], 1)
        lim = self.max_rate_dev * self.period0
        c1 = float(np.clip(c1, -lim, lim))
        # the line through the block minima, lowered to the lowest of the recent ones (lower envelope)
        recent = slice(max(0, len(km) - 10), len(km))
        low = float(np.min(em[recent] - (c0 + c1 * (km[recent] - km[-1]))))
        c0 += low
        self.b = c1
        self.a = float(c0 - c1 * km[-1])
        self.fitted = True

    def stats(self):
        return dict(received=self.received, lost=self.lost, repeats=self.repeats, late_fixes=self.late_fixes,
                    rate=self.rate, fitted=self.fitted)
