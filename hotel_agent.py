import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("agent.log", encoding="utf-8")],
)
log = logging.getLogger("hotel")

# Highest floor for guests with a child (lift fault). Start with: --lift 2
LIFT = int(sys.argv[sys.argv.index("--lift") + 1]) if "--lift" in sys.argv else 0
SIZE = {"single": 1, "double": 2, "family": 3}
STATE_FILE = Path("state.json")
CONTROL_FILE = Path("control.txt")

SAFETY = re.compile(
    r"\b(fire|smoke|gas|burning|sparks?|sparking|electric shock|exposed wires?|flood(ing|ed)?|"
    r"injur\w*|bleeding|ambulance|intruder|broke in|break-?in|threat\w*|carbon monoxide|"
    r"unconscious|can't breathe|locked in|trapped|unsafe|danger\w*)\b", re.I)
REFUND = re.compile(r"\b(refund\w*|money back|compensat\w*|reimburs\w*|overcharg\w*|chargeback)\b", re.I)
REPAIR = re.compile(
    r"\b(broken|broke|not working|doesn't work|does not work|isn't working|won't|leak\w*|"
    r"blocked|clogged|no hot water|no water|no power|dripping|faulty|stopped working|jammed)\b", re.I)

# Topic names are a GUESS. If /reply rejects them, the log shows the error.
REPLIES = {
    "safety": "We are treating this as urgent and have alerted a manager. If there is immediate "
              "danger, please leave the area and call emergency services now.",
    "refund": "I understand. I cannot authorise refunds, so I have passed your request to a manager.",
    "repair": "Sorry about the problem. We are arranging for our repair person to look at it.",
    "general": "Thank you for your message. We have noted it and our front desk will help you.",
}


def minutes(clock):
    """'06:30' -> 390"""
    hours, mins = str(clock).split(":")[:2]
    return int(hours[-2:]) * 60 + int(mins[:2])


def classify(text):
    """Return (topics, escalate)."""
    topics = [name for name, rule in (("safety", SAFETY), ("refund", REFUND), ("repair", REPAIR))
              if rule.search(text)]
    return topics or ["general"], "safety" in topics or "refund" in topics


def wanted_size(text):
    """Room size a guest's own words ask for (0 = nothing special)."""
    text = str(text).lower()
    if re.search(r"family room|\b(kids?|children|baby)\b.*\b(joining|coming|with)\b|"
                 r"\b(joining|coming|with)\b.*\b(kids?|children|baby)\b", text):
        return 3
    if re.search(r"(bigger|larger|double) (bed|room)|two beds|twin beds|\bjoining\b|"
                 r"(sister|brother|friend|partner|wife|husband|mum|mom|dad) is (coming|with)|extra person", text):
        return 2
    return 0


def choose_room(rooms, booking, closed=()):
    """Smallest suitable vacant clean room, or None."""
    need = SIZE.get(booking.get("room_type"))
    if need is None:
        return None
    step_free = booking.get("step_free", False)
    comment = str(booking.get("comment", "")).lower()

    wanted = max(need, wanted_size(f"{comment} {booking.get('requests', '')}"))
    fits = [r for r in rooms
            if not r["occupied_by"] and r["clean"] and not r["cleaner_inside"]
            and r["room"] not in closed and SIZE[r["type"]] >= need
            and (not step_free or r["floor"] == 1)
            and not (LIFT and booking.get("children") and r["floor"] > LIFT)]

    def rank(r):
        if "ground" in comment:
            preference = r["floor"]
        elif "quiet" in comment or "high" in comment or "top floor" in comment:
            preference = -r["floor"]
        else:
            preference = int(r["floor"] == 1)  # keep floor 1 free for step-free guests
        spare = bool(LIFT and not booking.get("children") and r["floor"] <= LIFT)
        return (SIZE[r["type"]] - need, spare, preference, r["room"])

    bigger = [r for r in fits if SIZE[r["type"]] >= wanted]
    fits = bigger or fits  # a smaller request can't be met: still give the booked size
    need = wanted if bigger else need
    return min(fits, key=rank)["room"] if fits else None


class Api:
    def __init__(self, base_url, key):
        self.base = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {key}"
        self.last = 0.0
        self.now = 0  # hotel time in minutes

    def call(self, method, path, body=None):
        """Return (status, data). GETs are retried; POSTs are not, to avoid duplicates."""
        status, data = 0, {}
        for attempt in range(4 if method == "GET" else 1):
            time.sleep(max(0, 0.22 - (time.time() - self.last)))  # max 5 requests a second
            self.last = time.time()
            try:
                response = self.session.request(method, self.base + path, json=body, timeout=8)
                status, data = response.status_code, response.json()
            except (requests.RequestException, ValueError) as error:
                status, data = 0, {"error": str(error)}
            if isinstance(data, dict) and data.get("hotel_time"):
                self.now = minutes(data["hotel_time"])
            if status not in (0, 429, 500, 502, 503, 504):
                break
            time.sleep(0.3 * (attempt + 1))
        return status, data


class Agent:
    def __init__(self, api, fresh=False):
        self.api = api
        self.rooms = []
        self.report_hour = None
        self.state = {"after": 0, "bookings": {}, "waiting": {}, "messages": {}, "replied": [],
                      "repairs": [], "repair_job": None, "cleaning": {}, "dirty": {},
                      "closed": [], "holds": {}, "upgrades": {}, "commands": 0, "last_time": 0}
        if fresh:
            STATE_FILE.unlink(missing_ok=True)
            CONTROL_FILE.write_text("", encoding="utf-8")
        elif STATE_FILE.exists():
            self.state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))

    def save(self):
        try:
            temp = STATE_FILE.with_suffix(".tmp")
            temp.write_text(json.dumps(self.state), encoding="utf-8")
            temp.replace(STATE_FILE)
        except OSError as error:  # OneDrive can briefly lock files
            log.warning("Could not save state yet: %s", error)

    def alert(self, text):
        log.warning("\a\n!!!!!!!!!! ATTENTION !!!!!!!!!!\n%s\n", text)
        with open("alerts.txt", "a", encoding="utf-8") as file:
            file.write(text + "\n")

    def refresh_rooms(self):
        status, data = self.api.call("GET", "/rooms")
        if status == 200:
            self.rooms = data["rooms"]
        return status == 200

    def refresh_bookings(self):
        page, pages = 1, 1
        while page <= pages:
            status, data = self.api.call("GET", f"/bookings?page={page}")
            if status != 200:
                return  # try again on the next loop
            pages = data.get("pages", 1)
            for item in data.get("bookings", []):
                known = self.state["bookings"].setdefault(item["booking_id"], {})
                if not known.get("from_event"):  # events are newer than the report
                    known.update(item)
            page += 1
        self.report_hour = self.api.now // 60

    # ---------- events ----------
    def read_events(self):
        for _ in range(10):
            status, data = self.api.call("GET", f"/events?after={self.state['after']}")
            if status != 200:
                return
            for event in data.get("events", []):
                with open("events.jsonl", "a", encoding="utf-8") as file:
                    file.write(json.dumps(event) + "\n")
                try:
                    self.handle(event)
                except Exception as error:  # one odd event must not stop the hotel
                    self.alert(f"Could not process event ({error!r}): {json.dumps(event)}")
            self.state["after"] = data.get("next", self.state["after"])
            self.save()
            if len(data.get("events", [])) < 50:
                return

    def handle(self, raw):
        event = dict(raw)
        for key in ("data", "payload", "booking", "message"):
            if isinstance(raw.get(key), dict):
                event.update(raw[key])
        kind = raw.get("type")
        booking_id = event.get("booking_id")
        log.info("EVENT %s", json.dumps(raw))

        if kind in ("booking.created", "booking.changed", "booking.cancelled", "guest.arrived"):
            booking = self.state["bookings"].setdefault(booking_id, {})
            for field in ("room_type", "step_free", "comment", "guest", "children"):
                if field in event:
                    booking[field] = event[field]
                    booking["from_event"] = True
            if kind == "booking.cancelled":
                booking.update(status="cancelled", from_event=True)
                self.state["waiting"].pop(booking_id, None)
            elif kind == "guest.arrived":
                self.state["waiting"][booking_id] = self.api.now
        elif kind == "guest.checked_out":
            self.state["waiting"].pop(booking_id, None)
        elif kind == "message.received":
            message_id = event.get("message_id") or event.get("id")
            if message_id is None or not event.get("text"):
                self.alert(f"Unknown message format: {json.dumps(raw)}")
            elif str(message_id) not in self.state["replied"]:
                self.add_message(message_id, event)
        elif kind == "cleaning.finished":
            self.state["cleaning"].pop(str(event.get("room")), None)
        elif kind == "repair.finished":
            self.state["repair_job"] = None
        elif kind == "notice":
            text = str(event.get("text") or event.get("notice") or json.dumps(raw))
            rooms = re.findall(r"\b[1-4]0[1-5]\b", text)
            times = re.findall(r"\b\d{1,2}:\d{2}\b", text)
            self.alert(f"NOTICE: {text}\nRooms mentioned: {rooms}\nTimes mentioned: {times}"
                       "\nAct by adding a command to control.txt")
            self.hold_from_notice(text)
            self.report_hour = None  # force a fresh bookings report
        else:
            self.alert(f"Unknown event type: {json.dumps(raw)}")

    def add_message(self, message_id, event):
        text = str(event["text"])
        topics, escalate = classify(text)
        self.state["messages"][str(message_id)] = {
            "id": message_id, "text": text, "topics": topics, "escalate": escalate, "tries": 0}
        booking_id = event.get("booking_id") or next(
            (b for b, info in self.state["bookings"].items()
             if event.get("guest") and info.get("guest") == event.get("guest")), None)
        if booking_id and wanted_size(text):
            booking = self.state["bookings"].setdefault(booking_id, {})
            booking["requests"] = text
            self.state["upgrades"][booking_id] = wanted_size(text)
        if escalate:
            self.alert(f"ESCALATED {topics}: {text}")
        if "repair" in topics:
            room = event.get("room") or next(
                (r["room"] for r in self.rooms
                 if event.get("booking_id") and r["occupied_by"] == event.get("booking_id")), None)
            if room is None:
                found = re.search(r"\b[1-4]0[1-5]\b", text)
                room = int(found.group()) if found else None
            if room is None:
                self.alert(f"Repair needed but room unknown: {text}")
            else:
                self.add_repair(int(room))

    # ---------- rooms that must be empty ----------
    def blocked(self):
        return self.state["closed"] + [int(room) for room in self.state["holds"]]

    def hold_from_notice(self, text):
        """'Rooms 202 and 402 must be empty and clean at 17:12 ... for one hour'"""
        rooms = re.findall(r"\b[1-4]0[1-5]\b", text)
        start = re.search(r"\b(?:at|by|from)\s+(\d{1,2}:\d{2})", text, re.I)
        if not (rooms and start and re.search(r"\b(empty|vacat\w*)\b", text, re.I)):
            return
        hours = re.search(r"\bfor (one|two|three|\d+) hours?\b", text, re.I)
        word = hours.group(1).lower() if hours else "one"
        length = 60 * int({"one": 1, "two": 2, "three": 3}.get(word, word))
        for room in rooms:
            self.state["holds"][room] = minutes(start.group(1)) + length
        self.alert(f"HANDLING AUTOMATICALLY: emptying rooms {rooms}. Please check they are right.")

    def move_guests(self):
        for key, end in list(self.state["holds"].items()):
            if self.api.now >= end:
                del self.state["holds"][key]
                continue
            guest = next((r["occupied_by"] for r in self.rooms if r["room"] == int(key)), None)
            if not guest:
                continue
            booking = self.state["bookings"].get(guest, {})
            target = choose_room(self.rooms, booking, self.blocked())
            if target:
                self.assign(guest, target)
            elif "room_type" not in booking:
                self.report_hour = None
            else:
                log.warning("No room yet for %s, who must leave room %s", guest, key)

    def upgrade_guests(self):
        """Move an already checked-in guest who has asked for a bigger room."""
        for booking_id, size in list(self.state["upgrades"].items()):
            current = next((r for r in self.rooms if r["occupied_by"] == booking_id), None)
            if not current:
                continue  # not in a room yet: choose_room will use the request
            if SIZE[current["type"]] < size:
                booking = self.state["bookings"][booking_id]
                target = choose_room(self.rooms, booking, self.blocked())
                if not target or SIZE[next(r["type"] for r in self.rooms if r["room"] == target)] < size:
                    continue
                self.assign(booking_id, target)
                if not any(r["occupied_by"] == booking_id and r["room"] == target for r in self.rooms):
                    continue
            del self.state["upgrades"][booking_id]

    def lift_moves(self):
        """Get every guest with a child onto a floor the lift reaches."""
        if not LIFT:
            return
        books = self.state["bookings"]
        high = [r["occupied_by"] for r in self.rooms if r["occupied_by"] and r["floor"] > LIFT]
        for guest in high + list(self.state["waiting"]):
            booking = books.get(guest, {})
            if "children" not in booking:
                log.warning("LIFT: children unknown for %s", guest)
                self.report_hour = None
                continue
            if not booking["children"]:
                continue
            target = choose_room(self.rooms, booking, self.blocked())
            if target:
                self.assign(guest, target)
                continue
            # No low room free: move a childless guest upstairs to make one
            if any(not x["occupied_by"] and not x["clean"] and x["floor"] <= LIFT
                   and SIZE[x["type"]] >= SIZE.get(booking.get("room_type"), 9) for x in self.rooms):
                continue  # one is being cleaned already
            for r in [dict(x) for x in self.rooms]:
                other = books.get(r["occupied_by"], {})
                if (r["floor"] <= LIFT and other.get("children") == 0 and not other.get("step_free")
                        and SIZE[r["type"]] >= SIZE.get(booking.get("room_type"), 9)):
                    upstairs = choose_room(self.rooms, other, self.blocked())
                    if upstairs:
                        log.info("LIFT: freeing room %s for %s", r["room"], guest)
                        self.assign(r["occupied_by"], upstairs)
                        break
            else:
                log.warning("LIFT: no room yet for %s", guest)

    # ---------- actions ----------
    def send_replies(self):
        queue = sorted(self.state["messages"].items(),
                       key=lambda item: "safety" not in item[1]["topics"])
        for key, message in queue:
            status, data = self.api.call("POST", "/reply", {
                "message_id": message["id"], "text": " ".join(REPLIES[t] for t in message["topics"]),
                "topics": message["topics"], "escalate": message["escalate"]})
            if 200 <= status < 300:
                log.info("Replied to %s %s", key, message["topics"])
                self.state["replied"].append(key)
                del self.state["messages"][key]
            else:
                message["tries"] += 1
                log.warning("Reply %s failed: %s %s", key, status, data)
                if message["tries"] >= 3:
                    self.alert(f"Reply failed 3 times: {message['text']} -> {data}")
                    self.state["replied"].append(key)
                    del self.state["messages"][key]
            self.save()

    def assign(self, booking_id, room):
        status, data = self.api.call("POST", "/assign", {"booking_id": booking_id, "room": room})
        self.refresh_rooms()  # verify with fresh information
        done = any(r["room"] == room and r["occupied_by"] == booking_id for r in self.rooms)
        if done:
            log.info("Assigned %s to room %s", booking_id, room)
            self.state["waiting"].pop(booking_id, None)
        else:
            log.warning("Assign %s -> %s not confirmed: %s %s", booking_id, room, status, data)
        self.save()

    def assign_rooms(self):
        order = sorted(self.state["waiting"].items(), key=lambda item: (
            not self.state["bookings"].get(item[0], {}).get("step_free"), item[1]))
        for booking_id, since in order:
            booking = self.state["bookings"].get(booking_id, {})
            if any(r["occupied_by"] == booking_id for r in self.rooms) or self.api.now - since > 30:
                if self.api.now - since > 30:
                    self.alert(f"Guest {booking_id} waited over 30 minutes")
                del self.state["waiting"][booking_id]
                continue
            if "room_type" not in booking:
                self.report_hour = None
                continue
            room = choose_room(self.rooms, booking, self.blocked())
            if room:
                self.assign(booking_id, room)

    def clean(self, room):
        status, data = self.api.call("POST", "/clean", {"room": room})
        if 200 <= status < 300:
            self.state["cleaning"][str(room)] = self.api.now
            log.info("Cleaning room %s", room)
        else:
            log.warning("Clean %s failed: %s %s", room, status, data)
        self.save()

    def schedule_cleaning(self):
        jobs, dirty, now = self.state["cleaning"], self.state["dirty"], self.api.now
        for r in self.rooms:
            key = str(r["room"])
            if r["clean"]:
                dirty.pop(key, None)
                jobs.pop(key, None)
            elif not r["occupied_by"]:
                dirty.setdefault(key, now)
                if key in jobs and now - jobs[key] > 40 and not r["cleaner_inside"]:
                    del jobs[key]  # job seems lost, so allow it again
        busy = set(jobs) | {str(r["room"]) for r in self.rooms if r["cleaner_inside"]}
        waiting = [self.state["bookings"].get(b, {}) for b in self.state["waiting"]]

        def rank(r):
            useful = any(SIZE[r["type"]] >= SIZE.get(b.get("room_type"), 9)
                         and (not b.get("step_free") or r["floor"] == 1) for b in waiting)
            return (str(r["room"]) not in self.state["holds"], not useful, bool(LIFT) and r["floor"] > LIFT, dirty.get(str(r["room"]), now))

        todo = [r for r in self.rooms if not r["clean"] and not r["occupied_by"]
                and str(r["room"]) not in busy and r["room"] not in self.state["closed"]]
        for r in sorted(todo, key=rank)[:max(0, 2 - len(busy))]:
            self.clean(r["room"])

    def add_repair(self, room):
        job = self.state["repair_job"]
        if room not in self.state["repairs"] and not (job and job["room"] == room):
            self.state["repairs"].append(room)

    def schedule_repair(self):
        job = self.state["repair_job"]
        if job and self.api.now - job["start"] <= 50:
            return
        self.state["repair_job"] = None
        if not self.state["repairs"]:
            return
        room = self.state["repairs"][0]
        status, data = self.api.call("POST", "/repair", {"room": room})
        if 200 <= status < 300:
            self.state["repairs"].pop(0)
            self.state["repair_job"] = {"room": room, "start": self.api.now}
            log.info("Repairing room %s", room)
        else:
            log.warning("Repair %s failed: %s %s", room, status, data)
        self.save()

    def read_commands(self):
        if not CONTROL_FILE.exists():
            return
        # utf-8-sig also copes with files saved by Windows Notepad
        lines = CONTROL_FILE.read_text(encoding="utf-8-sig").split("\n")[:-1]  # finished lines only
        for line in lines[self.state["commands"]:]:
            self.state["commands"] += 1
            words = line.split()
            try:
                if not words:
                    continue
                if words[0] == "close":
                    self.state["closed"].append(int(words[1]))
                elif words[0] == "open":
                    self.state["holds"].pop(words[1], None)
                    if int(words[1]) in self.state["closed"]:
                        self.state["closed"].remove(int(words[1]))
                elif words[0] == "vacate":
                    minutes(words[2])  # check the start time is valid
                    self.state["holds"][str(int(words[1]))] = minutes(words[3])
                elif words[0] == "clean":
                    room = int(words[1])
                    if any(r["room"] == room and r["occupied_by"] for r in self.rooms):
                        log.warning("Room %s is occupied, not cleaning", room)
                    else:
                        self.clean(room)
                elif words[0] == "repair":
                    self.add_repair(int(words[1]))
                elif words[0] == "assign":
                    booking_id, room = words[1], int(words[2])
                    booking = self.state["bookings"].get(booking_id, {})
                    target = [r for r in self.rooms if r["room"] == room]
                    if choose_room(target, booking):
                        self.assign(booking_id, room)
                    else:
                        log.warning("Room %s is not suitable for %s", room, booking_id)
                else:
                    log.warning("Unknown command: %s", line)
                log.info("Command done: %s", line)
            except (ValueError, IndexError):
                log.warning("Bad command: %s", line)

    def tick(self):
        """One round of work. Returns False when the day is over."""
        status, data = self.api.call("GET", "/status")
        if status == 409:
            if self.state["last_time"]:
                return False
            log.info("Waiting for a hotel day to start...")
            time.sleep(2)
            return True
        if status != 200:
            log.warning("Status check failed: %s %s", status, data)
            return True
        if data.get("finished"):
            return False
        if self.api.now < self.state["last_time"]:
            self.alert("Hotel clock went backwards. Stop and restart with --fresh")
            return False
        self.state["last_time"] = self.api.now
        if not self.refresh_rooms():
            return True
        if self.report_hour != self.api.now // 60:
            self.refresh_bookings()
        self.read_events()
        self.send_replies()  # safety deadlines are the shortest
        self.read_commands()
        if self.refresh_rooms():  # never act on old room information
            self.move_guests()
            self.lift_moves()
            self.assign_rooms()
            self.upgrade_guests()
            self.schedule_repair()
            self.schedule_cleaning()
        self.save()
        return True


def main():
    load_dotenv()
    key = os.getenv("HOTEL_API_KEY", "").strip()
    url = os.getenv("HOTEL_API_BASE_URL", "").strip()
    if not key or not url:
        sys.exit("Check HOTEL_API_KEY and HOTEL_API_BASE_URL in .env")
    agent = Agent(Api(url, key), fresh="--fresh" in sys.argv)
    log.info("Agent started. Press Ctrl+C to stop.")
    while True:
        try:
            if not agent.tick():
                break
            time.sleep(0.5)
        except KeyboardInterrupt:
            break
        except Exception:
            log.exception("Unexpected error, carrying on")
            time.sleep(1)
    agent.save()
    log.info("Agent stopped.")


if __name__ == "__main__":
    main()