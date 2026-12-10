"""Capture only this viewer's rendered window for reproducible project media."""

import ctypes
from ctypes import wintypes
from pathlib import Path

from PIL import Image


def window_image(app):
    app.update()
    user, gdi = ctypes.windll.user32, ctypes.windll.gdi32
    user.GetParent.argtypes = [wintypes.HWND]
    user.GetParent.restype = wintypes.HWND
    user.GetWindowDC.argtypes = [wintypes.HWND]
    user.GetWindowDC.restype = wintypes.HDC
    gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi.CreateCompatibleDC.restype = wintypes.HDC
    gdi.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi.SelectObject.restype = wintypes.HANDLE
    gdi.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    user.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    gdi.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi.DeleteDC.argtypes = [wintypes.HDC]
    user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    hwnd = user.GetParent(app.winfo_id()) or app.winfo_id()
    rect = wintypes.RECT()
    user.GetWindowRect(hwnd, ctypes.byref(rect))
    width, height = rect.right - rect.left, rect.bottom - rect.top
    dc = user.GetWindowDC(hwnd)
    memory = gdi.CreateCompatibleDC(dc)
    bitmap = gdi.CreateCompatibleBitmap(dc, width, height)
    previous = gdi.SelectObject(memory, bitmap)
    try:
        if not user.PrintWindow(hwnd, memory, 2):
            raise OSError("Viewer window capture failed")
        gdi.SelectObject(memory, previous)
        # BITMAPINFOHEADER followed by no palette for a 32-bit top-down DIB.
        header = ctypes.create_string_buffer(40)
        import struct

        struct.pack_into(
            "<IiiHHIIiiII", header, 0, 40, width, -height, 1, 32, 0, width * height * 4, 0, 0, 0, 0
        )
        pixels = ctypes.create_string_buffer(width * height * 4)
        if gdi.GetDIBits(memory, bitmap, 0, height, pixels, header, 0) != height:
            raise OSError("Viewer pixels could not be read")
        return Image.frombytes("RGB", (width, height), pixels.raw, "raw", "BGRX")
    finally:
        gdi.SelectObject(memory, previous)
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(memory)
        user.ReleaseDC(hwnd, dc)


def capture_demo(app, destination):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    frames = []

    def frame(step):
        try:
            if step == 1:
                app.load_example()
            elif step == 2:
                app.query.set("camera")
            elif step == 3:
                app.query.set("")
                app.table.selection_set(app.table.get_children()[2])
            elif step == 4:
                app.save(destination / "synthetic-device-evidence.json")
            image = window_image(app)
            frames.append(image)
            if step == 1:
                image.save(destination / "application.png")
            if step < 4:
                app.after(150, lambda: frame(step + 1))
            else:
                frames[0].save(
                    destination / "pipeline.gif",
                    save_all=True,
                    append_images=frames[1:],
                    duration=[3000, 5000, 4000, 4000, 4000],
                    loop=0,
                    optimize=True,
                )
                (destination / "CAPTURE_COMPLETE").write_text(
                    "Five real viewer states. Total GIF duration 20 seconds.\n"
                )
                app.destroy()
        except Exception:
            app.destroy()
            raise

    frame(0)
