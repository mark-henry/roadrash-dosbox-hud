#!/usr/bin/env python3
"""
Find rival rider structs in Road Rash. Run WHILE ACTIVELY RACING:
    sudo python3 find_rivals.py

Strategy A: scan ±64 KB around the player struct for an array of rider-shaped
            structs (0x328 = rider index 1..13, leading pointers sane, health
            in plausible range, distance ramping).
Strategy B: sweep all 128 MB of guest RAM for structs matching the player
            layout — catches an "active visible-rider pool" wherever it lives.

Prints the candidate rival struct guest-virtual addresses with their rider
index, distance (+0x1C), health (+0x2F0), crash (+0x2F4). The output rows are
ready to feed into the reader.
"""
import ctypes, struct, sys, subprocess, re, time

PTR_GLOBAL = 0x4642D8
STRUCT_LEN = 0x340
RAM = 128 * 1024 * 1024

libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
mts = ctypes.c_uint.in_dll(libc, "mach_task_self_")
libc.task_for_pid.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
libc.mach_vm_read_overwrite.argtypes = [ctypes.c_uint, ctypes.c_ulonglong, ctypes.c_ulonglong,
                                        ctypes.c_ulonglong, ctypes.POINTER(ctypes.c_ulonglong)]

def hread(task, addr, size):
    buf = (ctypes.c_char * size)(); out = ctypes.c_ulonglong(0)
    kr = libc.mach_vm_read_overwrite(task, addr, size, ctypes.addressof(buf), ctypes.byref(out))
    return bytes(buf[:out.value]) if kr == 0 else None

def _sizeM(tok):
    u, v = tok[-1], float(tok[:-1])
    return v * 1024 if u == 'G' else v / 1024 if u == 'K' else v

def find_membase(pid):
    vm = subprocess.run(['vmmap', '-w', str(pid)], capture_output=True, text=True).stdout
    regs = []
    for line in vm.splitlines():
        m = re.search(r'\b([0-9a-f]{6,})-([0-9a-f]{6,})\s+\[([^\]]+)\]', line)
        if not m: continue
        nums = re.findall(r'[\d.]+[KMG]', m.group(3))
        if not nums or _sizeM(nums[0]) < 50: continue
        regs.append((_sizeM(nums[-1]), int(m.group(1), 16)))
    regs.sort(reverse=True)
    return [b for _, b in regs] + [0x140000000]

def walk(rd, lin, cr3):
    pde = rd(cr3 + ((lin >> 22) << 2))
    if pde is None or not pde & 1: return None
    if pde & 0x80: return (pde & 0xFFC00000) | (lin & 0x3FFFFF)
    pte = rd((pde & 0xFFFFF000) + (((lin >> 12) & 0x3FF) << 2))
    if pte is None or not pte & 1: return None
    return (pte & 0xFFFFF000) | (lin & 0xFFF)

def _try_calibrate(task, bases):
    for base in bases:
        M = bytearray(RAM)
        for off in range(0, RAM, 1 << 20):
            c = hread(task, base + off, 1 << 20)
            if c: M[off:off + len(c)] = c
        rd = lambda p: int.from_bytes(M[p:p+4], 'little') if 0 <= p <= len(M) - 4 else None
        for cr3 in range(0, RAM, 0x1000):
            pp = walk(rd, PTR_GLOBAL, cr3)
            if pp is None: continue
            sl = rd(pp)
            if not sl or not (0x100000 <= sl <= 0x7FFFFFF): continue
            sp = walk(rd, sl, cr3)
            if sp is None or rd(sp + 0x328) != 0: continue
            if any(not (0x100000 <= (rd(sp + o) or 0) <= 0x7FFFFFF) for o in (0, 4, 8)): continue
            c = rd(sp + 0x2F4)
            if c is None or c > 8: continue
            return base, cr3, M, rd, sl, sp
    return None

def calibrate(task, pid, forced=None):
    bases = [forced] if forced else find_membase(pid)
    for attempt in range(120):
        r = _try_calibrate(task, bases)
        if r: print(); return r
        sys.stdout.write(f"\r  waiting for an active race... (try {attempt + 1}) ")
        sys.stdout.flush(); time.sleep(1.5)
    sys.exit("\ncalibration failed: never found the player struct.")

def looks_like_rider(rd, sp, expect_idx=None):
    """Does the struct at guest-physical sp look like a rider?"""
    if sp < 0 or sp + STRUCT_LEN >= RAM: return None
    idx = rd(sp + 0x328)
    if idx is None or not (0 <= idx <= 13): return None
    if expect_idx is not None and idx != expect_idx: return None
    # leading 3 pointers sane (guest-virtual range)
    for o in (0, 4, 8):
        v = rd(sp + o)
        if v is None or not (0x100000 <= v <= 0x7FFFFFF): return None
    # health 0..255, two copies near each other
    h1, h2 = rd(sp + 0x2EC), rd(sp + 0x2F0)
    if h1 is None or h2 is None: return None
    if not (0 <= h1 <= 255) or not (0 <= h2 <= 255): return None
    if h1 != h2 and abs(h1 - h2) > 5: return None
    # crash 0..8
    c = rd(sp + 0x2F4)
    if c is None or not (0 <= c <= 8): return None
    # distance plausible
    d = rd(sp + 0x1C)
    if d is None or not (0 <= d <= 5_000_000): return None
    return {'idx': idx, 'dist': d, 'health': h2, 'crash': c}

def find_virtual(rd, cr3, sp_target, search_bytes=64*1024):
    """Try to recover a guest-virtual address that maps to physical sp_target by
    scanning page tables near the player's mapping (cheap heuristic)."""
    # not reliable without full page-walk inversion; we just return None and let caller
    # report by physical offset relative to player.
    return None

def main():
    pids = subprocess.run(['pgrep', '-f', 'MacOS/dosbox-x'], capture_output=True, text=True).stdout.split()
    if not pids: sys.exit("no dosbox-x running")
    pid = int(pids[0])
    t = ctypes.c_uint(0)
    if libc.task_for_pid(mts.value, pid, ctypes.byref(t)) != 0:
        sys.exit("task_for_pid failed (need sudo)")
    task = t.value
    forced = None
    for k, a in enumerate(sys.argv[1:]):
        if a == '--membase': forced = int(sys.argv[k + 2], 16)
    print(f"pid {pid}; calibrating ...")
    membase, cr3, M, rd, player_v, player_p = calibrate(task, pid, forced)
    print(f"MemBase=0x{membase:X}  CR3=0x{cr3:X}  player vptr=0x{player_v:X} phys=0x{player_p:X}")
    p = rd(player_p + 0x1C); print(f"player: rider 0, dist {p}, health {rd(player_p + 0x2F0)}\n")

    # === Strategy A: scan a window around the player struct for adjacent riders ===
    print("=== A) scanning ±64 KB around player struct for an adjacent rider array ===")
    found_a = []
    A_LO, A_HI = max(0, player_p - 64 * 1024), min(RAM - STRUCT_LEN, player_p + 64 * 1024)
    for sp in range(A_LO, A_HI, 4):
        r = looks_like_rider(rd, sp)
        if r and r['idx'] != 0:
            found_a.append((sp, r))
    if found_a:
        # dedupe consecutive hits within 8 bytes (same struct grabbed at slightly-different starts)
        dedup = []
        for sp, r in found_a:
            if not dedup or sp - dedup[-1][0] > 16: dedup.append((sp, r))
        print(f"  {len(dedup)} adjacent rival-shaped structs:")
        for sp, r in dedup:
            print(f"    phys 0x{sp:X}  (player +0x{sp - player_p:X})  rider {r['idx']:2d}  dist {r['dist']:>8}  hp {r['health']:3d}  crash {r['crash']}")
    else:
        print("  none — rivals don't live adjacent to the player struct in memory.")

    # === Strategy B: full-RAM sweep for any struct matching the rider signature ===
    print("\n=== B) sweeping all 128 MB for rider-shaped structs (~30 s) ===")
    found_b = {}                                   # key = phys addr; value = info
    t0 = time.time()
    # rough prefilter: 0x328 in 0..13; then full validation
    for sp in range(0, RAM - STRUCT_LEN, 4):
        idx = M[sp + 0x328] | (M[sp + 0x329] << 8) | (M[sp + 0x32A] << 16) | (M[sp + 0x32B] << 24)
        if idx > 13: continue                      # signed range catches negatives too
        r = looks_like_rider(rd, sp)
        if r: found_b[sp] = r
    # dedupe nearby duplicate hits (within 8 bytes)
    keys = sorted(found_b)
    dedup = []
    for k in keys:
        if not dedup or k - dedup[-1] > 8: dedup.append(k)
    print(f"  scanned in {time.time() - t0:.1f}s; {len(dedup)} unique rider-shaped structs found:")
    by_idx = {}
    for sp in dedup:
        r = found_b[sp]; by_idx.setdefault(r['idx'], []).append((sp, r))
    for idx in sorted(by_idx):
        hits = by_idx[idx]
        for sp, r in hits:
            tag = ' <- PLAYER' if sp == player_p else ''
            print(f"    rider {idx:2d}  phys 0x{sp:08X}  (player + 0x{sp - player_p:+X})  dist {r['dist']:>8}  hp {r['health']:3d}  crash {r['crash']}{tag}")
    indices = sorted(by_idx)
    print(f"\n  rider indices present: {indices}")
    if set(range(14)).issubset(indices):
        print("  -> full 14-rider array is live (player + 13 rivals).")
    elif len(indices) > 1:
        print(f"  -> active pool of {len(indices)} riders (rivals enter/leave as they come on/off-screen).")

if __name__ == '__main__':
    main()
