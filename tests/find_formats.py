import sys
sys.path.insert(0, r"D:\blinkybot\libs")

import ctypes
import struct
import time

DLL_PATH = r"C:\Program Files (x86)\HiP2P Client\PPCS_API.dll"
INIT_KEY = "EEGDFHBBKAIEGEJJEPHFFIEAHDNJHKNAGNFLBDCEACJDLJKNDNANCCPKGIKGIJLIAKNAKDDLOJNJBLCKIC\x00"
DID = "BFELC-533411-EWMGT"
DEV_PWD = "InKKybRBcf0jabPdPpcxIQ=="
DATA_HAND = 1987479688

P2PKIT_VIDEO_FRAME_FLAG = 428216305
P2PKIT_AUDIO_FRAME_FLAG = 428216306

ppcs = ctypes.CDLL(DLL_PATH)
ppcs.PPCS_Initialize.restype = ctypes.c_int
ppcs.PPCS_Connect.restype = ctypes.c_int
ppcs.PPCS_Close.restype = ctypes.c_int
ppcs.PPCS_Write.restype = ctypes.c_int
ppcs.PPCS_Write.argtypes = [ctypes.c_int, ctypes.c_ubyte, ctypes.c_char_p, ctypes.c_int]
ppcs.PPCS_Read.restype = ctypes.c_int
ppcs.PPCS_Read.argtypes = [ctypes.c_int, ctypes.c_ubyte, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int]

def build_cmd(cmd_type, payload):
    buf = bytearray(len(payload) + 24)
    struct.pack_into('<I', buf, 0, DATA_HAND)
    struct.pack_into('<I', buf, 4, len(payload))
    struct.pack_into('<I', buf, 8, cmd_type)
    struct.pack_into('<I', buf, 12, 0)
    struct.pack_into('<I', buf, 16, 0)
    struct.pack_into('<I', buf, 20, 0)
    buf[24:] = payload
    return bytes(buf)

def send_cmd(session, cmd_type, payload):
    pkt = build_cmd(cmd_type, payload)
    return ppcs.PPCS_Write(ctypes.c_int(session), ctypes.c_ubyte(0), pkt, ctypes.c_int(len(pkt)))

print("Connecting...")
ppcs.PPCS_Initialize(INIT_KEY.encode())
time.sleep(1)
session = ppcs.PPCS_Connect(DID.encode(), ctypes.c_int(0))
print(f"Session: {session}\n")

if session < 0:
    exit()

time.sleep(1)

# Login
pwd_bytes = DEV_PWD.encode()
login_payload = bytearray(72)
login_payload[:min(len(pwd_bytes), 64)] = pwd_bytes[:64]
send_cmd(session, 16, bytes(login_payload))
time.sleep(1)

# Start video
print("Starting video stream...")
send_cmd(session, 1, bytes([0]))
time.sleep(2)

print("\nScanning all channels for data...\n")

buffer = ctypes.create_string_buffer(1000)
size = ctypes.c_int(1000)

for channel in range(8):
    print(f"Channel {channel}:")
    found_data = False
    
    for attempt in range(3):
        size.value = 1000
        ret = ppcs.PPCS_Read(
            ctypes.c_int(session),
            ctypes.c_ubyte(channel),
            buffer,
            ctypes.byref(size),
            ctypes.c_int(500)
        )
        
        if ret == 0 and size.value > 0:
            data = buffer.raw[:min(size.value, 100)]
            flag = struct.unpack('<I', data[0:4])[0] if len(data) >= 4 else 0
            
            print(f"  ✓ Got {size.value} bytes!")
            print(f"    First 4 bytes (flag): 0x{flag:08x}")
            print(f"    Hex: {data[:32].hex()}")
            
            if flag == P2PKIT_VIDEO_FRAME_FLAG:
                print(f"    >>> VIDEO FRAME!")
            elif flag == P2PKIT_AUDIO_FRAME_FLAG:
                print(f"    >>> AUDIO FRAME!")
            
            found_data = True
            break
        elif ret == -3:
            # Timeout, try again
            continue
        elif ret == -13:
            print(f"  ✗ Invalid channel")
            break
        else:
            print(f"  ✗ Error {ret}")
            break
    
    if not found_data:
        print(f"  - No data")
    print()

ppcs.PPCS_Close(ctypes.c_int(session))
ppcs.PPCS_DeInitialize()
print("Done!")