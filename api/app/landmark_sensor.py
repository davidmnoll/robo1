"""Measurements from bounded grayscale camera samples. No image is persisted."""
import base64
import binascii
import json
import struct
import zlib

import numpy as np
import zxingcpp

WIDTH, HEIGHT = 320, 240
MIN_SPAN = 64


def marker_value(station, revision, landmark):
    return json.dumps(["robo1-landmark",station,revision,landmark],ensure_ascii=False,separators=(",",":"))


def measurement(encoded):
    if not isinstance(encoded,str) or len(encoded) != WIDTH*HEIGHT*4//3:
        raise ValueError("Expected a 320 by 240 grayscale camera sample")
    try:
        raw = base64.b64decode(encoded,validate=True)
    except binascii.Error as exc:
        raise ValueError("Invalid camera sample") from exc
    if len(raw)!=WIDTH*HEIGHT:
        raise ValueError("Invalid sample size")
    pixels = np.frombuffer(raw,np.uint8).reshape(HEIGHT,WIDTH)
    found = []
    for code in zxingcpp.read_barcodes(pixels,formats=zxingcpp.BarcodeFormat.QRCode):
        corners = code.position
        span = min(math_distance(a,b) for a,b in ((corners.top_left,corners.top_right),
            (corners.top_right,corners.bottom_right),(corners.bottom_right,corners.bottom_left),(corners.bottom_left,corners.top_left)))
        if span >= MIN_SPAN:
            found.append((code.text,round(span)))
    return found


def math_distance(a,b):
    return ((a.x-b.x)**2+(a.y-b.y)**2)**.5


def marker_png(value):
    code=zxingcpp.create_barcode(value,zxingcpp.BarcodeFormat.QRCode)
    pixels=np.asarray(zxingcpp.write_barcode_to_image(code,scale=6))
    def chunk(tag,data):
        return struct.pack(">I",len(data))+tag+data+struct.pack(">I",zlib.crc32(tag+data))
    h,w=pixels.shape
    rows=b"".join(b"\0"+row.tobytes() for row in pixels)
    return b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",w,h,8,0,0,0,0))+chunk(b"IDAT",zlib.compress(rows))+chunk(b"IEND",b"")
