import os
import tempfile
import unittest

import hotel_agent as h


def room(number, kind, floor=None, occupied=None, clean=True):
    return {"room": number, "type": kind, "floor": floor or number // 100,
            "occupied_by": occupied, "clean": clean, "cleaner_inside": False}


class FakeApi:
    def __init__(self):
        self.now = 600
        self.posts = []
        self.rooms = [room(101, "single"), room(203, "double"), room(105, "family", clean=False),
                      room(201, "single", clean=False), room(301, "single", clean=False),
                      room(302, "single", occupied="B9", clean=False)]
        self.events = [
            {"type": "booking.created", "booking_id": "B1", "room_type": "single", "step_free": True},
            {"type": "guest.arrived", "booking_id": "B1"},
            {"type": "message.received", "message_id": "M1", "text": "I smell smoke"},
            {"type": "notice", "text": "Room 203 closes at 12:00"}]

    def call(self, method, path, body=None):
        if method == "POST":
            self.posts.append((path, body))
            for r in self.rooms:
                if path == "/assign" and r["room"] == body["room"]:
                    r["occupied_by"] = body["booking_id"]
            return 200, {}
        if path == "/status":
            return 200, {"finished": False}
        if path == "/rooms":
            return 200, {"rooms": [dict(r) for r in self.rooms]}
        if path.startswith("/bookings"):
            return 200, {"pages": 1, "bookings": []}
        after = int(path.split("=")[1])
        return 200, {"events": self.events[after:], "next": len(self.events)}


class Tests(unittest.TestCase):
    def test_full_round(self):
        os.chdir(tempfile.mkdtemp())
        api = FakeApi()
        agent = h.Agent(api, fresh=True)
        agent.tick()
        agent.tick()
        self.assertIn(("/assign", {"booking_id": "B1", "room": 101}), api.posts)
        replies = [b for p, b in api.posts if p == "/reply"]
        self.assertEqual(len(replies), 1)  # never reply twice
        self.assertTrue(replies[0]["escalate"])
        cleaned = [b["room"] for p, b in api.posts if p == "/clean"]
        self.assertEqual(len(cleaned), 2)  # two cleaners only
        self.assertNotIn(302, cleaned)  # occupied

    def test_inspector_notice(self):
        os.chdir(tempfile.mkdtemp())
        api = FakeApi()
        api.rooms = [room(202, "double", occupied="B5"), room(203, "double")]
        api.events = [{"type": "notice", "text": "A safety inspector is coming. Rooms 202 and 402 "
                       "must be empty and clean at 17:12 and stay that way for one hour."}]
        agent = h.Agent(api, fresh=True)
        agent.state["bookings"]["B5"] = {"room_type": "double"}
        agent.tick()
        self.assertEqual(agent.state["holds"], {"202": 1092, "402": 1092})
        self.assertIn(("/assign", {"booking_id": "B5", "room": 203}), api.posts)

    def test_room_rules(self):
        rooms = [room(101, "single"), room(203, "double")]
        self.assertEqual(h.choose_room(rooms, {"room_type": "double"}), 203)
        self.assertIsNone(h.choose_room(rooms, {"room_type": "double", "step_free": True}))
        self.assertIsNone(h.choose_room(rooms, {"room_type": "family"}))

    def test_bigger_bed(self):
        rooms = [room(201, "single"), room(203, "double")]
        booking = {"room_type": "single", "comment":
                   "My sister is joining me now, so we need a bigger bed than I booked."}
        self.assertEqual(h.choose_room(rooms, booking), 203)
        self.assertEqual(h.choose_room(rooms[:1], booking), 201)

    def test_messages(self):
        self.assertEqual(h.classify("I want a refund"), (["refund"], True))
        self.assertEqual(h.classify("The shower is broken"), (["repair"], False))
        self.assertEqual(h.classify("What time is breakfast?"), (["general"], False))


if __name__ == "__main__":
    unittest.main()