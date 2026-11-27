from __future__ import annotations

import logging
import queue
import threading
from datetime import datetime, timezone
from typing import Any
import tkinter as tk
from tkinter import ttk

from shapely.geometry import MultiPolygon, Polygon, shape
from tkintermapview import TkinterMapView

from usgs_data import BasinData, GageReading, USGSDataService, USGSRequestQueue


class BearRiverApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Bear River Gage Explorer")
        self.geometry("1360x820")
        self.minsize(1000, 620)

        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._closing = False
        self._refreshing = False
        self._has_loaded_data = False
        self._last_successful_update: datetime | None = None
        self._map_layers: list[Any] = []
        self._request_queue = USGSRequestQueue()
        self._data_service = USGSDataService(self._request_queue)

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(100, self._poll_events)
        self.after(150, self.refresh)

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        toolbar = ttk.Frame(self, padding=(12, 10))
        toolbar.grid(row=0, column=0, sticky="ew")
        toolbar.columnconfigure(0, weight=1)

        ttk.Label(
            toolbar,
            text="Bear River Gage Explorer",
            font=("TkDefaultFont", 16, "bold"),
        ).grid(row=0, column=0, sticky="w")
        self._refresh_button = ttk.Button(
            toolbar, text="Refresh gages", command=self.refresh
        )
        self._refresh_button.grid(row=0, column=1, padx=(12, 0), sticky="e")

        content = ttk.Panedwindow(self, orient=tk.HORIZONTAL)
        content.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 8))

        map_frame = ttk.Frame(content)
        map_frame.rowconfigure(0, weight=1)
        map_frame.columnconfigure(0, weight=1)
        self._map = TkinterMapView(map_frame, corner_radius=0)
        self._map.grid(row=0, column=0, sticky="nsew")
        self._map.set_position(41.7, -111.5)
        self._map.set_zoom(7)
        ttk.Label(
            map_frame,
            text="Map tiles © OpenStreetMap contributors; basin boundary: USGS WBD",
            anchor="e",
        ).grid(row=1, column=0, sticky="ew", pady=(4, 0))

        gage_frame = ttk.LabelFrame(
            content, text="Recently reporting gages (last 7 days)", padding=8
        )
        gage_frame.rowconfigure(0, weight=1)
        gage_frame.columnconfigure(0, weight=1)
        columns = ("site", "discharge", "time", "quality")
        self._gage_table = ttk.Treeview(
            gage_frame, columns=columns, show="headings", height=24
        )
        self._gage_table.heading("site", text="Gage")
        self._gage_table.heading("discharge", text="Discharge")
        self._gage_table.heading("time", text="Observed (UTC)")
        self._gage_table.heading("quality", text="Data quality")
        self._gage_table.column("site", width=205, minwidth=150)
        self._gage_table.column("discharge", width=100, minwidth=90)
        self._gage_table.column("time", width=180, minwidth=150)
        self._gage_table.column("quality", width=150, minwidth=120)
        scrollbar = ttk.Scrollbar(
            gage_frame, orient=tk.VERTICAL, command=self._gage_table.yview
        )
        self._gage_table.configure(yscrollcommand=scrollbar.set)
        self._gage_table.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._gage_table.tag_configure("provisional", foreground="#805500")

        content.add(map_frame, weight=3)
        content.add(gage_frame, weight=2)

        self._status = tk.StringVar(value="Starting Bear River data load...")
        ttk.Label(
            self,
            textvariable=self._status,
            anchor="w",
            padding=(12, 7),
            wraplength=1300,
        ).grid(row=2, column=0, sticky="ew")

    def refresh(self) -> None:
        if self._closing or self._refreshing:
            return
        self._refreshing = True
        self._refresh_button.configure(state=tk.DISABLED)
        self._status.set("Refreshing USGS gage and basin data...")
        threading.Thread(
            target=self._load_data,
            name="bear-river-refresh",
            daemon=True,
        ).start()

    def _load_data(self) -> None:
        try:
            data = self._data_service.load()
        except Exception as error:
            logging.exception("Failed to refresh Bear River USGS data")
            self._events.put(("error", str(error)))
        else:
            self._events.put(("success", data))

    def _poll_events(self) -> None:
        if self._closing:
            return
        while True:
            try:
                event, payload = self._events.get_nowait()
            except queue.Empty:
                break
            self._refreshing = False
            self._refresh_button.configure(state=tk.NORMAL)
            if event == "success":
                self._apply_data(payload)
            else:
                self._show_refresh_error(str(payload))
        self.after(100, self._poll_events)

    def _apply_data(self, data: BasinData) -> None:
        new_layers: list[Any] = []
        try:
            boundary = shape(data.boundary_geometry).simplify(
                0.002, preserve_topology=True
            )
            for polygon in _polygons(boundary):
                positions = [
                    (latitude, longitude)
                    for longitude, latitude in polygon.exterior.coords
                ]
                if len(positions) >= 4:
                    new_layers.append(
                        self._map.set_polygon(
                            positions,
                            fill_color="#5b8c5a",
                            outline_color="#275c32",
                            border_width=2,
                        )
                    )

            for gage in data.gages:
                new_layers.append(
                    self._map.set_marker(
                        gage.latitude,
                        gage.longitude,
                        text=gage.site_number,
                        marker_color_circle="#2878b5",
                        marker_color_outside="#164b73",
                    )
                )

            self._replace_gage_rows(data.gages)
        except Exception:
            _delete_layers(new_layers)
            logging.exception("Failed to render refreshed Bear River data")
            self._show_refresh_error("Could not display the refreshed USGS data.")
            return

        _delete_layers(self._map_layers)
        self._map_layers = new_layers
        self._has_loaded_data = True
        self._last_successful_update = data.retrieved_at
        if data.gages:
            self._status.set(
                f"Loaded {len(data.gages)} gages reporting within seven days. "
                f"Data retrieved {format_timestamp(data.retrieved_at)}."
            )
        else:
            self._status.set(
                "Basin data loaded; no numeric discharge readings were reported "
                "within the last seven days."
            )

    def _replace_gage_rows(self, gages: tuple[GageReading, ...]) -> None:
        for item in self._gage_table.get_children():
            self._gage_table.delete(item)
        for gage in gages:
            tags = ("provisional",) if gage.approval_status.casefold() == "provisional" else ()
            self._gage_table.insert(
                "",
                tk.END,
                values=(
                    f"{gage.name} ({gage.site_number})",
                    f"{gage.value:.1f} {gage.unit}",
                    format_timestamp(gage.observed_at),
                    gage.quality_label,
                ),
                tags=tags,
            )

    def _show_refresh_error(self, message: str) -> None:
        if self._has_loaded_data and self._last_successful_update is not None:
            self._status.set(
                "Refresh failed; keeping the last successful data from "
                f"{format_timestamp(self._last_successful_update)}. {message}"
            )
        else:
            self._status.set(f"Could not load USGS data. {message}")

    def _close(self) -> None:
        self._closing = True
        self._request_queue.shutdown()
        self.destroy()


def _polygons(geometry: Any) -> list[Polygon]:
    if isinstance(geometry, Polygon):
        return [geometry]
    if isinstance(geometry, MultiPolygon):
        return list(geometry.geoms)
    return []


def _delete_layers(layers: list[Any]) -> None:
    for layer in layers:
        layer.delete()


def format_timestamp(value: datetime) -> str:
    utc_value = value.astimezone(timezone.utc)
    return utc_value.isoformat(timespec="seconds").replace("+00:00", "Z UTC")


def main() -> None:
    app = BearRiverApp()
    app.mainloop()


if __name__ == "__main__":
    main()
