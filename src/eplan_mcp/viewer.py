"""Portable export viewer. Source fields are observations, never inferred connections."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
import tkinter as tk
import xml.etree.ElementTree as ET
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .xml_reader import XML_LIMIT, xml_document

VIEWER_VERSION = "1.0.0"
FIELDS = ("tag", "description", "ip", "io", "power", "air")
SAMPLE = b"""<?xml version="1.0" encoding="utf-8"?>
<Project name="Synthetic packaging cell">
  <Device tag="-A1" description="Cell controller" ip="192.0.2.10" io="CPU" power="-PS1 / 24 VDC" air=""/>
  <Device tag="-B1" description="Part-present sensor" ip="" io="DI 0.0" power="-PS1 / 24 VDC" air=""/>
  <Device tag="-B2" description="Inspection camera" ip="192.0.2.20" io="DI 0.1" power="-PS1 / 24 VDC" air="-FRL1 / 5.5 bar"/>
  <Device tag="-Y1" description="Clamp valve" ip="" io="DO 0.0" power="-PS1 / 24 VDC" air="-FRL1 / 5.5 bar"/>
  <Device tag="-PS1" description="Control power supply" ip="" io="" power="230 VAC input" air=""/>
  <Device tag="-FRL1" description="Air preparation unit" ip="" io="" power="" air="Plant air inlet"/>
</Project>"""


def inspect_export(data: bytes, suffix: str, source: str) -> dict:
    if len(data) > XML_LIMIT:
        raise ValueError("Export exceeds the 16 MiB viewer limit")
    if suffix.lower() == ".xml":
        try:
            root = xml_document(data)
        except ET.ParseError as error:
            raise ValueError(f"Malformed XML: {error}") from error
        records = [dict(node.attrib) for node in root.iter() if node.tag == "Device"]
        if not records:
            raise ValueError(
                "No Device records found. Viewer XML uses exact Device elements and explicit attributes."
            )
    elif suffix.lower() == ".csv":
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
        if (
            not reader.fieldnames
            or len(reader.fieldnames) != len(set(reader.fieldnames))
            or "tag" not in reader.fieldnames
        ):
            raise ValueError("CSV needs unique headers including tag; use UTF-8 and comma separators")
        records = []
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("CSV row width differs from its header")
            records.append(row)
            if len(records) > 10000:
                raise ValueError("Viewer limit is 10,000 records")
    else:
        raise ValueError("Choose an XML or CSV export")
    if len(records) > 10000:
        raise ValueError("Viewer limit is 10,000 records")
    return {
        "source": source,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "interpretation": "Explicit source fields; supply paths are not independently verified",
        "records": records,
    }


class Viewer(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("EPLAN MCP Server | Export Viewer")
        self.geometry("1380x900")
        self.minsize(1050, 650)
        self.configure(bg="#0b1323")
        self.report = None
        self.query = tk.StringVar()
        self.status = tk.StringVar(value="Ready. Open a local export or load the synthetic example.")
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(
            "Treeview",
            background="#111e32",
            foreground="#dce8f5",
            fieldbackground="#111e32",
            rowheight=44,
            font=("Segoe UI", 11),
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background="#1a2c45",
            foreground="#b5c8de",
            font=("Segoe UI", 10, "bold"),
            padding=12,
        )
        style.map("Treeview", background=[("selected", "#145e69")])
        header = tk.Frame(self, bg="#0b1323", padx=32, pady=25)
        header.pack(fill="x")
        tk.Label(header, text="E /", bg="#0b1323", fg="#50dec4", font=("Segoe UI", 28, "bold")).pack(
            side="left", padx=(0, 20)
        )
        titles = tk.Frame(header, bg="#0b1323")
        titles.pack(side="left")
        tk.Label(
            titles, text="EPLAN MCP Server", bg="#0b1323", fg="white", font=("Segoe UI", 23, "bold")
        ).pack(anchor="w")
        tk.Label(
            titles,
            text="EXPORT VIEWER   /   DEVICE EVIDENCE",
            bg="#0b1323",
            fg="#8ca6c5",
            font=("Segoe UI", 10),
        ).pack(anchor="w", pady=(5, 0))
        tk.Label(
            header,
            text="LOCAL • READ ONLY",
            bg="#153332",
            fg="#64e6cb",
            padx=15,
            pady=9,
            font=("Segoe UI", 10, "bold"),
        ).pack(side="right")
        toolbar = tk.Frame(self, bg="#111e32", padx=24, pady=16)
        toolbar.pack(fill="x", padx=30)
        for label, command in (
            ("Open export…", self.open_export),
            ("Load example", self.load_example),
            ("Save JSON…", self.save_dialog),
            ("Licenses", self.show_licenses),
        ):
            tk.Button(
                toolbar,
                text=label,
                command=command,
                bg="#1c3951",
                fg="white",
                activebackground="#245574",
                activeforeground="white",
                relief="flat",
                padx=18,
                pady=10,
                font=("Segoe UI", 10, "bold"),
            ).pack(side="left", padx=(0, 12))
        tk.Label(toolbar, text="Find device", bg="#111e32", fg="#a7bed7", font=("Segoe UI", 10)).pack(
            side="left", padx=(25, 12)
        )
        tk.Entry(
            toolbar,
            textvariable=self.query,
            bg="#0b1323",
            fg="white",
            insertbackground="white",
            relief="flat",
            font=("Segoe UI", 12),
            width=25,
        ).pack(side="left", ipady=8)
        self.query.trace_add("write", lambda *_: self.refresh())
        self.summary = tk.Label(
            self,
            text="Device names   ·   IP addresses   ·   I/O   ·   Power   ·   Air",
            bg="#0b1323",
            fg="#6ce2ca",
            font=("Segoe UI", 14),
            anchor="w",
        )
        self.summary.pack(fill="x", padx=34, pady=24)
        container = tk.Frame(self, bg="#111e32")
        container.pack(fill="both", expand=True, padx=30)
        self.table = ttk.Treeview(container, columns=FIELDS, show="headings", selectmode="browse", height=8)
        for key, label, width in zip(
            FIELDS,
            (
                "DEVICE",
                "DESCRIPTION",
                "IP ADDRESS",
                "I/O POINT",
                "POWER • SOURCE FIELD",
                "AIR • SOURCE FIELD",
            ),
            (100, 260, 150, 100, 220, 220),
        ):
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=70)
        scroll = ttk.Scrollbar(container, orient="vertical", command=self.table.yview)
        scroll.pack(side="right", fill="y")
        self.table.configure(yscrollcommand=scroll.set)
        self.table.pack(fill="both", expand=True)
        self.provenance = tk.Label(
            self,
            text="Source hash and record counts appear here after a successful read.",
            bg="#0b1323",
            fg="#91abc8",
            anchor="w",
            font=("Consolas", 10),
        )
        self.provenance.pack(fill="x", padx=34, pady=(20, 8))
        tk.Label(
            self, textvariable=self.status, bg="#0b1323", fg="#d7e7f5", anchor="w", font=("Segoe UI", 11)
        ).pack(fill="x", padx=34, pady=(0, 12))
        tk.Label(
            self,
            text="Explicit export fields only. Power and air links require source verification. Independent project; no native EPLAN license required.",
            bg="#0b1323",
            fg="#718ba8",
            anchor="w",
            font=("Segoe UI", 9),
        ).pack(fill="x", padx=34, pady=(0, 20))

    def load(self, data, suffix, name):
        report = inspect_export(data, suffix, name)
        self.report = report
        self.query.set("")
        self.refresh()
        self.provenance.configure(text=f"SHA-256  {report['sha256']}   |   {report['size_bytes']:,} bytes")
        self.status.set(f"Read complete • {name} • Original source preserved")

    def load_example(self):
        self.load(SAMPLE, ".xml", "synthetic-cell.xml (bundled example)")

    def open_export(self):
        name = filedialog.askopenfilename(filetypes=[("Device exports", "*.xml *.csv")])
        if name:
            try:
                with Path(name).open("rb") as stream:
                    self.load(stream.read(XML_LIMIT + 1), Path(name).suffix, Path(name).name)
            except (OSError, ValueError, UnicodeError) as error:
                messagebox.showerror("Export could not be read", str(error))

    def refresh(self):
        self.table.delete(*self.table.get_children())
        if self.report is None:
            return
        records = self.report["records"]
        query = self.query.get().casefold()
        shown = [row for row in records if query in json.dumps(row, ensure_ascii=False).casefold()]
        for row in shown:
            self.table.insert("", "end", values=[row.get(key, "") for key in FIELDS])
        self.summary.configure(
            text=f"{len(shown)} / {len(records)} devices     ·     {sum(bool(r.get('ip')) for r in records)} IP addresses     ·     {sum(bool(r.get('io')) for r in records)} I/O points     ·     Source-bound evidence"
        )

    def save(self, path):
        if self.report is None:
            raise ValueError("Read an export first")
        # Never overwrite an input or an existing user report.
        with Path(path).open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(self.report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        self.status.set(
            f"JSON saved • {Path(path).name} • {len(self.report['records'])} records with source SHA-256"
        )

    def save_dialog(self):
        if self.report is None:
            messagebox.showinfo("Read an export", "Open an export or load the bundled example first.")
            return
        name = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON report", "*.json")])
        if name:
            try:
                self.save(name)
            except (OSError, ValueError) as error:
                messagebox.showerror("Report could not be saved", str(error))

    def show_licenses(self):
        if getattr(sys, "frozen", False):
            path = Path(sys._MEIPASS) / "THIRD_PARTY_NOTICES.txt"
        else:
            path = Path(__file__).resolve().parents[2] / "LICENSE"
        window = tk.Toplevel(self)
        window.title("Licenses and notices")
        window.geometry("850x600")
        text = tk.Text(window, wrap="word", padx=18, pady=18)
        text.pack(fill="both", expand=True)
        text.insert("1.0", path.read_text(encoding="utf-8"))
        text.configure(state="disabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-test", action="store_true", help="Verify the bundled pipeline without opening a window"
    )
    parser.add_argument("--capture-demo", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.self_test:
        report = inspect_export(SAMPLE, ".xml", "synthetic-cell.xml")
        assert len(report["records"]) == 6 and report["records"][2]["ip"] == "192.0.2.20"
        print(json.dumps({"viewer_version": VIEWER_VERSION, "devices": 6, "sha256": report["sha256"]}))
        return
    app = Viewer()
    if args.capture_demo:
        from .viewer_capture import capture_demo

        app.after(500, lambda: capture_demo(app, args.capture_demo))
    app.mainloop()


if __name__ == "__main__":
    main()
