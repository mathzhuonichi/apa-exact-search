"""Reproduce the finite lemmas in the appendix on higher sums.

Run with Python 3.10+, NumPy and SymPy. All primality queries in the
window checks are below 2**64, where sympy.isprime is deterministic.
Use python check_higher_sums.py --jobs 8 to run independent moduli in parallel.
"""
import argparse
from collections import Counter
from itertools import combinations_with_replacement
from math import gcd, isqrt
from multiprocessing import Pool

import numpy as np
from sympy import isprime


def windows(bounds):
    """Check all integer windows up to the analytic cutoff, skipping overlaps."""
    count = 0
    for d in range(*bounds):
        a = max(7, (7 * d.bit_length() + 9) // 10)  # a >= log d
        start2 = 500 if d < 512 else 256 if d < 8192 else (d*d + 3)//4
        start5 = 600 if d <= 19 else max(10000, (3*d*d + 4)//5)
        for v, t, end in [(2, start2, 768*d*a*a), (5, start5, 2048*d*a*a)]:
            assert 1 + d*end < 2**64
            while t < end:
                j = t
                while j*v >= (v-1)*t and not isprime(1+d*j):
                    j -= 1
                assert v*j >= (v-1)*t, (d, v, t)
                # This j works through floor(v*j/(v-1)), inclusively.
                t = v*j//(v-1) + 1
                count += 1
    return count


def sieve(n):
    prime = np.ones(n+1, dtype=bool)
    prime[:2] = False
    for p in range(2, isqrt(n)+1):
        if prime[p]:
            prime[p*p::p] = False
    return prime


def progression(d, n):
    """Indicator of primality of 1+d*j, for 0 <= j <= n."""
    result = np.ones(n+1, dtype=bool)
    result[0] = False
    for p in np.flatnonzero(sieve(isqrt(1+d*n))).tolist():
        if d % p == 0:
            continue
        j = -pow(d, -1, p) % p
        if 1+d*j == p:
            j += p
        result[j::p] = False
    return result


def bits(indicator):
    return int.from_bytes(np.packbits(indicator, bitorder="little").tobytes(),
                          byteorder="little")


def sum_bits(values, addends, limit):
    result = 0
    for a in addends:
        result |= values << int(a)
    return result & ((1 << (limit+1))-1)


def small_basis(d):
    """The case k in A and 5 <= d=k-1 <= 511."""
    n = 2_000_000 if d == 5 else 5000
    prime = sieve(1+d*n)
    y = 1+d*np.arange(n+1, dtype=np.int64)
    allowed = prime[y] | ((y % 2 == 0) & prime[y//2]) | ((y % 3 == 0) & prime[y//3])
    allowed[:2] = True
    mask = bits(allowed)
    if d == 5:
        assert sum_bits(mask, np.flatnonzero(allowed[:329]), n) == (1 << (n+1))-1
        return 0
    indices = np.flatnonzero(allowed)
    sums = sum_bits(mask, indices, n)
    assert sums >> 1000 == (1 << (n-999))-1, d
    for _ in range(d-1):
        if sums == (1 << (n+1))-1:
            break
        sums = sum_bits(sums, indices, n)
    assert sums == (1 << (n+1))-1, d
    limit = 16_000_000
    offsets = np.flatnonzero(progression(d, limit))
    gap = int(np.diff(offsets, prepend=0, append=limit+1).max())
    assert gap <= 4000, (d, gap)
    return gap


def three_factors():
    m, p, b = 61_658_749, 1024, 160_000
    assert (m+p)**2 <= b**3 and m <= p*b and b <= m-p
    assert 2*(m//(p*p)) == 116
    prime = sieve(m+p)
    assert prime[m] and prime[m+120] and not prime[m+1:m+120].any()
    for e in (128, 256, 512, 1024):
        assert not (prime[m-e+1:m+1] & prime[m+1:m+e+1]).any()
    assert np.count_nonzero(~prime[b+1:m-p+1:2]) == 27_109_033
    assert prime[2**21-9]
    print("Three-factor example checked.", flush=True)


def bounded_even_part():
    def cube(s):
        return {a*b*c for a, b, c in combinations_with_replacement(s, 3)}

    def counts(required, allowed):
        while True:
            products = cube(allowed)
            keep = {x for x in allowed if all(x+y in products for y in required)}
            if not required <= keep:
                return Counter()
            if keep == allowed:
                break
            allowed = keep
        if required == allowed:
            return Counter([max(allowed)])
        a = max(allowed-required)
        return counts(required | {a}, allowed) + counts(required, allowed-{a})

    tiny = {1, 2, 3, 5, 7}
    assert {a+b for a in tiny for b in tiny} <= cube(tiny)
    for e in (4, 6):
        forced = tiny | {e}
        for n in range(9, 46, 2):
            if isprime(n) and (n-2 in forced or n-e in forced):
                forced.add(n)
        allowed = set(range(1, max(forced)+1, 2)) | set(range(2, e+1, 2))
        products = cube(allowed)
        for n in range(max(forced)+2, 15_001, 2):
            if all(n+b in products for b in forced if b % 2):
                allowed.add(n)
                products.update(n*a*b for a, b in combinations_with_replacement(allowed, 2))
        assert (len(allowed), max(allowed)) == ((61, 769) if e == 4 else (67, 401))
        assert e**2*max(allowed) < 15_000
        expected = {23: 8, 31: 28, 47: 264, 61: 64} if e == 4 else {}
        assert counts(forced, allowed) == expected
    print("Classification through largest even element 6 checked.", flush=True)


def no_one():
    for k in range(3, 29):
        for m in range(2, k):
            candidates = set(range(m, k+1))
            while candidates:
                new = {a for a in candidates if all(
                    any(u <= isqrt(z) and z % u == 0 for u in candidates)
                    for j in range(k+1) for z in [k*m+j*(a-m)])}
                if new == candidates:
                    break
                candidates = new
            assert gcd(*candidates) != 1, (k, m)

    n = 20_000_000
    primes = np.flatnonzero(sieve(n))
    for q in range(1, 25):
        v = 10 if q == 1 else 4
        low = 127 if q == 1 else 9*q*q
        residues = primes % q
        for a in range(q):
            if gcd(a, q) > 1:
                continue
            seq = primes[residues == a]
            assert seq[0] <= low and v*seq[-1] >= (v-1)*n
            assert np.all((seq[1:] <= low) | (v*seq[:-1] >= (v-1)*seq[1:]))
    print("Small divisors and prime gaps checked.", flush=True)


def initial_sums():
    zhou = [*range(1, 14), 15, 16, 17, *range(19, 110, 2), 113]
    assert {x+y for x in zhou for y in zhou} <= {x*y for x in zhou for y in zhou}

    def sums(b, k):
        s = 1
        for length in range(1, k+1):
            s = sum_bits(s, b, k*max(b))
            if length >= k-2:
                yield length, s

    for k in range(5, 30):
        primes = [i for i in range(k, 2*k+1) if isprime(i)]
        b = [1, 2] + primes
        _, s = list(sums(b, k))[-1]
        b.extend(i for i in range(2*k+1, s.bit_length()) if s >> i & 1 and isprime(i))
        for length, table in sums(b, k):
            assert all(table >> i & 1
                       for i in range(length+primes[0]-1, 4*(k+primes[0]-1)+1))
    for k in range(6, 52, 2):
        doubles = [2*p for p in range(k//2, 3*k//2+1) if isprime(p)]
        for length, table in sums([1, 3]+doubles, k):
            assert all(table >> i & 1
                       for i in range(length+doubles[0]-1, 4*(k+doubles[0]-1)+1, 2))
    print("Zhou's set and initial intervals checked.", flush=True)


def missing_k():
    limit = 1_000_000
    for d in range(3, 31):
        primes = progression(d, limit)
        for k in range((d+1)**2, 1024):
            cost = k-d+1-6
            start = 5 if (k, d) == (16, 3) else 2*k//(d+1)-1
            ix = np.flatnonzero(primes[:1501])
            ix = ix[ix >= start]
            # Choose zero, one or two prime indices; fill the rest with ones.
            single = bits(primes[:1501]) >> start << start
            double = sum_bits(single, ix, 1500)
            reach = (1 << (cost+1))-1
            for mask, spare in [(single, cost-1), (double, cost-2)]:
                # Bitwise dilation by [0,spare].
                covered = 0
                while covered < spare:
                    step = min(covered+1, spare-covered)
                    mask |= mask << step
                    covered += step
                reach |= mask
            assert (~reach) & ((1 << 1501)-1) == 0, (d, k)

        primes[:511] = False
        single = bits(primes)
        single |= single << 1
        reach = (1 << 1501)-1
        target = (1 << (limit+1))-1
        for j in np.flatnonzero(primes):
            reach |= single << int(j)
            if reach & target == target:
                break
        assert reach & target == target, d
    print("Missing-k interval covers checked.", flush=True)


def parallel(jobs, part):
    with Pool(jobs) as pool:
        if part in ("all", "windows"):
            blocks = [(d, min(d+500, 500000)) for d in range(3, 500000, 500)]
            total = sum(pool.imap_unordered(windows, blocks))
            print("Prime windows checked:", total, flush=True)
        if part in ("all", "bases"):
            largest = max(pool.imap_unordered(small_basis, range(5, 512)))
            print("Small bases checked. Largest gap:", largest, flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--part", choices=["all", "windows", "bases", "other"],
                        default="all")
    args = parser.parse_args()
    if args.part in ("all", "other"):
        three_factors()
        bounded_even_part()
        no_one()
        initial_sums()
        missing_k()
    if args.part != "other":
        parallel(args.jobs, args.part)
