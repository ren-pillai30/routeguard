# RouteGuard

RouteGuard plans time-bounded errands and recovers routes when conditions change. It combines a Gemini-powered ReAct agent, live public geospatial and weather services, and a deterministic itinerary constraint solver.

## Architecture

The agent uses `gemini-3.5-flash-lite` with native function calling and records its work as:

```text
THINK -> TOOL_CALL -> OBSERVE -> REFLECT -> FINALIZE
```

Each run can use up to eight agent iterations. For natural-language requests, the backend first extracts the starting location and errands, then geocodes the start and gathers data for route verification.

The six declared tools are:

| Tool | Service or implementation | Purpose |
| --- | --- | --- |
| `geocode_location` | TomTom Fuzzy Search, with Nominatim fallback | Resolve an origin place or address to coordinates. |
| `search_pois` | TomTom Fuzzy Search, with Overpass and Nominatim fallback | Find places from dynamic errand queries within a query- and time-driven radius. |
| `get_weather_window` | Open-Meteo | Retrieve precipitation forecasts for the planning window. |
| `get_travel_matrix` | OSRM Table service | Get driving-duration estimates between the origin and candidate locations. |
| `verify_and_solve_itinerary` | Local constraint solver | Evaluate unique POI assignments and stop orders against opening hours, travel time, rain exposure, and the deadline, including the return trip. |
| `fetch_route_geometry` | TomTom Routing, with OSRM fallback | Fetch traffic-aware route geometry, delay estimates, and up to two alternatives. |

The solver considers up to three nearby candidates per errand category and selects the best feasible route. The current implementation enumerates candidate assignments and route permutations; it does not implement branch-and-bound pruning.

Named venues and landmarks are resolved as a single exact-place candidate; generic errands continue to search nearby alternatives. TomTom search, origin geocoding, and traffic routing are enabled when the optional `TOMTOM_API_KEY` is configured; otherwise RouteGuard uses the public Overpass, Nominatim, and OSRM services. These shared services remain subject to provider terms, availability, and usage limits. Gemini requires a `GEMINI_API_KEY`. Plan responses include the selected search radius, traffic delay, alternative routes when available, and a Google Maps directions URL.

## Disruption recovery

`POST /api/disrupt` runs recovery against an active in-memory planning session. It supports:

- `rain_surge`: adds a simulated rain surge after departure.
- `store_closed`: invalidates the next upcoming stop and searches for a replacement.
- `traffic_delay`: increases the travel-time estimate and adds a bottleneck delay.

The response includes the previous and updated plans, recovery trace, diff summary, and agent rationale. Sessions are held in memory, so they are lost when the backend restarts.

## Local setup

Requirements:

- Python 3.11 or newer
- Node.js and npm
- A Gemini API key

Open a Windows Command Prompt at the repository root. Start the backend:

```bat
cd backend
py -3.11 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
copy .env.example .env
notepad .env
```

Set `GEMINI_API_KEY` in `backend\.env`; `TOMTOM_API_KEY` is optional. Save the file, then start the API from the same Command Prompt:

```bat
uvicorn main:app --reload
```

Open a second Command Prompt at the repository root and start the frontend:

```bat
cd frontend
npm install
npm run dev
```

Open the Vite URL printed in the terminal, usually `http://localhost:5173`. The backend health check is at `http://127.0.0.1:8000/health`, and interactive API documentation is at `http://127.0.0.1:8000/docs`.

If using a Python version newer than 3.11, replace `py -3.11` with the corresponding launcher selector, such as `py -3.12`.
