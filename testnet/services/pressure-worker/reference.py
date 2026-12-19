"""Independent offline reference for the Mainnet pressure-profile task.

Usage: python3 -IB reference.py COMMIT_HEX PRESSURE_PA WORK_FACTOR
No station identifier, location, timestamp or key needed to reproduce the result.
"""
import hashlib
import json
import re
import sys
from decimal import Decimal

def nearest(num,den):
    q,r = divmod(num,den)
    return q + (r*2 >= den)

def profile(commit, pressure, factor):
    if (not re.fullmatch('[0-9a-f]{64}',commit) or not 30000 <= pressure <= 120000 or
            factor not in (1000,2000,4000,24000,120000,480000,960000,2880000,14400000)):
        raise ValueError('expected a canonical commit, pressure in whole Pa and a supported factor')
    g = Decimal('9.80665')
    rt = Decimal('287.05') * Decimal('288.15')
    per_meter = factor//1000
    coefficient = int(Decimal(2)*rt*per_meter*100000)
    gravity = int(g*100000)
    one = 10**15
    alpha = one
    digest = hashlib.sha3_256(b'pressure-profile-v1\0' + bytes.fromhex(commit))
    digest.update(factor.to_bytes(8,'big'))
    digest.update(pressure.to_bytes(8,'big'))
    samples = []
    for layer in range(1000):
        for _ in range(per_meter):
            alpha = nearest(alpha*(coefficient-gravity),coefficient+gravity)
        value = nearest(pressure*alpha,10**9)
        digest.update(value.to_bytes(8,'big'))
        samples.append(value)
    return {'work_hash':digest.hexdigest(), 'pressure_pa':pressure,
            'micro_pa':[samples[z-1] for z in [100,500,1000]]}

if __name__ == '__main__':
    print(json.dumps(profile(sys.argv[1],int(sys.argv[2]),int(sys.argv[3])),sort_keys=True))
