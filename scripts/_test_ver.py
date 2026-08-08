import sys

sys.path.insert(0, ".")

from app.algorithms.versions import ComparableVersion, version_is_newer

# user case + regression matrix
cases = [
    # (candidate, current, expect_is_newer)
    ("4.34", "4.34.0.8979", False),       # downgrade / format change
    ("4.35", "4.34.0.8979", True),        # real upgrade
    ("8.3.0", "8.3", False),              # trailing-zero padding
    ("8.3.0.0", "8.3", False),            # trailing-zero padding
    ("1.0.0.0", "1.0", False),            # trailing-zero padding
    ("13.7", "13.4.6.0", True),           # real newer
    ("150.0.7871.187", "151.0", False),   # downgrade (Chrome)
    ("4.34.1", "4.34.0.8979", True),      # upgrade
    ("4.34.0.9000", "4.34.0.8979", True), # upgrade
    ("22.41.0.0", "22.41", False),        # padding
    ("1.2.3", "1.2.3", False),            # equal
]
fails = 0
for cand, cur, expect in cases:
    got = version_is_newer(cand, cur)
    mark = "OK " if got == expect else "FAIL"
    if got != expect:
        fails += 1
    print(f"{mark} is_newer({cand!r}, {cur!r}) = {got} (expect {expect})")

# equivalence checks
equiv = [
    ("8.3.0", "8.3"),
    ("8.3.0.0", "8.3"),
    ("1.0", "1.0.0.0"),
    ("4.34", "4.34.0"),
]
for a, b in equiv:
    same = ComparableVersion(a) == ComparableVersion(b)
    print(f"eq {a} == {b}: {same}")

print("FAILS:", fails)
sys.exit(1 if fails else 0)