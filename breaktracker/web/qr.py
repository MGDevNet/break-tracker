"""Server-side QR as inline SVG (python3-qrcode for the matrix; no PIL, no lxml, no CDN)."""
from __future__ import annotations

import qrcode
from qrcode.constants import ERROR_CORRECT_M


def qr_matrix(data: str) -> list[list[bool]]:
    q = qrcode.QRCode(error_correction=ERROR_CORRECT_M, border=4)
    q.add_data(data)
    q.make(fit=True)
    return q.get_matrix()          # includes the 4-module quiet zone


def qr_svg(data: str, size_mm: float = 30.0) -> str:
    m = qr_matrix(data)
    n = len(m)
    path = "".join(f"M{x},{y}h1v1h-1z" for y, row in enumerate(m) for x, v in enumerate(row) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="{size_mm}mm" height="{size_mm}mm" '
            f'shape-rendering="crispEdges" role="img" aria-label="badge QR code">'
            f'<rect width="{n}" height="{n}" fill="#fff"/><path d="{path}" fill="#000"/></svg>')
