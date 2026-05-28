#!/usr/bin/env python3
"""
Find cop / police-bike structs in guest RAM. Run WHILE PAUSED with a cop visible:
    sudo python3 find_cops.py
    sudo python3 find_cops.py --membase 0x112DE4000

Strategy:
  1. Query /snapshot from the running reader to learn the player's current dist (+0x1C)
     and all 13 known rivals' addresses (so we can EXCLUDE them).
  2. Scan all 128 MB of guest RAM for rider-shaped structs (same signature as find_rivals)
     whose +0x1C dist is within ±30000 of the player — i.e. live & on-track.
  3. Print survivors. The cop should be among the few that aren't in the known array.
"""
import ctypes, struct, sys, subprocess, re, time, urllib.request, json

PTR_GLOBAL = 0x4642D8
STRUCT_LEN = 0x340
RIVAL_STRIDE = 0x32C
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

def _sizeM(t): u, v = t[-1], float(t[:-1]); return v*1024 if u=='G' else v/1024 if u=='K' else v
def find_bases(pid):
    vm = subprocess.run(['vmmap', '-w', str(pid)], capture_output=True, text=True).stdout
    regs = []
    for line in vm.splitlines():
        m = re.search(r'\b([0-9a-f]{6,})-([0-9a-f]{6,})\s+\[([^\]]+)\]', line)
        if not m: continue
        n = re.findall(r'[\d.]+[KMG]', m.group(3))
        if not n or _sizeM(n[0]) < 50: continue
        regs.append((_sizeM(n[-1]), int(m.group(1), 16)))
    regs.sort(reverse=True); return [b for _,b in regs] + [0x140000000]

def walk(rd, lin, cr3):
    pde = rd(cr3 + ((lin >> 22) << 2))
    if pde is None or not pde & 1: return None
    if pde & 0x80: return (pde & 0xFFC00000) | (lin & 0x3FFFFF)
    pte = rd((pde & 0xFFFFF000) + (((lin >> 12) & 0x3FF) << 2))
    if pte is None or not pte & 1: return None
    return (pte & 0xFFFFF000) | (lin & 0xFFF)

def main():
    forced = None
    for i, a in enumerate(sys.argv[1:]):
        if a == '--membase' and i + 2 <= len(sys.argv[1:]): forced = int(sys.argv[i+2], 16)

    # query /snapshot for player dist and known rivals
    try:
        snap = json.loads(urllib.request.urlopen('http://localhost:8723/snapshot', timeout=2).read())
    except Exception as e:
        sys.exit(f"can't reach reader at :8723 — is it running? ({e})")
    if 'error' in snap: sys.exit(f"reader error: {snap['error']}")
    player_dist = snap['v'][0x1C // 4]
    known_dists = {r['dist'] for r in snap['rivals'] if r['dist']}
    known_dists.add(player_dist)
    print(f"player dist = {player_dist}; will scan for rider-shaped structs with dist in [{player_dist-30000}..{player_dist+30000}]")
    print(f"will exclude dists matching the 13 known rivals: {sorted(known_dists)[:5]}... (and player)")

    pid = int(subprocess.check_output(['pgrep', '-f', 'MacOS/dosbox-x']).split()[0])
    t = ctypes.c_uint(0)
    if libc.task_for_pid(mts.value, pid, ctypes.byref(t)) != 0:
        sys.exit("task_for_pid failed (need sudo)")
    task = t.value

    # find membase & prefetch
    for base in ([forced] if forced else find_bases(pid)):
        print(f"\nprefetching 128 MB at MemBase 0x{base:X}...")
        M = bytearray(RAM)
        for off in range(0, RAM, 1 << 20):
            c = hread(task, base + off, 1 << 20)
            if c: M[off:off+len(c)] = c
        rd = lambda p: int.from_bytes(M[p:p+4], 'little') if 0 <= p <= len(M)-4 else None

        # find CR3 by locating the player struct (same calibration as the reader)
        cr3 = None
        for c3 in range(0, RAM, 0x1000):
            pp = walk(rd, PTR_GLOBAL, c3)
            if pp is None: continue
            sl = rd(pp)
            if not sl or not (0x100000 <= sl <= 0x7FFFFFF): continue
            sp = walk(rd, sl, c3)
            if sp is None or rd(sp + 0x328) != 0: continue
            cr3 = c3; break
        if cr3 is None:
            print(f"  no player struct found at this MemBase; skipping"); continue
        print(f"  CR3 = 0x{cr3:X}\n")

        # scan for rider-shaped structs: rider-index in [0..30], distance near player, health [0..255]
        hits = []
        DIST_LO, DIST_HI = player_dist - 30000, player_dist + 30000
        for sp in range(0, RAM - STRUCT_LEN, 4):
            d = rd(sp + 0x1C)
            if d is None or not (DIST_LO <= d <= DIST_HI): continue
            idx = rd(sp + 0x328)
            if idx is None or not (0 <= idx <= 30): continue
            hp = rd(sp + 0x2F0); hp2 = rd(sp + 0x2EC)
            if hp is None or not (0 <= hp <= 255): continue
            if hp2 is None or abs(hp - hp2) > 5: continue
            cr = rd(sp + 0x2F4)
            if cr is None or not (0 <= cr <= 8): continue
            # sanity: leading pointers
            ok = True
            for o in (0, 4, 8):
                v = rd(sp + o)
                if v is None or not (0x100000 <= v <= 0x7FFFFFF): ok = False; break
            if not ok: continue
            hits.append({'phys': sp, 'idx': idx, 'dist': d, 'hp': hp, 'crash': cr})

        # dedupe overlapping hits (within 8 bytes)
        hits.sort(key=lambda h: h['phys'])
        deduped = []
        for h in hits:
            if not deduped or h['phys'] - deduped[-1]['phys'] > 8:
                deduped.append(h)

        # split into known (in our rivals array) vs unknown
        known, unknown = [], []
        for h in deduped:
            (known if h['dist'] in known_dists else unknown).append(h)

        print(f"=== KNOWN structs (matching player or rivals already streamed) ===")
        for h in known:
            print(f"  phys 0x{h['phys']:08X}  idx {h['idx']:>3}  dist {h['dist']:>9}  hp {h['hp']:>3}  crash {h['crash']}")
        print(f"\n=== UNKNOWN rider-shaped structs near player (cop candidates!) ===")
        if not unknown:
            print(f"  none — either no cops on screen, or they use a different struct layout")
        for h in unknown:
            print(f"  phys 0x{h['phys']:08X}  idx {h['idx']:>3}  dist {h['dist']:>9}  hp {h['hp']:>3}  crash {h['crash']}")
        return

if __name__ == '__main__':
    main()
