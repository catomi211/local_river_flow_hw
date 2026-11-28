from __future__ import annotations

import logging
import calendar
from collections import deque
import math
import os
import queue
import sqlite3
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta, timezone
from typing import Any
import tkinter as tk
from tkinter import filedialog, ttk

import matplotlib.dates as mdates
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
from PIL import Image, ImageDraw, ImageTk
from shapely.geometry import MultiPolygon, Polygon, shape
from tkintermapview import TkinterMapView

from usgs_data import (
    BasinData,
    DailyMean,
    GageReading,
    USGSDataService,
    USGSRequestQueue,
)


class OnDemandTileMapView(TkinterMapView):
    """Load visible map tiles on demand without TkinterMapView's wide pre-cache sweep."""

    _loader_lock = threading.Lock()
    _active_loaders = 0
    _maximum_active_loaders = 3

    def pre_cache(self) -> None:
        while self.running:
            time.sleep(0.5)

    def load_images_background(self) -> None:
        with self._loader_lock:
            if self._active_loaders >= self._maximum_active_loaders:
                return
            type(self)._active_loaders += 1
        try:
            super().load_images_background()
        finally:
            with self._loader_lock:
                type(self)._active_loaders -= 1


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
        self._boundary_positions: list[list[tuple[float, float]]] = []
        self._map_layers: list[Any] = []
        self._map_markers: dict[str, Any] = {}
        self._marker_colors: dict[str, tuple[str, str]] = {}
        self._marker_icon_cache: dict[tuple[str, str], ImageTk.PhotoImage] = {}
        self._marker_selected_site: str | None = None
        self._gages_by_site_number: dict[str, GageReading] = {}
        self._all_gages_by_site_number: dict[str, GageReading] = {}
        self._recent_site_numbers: set[str] = set()
        self._selected_site_number: str | None = None
        self._comparison_site_number: str | None = None
        self._daily_cache: dict[str, tuple[DailyMean, ...]] = {}
        self._median_cache: dict[str, tuple[float | None, int, str]] = {}
        self._daily_requests: set[str] = set()
        self._history_active: set[str] = set()
        self._history_pending: deque[str] = deque()
        self._favorites: set[str] = set()
        self._show_historical = False
        self._replay_date: date | None = None
        self._replay_after_id: str | None = None
        self._selected_gage_url: str | None = None
        self._request_queue = USGSRequestQueue()
        self._data_service = USGSDataService(self._request_queue)
        self._cache_path = os.path.join(
            os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
            "BearRiverGageExplorer", "cache.sqlite3"
        )
        self._init_median_cache()

        self._build_ui()
        self._load_favorites()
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
        self._history_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(toolbar, text="Show historical gages", variable=self._history_var,
                        command=self._toggle_historical).grid(row=0, column=2, padx=10)
        ttk.Button(toolbar, text="Use live flow", command=self._use_live_flow).grid(row=0, column=3)
        ttk.Label(toolbar, text="Spring runoff date").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self._replay_slider = ttk.Scale(toolbar, from_=0, to=121, orient=tk.HORIZONTAL,
                                         command=self._on_replay_change)
        self._replay_slider.grid(row=1, column=1, columnspan=3, sticky="ew", pady=(8, 0))
        self._replay_label = tk.StringVar(value="Live flow")
        ttk.Label(toolbar, textvariable=self._replay_label).grid(row=1, column=4, padx=8)

        content = ttk.Panedwindow(self, orient=tk.HORIZONTAL)
        content.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 8))

        map_frame = ttk.Frame(content)
        map_frame.rowconfigure(0, weight=1)
        map_frame.columnconfigure(0, weight=1)
        self._map = OnDemandTileMapView(map_frame, corner_radius=0)
        self._map.grid(row=0, column=0, sticky="nsew")
        self._map.set_position(41.7, -111.5)
        self._map.set_zoom(8)
        ttk.Label(
            map_frame,
            text="Map tiles © OpenStreetMap contributors; basin boundary: USGS WBD",
            anchor="e",
        ).grid(row=1, column=0, sticky="ew", pady=(4, 0))
        ttk.Label(
            map_frame,
            text="Median flow: red = low; green = normal; blue = high; gray = unavailable",
        ).grid(row=2, column=0, sticky="w", pady=(3, 0))

        right_panel = ttk.Panedwindow(content, orient=tk.VERTICAL)
        gage_frame = ttk.LabelFrame(right_panel, text="Gages", padding=8)
        gage_frame.rowconfigure(0, weight=1)
        gage_frame.columnconfigure(0, weight=1)
        columns = ("site", "discharge", "time", "quality")
        self._gage_table = ttk.Treeview(
            gage_frame, columns=columns, show="headings", height=10
        )
        self._gage_table.heading("site", text="Gage")
        self._gage_table.heading("discharge", text="Discharge")
        self._gage_table.heading("time", text="Observed (UTC)")
        self._gage_table.heading("quality", text="Data quality")
        self._gage_table.column("site", width=180, minwidth=130)
        self._gage_table.column("discharge", width=95, minwidth=75)
        self._gage_table.column("time", width=135, minwidth=105)
        self._gage_table.column("quality", width=120, minwidth=90)
        scrollbar = ttk.Scrollbar(
            gage_frame, orient=tk.VERTICAL, command=self._gage_table.yview
        )
        horizontal_scrollbar = ttk.Scrollbar(
            gage_frame, orient=tk.HORIZONTAL, command=self._gage_table.xview
        )
        self._gage_table.configure(
            xscrollcommand=horizontal_scrollbar.set,
            yscrollcommand=scrollbar.set,
        )
        self._gage_table.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        self._gage_table.tag_configure("provisional", foreground="#805500")
        self._gage_table.bind("<<TreeviewSelect>>", self._on_gage_table_select)

        details_frame = ttk.LabelFrame(right_panel, text="Gage details", padding=8)
        details_frame.columnconfigure(0, weight=1)
        details_frame.columnconfigure(1, weight=1)
        details_frame.rowconfigure(6, weight=1)
        self._detail_wrap_labels: list[ttk.Label] = []
        self._detail_name = tk.StringVar(value="Select a gage")
        self._detail_name_label = ttk.Label(
            details_frame,
            textvariable=self._detail_name,
            font=("TkDefaultFont", 12, "bold"),
            wraplength=480,
        )
        self._detail_name_label.grid(row=0, column=0, columnspan=2, sticky="ew")
        self._detail_wrap_labels.append(self._detail_name_label)
        self._detail_metadata = tk.StringVar()
        self._detail_metadata_label = ttk.Label(
            details_frame,
            textvariable=self._detail_metadata,
            wraplength=480,
        )
        self._detail_metadata_label.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self._detail_wrap_labels.append(self._detail_metadata_label)
        self._detail_reading = tk.StringVar()
        self._detail_reading_label = ttk.Label(
            details_frame,
            textvariable=self._detail_reading,
            wraplength=480,
            justify=tk.LEFT,
        )
        self._detail_reading_label.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self._detail_wrap_labels.append(self._detail_reading_label)
        self._detail_median = tk.StringVar(value="Date median: waiting for history")
        self._detail_median_label = ttk.Label(details_frame, textvariable=self._detail_median, wraplength=480)
        self._detail_median_label.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self._detail_wrap_labels.append(self._detail_median_label)
        self._favorite_button = ttk.Button(details_frame, text="☆ Favorite", command=self._toggle_favorite)
        self._favorite_button.grid(row=4, column=1, sticky="e")
        self._comparison_label = tk.StringVar(value="Compare same-river gage:")
        ttk.Label(details_frame, textvariable=self._comparison_label).grid(row=5, column=0, sticky="w", pady=(6, 0))
        self._comparison_var = tk.StringVar(value="")
        self._comparison_picker = ttk.Combobox(details_frame, textvariable=self._comparison_var, state="readonly", width=32)
        self._comparison_picker.grid(row=5, column=1, sticky="ew", pady=(6, 0))
        self._comparison_picker.bind("<<ComboboxSelected>>", self._on_comparison_selected)
        self._gage_link = ttk.Label(
            details_frame,
            text="Open USGS gage page",
            foreground="#145a9e",
            cursor="hand2",
        )
        self._gage_link.grid(row=4, column=0, sticky="w", pady=(4, 0))
        self._gage_link.bind("<Button-1>", self._open_selected_gage_page)

        chart_frame = ttk.Frame(details_frame)
        chart_frame.grid(row=6, column=0, columnspan=2, sticky="nsew", pady=(4, 0))
        chart_frame.rowconfigure(2, weight=1)
        chart_frame.columnconfigure(0, weight=1)
        export_frame = ttk.Frame(chart_frame)
        export_frame.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Button(export_frame, text="Export comparison graph…", command=self._export_comparison_graph).pack(side=tk.LEFT)
        ttk.Button(export_frame, text="Export river map…", command=self._export_river_map).pack(side=tk.LEFT, padx=(6, 0))
        self._chart_status = tk.StringVar(
            value="Select a gage to load its daily mean discharge history."
        )
        self._chart_status_label = ttk.Label(
            chart_frame,
            textvariable=self._chart_status,
            wraplength=480,
        )
        self._chart_status_label.grid(row=1, column=0, sticky="ew")
        self._detail_wrap_labels.append(self._chart_status_label)
        details_frame.bind("<Configure>", self._resize_detail_text)
        self._figure = Figure(figsize=(5.4, 2.4), dpi=90, constrained_layout=True)
        self._axes = self._figure.add_subplot(111)
        self._axes.set_xlabel("Date")
        self._axes.set_ylabel("Discharge")
        self._chart = FigureCanvasTkAgg(self._figure, master=chart_frame)
        self._chart.get_tk_widget().grid(row=2, column=0, sticky="nsew")

        right_panel.add(gage_frame, weight=2)
        right_panel.add(details_frame, weight=3)

        content.add(map_frame, weight=3)
        content.add(right_panel, weight=2)

        self._status = tk.StringVar(value="Starting Bear River data load...")
        ttk.Label(
            self,
            textvariable=self._status,
            anchor="w",
            padding=(12, 7),
            wraplength=1300,
        ).grid(row=2, column=0, sticky="ew")

    def _resize_detail_text(self, event: tk.Event) -> None:
        wraplength = max(160, event.width - 24)
        for label in self._detail_wrap_labels:
            if int(label.cget("wraplength")) != wraplength:
                label.configure(wraplength=wraplength)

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
            boundary_positions = _boundary_positions(data.boundary_geometry)
        except Exception as error:
            logging.exception("Failed to refresh Bear River USGS data")
            self._events.put(("error", str(error)))
        else:
            self._events.put(("success", (data, boundary_positions)))

    def _poll_events(self) -> None:
        if self._closing:
            return
        while True:
            try:
                event, payload = self._events.get_nowait()
            except queue.Empty:
                break
            if event in ("success", "error"):
                self._refreshing = False
                self._refresh_button.configure(state=tk.NORMAL)
            if event == "success":
                self._apply_data(*payload)
            elif event == "error":
                self._show_refresh_error(str(payload))
            elif event == "daily_success":
                self._apply_daily_history(*payload)
            elif event == "daily_error":
                self._show_daily_history_error(*payload)
        self.after(100, self._poll_events)

    def _apply_data(
        self, data: BasinData, boundary_positions: list[list[tuple[float, float]]]
    ) -> None:
        new_layers: list[Any] = []
        new_markers: dict[str, Any] = {}
        selected_site_number = self._selected_site_number
        try:
            for positions in boundary_positions:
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
                self._marker_colors.setdefault(gage.site_number, ("#888888", "#555555"))
                marker = self._create_gage_marker(gage)
                new_layers.append(marker)
                new_markers[gage.site_number] = marker

            self._recent_site_numbers = {gage.site_number for gage in data.gages}
            all_gages = data.historical_gages or data.gages
            self._all_gages_by_site_number = {gage.site_number: gage for gage in all_gages}
            self._replace_gage_rows(data.gages)
        except Exception:
            _delete_layers(new_layers)
            logging.exception("Failed to render refreshed Bear River data")
            self._show_refresh_error("Could not display the refreshed USGS data.")
            return

        _delete_layers(self._map_layers)
        self._map_layers = new_layers
        self._map_markers = new_markers
        self._boundary_positions = boundary_positions
        self._has_loaded_data = True
        self._last_successful_update = data.retrieved_at
        for gage in data.gages:
            self._marker_colors[gage.site_number] = ("#888888", "#555555")
            median_ready = self._update_median_display(
                gage, self._daily_cache.get(gage.site_number, ()), update_detail=False
            )
            if not median_ready:
                self._queue_daily_history(gage.site_number)
        if selected_site_number in self._gages_by_site_number:
            self._select_gage(selected_site_number, force=True)
        else:
            self._clear_gage_detail(
                "Select a gage from the list or map to view its details."
            )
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
        if not self._all_gages_by_site_number:
            self._all_gages_by_site_number = {gage.site_number: gage for gage in gages}
        self._gages_by_site_number = dict(self._all_gages_by_site_number)
        for item in self._gage_table.get_children():
            self._gage_table.delete(item)
        shown_gages = list(self._all_gages_by_site_number.values()) if self._show_historical else [g for g in self._all_gages_by_site_number.values() if g.site_number in self._recent_site_numbers or g.site_number in self._favorites]
        for gage in shown_gages:
            tags = ("provisional",) if gage.approval_status.casefold() == "provisional" else ()
            self._gage_table.insert(
                "",
                tk.END,
                iid=gage.site_number,
                values=(
                    f"{'★ ' if gage.site_number in self._favorites else ''}{gage.name} ({gage.site_number})",
                    f"{gage.value:.1f} {gage.unit}",
                    format_timestamp(gage.observed_at),
                    gage.quality_label,
                ),
                tags=tags,
            )

    def _on_gage_table_select(self, _event: Any = None) -> None:
        selection = self._gage_table.selection()
        if selection:
            self._select_gage(selection[0])

    def _select_gage(self, site_number: str, force: bool = False) -> None:
        gage = self._gages_by_site_number.get(site_number)
        if gage is None:
            return
        if site_number == self._selected_site_number and not force:
            return

        self._selected_site_number = site_number
        self._gage_table.selection_set(site_number)
        self._gage_table.focus(site_number)
        self._gage_table.see(site_number)
        self._update_marker_selection()
        self._render_gage_metadata(gage)
        self._refresh_comparison_choices(gage)
        self._favorite_button.configure(text="★ Favorite" if site_number in self._favorites else "☆ Favorite")

        if site_number in self._daily_cache:
            self._render_daily_history(gage, self._daily_cache[site_number])
        else:
            self._chart_status.set("Loading daily mean discharge history...")
            self._draw_chart_message("Loading daily mean discharge history...")
            self._queue_daily_history(site_number, priority=True)

    def _render_gage_metadata(self, gage: GageReading) -> None:
        self._detail_name.set(f"{gage.name} (USGS {gage.site_number})")
        self._detail_metadata.set(
            f"Drainage area: {gage.drainage_area:,.1f} mi²"
            if gage.drainage_area is not None
            else ""
        )
        time_zone = gage.time_zone or "not reported"
        self._detail_reading.set(
            f"Most recent discharge: {gage.value:.1f} {gage.unit}\n"
            f"Observed: {format_timestamp(gage.observed_at)} "
            f"(USGS time zone: {time_zone})\n"
            f"Data quality: {gage.quality_label}"
        )
        self._selected_gage_url = (
            f"https://waterdata.usgs.gov/monitoring-location/USGS-{gage.site_number}/"
        )
        self._update_median_display(gage, self._daily_cache.get(gage.site_number, ()))

    def _init_median_cache(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._cache_path), exist_ok=True)
            with sqlite3.connect(self._cache_path) as db:
                db.execute("CREATE TABLE IF NOT EXISTS date_medians (site TEXT, day TEXT, median REAL, count INTEGER, period TEXT, saved TEXT, PRIMARY KEY(site, day))")
                db.execute("DELETE FROM date_medians WHERE saved < ?", ((datetime.now(timezone.utc)-timedelta(days=7)).isoformat(),))
        except sqlite3.Error as error:
            logging.warning("Could not initialize median cache: %s", error)

    def _update_median_display(
        self,
        gage: GageReading,
        records: tuple[DailyMean, ...],
        update_detail: bool = True,
    ) -> bool:
        day = self._replay_date or gage.observed_at.date()
        median = None
        count = 0
        period = ""
        try:
            with sqlite3.connect(self._cache_path) as db:
                row = db.execute("SELECT median, count, period, saved FROM date_medians WHERE site=? AND day=?", (gage.site_number, day.isoformat())).fetchone()
            if row:
                saved = datetime.fromisoformat(row[3])
                if saved.tzinfo and datetime.now(timezone.utc)-saved.astimezone(timezone.utc) <= timedelta(days=7):
                    median, count, period = float(row[0]), int(row[1]), str(row[2])
        except (sqlite3.Error, ValueError, TypeError) as error:
            logging.warning("Could not read median cache; rebuilding from USGS history: %s", error)
        if median is None:
            if not records:
                if update_detail:
                    self._detail_median.set("Date median: loading historical record...")
                self._set_marker_color(gage.site_number, ("#888888", "#555555"))
                return False
            matching = sorted(r.value for r in records if r.observed_on.month == day.month and r.observed_on.day == day.day)
            count = len(matching)
            period = f"{records[0].observed_on} to {records[-1].observed_on}"
            if count < 3:
                if update_detail:
                    self._detail_median.set(f"Date median unavailable: fewer than 3 valid observations; n={count}; {period}")
                self._set_marker_color(gage.site_number, ("#888888", "#555555"))
                return False
            median = matching[count//2] if count % 2 else (matching[count//2-1] + matching[count//2]) / 2
            try:
                with sqlite3.connect(self._cache_path) as db:
                    db.execute("INSERT OR REPLACE INTO date_medians VALUES (?, ?, ?, ?, ?, ?)", (gage.site_number, day.isoformat(), median, count, period, datetime.now(timezone.utc).isoformat()))
            except sqlite3.Error as error:
                logging.warning("Could not save date median cache: %s", error)
        value = gage.value
        if self._replay_date is not None:
            value = next((record.value for record in records if record.observed_on == day), math.nan)
        category = ("Well below normal" if value < median * .75 else "Well above normal" if value > median * 1.25 else "Normal") if median > 0 and math.isfinite(value) else "Unavailable (zero median or missing flow)"
        if update_detail:
            self._detail_median.set(f"Date median ({period}): {median:.1f} {gage.unit}; n={count}; {category}")
        color = {
            "Well below normal": ("#c83c3c", "#7e2020"),
            "Normal": ("#319447", "#1c5d2a"),
            "Well above normal": ("#2878c8", "#164b73"),
        }.get(category, ("#888888", "#555555"))
        self._set_marker_color(gage.site_number, color)
        return True

    def _set_marker_color(self, site_number: str, color: tuple[str, str]) -> None:
        if site_number in self._map_markers and self._marker_colors.get(site_number) != color:
            self._marker_colors[site_number] = color
            self._replace_gage_marker(site_number)

    def _load_favorites(self) -> None:
        try:
            with sqlite3.connect(self._cache_path) as db:
                db.execute("CREATE TABLE IF NOT EXISTS favorites (site TEXT PRIMARY KEY)")
                self._favorites = {row[0] for row in db.execute("SELECT site FROM favorites")}
        except sqlite3.Error as error:
            logging.warning("Could not load local favorites: %s", error)

    def _toggle_favorite(self) -> None:
        site = self._selected_site_number
        if not site:
            return
        try:
            with sqlite3.connect(self._cache_path) as db:
                if site in self._favorites:
                    db.execute("DELETE FROM favorites WHERE site=?", (site,))
                    self._favorites.remove(site)
                else:
                    db.execute("INSERT OR IGNORE INTO favorites VALUES (?)", (site,))
                    self._favorites.add(site)
        except sqlite3.Error as error:
            self._status.set(f"Could not save favorite locally: {error}")
            return
        self._favorite_button.configure(text="★ Favorite" if site in self._favorites else "☆ Favorite")
        self._replace_gage_rows(tuple(self._gages_by_site_number.values()))
        self._replace_gage_marker(site)

    def _toggle_historical(self) -> None:
        self._show_historical = self._history_var.get()
        self._replace_gage_rows(tuple(self._gages_by_site_number.values()))
        visible = {g.site_number for g in self._all_gages_by_site_number.values()
                   if self._show_historical or g.site_number in self._recent_site_numbers or g.site_number in self._favorites}
        for site in list(self._map_markers):
            if site not in visible:
                marker = self._map_markers.pop(site)
                self._map_layers = [layer for layer in self._map_layers if layer is not marker]
                marker.delete()
        for site in visible - self._map_markers.keys():
            gage = self._all_gages_by_site_number[site]
            self._marker_colors.setdefault(site, ("#888888", "#555555"))
            marker = self._create_gage_marker(gage)
            self._map_markers[site] = marker
            self._map_layers.append(marker)
        self._update_marker_selection()
        for site in visible:
            gage = self._all_gages_by_site_number[site]
            median_ready = self._update_median_display(
                gage, self._daily_cache.get(site, ()), update_detail=False
            )
            if not median_ready:
                self._queue_daily_history(site)
        self._status.set("Showing all gages with a numeric USGS reading in the available historical inventory." if self._show_historical else "Showing recently reporting gages and favorites.")

    def _on_replay_change(self, value: str) -> None:
        if self._replay_after_id:
            self.after_cancel(self._replay_after_id)
        offset = int(float(value))
        self._replay_after_id = self.after(200, lambda: self._apply_replay_date(date(date.today().year, 3, 1) + timedelta(days=offset)))

    def _apply_replay_date(self, selected_date: date) -> None:
        self._replay_after_id = None
        self._replay_date = selected_date
        self._replay_label.set(selected_date.isoformat())
        for site, gage in self._gages_by_site_number.items():
            records = self._daily_cache.get(site)
            if records and selected_date.year == date.today().year:
                self._update_median_display(gage, records)
        if self._selected_site_number:
            gage = self._gages_by_site_number.get(self._selected_site_number)
            if gage:
                self._update_median_display(gage, self._daily_cache.get(gage.site_number, ()))

    def _use_live_flow(self) -> None:
        self._replay_date = None
        self._replay_label.set("Live flow")
        if self._selected_site_number:
            gage = self._gages_by_site_number.get(self._selected_site_number)
            if gage:
                self._update_median_display(gage, self._daily_cache.get(gage.site_number, ()))

    def _update_marker_selection(self) -> None:
        changed_sites = {self._marker_selected_site, self._selected_site_number}
        for site_number in changed_sites:
            if site_number in self._map_markers:
                self._replace_gage_marker(site_number)
        self._marker_selected_site = self._selected_site_number

    def _create_gage_marker(self, gage: GageReading) -> Any:
        circle_color, normal_outline = self._marker_colors.get(
            gage.site_number, ("#888888", "#555555")
        )
        outline_color = (
            "#f2c94c" if gage.site_number == self._selected_site_number
            else normal_outline
        )
        icon = self._star_marker_icon(circle_color, outline_color) if gage.site_number in self._favorites else None
        return self._map.set_marker(
            gage.latitude,
            gage.longitude,
            marker_color_circle=circle_color,
            marker_color_outside=outline_color,
            icon=icon,
            icon_anchor="s",
            command=lambda _marker, site=gage.site_number: self._select_gage(site),
        )

    def _replace_gage_marker(self, site_number: str) -> None:
        old_marker = self._map_markers.get(site_number)
        gage = self._all_gages_by_site_number.get(site_number)
        if old_marker is None or gage is None:
            return
        replacement = self._create_gage_marker(gage)
        self._map_markers[site_number] = replacement
        self._map_layers = [replacement if layer is old_marker else layer for layer in self._map_layers]
        old_marker.delete()

    def _star_marker_icon(self, fill: str, outline: str) -> ImageTk.PhotoImage:
        key = (fill, outline)
        cached = self._marker_icon_cache.get(key)
        if cached is not None:
            return cached
        image = Image.new("RGBA", (32, 40), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.polygon([(16, 39), (3, 17), (4, 9), (9, 3), (23, 3), (28, 9), (29, 17)], fill=outline)
        draw.ellipse((4, 2, 28, 26), fill=fill, outline=outline, width=2)
        points = []
        for index in range(10):
            angle = -math.pi / 2 + index * math.pi / 5
            radius = 8 if index % 2 == 0 else 3.6
            points.append((16 + radius * math.cos(angle), 14 + radius * math.sin(angle)))
        draw.polygon(points, fill="#ffe680", outline="#493900")
        photo = ImageTk.PhotoImage(image, master=self._map)
        self._marker_icon_cache[key] = photo
        return photo

    def _refresh_comparison_choices(self, selected: GageReading) -> None:
        river = (selected.river_name or "").strip().casefold()
        choices = {
            f"{g.name} ({g.site_number})": g.site_number
            for g in self._all_gages_by_site_number.values()
            if g.site_number != selected.site_number and river
            and (g.river_name or "").strip().casefold() == river
        }
        self._comparison_choices = choices
        self._comparison_picker.configure(values=tuple(choices))
        selected_label = next((label for label, site in choices.items()
                               if site == self._comparison_site_number), "")
        if not selected_label:
            self._comparison_site_number = None
            self._comparison_var.set("")
        else:
            self._comparison_var.set(selected_label)
        self._comparison_picker.configure(state="readonly" if choices else "disabled")
        self._comparison_label.set(
            f"Compare {river.title()} gage:" if choices else "No same-river gages found:"
        )

    def _on_comparison_selected(self, _event: Any = None) -> None:
        site = self._comparison_choices.get(self._comparison_var.get())
        if not site or site not in self._all_gages_by_site_number:
            return
        self._comparison_site_number = site
        if site in self._daily_cache:
            self._render_selected_hydrographs()
        else:
            self._queue_daily_history(site, priority=True)

    def _export_comparison_graph(self) -> None:
        primary = self._selected_site_number
        comparison = self._comparison_site_number
        if not primary or not comparison:
            self._status.set("Select two gages on the same river before exporting a comparison graph.")
            return
        if primary not in self._daily_cache or comparison not in self._daily_cache:
            self._status.set("The comparison graph is still loading. Try exporting after both hydrographs appear.")
            return
        path = filedialog.asksaveasfilename(
            title="Save comparison graph",
            defaultextension=".png",
            initialfile=f"gage-comparison-{primary}-{comparison}.png",
            filetypes=(("PNG image", "*.png"),),
        )
        if not path:
            return
        try:
            self._figure.savefig(path, dpi=160, bbox_inches="tight")
        except (OSError, ValueError) as error:
            self._status.set(f"Could not export comparison graph: {error}")
            return
        self._status.set(f"Comparison graph saved to {path}")

    def _export_river_map(self) -> None:
        selected = self._all_gages_by_site_number.get(self._selected_site_number or "")
        river = (selected.river_name or "").strip() if selected else ""
        if not river:
            self._status.set("Select a gage with a recognized river name before exporting a river map.")
            return
        river_gages = [
            gage for gage in self._all_gages_by_site_number.values()
            if (gage.river_name or "").strip().casefold() == river.casefold()
        ]
        if not river_gages:
            self._status.set(f"No gage locations were found for {river}.")
            return
        path = filedialog.asksaveasfilename(
            title="Save river gage map",
            defaultextension=".png",
            initialfile=f"{river.casefold().replace(' ', '-')}-gages.png",
            filetypes=(("PNG image", "*.png"),),
        )
        if not path:
            return

        figure = Figure(figsize=(9, 7), dpi=120, constrained_layout=True)
        axes = figure.add_subplot(111)
        for positions in self._boundary_positions:
            axes.plot(
                [longitude for latitude, longitude in positions],
                [latitude for latitude, longitude in positions],
                color="#527b52", linewidth=1.1, label="HUC 1601 boundary",
            )
        for gage in river_gages:
            circle, _outline = self._marker_colors.get(
                gage.site_number, ("#888888", "#555555")
            )
            axes.scatter(
                gage.longitude, gage.latitude,
                color=circle,
                marker="*" if gage.site_number in self._favorites else "o",
                s=90 if gage.site_number in self._favorites else 46,
                edgecolors="#333333", linewidths=0.6, zorder=3,
            )
            axes.annotate(
                gage.site_number, (gage.longitude, gage.latitude),
                xytext=(4, 4), textcoords="offset points", fontsize=7,
            )
        axes.set_title(f"{river} gages — Bear River basin")
        axes.set_xlabel("Longitude")
        axes.set_ylabel("Latitude")
        axes.grid(True, alpha=0.25)
        axes.set_aspect("equal", adjustable="datalim")
        axes.text(
            0.01, 0.01,
            "Gage locations: USGS Water Data; basin boundary: USGS WBD",
            transform=axes.transAxes, fontsize=7,
        )
        try:
            figure.savefig(path, dpi=180, bbox_inches="tight")
        except (OSError, ValueError) as error:
            self._status.set(f"Could not export river map: {error}")
            return
        finally:
            figure.clear()
        self._status.set(f"{river} gage map saved to {path}")

    def _render_selected_hydrographs(self) -> None:
        site = self._selected_site_number
        if site and site in self._daily_cache and site in self._gages_by_site_number:
            self._render_daily_history(self._gages_by_site_number[site], self._daily_cache[site])

    def _load_daily_history(self, site_number: str) -> None:
        try:
            daily_means = self._data_service.load_daily_means(site_number, "P5Y")
        except Exception as error:
            logging.exception(
                "Failed to load USGS daily mean discharge for site %s",
                site_number,
            )
            self._events.put(("daily_error", (site_number, str(error))))
        else:
            self._events.put(("daily_success", (site_number, daily_means)))

    def _queue_daily_history(self, site_number: str, priority: bool = False) -> None:
        if site_number in self._daily_cache:
            return
        if site_number in self._daily_requests:
            if priority and site_number not in self._history_active:
                try:
                    self._history_pending.remove(site_number)
                except ValueError:
                    return
                self._history_pending.appendleft(site_number)
        else:
            self._daily_requests.add(site_number)
            if priority:
                self._history_pending.appendleft(site_number)
            else:
                self._history_pending.append(site_number)
        self._start_daily_history_requests()

    def _start_daily_history_requests(self) -> None:
        while self._history_pending and len(self._history_active) < 2 and not self._closing:
            site_number = self._history_pending.popleft()
            self._history_active.add(site_number)
            threading.Thread(
                target=self._load_daily_history,
                args=(site_number,),
                name=f"usgs-daily-{site_number}",
                daemon=True,
            ).start()

    def _apply_daily_history(
        self, site_number: str, daily_means: tuple[DailyMean, ...]
    ) -> None:
        self._daily_requests.discard(site_number)
        self._history_active.discard(site_number)
        self._daily_cache[site_number] = daily_means
        gage = self._all_gages_by_site_number.get(site_number)
        if gage is not None:
            self._update_median_display(
                gage, daily_means, update_detail=(site_number == self._selected_site_number)
            )
        if site_number == self._selected_site_number:
            gage = self._gages_by_site_number.get(site_number)
            if gage is not None:
                self._render_daily_history(gage, daily_means)
        elif site_number == self._comparison_site_number:
            self._render_selected_hydrographs()
        self._start_daily_history_requests()

    def _show_daily_history_error(self, site_number: str, message: str) -> None:
        self._daily_requests.discard(site_number)
        self._history_active.discard(site_number)
        self._start_daily_history_requests()
        if site_number != self._selected_site_number:
            return
        self._chart_status.set(f"Could not load daily mean history: {message}")
        self._draw_chart_message("Daily mean history is unavailable.")

    def _render_daily_history(
        self, gage: GageReading, daily_means: tuple[DailyMean, ...]
    ) -> None:
        self._axes.clear()
        chart_start = date.today() - timedelta(days=365)
        daily_means = tuple(record for record in daily_means if record.observed_on >= chart_start)
        if not daily_means:
            self._chart_status.set(
                "No valid daily mean discharge observations were returned "
                "for the past year."
            )
            self._axes.text(
                0.5,
                0.5,
                "No daily mean data available",
                ha="center",
                va="center",
                transform=self._axes.transAxes,
            )
            self._chart.draw_idle()
            return

        values_by_date = {
            record.observed_on: record.value for record in daily_means
        }
        first_date = daily_means[0].observed_on
        last_date = daily_means[-1].observed_on
        dates = [
            first_date + timedelta(days=offset)
            for offset in range((last_date - first_date).days + 1)
        ]
        values = [values_by_date.get(day, math.nan) for day in dates]
        unit = daily_means[0].unit
        if unit == "unit unavailable":
            unit = gage.unit

        self._axes.plot(dates, values, color="#2878b5", linewidth=1.5,
                        label=f"Selected: {gage.name} ({gage.site_number})")
        comparison_id = self._comparison_site_number
        comparison_gage = self._all_gages_by_site_number.get(comparison_id or "")
        comparison_records = self._daily_cache.get(comparison_id or "", ())
        if comparison_gage and comparison_id != gage.site_number:
            comparison_records = tuple(r for r in comparison_records if r.observed_on >= chart_start)
            compare_values = {r.observed_on: r.value for r in comparison_records}
            if comparison_records:
                compare_dates = [comparison_records[0].observed_on + timedelta(days=i)
                                 for i in range((comparison_records[-1].observed_on-comparison_records[0].observed_on).days + 1)]
                self._axes.plot(compare_dates, [compare_values.get(day, math.nan) for day in compare_dates],
                                color="#d47a00", linewidth=1.5,
                                label=f"Compare: {comparison_gage.name} ({comparison_gage.site_number})")
            else:
                self._chart_status.set(f"Waiting for history for {comparison_gage.name} ({comparison_gage.site_number}).")
        provisional = [
            record
            for record in daily_means
            if record.approval_status.casefold() == "provisional"
        ]
        qualified = [record for record in daily_means if record.qualifier]
        if provisional:
            self._axes.scatter(
                [record.observed_on for record in provisional],
                [record.value for record in provisional],
                color="#d47a00",
                s=15,
                label="Provisional",
                zorder=3,
            )
        if qualified:
            self._axes.scatter(
                [record.observed_on for record in qualified],
                [record.value for record in qualified],
                color="#7a5195",
                marker="x",
                s=18,
                label="Qualified",
                zorder=4,
            )
        self._axes.legend(loc="upper left", fontsize="small")

        locator = mdates.AutoDateLocator(minticks=3, maxticks=6)
        self._axes.xaxis.set_major_locator(locator)
        self._axes.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
        self._axes.set_title("Daily mean discharge - past year")
        self._axes.set_xlabel("Date")
        self._axes.set_ylabel(f"Discharge ({unit})")
        self._axes.grid(True, alpha=0.25)
        quality_summary = []
        if provisional:
            quality_summary.append(f"{len(provisional)} provisional")
        if qualified:
            quality_summary.append(f"{len(qualified)} qualified")
        quality_text = (
            f"; {', '.join(quality_summary)}" if quality_summary else ""
        )
        current_year_records = [record for record in daily_means if record.observed_on.year == date.today().year]
        expected_days = 366 if calendar.isleap(date.today().year) else 365
        missing_days = max(0, expected_days - len(current_year_records))
        annual_label = "Partial-year estimate" if missing_days else "Annual mean"
        annual_mean = (sum(record.value for record in current_year_records) / len(current_year_records)) if current_year_records else None
        annual_text = (f"; {annual_label} {date.today().year}: {annual_mean:.1f} {unit} from {len(current_year_records)} valid days, {missing_days} missing"
                       if annual_mean is not None else f"; no valid daily values for {date.today().year}")
        self._chart_status.set(
            f"{len(daily_means)} daily mean observations, "
            f"{first_date.isoformat()} through {last_date.isoformat()}"
            f"{quality_text}{annual_text}."
        )
        self._chart.draw_idle()

    def _draw_chart_message(self, message: str) -> None:
        self._axes.clear()
        self._axes.text(
            0.5,
            0.5,
            message,
            ha="center",
            va="center",
            transform=self._axes.transAxes,
        )
        self._chart.draw_idle()

    def _open_selected_gage_page(self, _event: Any = None) -> None:
        if self._selected_gage_url is None:
            return
        try:
            opened = webbrowser.open(self._selected_gage_url)
        except Exception:
            logging.exception("Could not open the USGS gage page")
            self._status.set("Could not open the USGS gage page.")
            return
        if not opened:
            self._status.set("Could not open the USGS gage page.")

    def _clear_gage_detail(self, message: str) -> None:
        self._selected_site_number = None
        self._selected_gage_url = None
        self._detail_name.set("Select a gage")
        self._detail_metadata.set("")
        self._detail_reading.set("")
        self._chart_status.set(message)
        self._draw_chart_message(message)
        self._update_marker_selection()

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


def _boundary_positions(geometry: Any) -> list[list[tuple[float, float]]]:
    simplified = shape(geometry).simplify(0.05, preserve_topology=True)
    return [
        [(latitude, longitude) for longitude, latitude in polygon.exterior.coords]
        for polygon in _polygons(simplified)
    ]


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
