"""Bounded, read-only XML parser shared by the desktop viewer and local readers."""

import xml.etree.ElementTree as ET

XML_LIMIT = 16 * 1024 * 1024


def xml_document(data):
    if len(data) > XML_LIMIT:
        raise ValueError("XML exceeds 16 MiB")
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = data.decode(encoding)
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper() or "\x00" in text:
        raise ValueError("DTD, entity declarations and null bytes are not allowed")
    root = ET.fromstring(text)
    stack, count = [(root, 0)], 0
    while stack:
        element, depth = stack.pop()
        count += 1
        if depth > 64 or count > 100_000:
            raise ValueError("XML exceeds depth/node budget")
        stack.extend((c, depth + 1) for c in element)
    return root
