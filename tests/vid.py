import ctypes, struct, time

DLL_PATH = "C:\\Users\\Caleb\\Desktop\\Python\\BlinkyBot - yay\\blinkybot\\PPCS_API.dll"
INIT_KEY = "EEGDFHBBKAIEGEJJEPHFFIEAHDNJHKNAGNFLBDCEACJDLJKNDNANCCPKGIKGIJLIAKNAKDDLOJNJBLCKIC\x00"
DID = "BFELC-533411-EWMGT"
DEV_PWD = "InKKybRBcf0jabPdPpcxIQ=="
DATA_HAND = 1987479688
VIDEO_MAGIC = 0x88887676

ppcs = ctypes.CDLL(DLL_PATH)
ppcs.PPCS_Write.argtypes = [ctypes.c_int, ctypes.c_ubyte, ctypes.c_char_p, ctypes.c_int]
ppcs.PPCS_Read.argtypes = [ctypes.c_int, ctypes.c_ubyte, ctypes.c_char_p,
                           ctypes.POINTER(ctypes.c_int), ctypes.c_uint]

def ppcs_cmd(cmd, payload):  # existing working PTZ/login format
    return struct.pack('<IIIIII', DATA_HAND, len(payload), cmd, 0, 0, 0) + payload

def vid_pkt(cmd, payload=b""):  # captured 0x88887676 format: 24-byte header
    return struct.pack('<IIIIII', VIDEO_MAGIC, len(payload), cmd, 0, 0, 0) + payload

def write(s, ch, data):
    return ppcs.PPCS_Write(s, ch, data, len(data))

def read_all(s, secs, tag):
    end = time.time() + secs
    got = 0
    while time.time() < end:
        for ch in range(4):
            buf = ctypes.create_string_buffer(65536)
            n = ctypes.c_int(65536)
            r = ppcs.PPCS_Read(s, ch, buf, ctypes.byref(n), 50)
            if r == 0 and n.value > 0:
                got += 1
                print(f"  [{tag}] CH{ch} {n.value}B: {buf.raw[:n.value][:48].hex(' ')}")
    return got

print("init", ppcs.PPCS_Initialize(INIT_KEY.encode()))
time.sleep(1)
s = ppcs.PPCS_Connect(DID.encode(), 0)
print("session", s)
if s < 0:
    raise SystemExit

pwd = bytearray(72); pwd[:len(DEV_PWD)] = DEV_PWD.encode()
write(s, 0, ppcs_cmd(16, bytes(pwd)))
time.sleep(1)
print("--- listening after login")
read_all(s, 2, "login")

auth = bytearray(72); auth[15:23] = b"MGtNaBLW"
seq = [("keepalive 0x0600", vid_pkt(0x0600, b"\x00\x06\x00\x00")),
       ("0x0509", vid_pkt(0x0509, b"\x00")),
       ("0x0372", vid_pkt(0x0372, b"\x00" * 8)),
       ("auth 0x0010", vid_pkt(0x0010, bytes(auth))),
       ("0x0362", vid_pkt(0x0362, b"\x00" * 8)),
       ("start 0x1010", vid_pkt(0x1010, b"\x00" * 16))]

for ch in (0, 1, 2, 3):
    print(f"=== sending sequence on CH{ch}")
    for name, pkt in seq:
        print(f"  write {name}: {write(s, ch, pkt)}")
        read_all(s, 0.5, name)
    print(f"  listening 3s after CH{ch}")
    read_all(s, 3, f"after-ch{ch}")

ppcs.PPCS_Close(s)
ppcs.PPCS_DeInitialize()
print("done")