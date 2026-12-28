"""見本の空。本物らしく動く、作り物の便を飛ばす（通信なし・0 クレジット）。

中継の試験と、見本の便を配るサーバー（publish.py）で使う。FR24 のデータは入っていない。
"""
import math
import random

import relay as R

AIRPORTS = R.load_airports()
# サーバーで飛ばす便: 幹線ごとの、空港の組と機種
ROUTES = {
    "atlantic": ([("KJFK", "EGLL"), ("KORD", "EDDF"), ("KBOS", "LFPG"), ("CYYZ", "EHAM")], ["B789", "B77W", "A359", "A333", "A388"]),
    "pacific": ([("KSFO", "RJTT"), ("KLAX", "RKSI"), ("CYVR", "VHHH"), ("KLAX", "YSSY")], ["B77W", "B789", "A359", "A388"]),
    "eurasia": ([("EGLL", "WSSS"), ("EDDF", "RJTT"), ("LFPG", "RKSI"), ("EFHK", "RJAA")], ["A359", "B77W", "A388", "B789"]),
}
SLOT_H = 4            # どの組も、この時間ごとに 1 便ずつ、両方の向きへ飛び立つ


class Sky(R.SampleApi):
    """本物らしく動く空。便は大圏から少しふくらんで飛び、着陸の前に速さを落とし、着いて 5 分で応答から消える"""

    def __init__(self, flights, clock):
        super().__init__({"frames": []}, clock, AIRPORTS)
        self.flights = flights

    def positions(self, kind, params):
        self.frames = [(0, [r for r in map(self.row, self.flights) if r])]
        return super().positions(kind, params)

    @staticmethod
    def flight(callsign, orig, dest, off, kt=500, type="B789", detour=1.02, swell=150, eta_error=0, hidden=()):
        """off: 離陸の時刻。detour: 実際に飛ぶ道のりは大圏の何倍か。swell: 大圏からのふくらみ（km）。hidden: 応答から消える時間帯"""
        o, d = AIRPORTS[orig], AIRPORTS[dest]
        km, v, slow = R.distance_km(o["lat"], o["lon"], d["lat"], d["lon"]), kt * R.KNOT_MS / 1000, 140 * R.KNOT_MS / 1000
        cruise = (km * detour - 250) / v
        return dict(callsign=callsign, fr24_id="id-" + callsign, type=type, o=o, d=d, km=km, v=v, slow=slow, total=km * detour, off=off,
                    down=off + cruise, land=off + cruise + 500 / (v + slow), swell=swell, eta_error=eta_error, hidden=hidden)

    @staticmethod
    def spot(f, x):
        """道のりの x（0〜1）の場所"""
        def unit(p):
            la, lo = math.radians(p["lat"]), math.radians(p["lon"])
            return math.cos(la) * math.cos(lo), math.cos(la) * math.sin(lo), math.sin(la)
        a, b = unit(f["o"]), unit(f["d"])
        w = f["km"] / R.EARTH_KM
        side = f["swell"] / R.EARTH_KM * math.sin(math.pi * x) / math.sin(w)
        n = (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
        p = [(math.sin((1 - x) * w) * i + math.sin(x * w) * j) / math.sin(w) + side * k for i, j, k in zip(a, b, n)]
        return math.degrees(math.atan2(p[2], math.hypot(p[0], p[1]))), math.degrees(math.atan2(p[1], p[0]))

    def row(self, f):
        now = self.clock()
        if not f["off"] <= now < f["land"] + 300 or any(a <= now < b for a, b in f["hidden"]):
            return None
        t = min(now, f["land"]) - f["down"]                          # 着陸に入ってからの秒数
        rate = (f["v"] - f["slow"]) / (f["land"] - f["down"])
        gone = f["total"] - 250 + (f["v"] * t if t < 0 else f["v"] * t - rate * t * t / 2)
        x = min(1.0, gone / f["total"])
        (lat, lon), (lat2, lon2) = self.spot(f, x), self.spot(f, x + 0.001)
        track = math.degrees(math.atan2(math.radians((lon2 - lon + 180) % 360 - 180) * math.cos(math.radians(lat)), math.radians(lat2 - lat))) % 360
        landed = now >= f["land"]
        return {"fr24_id": f["fr24_id"], "callsign": f["callsign"], "flight": f["callsign"], "type": f["type"], "lat": round(lat, 5), "lon": round(lon, 5),
                "track": round(track), "alt": 0 if landed else int(37000 * min(1, gone / 200, (f["total"] - gone) / 250)),
                "gspeed": 10 if landed else round((f["v"] - rate * max(0, t)) * 1000 / R.KNOT_MS), "vspeed": 0, "timestamp": R.iso(now),
                "orig_icao": f["o"]["icao"], "dest_icao": f["d"]["icao"], "eta": R.iso(f["land"] + f["eta_error"])}


def timetable(now):
    """いま飛んでいる便。時刻だけで決まるので、いつ・どこで動かしても同じ空になる"""
    flights = []
    slot = int(now // (SLOT_H * 3600))
    for r, (pairs, types) in enumerate(ROUTES.values()):
        for i, pair in enumerate(pairs):
            for back in (0, 1):
                for n in range(slot - 5, slot + 1):                    # いちばん長い便で 16 時間ほど
                    rnd = random.Random("%d-%d-%d-%d" % (r, i, back, n))
                    off = (n + rnd.random() * 0.8) * SLOT_H * 3600
                    f = Sky.flight("TST%d%d%02d" % (r + 1, i * 2 + back, n % 100), *(pair[::-1] if back else pair), off, kt=rnd.randint(460, 510), type=rnd.choice(types),
                                   detour=1.005 + rnd.random() * 0.02, swell=rnd.randint(-150, 150), eta_error=rnd.randint(-600, 600))
                    if off <= now < f["land"] + 300:
                        flights.append(f)
    return flights
