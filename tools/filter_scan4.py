"""Screen an inclusive range of maxima using bounded DPLL and forced sums.

Write one unresolved maximum per line to stdout. The resulting list can be
passed to run_events_parallel.py via --candidates. Survivors include all
budget cutoffs and need further checking. This independent filter does not
attempt to reproduce the historical candidate list.

v4 over v3:
- also tracks sums s <= M (composite) as constraints when tight (<= TIGHT
  witness pairs, including the pair (1,s)): supplies the "4 or 8 or 16"
  even-element disjunctions that ignite kills, esp. for odd M
- branch candidates ordered evens-first (even elements create odd prime sums
  with big odds -> the main kill mechanism)
- two-tier budgets in main (cheap pass, then heavy pass on survivors)

Usage: python3 tools/filter_scan4.py LO HI [NCAP1] [NCAP2] > candidates.txt
"""
import argparse
import sys
import time
from math import isqrt
from collections import deque

KILL, SURV = 0, 1
TIGHT = 4


def sieve(n):
    b = bytearray([1]) * (n + 1)
    b[0:2] = b"\x00\x00"
    for i in range(2, isqrt(n) + 1):
        if b[i]:
            b[i * i:: i] = bytearray(len(range(i * i, n + 1, i)))
    return b


class State:
    __slots__ = ("F", "Fl", "EXC", "pend", "dc")

    def __init__(self):
        self.F = set()
        self.Fl = []
        self.EXC = set()
        self.pend = {}
        self.dc = {}

    def clone(self):
        st = State.__new__(State)
        st.F = set(self.F)
        st.Fl = list(self.Fl)
        st.EXC = set(self.EXC)
        st.pend = dict(self.pend)
        st.dc = dict(self.dc)
        return st


def make_runner(HI, isp):
    fp_cache = {}
    small_primes = [i for i in range(2, isqrt(2 * HI + 4) + 2) if isp[i]]

    def raw_pairs(s):
        r = fp_cache.get(s)
        if r is None:
            n = s
            fac = []
            for p in small_primes:
                if p * p > n:
                    break
                if n % p == 0:
                    c = 0
                    while n % p == 0:
                        n //= p
                        c += 1
                    fac.append((p, c))
            if n > 1:
                fac.append((n, 1))
            divs = [1]
            for (p, c) in fac:
                divs = [d * p ** i for d in divs for i in range(c + 1)]
            r = sorted((d, s // d) for d in divs if 2 <= d and d * d <= s)
            fp_cache[s] = r
        return r

    def run_M(M, node_cap=600, fcap=400, depth_cap=30):

        def dead(v, st):
            if v in st.EXC:
                return True
            c = st.dc.get(v, 0)
            if c is True:
                return True
            Fl = st.Fl
            n = len(Fl)
            if c < n:
                for i in range(c, n):
                    t = Fl[i] + v
                    if t > M and isp[t]:
                        st.dc[v] = True
                        return True
                st.dc[v] = n
            return False

        def note_sum(st, q, s):
            """Record constraint for sum s (guaranteed in A+A). KILL-> True."""
            if s <= M:
                if isp[s]:
                    if s not in st.F:
                        q.append(s)
                elif s > 3 and s not in st.pend and s not in st.F:
                    rp = raw_pairs(s)
                    if len(rp) < TIGHT:
                        if not any(d in st.F and e in st.F for (d, e) in rp):
                            st.pend[s] = None
            else:
                if isp[s]:
                    return True
                if s not in st.pend:
                    st.pend[s] = None
            return False

        def live_list(st, s):
            W = st.pend[s]
            if W is None:
                W = [(d, e) for (d, e) in raw_pairs(s) if e <= M]
                if s <= M:
                    W = [(1, s)] + W
            return [(d, e) for (d, e) in W
                    if not dead(d, st) and not dead(e, st)]

        def propagate(st, q):
            while True:
                while q:
                    v = q.popleft()
                    if v in st.F:
                        continue
                    if dead(v, st):
                        return KILL
                    for y in st.Fl:
                        if note_sum(st, q, v + y):
                            return KILL
                    if note_sum(st, q, v + v):
                        return KILL
                    st.F.add(v)
                    st.Fl.append(v)
                    st.pend.pop(v, None)   # value v itself witnesses (1,v)
                    if len(st.Fl) > fcap:
                        return None
                progressed = False
                for s in list(st.pend):
                    W2 = live_list(st, s)
                    if not W2:
                        return KILL
                    if len(W2) == 1:
                        d, e = W2[0]
                        del st.pend[s]
                        if d not in st.F:
                            q.append(d)
                        if e not in st.F:
                            q.append(e)
                        progressed = True
                    elif any(d in st.F and e in st.F for (d, e) in W2):
                        del st.pend[s]
                        progressed = True
                    else:
                        st.pend[s] = W2
                if q:
                    continue
                if not progressed:
                    return None

        nodes = [0]

        def search(st, q, depth):
            nodes[0] += 1
            if nodes[0] > node_cap:
                return SURV
            if propagate(st, q) == KILL:
                return KILL
            if len(st.Fl) > fcap or depth > depth_cap:
                return SURV
            if not st.pend:
                return SURV
            s_best = min(st.pend, key=lambda s: (len(st.pend[s]), s))
            W_best = st.pend[s_best]
            cand = sorted({v for de in W_best for v in de
                           if v not in st.F and v != 1},
                          key=lambda v: (v & 1, v))
            if not cand:
                return SURV
            v = cand[0]
            st1 = st.clone()
            if search(st1, deque([v]), depth + 1) == SURV:
                return SURV
            st2 = st.clone()
            st2.EXC.add(v)
            return search(st2, deque(), depth + 1)

        st0 = State()
        return search(st0, deque((1, 2, 3, 5, 7, M)), 0), nodes[0]

    return run_M


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lo", type=int)
    parser.add_argument("hi", type=int)
    parser.add_argument("ncap1", type=int, nargs="?", default=600)
    parser.add_argument("ncap2", type=int, nargs="?", default=12000)
    args = parser.parse_args()
    lo, hi, ncap1, ncap2 = args.lo, args.hi, args.ncap1, args.ncap2
    if not 7 <= lo <= hi <= 1_000_000:
        parser.error("require 7 <= lo <= hi <= 1000000")
    if min(ncap1, ncap2) < 0:
        parser.error("node caps must be nonnegative")
    t0 = time.time()
    isp = sieve(2 * hi + 4)
    run_M = make_runner(hi, isp)
    t1 = time.time()
    tier1 = []
    for M in range(lo, hi + 1):
        r, nd = run_M(M, node_cap=ncap1)
        if r == SURV:
            tier1.append(M)
    t2 = time.time()
    surv = []
    for M in tier1:
        r, nd = run_M(M, node_cap=ncap2, fcap=600, depth_cap=48)
        if r == SURV:
            surv.append(M)
    # Emit the list only after both passes have finished.
    for M in surv:
        print(M)
    odd = sum(1 for M in surv if M & 1)
    print(f"--- filter4 [{lo},{hi}] caps=({ncap1},{ncap2}): "
          f"tier1 {len(tier1)}, final {len(surv)} ({odd} odd) "
          f"| t1 {t2-t1:.1f}s t2 {time.time()-t2:.1f}s sieve {t1-t0:.1f}s",
          file=sys.stderr)
