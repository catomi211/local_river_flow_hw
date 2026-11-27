### Bear River Gage Explorer

## Purpose
Create a Python desktop application for students that displays USGS stream gages in the Bear River basin, identified as Hydrologic Unit 1601. Use Tkinter/ttk for the desktop interface and a native Tkinter-compatible interactive map control; the application must not require a web browser.

The app should provide a basin-scale map and gage-level information using live USGS data. Users should be able to:
- Explore gage locations within or associated with the Bear River basin.
- View gage metadata, the most recent discharge reading, and daily flow for the past year.
- Distinguish among gages with the following meanings:
  - **Active gages:** USGS gages that are currently operating or designated active.
  - **Recently reporting gages:** Active gages with a valid flow reading within the app's recent-reading time window.
  - **Historical gages:** Gages with archived flow data that are no longer active or do not have a recent flow reading.
- Interpret current flow by comparing it with the median flow for the same calendar date.
- Compare the hydrographs of two gages on the same river.

## Desktop platform and packaging
- Run as a local Python desktop application. Use Tkinter/ttk for application windows, controls, status messages, and detail panels; use a native Tkinter-compatible map control for map interaction.
- Require Python 3.11 or later and target Windows initially. Use `tkintermapview` for the native map control, Shapely to simplify and draw the HUC boundary, and Matplotlib's TkAgg backend for hydrographs; declare third-party packages in `requirements.txt`.
- Launch the application from the project directory with `python app.py`.
- Specify the distribution format before implementation. The map control must be compatible with the supported platforms.
- Store persistent application data in a per-user application data directory, not in the project directory or the current working directory.
- Open USGS gage links in the operating system's default web browser.

## Inputs
- The app retrieves the following data from current USGS public data services when the application starts or when the user requests refreshed data:
  - The Bear River basin boundary for Hydrologic Unit 1601 from the USGS Watershed Boundary Dataset service.
  - The USGS stream-gage inventory from the current USGS Water Data OGC API, including site name, site number, latitude, longitude, drainage area, site type, timezone, and HUC. Filter to USGS stream locations whose HUC begins with `1601`.
  - The latest continuous discharge value and timestamp (parameter code `00060`) for each matching gage, from the current USGS Water Data OGC API.
  - A full year of historical daily mean discharge (USGS parameter code `00060`, statistic code `00003`) for a selected gage from the current USGS Water Data OGC API `daily` collection.
  - No more than one year of historical daily discharge per selected gage. Do not request older daily history to calculate date medians.
- Use the USGS Water Data OGC API v1 `monitoring-locations` and `latest-continuous` collections and the USGS Fabric 2025 WBD HUC04 collection for boundary `1601`. Do not use the retired `waterservices.usgs.gov` endpoints.
- Route USGS Water Data API requests through a shared request queue. Limit the app to no more than two simultaneous requests and space request starts by at least 350 milliseconds.
- When USGS returns HTTP 429 (rate limited) or 503 (temporarily unavailable), honor `Retry-After` when provided; otherwise use exponential backoff. Retry up to four times after the initial attempt, with no more than 60 seconds of automatic retry waiting per request. If the server's requested wait exceeds that budget or retries are exhausted, stop and show an explicit error instead of treating the data as missing.
- Read an optional USGS API key from the `USGS_API_KEY` environment variable and send it in the `X-Api-Key` request header. Never hard-code, log, or commit the key. If no key is configured, make normal requests and show explicit rate-limit errors if the service rejects them.
- Cache each gage's one-year daily series in memory for the lifetime of the running application. Persist any calculable date medians in a local SQLite database in the per-user application data directory for up to seven days, and reuse replay values for the same gage and date while the application is running. Expired cache entries must not be used. Do not make additional history requests to fill gaps in the one-year record.
- If the local cache cannot be read, report the cache issue and rebuild it from live USGS data; do not present invalid cached values as current.
- Persist favorite gage IDs in the same local database so favorites remain after the application closes and reopens. Keep this data on the user's computer; do not require an account or cloud synchronization.
- Run network requests and retry waits outside Tkinter's main event loop. Keep the interface responsive while requests are pending, and apply results and status changes on the Tkinter UI thread. Do not access Tkinter widgets from worker threads.
- Debounce runoff-slider changes so rapid movement does not launch a request for every intermediate date. Ignore results from earlier selected dates after the user has selected a newer date, including results that complete after the application begins closing.
- Gage and boundary data must come from live USGS sources; do not use a previously downloaded, manually maintained gage list or the retired waterservices.usgs.gov service.
- Filter the downloaded gages to those within or associated with the Bear River basin and Hydrologic Unit 1601.
- Include only gages that report discharge. Gages that report only other measurements or lack discharge data should not appear as streamflow markers.
- Consider a gage recently reporting when it has a numeric discharge observation from the preceding 168 hours (seven days), measured against the current UTC time. Exclude missing or non-numeric observations and observations with future timestamps. Include numeric provisional observations and numeric observations with qualifiers, including zero values, but visibly label their approval status and qualifiers.
- Preserve the USGS timestamp and timezone in each flow reading and display it with the gage's USGS page link.
- A user can select:
  - A gage to inspect its metadata and most recent flow.
  - A year or date range for historical daily flow, when such controls are included.
  - A second gage on the same river for hydrograph comparison.
- The app should handle unavailable data, service failures, missing coordinates, missing drainage area, and gages without sufficient historical records without showing misleading readings or map markers.
- Show loading, success, and error status in the application window. A network failure must remain distinguishable from a gage with missing or insufficient data.
- During a refresh, keep the last successfully loaded map, markers, gage details, and hydrographs visible until replacement data successfully loads. Show that a refresh is in progress without clearing the existing display. If a refresh partially or fully fails, retain the previous data, identify it as stale with its last successful reading/update time, and show the refresh error; never present failed requests as missing gages or as fresh data. On the first load, when no prior data exists, show the normal loading or error state.

## Calculations
- Use USGS discharge values with units of cubic feet per second (cfs or ft³/s).
- For each gage, calculate the median daily mean discharge for the calendar date of interest:
  - Collect all valid daily mean discharge observations for that gage on the same month and day across the available historical record.
  - Sort the observations from lowest to highest.
  - If the record contains an odd number of observations, use the middle value.
  - If it contains an even number, calculate the arithmetic mean of the two middle values.
  - Record the number of observations used and the historical period covered.
- Compare today's most recent discharge with the corresponding date median:
  - **Well below normal:** current discharge is below 75% of the date median.
  - **Normal:** current discharge is at least 75% and no more than 125% of the date median.
  - **Well above normal:** current discharge is above 125% of the date median.
- Do not calculate or display a date median when there are fewer than 10 valid historical observations for the same month and day or when required USGS observations are missing. With the one-year history limit, show classifications as unavailable when the record does not meet this minimum; do not fetch older data to create a classification.
- Exclude missing, flagged, and invalid daily mean discharge values from median calculations. Retain and clearly identify provisional USGS values separately if they are included.
- Round displayed discharge and median values to one decimal place in cfs. Retain more precision internally for calculations and comparisons.
- For a selected gage and one complete year, calculate the mean annual daily discharge as the arithmetic mean of all valid daily mean discharge values within that year: mean annual discharge = sum of valid daily mean discharges / number of valid daily observations`
- If the year is incomplete or has missing observations, display it as a partial-year estimate and report the number of valid observations and missing days.
- Convert no units manually for display; use the unit reported by USGS. Confirm and retain cfs if USGS supplies discharge in cubic feet per second.
- Recalculate date medians and condition categories only after adding or refreshing historical discharge data.

## Outputs
- An interactive map in the main application window showing the Bear River basin boundary for Hydrologic Unit 1601. The native map control must support pan and zoom and provide attribution for any map tiles or map data it displays.
- Stream-gage markers for gages in the basin that report discharge.
- A table of recently reporting gages showing name, site number, discharge value and unit, observation timestamp, approval status, and qualifiers.
- A gage detail panel in the application window showing:
  - Gage name and USGS site number
  - Drainage area
  - Most recent discharge in cfs
  - Date and time of the reading
  - Link to the gage's USGS page
  - A hydrograph of daily mean discharge for the past year, rendered with a plotting component compatible with Tkinter
- Controls for refreshing gage data, showing historical gages, replaying spring runoff dates, returning to live flow, marking a gage as a favorite, and selecting a second gage for comparison.

## Look and feel
- Use a clean, student-friendly, resizable desktop window with the Bear River basin boundary clearly visible.
- Place one colored marker at each USGS gage location that reports discharge.
- Color markers to show whether the flow for the date currently displayed is well below normal, normal, or well above normal. In live mode, use the latest flow and its corresponding date median; in replay mode, use the selected date and its corresponding date median. Use red for low, green for normal, and blue for above normal.
- Include a simple legend explaining the marker colors.
- By default, show only recently reporting gages and provide an option to display historical gages.
- Make selected gages visually distinct from unselected gages.
- Show the gage name, most recent discharge, reading date and time, and a link to the USGS gage page in a clear detail panel.
- Keep the map, detail panel, controls, and hydrographs usable when the desktop window is resized and at common display scaling settings. Support keyboard navigation and provide clear labels for controls and status messages.

## Additional feature requirements
- Toggle between recently reporting and historical gages.
- Compare each gage's flow for the date currently displayed with its median flow for that calendar date, using the well below normal, normal, and well above normal categories.
- Use a slider to replay flow conditions across a spring runoff season and update the map as the selected date changes.
- Select two gages on the same river to compare their hydrographs and observe how a flow event moves downstream.
- Keep each selected gage visible and labeled when comparing hydrographs.

- My feature: Allow users to mark a selected gage with a star for personalization.
  - The star option is available from the selected gage's detail panel.
  - Starred gages remain visually distinct after changing the map display mode or refreshing gage data.
  - Favorites are stored locally so they remain after the application closes and reopens.
  - Clicking the star option again removes the gage from the personalized view.

## Build stages
1. **Project and map foundation**
   - Set up the Python desktop application with a Tkinter/ttk interface and native Tkinter-compatible map control.
   - Display the Hydrologic Unit 1601 basin boundary.
   - Create loading and error states.
   - Install dependencies with `python -m pip install -r requirements.txt` and launch the app from the project directory with `python app.py`.

2. **Live USGS data integration**
   - Retrieve gage locations and discharge readings from current USGS public data services.
   - Query USGS Water Data OGC API v1 monitoring locations and latest continuous discharge; retrieve HUC 1601 boundary geometry from the USGS Fabric WBD service.
   - Apply the seven-day recent-reading cutoff and display provisional/qualified readings with their labels.
   - Read an optional API key from `USGS_API_KEY` without exposing it in the UI or logs.
   - Queue and throttle Water Data requests outside the Tkinter event loop; honor rate-limit retry instructions and show a clear error when bounded retries are exhausted.
   - Apply completed request results to the interface on the Tkinter UI thread.
   - Filter gages to the Bear River basin.
   - Exclude gages without discharge data or valid coordinates.
   - Display recently reporting gages and reading timestamps.

3. **Gage detail view**
   - Make map markers and gage-table rows selectable and show the selected gage's details.
   - Display gage name, site number, drainage area, most recent discharge, timestamp, and USGS link.
   - Retrieve the selected gage's past-year daily mean discharge from the `daily` collection using parameter `00060`, statistic `00003`, and the `P1Y` time interval.
   - Add a one-year daily mean discharge hydrograph using Matplotlib's TkAgg backend, showing gaps for missing daily values and identifying provisional or qualified observations.
   - Run history requests outside Tkinter's event loop and ignore results for a gage that is no longer selected.

4. **Median-flow classifications**
   - Use only the selected gage's one-year daily discharge history; do not fetch a multi-decade record.
   - Reuse one historical-series request per gage while the application is running and cache computed date medians locally for up to seven days.
   - Calculate median flow by calendar date.
   - When the one-year record has fewer than 10 observations for a month/day, show an unavailable classification with the observation count.
   - Apply the below-normal, normal, and above-normal categories.
   - Add the marker legend and missing-data handling.

5. **Historical and runoff features**
   - Add the recently reporting/historical gage toggle.
   - Add the spring runoff date slider.
   - Update map conditions for the selected date.
   - Add a "Use live flow" control to exit replay mode and return to current readings.
   - Add the star toggle from the gage detail panel and persist starred gage IDs locally.

6. **Gage comparison**
   - Allow selection of two gages on the same river.
   - Compare their hydrographs.
   - Identify each selected gage clearly.

7. **Validation and refinement**
   - Verify the live gage spot checks.
   - Compare annual mean results between USGS data, Excel, and the app.
   - Test missing, stale, provisional, and unavailable data.
   - Test interface responsiveness during slow requests and retries, stale-result handling during runoff replay, and cache/favorite persistence across application restarts.
   - Test that displayed data remains visible during refresh and is clearly marked stale if replacement data cannot be loaded.
   - Test window resizing, display scaling, supported operating systems, and the documented distribution format.

## Validation
The following are live USGS spot checks. Values may change as gages report new observations, so record the observation date and time and compare against a matching USGS snapshot.

- **Bear River at Pescadero, ID**
  - USGS site number: [10068500]
  - Parameter: Discharge
  - Unit: cfs
  - Observation date and time: Nov 27, 2026
  - Most recent discharge: 55.2
  - USGS gage page: [https://waterdata.usgs.gov/monitoring-location/USGS-10068500/#period=P7D&dataTypeId=continuous-00060-0&showMedian=true&showFieldMeasurements=true]

- **Bear River At Border, WY**
  - USGS site number: [10039500]
  - Parameter: Discharge
  - Unit: cfs
  - Observation date and time: Nov 27,2026
  - Most recent discharge: 0 (Ice affected)
  - USGS gage page: [https://waterdata.usgs.gov/monitoring-location/USGS-10039500/#period=P7D&dataTypeId=continuous-00060-0&showMedian=true&showFieldMeasurements=true]

- **COM F Logan R AB ST D And Cache HL Can NR Logan, UT**
  - USGS site number: [10109001]
  - Parameter: Discharge
  - Unit: cfs
  - Observation date and time: Nov 27, 2026
  - Most recent discharge: 84.7
  - USGS gage page: [https://waterdata.usgs.gov/monitoring-location/USGS-10109001/#period=P7D&dataTypeId=continuous-00060-0&showMedian=true&showFieldMeasurements=true]

## Final Validation
- Download a complete year of daily mean discharge for one gage using USGS parameter 00060.
- Record the gage name, USGS site number, calendar year, and USGS data source.
- Compute the mean annual flow in Excel using only valid daily observations.
- Compare the Excel mean with the mean flow shown by the app.
- Record the Excel mean, app mean, difference, and agreed comparison tolerance.
- Report any missing observations or partial-year data; do not treat incomplete data as a complete-year result.

## Out of scope
- The retired waterservices.usgs.gov service will not be used.
- Gages outside Hydrologic Unit 1601 or the Bear River basin are not part of the primary map view.
- Gages that do not report discharge will not be shown as streamflow markers.
- Flood forecasts, flood warnings, alerts, and emergency-response decisions are not included.
- Weather forecasts, groundwater measurements, water quality measurements, and reservoir operations are not primary features.
- User accounts, saved dashboards, data uploads, and custom data sources are not included.
- The app will not replace authoritative USGS information or provide an official hydrologic forecast or warning.

