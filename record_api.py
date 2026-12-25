import json
import os
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()
API_KEY = os.getenv("HOTEL_API_KEY", "").strip()
BASE_URL = os.getenv("HOTEL_API_BASE_URL", "").strip().rstrip("/")
HEADERS = {"Authorization": f"Bearer {API_KEY}"}
OUTPUT = Path("samples") / "recording.json"
RUN_SECONDS = 8 * 60


def get(path):
    """Read one address. Returns the JSON data, or None if it failed."""
    time.sleep(0.3)  # stay under 5 requests per second
    try:
        response = requests.get(BASE_URL + path, headers=HEADERS, timeout=10)
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        print("Request failed:", path, error)
        return None
    if response.status_code != 200:
        print("Status", response.status_code, path, data)
        return None
    return data


def main():
    OUTPUT.parent.mkdir(exist_ok=True)
    record = {"rooms": get("/rooms"), "booking_pages": [], "events": [], "clock": []}

    first = get("/bookings")
    if first:
        record["booking_pages"].append(first)
        # "?page=" is a guess, so we check which page really comes back
        for number in range(2, first.get("pages", 1) + 1):
            data = get(f"/bookings?page={number}")
            if data:
                print("Asked for page", number, "and got page", data.get("page"))
                record["booking_pages"].append(data)

    after = 0
    start = time.time()
    try:
        while time.time() - start < RUN_SECONDS:
            data = get(f"/events?after={after}")
            if data:
                new = data["events"]
                record["events"].extend(new)
                after = data["next"]
                record["clock"].append(
                    {"seconds": round(time.time() - start), "hotel_time": data["hotel_time"]}
                )
                print(data["hotel_time"], "new:", len(new), "total:", len(record["events"]))
                OUTPUT.write_text(json.dumps(record, indent=2), encoding="utf-8")
                if len(new) == 50:
                    continue  # there may be more waiting

            status = get("/status")
            if status and status.get("finished"):
                print("The hotel day has finished.")
                break
            time.sleep(3)
    except KeyboardInterrupt:
        print("Stopped by you.")

    OUTPUT.write_text(json.dumps(record, indent=2), encoding="utf-8")
    print("Saved to", OUTPUT)


if __name__ == "__main__":
    main()