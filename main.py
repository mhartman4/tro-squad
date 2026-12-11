from flask import Flask, send_from_directory
import random
import requests
import os
import json
import hashlib
import time
import threading
from google.transit import gtfs_realtime_pb2
from dotenv import load_dotenv
load_dotenv()

app = Flask(__name__)

wmata_api_key = os.getenv('WMATA_API_KEY')

# Path for our main Svelte page
@app.route("/")
def base():
    return send_from_directory('client/public', 'index.html')

# Fingerprint of the built front end. The page checks it when it comes back to
# the foreground: an iPhone home-screen app resumes without reloading, so
# without this it keeps showing whatever version it last loaded.
FRONTEND_FILES = ["index.html", "bundle.js", "bundle.css", "global.css"]

@app.route("/version")
def version():
    h = hashlib.sha256()
    for name in FRONTEND_FILES:
        with open(os.path.join("client/public", name), "rb") as f:
            h.update(f.read())
    return {"version": h.hexdigest()[:16]}, 200, {"Cache-Control": "no-store"}

# Path for all the static files (compiled JS/CSS, etc.)
@app.route("/<path:path>")
def home(path):
    return send_from_directory('client/public', path)

@app.route("/train_predictions")
def train_predictions():
    all_predictions = json.loads(requests.get("https://api.wmata.com/StationPrediction.svc/json/GetPrediction/All", headers={"Cache-Control": "no-cache", 'api_key': wmata_api_key}).text)
    return json.dumps(all_predictions["Trains"])

@app.route("/stations")
def stations():
    response = json.loads(requests.get("https://api.wmata.com/Rail.svc/json/jStations", headers={"Cache-Control": "no-cache", 'api_key': wmata_api_key}).text)
    stations = []
    
    ## WMATA treats intersection stations as two different ones, let's merge them and add an array of lines
    for station in response["Stations"]:
        station["Lines"] = [station["LineCode1"],station["LineCode2"],station["LineCode3"],station["LineCode4"]]
        station["Lines"] = [line for line in station["Lines"] if line != None]
    for station in response["Stations"]:
        matches = [match for match in response["Stations"] if station["StationTogether1"] == match["Code"]]
        for match in matches:
            for line in match["Lines"]:
                station["Lines"].append(line)
            response["Stations"].remove(match)
    return response["Stations"]


@app.route("/bus_stops")
def bus_stops():
    response = json.loads(requests.get("http://api.wmata.com/Bus.svc/json/jStops", headers={"Cache-Control": "no-cache", 'api_key': wmata_api_key}).text)
    return response["Stops"]

@app.route("/incidents")
def incidents():
    response = json.loads(requests.get("https://api.wmata.com/Incidents.svc/json/Incidents", headers={"Cache-Control": "no-cache", 'api_key': wmata_api_key}).text)
    incidents = response["Incidents"]
    # Filter out incidents with "escalator replacement" in description
    filtered_incidents = [
        incident for incident in incidents
        if incident.get("Description") and "escalator replacement" not in incident.get("Description", "").lower()
    ]
    return filtered_incidents

# Bus predictions come from WMATA's GTFS-realtime TripUpdates feed (the old
# NextBusService jPredictions endpoint started returning 500s for every stop).
# The feed covers the whole system, so fetch it once and cache it briefly
# instead of making one request per stop.
BUS_FEED_TTL = 20  # seconds
_bus_feed_cache = {"fetched_at": 0, "by_stop": None}
_bus_feed_lock = threading.Lock()

def _wmata_get(url):
    r = requests.get(url, headers={"Cache-Control": "no-cache", "api_key": wmata_api_key}, timeout=15)
    r.raise_for_status()
    return r

def _load_bus_arrivals():
    """Return {stop_id: [(arrival_epoch, route_id, direction_text), ...]}."""
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(_wmata_get("https://api.wmata.com/gtfs/bus-gtfsrt-tripupdates.pb").content)

    # TripUpdates have no destination text; bus positions do, keyed by vehicle.
    headsigns = {}
    try:
        for bus in _wmata_get("https://api.wmata.com/Bus.svc/json/jBusPositions").json()["BusPositions"]:
            parts = [p for p in (bus.get("DirectionText"), bus.get("TripHeadsign")) if p]
            headsigns[bus["VehicleID"]] = " to ".join(p.title() for p in parts)
    except (requests.RequestException, ValueError, KeyError) as e:
        print(f"bus positions unavailable, predictions will lack destinations: {e}")

    by_stop = {}
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        tu = entity.trip_update
        direction = headsigns.get(tu.vehicle.id, "")
        for stu in tu.stop_time_update:
            when = stu.arrival.time or stu.departure.time
            if when:
                by_stop.setdefault(stu.stop_id, []).append((when, tu.trip.route_id, direction))
    return by_stop

def _bus_arrivals():
    with _bus_feed_lock:
        if _bus_feed_cache["by_stop"] is None or time.time() - _bus_feed_cache["fetched_at"] > BUS_FEED_TTL:
            _bus_feed_cache["by_stop"] = _load_bus_arrivals()
            _bus_feed_cache["fetched_at"] = time.time()
        return _bus_feed_cache["by_stop"]

@app.route("/bus_predictions/<stops>")
def bus_predictions(stops):
    stop_ids = json.loads(stops)
    try:
        by_stop = _bus_arrivals()
    except Exception as e:
        # Return None per stop so the board says "unavailable" instead of spinning.
        print(f"bus predictions feed failed: {e}")
        return {stop: None for stop in stop_ids}

    now = time.time()
    predictions = {}
    for stop in stop_ids:
        upcoming = sorted(a for a in by_stop.get(str(stop), []) if a[0] >= now - 30)
        predictions[stop] = [
            {"RouteID": route, "DirectionText": direction, "Minutes": max(0, round((when - now) / 60))}
            for when, route, direction in upcoming[:8]
        ]
    return predictions

if __name__ == "__main__":
    app.run(debug=True, port=1976)