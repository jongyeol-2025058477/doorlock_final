"""Check complete single-scan baseline JPEGs from the Pi encoder.

Check entropy codes and block counts without reconstructing pixels. In
particular, an EOI marker after a partial scan is not a complete picture.
"""

from functools import lru_cache


@lru_cache(maxsize=4)
def _huffman(counts, symbols):
    # A 16-bit prefix covers even the longest code. Each entry gives the
    # symbol and how many bits to skip (code plus coefficient magnitude).
    table = []
    index = 0
    for length, count in enumerate(counts, 1):
        span = 1 << (16 - length)
        if len(table) + count * span >= 65536:  # all-ones is reserved
            raise ValueError("oversubscribed Huffman table")
        for symbol in symbols[index:index + count]:
            table.extend([(symbol, length + (symbol & 15))] * span)
        index += count
    return table


def _scan_complete(data, blocks, units):
    # Between markers every FF is a data byte followed by a stuffed 00.
    if data.count(b"\xff") != data.count(b"\xff\x00"):
        return False
    data = data.replace(b"\xff\x00", b"\xff")
    end = len(data) * 8
    data += b"\x00\x00\x00"

    def read(table, bit):
        byte, shift = divmod(bit, 8)
        prefix = int.from_bytes(data[byte:byte + 3], "big") >> (8 - shift)
        return table[prefix & 0xffff]

    bit = 0
    for _ in range(units):
        for dc, ac in blocks:
            _category, size = read(dc, bit)
            bit += size
            position = 1
            while position < 64:
                symbol, size = read(ac, bit)
                bit += size
                if symbol == 0:  # end of block
                    break
                position += (symbol >> 4) + 1  # includes 0xf0 (16 zeros)
            if position > 64 or bit > end:
                return False
    padding = end - bit
    if padding >= 8:
        return False
    mask = (1 << padding) - 1
    return data[-4] & mask == mask


def _check(jpeg, width, height):
    if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        return False
    interval = 0
    quantizers = set()
    tables = {}
    components = {}
    offset = 2
    while offset < len(jpeg) - 2:
        if jpeg[offset] != 0xff:
            return False
        marker = jpeg[offset + 1]
        length = int.from_bytes(jpeg[offset + 2:offset + 4], "big")
        start = offset + 4
        offset += length + 2
        if length < 2 or offset > len(jpeg) - 2:
            return False
        segment = jpeg[start:offset]
        if 0xe0 <= marker <= 0xef or marker == 0xfe:  # metadata
            continue
        if not segment:
            return False
        if marker == 0xdb:  # DQT, 8-bit precision
            for i in range(0, len(segment), 65):
                values = segment[i + 1:i + 65]
                if segment[i] > 3 or len(values) != 64 or 0 in values:
                    return False
                quantizers.add(segment[i])
        elif marker == 0xc4:  # DHT
            while segment:
                key = segment[0]
                counts = segment[1:17]
                count = sum(counts)
                symbols = segment[17:17 + count]
                if (key not in (0, 1, 16, 17) or key in tables
                        or not 0 < count <= 256 or len(symbols) != count):
                    return False
                if key < 16:
                    if max(symbols) > 11:
                        return False
                elif any(s not in (0, 0xf0) and not 1 <= (s & 15) <= 10 for s in symbols):
                    return False
                tables[key] = _huffman(counts, symbols)
                segment = segment[17 + count:]
        elif marker == 0xdd and len(segment) == 2:  # DRI
            interval = int.from_bytes(segment, "big")
        elif marker == 0xc0:  # SOF0
            n = segment[5]
            if (components or segment[0] != 8 or n not in (1, 3) or len(segment) != 6 + 3 * n
                    or int.from_bytes(segment[1:3], "big") != height
                    or int.from_bytes(segment[3:5], "big") != width):
                return False
            for i in range(6, len(segment), 3):
                key, sampling, quantizer = segment[i:i + 3]
                h, v = divmod(sampling, 16)
                if key in components or not (1 <= h <= 4 and 1 <= v <= 4):
                    return False
                components[key] = (h, v, quantizer)
        elif marker == 0xda:  # SOS, all components in one scan
            n = segment[0]
            if (not components or n != len(components) or len(segment) != 4 + 2 * n
                    or segment[-3:] != b"\x00\x3f\x00"):
                return False
            # Even components with identical sampling and tables must appear
            # in the order declared by SOF0 for this interleaved scan.
            if segment[1:-3:2] != bytes(components):
                return False
            blocks = []
            max_h = max_v = 1
            for i in range(1, len(segment) - 3, 2):
                h, v, q = components[segment[i]]
                if q not in quantizers:
                    return False
                if n == 1:
                    h = v = 1
                max_h, max_v = max(max_h, h), max(max_v, v)
                dc, ac = divmod(segment[i + 1], 16)
                blocks.extend([(tables[dc], tables[16 + ac])] * (h * v))
            across = (width + 8 * max_h - 1) // (8 * max_h)
            down = (height + 8 * max_v - 1) // (8 * max_v)
            if len(blocks) > 10:
                return False
            remaining = across * down
            restart = 0
            while interval and remaining > interval:
                boundary = jpeg.index(bytes([0xff, 0xd0 + restart]), offset)
                if not _scan_complete(jpeg[offset:boundary], blocks, interval):
                    return False
                offset = boundary + 2
                remaining -= interval
                restart = (restart + 1) % 8
            return _scan_complete(jpeg[offset:-2], blocks, remaining)
        else:
            return False
    return False


def complete_jpeg(jpeg, width, height):
    try:
        return _check(jpeg, width, height)
    except (IndexError, KeyError, ValueError):  # short field, missing table, invalid code
        return False
