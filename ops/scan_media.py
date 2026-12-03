#!/usr/bin/env python3
"""ClamAV INSTREAM client. Only exit status leaves this process."""
import socket
import struct
import sys


def main():
    try:
        with socket.create_connection(('127.0.0.1', 53310), timeout=10) as conn:
            conn.settimeout(120)
            conn.sendall(b'zINSTREAM\0')
            with open(sys.argv[1], 'rb') as source:
                while data := source.read(1024 * 1024):
                    conn.sendall(struct.pack('!I', len(data)) + data)
            conn.sendall(struct.pack('!I', 0))
            result = b''
            while not result.endswith(b'\0') and len(result) < 4096:
                data = conn.recv(4096)
                if not data:
                    break
                result += data
            if result.endswith(b': OK\0'):
                return 0
            if result.endswith(b' FOUND\0'):
                return 1
    except Exception:
        pass
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
