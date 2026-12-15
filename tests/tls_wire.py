"""Bounded public ServerHello observation for one real libpq connection.

The relay forwards bytes unchanged. Only the plaintext ServerHello is decoded;
no TLS secrets, certificates, application data or packet captures are retained.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import selectors
import socket


GROUPS = {0x11EC: 'X25519MLKEM768', 29: 'X25519', 23: 'prime256v1'}
HELLO_RETRY_RANDOM = bytes.fromhex('cf21ad74e59a6111be1d8c021e65b891c2a211167abb8c5e079e09e2c8a8339c')
CIPHERS = {0x1301: 'TLS_AES_128_GCM_SHA256', 0x1302: 'TLS_AES_256_GCM_SHA384',
           0x1303: 'TLS_CHACHA20_POLY1305_SHA256'}


def server_hello(wire):
    """Return selected values, or None for an incomplete PostgreSQL/TLS prefix."""
    if not wire:
        return None
    assert wire[0:1] == b'S', 'PostgreSQL did not accept SSLRequest'
    offset = 1
    handshake = bytearray()
    retried = False
    while offset + 5 <= len(wire):
        kind = wire[offset]
        size = int.from_bytes(wire[offset + 3:offset + 5], 'big')
        if offset + 5 + size > len(wire):
            return None
        if kind == 20:
            assert wire[offset + 5:offset + 5 + size] == b'\x01', 'invalid compatibility CCS'
            offset += 5 + size
            continue
        assert kind == 22, 'expected plaintext handshake'
        handshake.extend(wire[offset + 5:offset + 5 + size])
        offset += 5 + size
        if len(handshake) < 4:
            continue
        assert handshake[0] == 2, 'expected ServerHello'
        length = int.from_bytes(handshake[1:4], 'big')
        if len(handshake) < 4 + length:
            continue
        hello = handshake[4:4 + length]
        # Legacy version, random and session id, followed by selected cipher.
        pos = 35 + hello[34]
        cipher = int.from_bytes(hello[pos:pos + 2], 'big')
        pos += 3  # cipher + compression
        end = pos + 2 + int.from_bytes(hello[pos:pos + 2], 'big')
        pos += 2
        assert end == len(hello), 'invalid ServerHello extensions'
        extensions = {}
        while pos < end:
            key = int.from_bytes(hello[pos:pos + 2], 'big')
            length = int.from_bytes(hello[pos + 2:pos + 4], 'big')
            assert key not in extensions and pos + 4 + length <= end
            extensions[key] = hello[pos + 4:pos + 4 + length]
            pos += 4 + length
        assert extensions.get(43) == b'\x03\x04', 'expected negotiated TLS 1.3'
        share = extensions[51]
        if hello[2:34] == HELLO_RETRY_RANDOM:
            assert not retried and len(share) == 2, 'invalid HelloRetryRequest'
            retried = True
            handshake = handshake[4 + len(hello):]
            continue
        assert len(share) > 4 and len(share) == 4 + int.from_bytes(share[2:4], 'big'), 'missing fresh key share'
        return {'protocol': 'TLSv1.3', 'group': GROUPS[int.from_bytes(share[:2], 'big')],
                'cipher': CIPHERS[cipher],
                'handshake': 'fresh ServerHello after HRR' if retried else 'fresh ServerHello'}
    return None


@contextmanager
def observe(bind_address, server_address):
    """Bind only the isolated CI bridge gateway; accept exactly one operation."""
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((bind_address, 5432))
        listener.listen(1)
        listener.settimeout(15)

        def relay():
            prefix = bytearray()
            selected = None
            with listener.accept()[0] as client, socket.create_connection((server_address, 5432), timeout=15) as upstream:
                client.settimeout(15)
                with selectors.DefaultSelector() as selector:
                    selector.register(client, selectors.EVENT_READ, upstream)
                    selector.register(upstream, selectors.EVENT_READ, client)
                    while True:
                        events = selector.select(timeout=15)
                        assert events, 'libpq relay timed out'
                        for key, _ in events:
                            block = key.fileobj.recv(16384)
                            if not block:
                                assert selected, 'missing negotiated key share'
                                return selected
                            if key.fileobj is upstream and selected is None:
                                prefix.extend(block)
                                assert len(prefix) <= 65536, 'ServerHello capture bound exceeded'
                                selected = server_hello(prefix)
                                if selected:
                                    prefix.clear()
                            key.data.sendall(block)

        future = pool.submit(relay)
        try:
            yield listener.getsockname()[1], future
        finally:
            listener.close()
