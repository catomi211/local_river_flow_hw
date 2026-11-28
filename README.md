# Bear River Gage Explorer

A Python desktop app for exploring USGS stream gages in the Bear River basin (HUC 1601). It uses Tkinter for the interface, a native Tkinter map, and Matplotlib for hydrographs. It retrieves gage and flow data from USGS when it starts and when you refresh.

## Requirements

- Python 3.11 or later; Windows is the initial target.
- An internet connection for USGS data and map tiles.

## Install and launch

Open PowerShell or a terminal in the project folder, then run:

```powershell
python -m pip install -r requirements.txt
python app.py
```

The app reads an optional USGS API key from the `USGS_API_KEY` environment variable. It works without a key when USGS permits unauthenticated requests.

## Main features

- **Map and gage list:** View the HUC 1601 basin, gage locations, and recently reporting gages. Use **Show historical gages** to include older numeric readings. Select a marker or table row to open its details.
- **Gage details:** See the latest discharge, observation time, approval/quality information, drainage area when reported, and a link to the USGS gage page. Missing drainage area is omitted.
- **Hydrograph:** The app retrieves up to five years of daily mean discharge for the selected gage, while the chart displays the most recent year. Missing daily values appear as gaps.
- **Flow categories:** Markers show flow relative to the date median: red for well below normal, green for normal, blue for well above normal, and gray when a category is unavailable. Colors are applied from valid cached medians immediately and update as background history loads.
- **Runoff replay:** Move the spring runoff date slider to view available historical daily flow for that date. Choose **Use live flow** to return to the latest reading.
- **Favorites:** Use the star button in gage details. Favorites are saved locally and shown with a star inside their map locator.
- **Gage comparison:** Select a second gage with the same inferred river name to compare hydrographs. The comparison graph can be saved as a PNG.
- **River map export:** Save a PNG map of the selected gage's river locations, the HUC 1601 boundary, site numbers, flow colors, and favorite stars.
- **Refresh:** Choose **Refresh gages** to request updated USGS data. Previously loaded results remain visible while refresh is underway.

## Calculations

- Discharge values use the unit provided by USGS (normally cubic feet per second, cfs). Displayed flow and median values are rounded to one decimal place; calculations use the underlying values.
- For a date median, the app gathers valid daily mean observations from the five-year history for the same month and day, sorts them, and takes the middle value. For an even count, it averages the two middle values. At least three valid observations are required; otherwise, the median and category are unavailable.
- The current or replayed discharge is compared with its date median. Below 75% is **Well below normal**; from 75% through 125%, inclusive, is **Normal**; above 125% is **Well above normal**. A zero or unavailable median cannot be classified.
- The current calendar year's mean daily discharge is the arithmetic mean of its valid daily observations. If the year is incomplete, the app labels the result a partial-year estimate and reports the valid and missing day counts.

## Data, caching, and rate limits

USGS requests and retry waits run in background workers so the Tkinter event loop can continue responding. Water Data requests are queued and throttled. For HTTP 429 or 503 responses, the app honors `Retry-After` when provided and otherwise uses exponential backoff, with bounded retries. If the retry budget is exhausted, the app reports an error instead of presenting failed data as missing.

Favorites and date medians are stored in a SQLite database in the user's local application-data directory. Date median cache entries expire after seven days. Gage-history data is cached in memory while the app is running.
