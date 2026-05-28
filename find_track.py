#!/usr/bin/env python3
"""
Hunt for the track-length / finish-line global. Two-step workflow:

  # racing track A:
  sudo python3 find_track.py snapshot a.bin

  # restart, race a DIFFERENT track, then:
  sudo python3 find_track.py snapshot b.bin

  # offline diff (no sudo) — prints dwords that changed between tracks AND look
  # like plausible track-length / finish-line constants:
  python3 find_track.py diff a.bin b.bin

Other modes (need sudo, racing):
  sudo python3 find_track.py value 458388      # find all addrs holding this dword
  sudo python3 find_track.py near              # dwords near player +0x1C in EXE region

All live modes take --membase HEX (skip the auto-search):
  sudo python3 find_track.py snapshot a.bin --membase 0x112DE4000

Snapshots cover the ROADRASH.EXE region in guest-virtual space (0x400000-0x500000,
~1 MB), where static globals live (we already know player ptr at 0x4642D8, cash at
0x4B8A18 etc. live in this range).
"""
import ctypes, struct, sys, subprocess, re, time, os

PTR_GLOBAL = 0x4642D8
EXE_BASE, EXE_LEN = 0x400000, 0xC00000          # 12 MB window: covers EXE + heap (rider/track state)
RAM = 128 * 1024 * 1024

libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
mts = ctypes.c_uint.in_dll(libc, "mach_task_self_")
libc.task_for_pid.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
libc.mach_vm_read_overwrite.argtypes = [ctypes.c_uint, ctypes.c_ulonglong, ctypes.c_ulonglong,
                                        ctypes.c_ulonglong, ctypes.POINTER(ctypes.c_ulonglong)]

def hread(task, a, n):
    buf = (ctypes.c_char * n)(); out = ctypes.c_ulonglong(0)
    kr = libc.mach_vm_read_overwrite(task, a, n, ctypes.addressof(buf), ctypes.byref(out))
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

def calibrate(task, pid, forced=None):
    for base in ([forced] if forced else find_bases(pid)):
        M = bytearray(RAM)
        for o in range(0, RAM, 1 << 20):
            c = hread(task, base + o, 1 << 20)
            if c: M[o:o+len(c)] = c
        rd = lambda p: int.from_bytes(M[p:p+4], 'little') if 0 <= p <= len(M)-4 else None
        for cr3 in range(0, RAM, 0x1000):
            pp = walk(rd, PTR_GLOBAL, cr3)
            if pp is None: continue
            sl = rd(pp)
            if not sl or not (0x100000 <= sl <= 0x7FFFFFF): continue
            sp = walk(rd, sl, cr3)
            if sp is None or rd(sp + 0x328) != 0: continue
            if any(not (0x100000 <= (rd(sp+o) or 0) <= 0x7FFFFFF) for o in (0,4,8)): continue
            c = rd(sp + 0x2F4)
            if c is None or c > 8: continue
            return base, cr3, M, rd, sp
    return None

def read_exe_window(M, rd, cr3):
    """Walk the EXE-virtual window into a flat bytes buffer; pages we can't reach -> zeros."""
    out = bytearray(EXE_LEN)
    for off in range(0, EXE_LEN, 0x1000):
        p = walk(rd, EXE_BASE + off, cr3)
        if p is None or p + 0x1000 > RAM: continue
        out[off:off+0x1000] = M[p:p+0x1000]
    return bytes(out)

# ---------------------------------------------------------------------------
def _arg(name, default=None):
    """Pull '--name value' out of sys.argv non-destructively."""
    for i, a in enumerate(sys.argv):
        if a == '--' + name and i + 1 < len(sys.argv): return sys.argv[i + 1]
    return default

def attach_and_snapshot():
    pid = int(subprocess.check_output(['pgrep', '-f', 'MacOS/dosbox-x']).split()[0])
    t = ctypes.c_uint(0)
    if libc.task_for_pid(mts.value, pid, ctypes.byref(t)) != 0:
        sys.exit("task_for_pid failed (need sudo)")
    forced = _arg('membase'); forced = int(forced, 16) if forced else None
    print(f"pid {pid}; calibrating ...{' (membase forced)' if forced else ''}")
    r = None
    for _ in range(60):
        r = calibrate(t.value, pid, forced)
        if r: break
        sys.stdout.write("\r  waiting for an active race... "); sys.stdout.flush(); time.sleep(1.5)
    if not r: sys.exit("\nnever found the player struct (be racing).")
    base, cr3, M, rd, player_p = r
    print(f"\nMemBase=0x{base:X}  CR3=0x{cr3:X}  player +0x1C = {rd(player_p + 0x1C)}")
    exe = read_exe_window(M, rd, cr3)
    return exe, rd, M, player_p, cr3

def cmd_snapshot(outpath):
    exe, rd, M, player_p, cr3 = attach_and_snapshot()
    label = (_arg('label') or '')[:60].encode()
    p1c = rd(player_p + 0x1C)
    # New header: magic + p1c + player_p + base + len + label-padded-to-64
    hdr = struct.pack('<IIIIII', p1c, player_p, EXE_BASE, EXE_LEN, len(label), 0) + label.ljust(64, b'\0')
    with open(outpath, 'wb') as f: f.write(b'RRT2' + hdr + exe)
    print(f"snapshot saved: {outpath}  ({len(exe)//(1<<20)} MB, player +0x1C = {p1c}, label={label.decode()!r})")

def cmd_value(val):
    exe, *_ = attach_and_snapshot()
    target = struct.pack('<i', val)
    hits = [EXE_BASE + i for i in range(0, EXE_LEN - 4) if exe[i:i+4] == target]
    print(f"value {val} (0x{val&0xFFFFFFFF:X}) found at {len(hits)} addresses in snapshot window:")
    for v in hits[:60]: print(f"  0x{v:X}")
    if len(hits) > 60: print(f"  ... {len(hits)-60} more")

def cmd_findval(snapshot_path, val):
    """Search a saved snapshot for a dword value, with tolerance for fixed-point fuzz."""
    p1c, _, base, ln, label, data = _load_snapshot(snapshot_path)
    target = val
    print(f"searching {snapshot_path} (label={label!r}, +0x1C={p1c}) for value {val}")
    hits, near = [], []
    for i in range(0, ln - 4, 4):
        v = struct.unpack_from('<i', data, i)[0]
        if v == target: hits.append((base + i, v))
        elif abs(v - target) <= 4: near.append((base + i, v))
    print(f"  EXACT matches: {len(hits)}")
    for a,v in hits[:50]: print(f"    0x{a:08X}  {v}")
    if len(hits) > 50: print(f"    ... {len(hits)-50} more")
    if near and len(hits) < 30:
        print(f"  NEAR matches (±4): {len(near)}")
        for a,v in near[:20]: print(f"    0x{a:08X}  {v}  (Δ{v-target:+})")

def cmd_near():
    exe, rd, M, player_p, cr3 = attach_and_snapshot()
    p = rd(player_p + 0x1C)
    lo, hi = p, p + 500_000
    print(f"\ndwords in EXE region with values in [{lo}..{hi}] (plausible 'finish line ahead of you'):")
    rows = []
    for i in range(0, EXE_LEN - 4, 4):
        v = struct.unpack_from('<i', exe, i)[0]
        if lo <= v <= hi: rows.append((EXE_BASE + i, v, v - p))
    for a, v, dp in sorted(rows, key=lambda r: r[2])[:60]:
        print(f"  0x{a:X}: {v}  (player+{dp})")
    if len(rows) > 60: print(f"  ... {len(rows)-60} more")

def _load_snapshot(path):
    """Returns (player_+0x1C, player_phys, base, length, label, data) for RRT2 or RRTR."""
    f = open(path,'rb').read()
    if f[:4] == b'RRT2':
        p1c, ppp, base, ln, llen, _ = struct.unpack('<IIIIII', f[4:28])
        label = f[28:28+llen].decode(errors='replace')
        return p1c, ppp, base, ln, label, f[92:92+ln]
    elif f[:4] == b'RRTR':
        p1c, ppp = struct.unpack('<II', f[4:12])
        return p1c, ppp, 0x400000, 0x100000, '', f[12:12+0x100000]
    else: sys.exit(f"bad snapshot file: {path}")

def cmd_diff(pa, pb):
    pa1c, _, base_a, len_a, lbl_a, ea = _load_snapshot(pa)
    pb1c, _, base_b, len_b, lbl_b, eb = _load_snapshot(pb)
    if (base_a, len_a) != (base_b, len_b):
        sys.exit(f"snapshot window mismatch: A=0x{base_a:X}+{len_a}  B=0x{base_b:X}+{len_b}")
    print(f"snapshot A: +0x1C = {pa1c}  label={lbl_a!r}")
    print(f"snapshot B: +0x1C = {pb1c}  label={lbl_b!r}")
    EXE_BASE = base_a   # local rebind for the rest of the function
    diffs = []
    for i in range(0, EXE_LEN - 4, 4):
        va = struct.unpack_from('<i', ea, i)[0]; vb = struct.unpack_from('<i', eb, i)[0]
        if va == vb: continue
        # focus on plausible track-length / finish-line ranges (positive ints, not pointers)
        if not (1000 <= abs(va) <= 5_000_000): continue
        if not (1000 <= abs(vb) <= 5_000_000): continue
        diffs.append((EXE_BASE + i, va, vb))
    print(f"\n{len(diffs)} dwords changed between the two tracks (in plausible track-data range):")
    # heuristic: highlight ones where ratio is "track-length-like" (10x to 1/10x)
    for a, va, vb in sorted(diffs, key=lambda r: -abs(r[1]-r[2]))[:80]:
        flag = ''
        if 50_000 <= abs(va) <= 1_000_000 and 50_000 <= abs(vb) <= 1_000_000:
            flag = ' <-- track-length range'
        print(f"  0x{a:X}:  A={va:>10}   B={vb:>10}   Δ={vb-va:+}{flag}")

def main():
    # strip --flag value pairs from positional args so subcommands see only their own
    pos = []; i = 1
    while i < len(sys.argv):
        if sys.argv[i].startswith('--'): i += 2
        else: pos.append(sys.argv[i]); i += 1
    if not pos: print(__doc__); sys.exit(0)
    cmd = pos[0]
    if   cmd == 'snapshot' and len(pos) >= 2: cmd_snapshot(pos[1])
    elif cmd == 'value'    and len(pos) >= 2: cmd_value(int(pos[1]))
    elif cmd == 'near':                       cmd_near()
    elif cmd == 'diff'     and len(pos) >= 3: cmd_diff(pos[1], pos[2])
    elif cmd == 'findval'  and len(pos) >= 3: cmd_findval(pos[1], int(pos[2]))
    else: print(__doc__); sys.exit(1)

if __name__ == '__main__':
    main()
