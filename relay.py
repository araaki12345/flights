#!/usr/bin/env python3
"""FR24 の公式 API から 3 つの幹線の便を 1 機ずつ追い、ワールドが読む flights.json を書き出す中継。

  python relay.py once      いま必要な分だけ問い合わせて flights.json を書く
  python relay.py loop      動かし続ける（1 分おきに確かめ、時間が来たものだけ問い合わせる）
  python relay.py sample    見本の応答だけで動かす（通信しない・クレジットを使わない）
  python relay.py usage     使ったクレジットを見る（0 クレジット）
  python relay.py probe --routes US-GB [--endpoint full] [--limit 1]
                            応答の形を確かめる（合計 100 クレジットまでしか呼ばない）

設定は config.json。鍵は環境変数 FR24_API_TOKEN か local.json の tokenFile から読み、画面にもファイルにも出さない。
Python の標準ライブラリだけで動く。
"""
import argparse
import datetime as dt
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "https://fr24api.flightradar24.com/api"
USER_AGENT = "flight-lounge-relay/1.0"
COST = {"full": 8, "light": 6}
EARTH_KM = 6371.0
KNOT_MS = 0.5144
# 着陸のしかた。ワールド（FlightTracker.cs）と同じ値にする
LANDING_KM = 250          # 空港までこの距離に近づいたら着陸に入る
TOUCHDOWN_KT = 140        # 接地の速さ
STALE_SEC = 5400          # 位置がこれより古くなったら、到着予定に着く速さに変える
PROBE_CAP = 100           # 形の確認で使ってよいクレジットの合計
MIN_CALL_GAP = 6.5        # 毎分 10 回まで
KEEP_DAYS = 30            # データを残してよい日数（FR24 の決まり）


# ───────────── 小さな道具 ─────────────

def iso(t):
    return dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def distance_km(lat1, lon1, lat2, lon2):
    a, b = math.radians(lat1), math.radians(lat2)
    h = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(h)))


def write_json(path, data):
    """途中まで書けたファイルを読ませないよう、別名で書いてから差し替える"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_config(path=None):
    cfg = read_json(path or os.path.join(HERE, "config.json"))
    if cfg is None:
        raise SystemExit("config.json を読めません")
    if path is None:
        cfg.update(read_json(os.path.join(HERE, "local.json")) or {})        # このパソコンだけの設定（鍵のファイルの場所）。git には入れない
    for key in ("output", "state"):
        cfg[key] = os.path.normpath(os.path.join(HERE, cfg[key]))
    return cfg


def load_airports(path=None):
    """空港の表。ICAO と IATA のどちらでも引ける"""
    table = {}
    with open(path or os.path.join(HERE, "airports.tsv"), encoding="utf-8") as f:
        for line in f:
            if not line.strip() or line.startswith("#"):
                continue
            c = line.rstrip("\n").split("\t")
            a = {"icao": c[0], "iata": c[1], "country": c[2], "lat": float(c[3]), "lon": float(c[4])}
            table[a["icao"]] = a
            if a["iata"]:
                table.setdefault(a["iata"], a)
    return table


def load_token(cfg):
    tok = os.environ.get("FR24_API_TOKEN", "").strip()
    if tok:
        return tok
    try:
        with open(cfg.get("tokenFile", ""), encoding="utf-8-sig") as f:
            return f.read().strip()
    except OSError:
        return ""


# ───────────── API ─────────────

class ApiError(Exception):
    def __init__(self, message, status=0, spent=0):
        super().__init__(message)
        self.status = status
        self.spent = spent        # 失敗したが、使ったかもしれないクレジット


class LiveApi:
    """FR24 の公式 API。鍵は送信ヘッダーにだけ使う"""

    def __init__(self, token):
        self._token = token
        self._last = 0.0

    def _get(self, path, params):
        wait = self._last + MIN_CALL_GAP - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        req = urllib.request.Request(BASE + path + "?" + urllib.parse.urlencode(params, safe=",:"), headers={
            "Authorization": "Bearer " + self._token,
            "Accept-Version": "v1",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            raise ApiError("HTTP %d" % e.code, status=e.code) from None
        except TimeoutError:
            raise ApiError("時間切れ", spent=-1) from None
        except (urllib.error.URLError, OSError) as e:
            raise ApiError("つながりません (%s)" % type(e).__name__) from None
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError:
            raise ApiError("応答が JSON ではありません", spent=-1) from None
        return data

    def positions(self, kind, params):
        data = self._get("/live/flight-positions/" + kind, params)
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ApiError("応答に data がありません", spent=-1)
        return rows

    def usage(self, period="24h"):
        return self._get("/usage", {"period": period})


class SampleApi:
    """見本の応答。samples/fleet.json の「時刻ごとの機体の一覧」から、本物と同じ絞り込みで返す"""

    LIGHT = ("fr24_id", "hex", "callsign", "lat", "lon", "track", "alt", "gspeed", "vspeed", "squawk", "timestamp", "source")

    def __init__(self, fleet, clock, airports):
        self.frames = [(parse_iso(f["at"]), f["aircraft"]) for f in fleet["frames"]]
        self.clock = clock
        self.airports = airports
        self.calls = []

    def positions(self, kind, params):
        self.calls.append((kind, dict(params)))
        now = self.clock()
        rows = []
        for at, aircraft in self.frames:
            if at <= now:
                rows = aircraft
        out = [r for r in rows if self._match(r, params)]
        out = out[:int(params.get("limit", 20))]
        if kind == "light":
            out = [{k: r.get(k) for k in self.LIGHT} for r in out]
        return [dict(r) for r in out]

    def _match(self, r, p):
        if "callsigns" in p and r.get("callsign") not in p["callsigns"].split(","):
            return False
        if "aircraft" in p and r.get("type") not in p["aircraft"].split(","):
            return False
        if "altitude_ranges" in p:
            lo, hi = p["altitude_ranges"].split("-")
            if not int(lo) <= r["alt"] <= int(hi):
                return False
        if "bounds" in p:
            north, south, west, east = map(float, p["bounds"].split(","))
            if not (south <= r["lat"] <= north and west <= r["lon"] <= east):
                return False
        if "routes" in p:
            a, b = (self.airports.get(r.get(k) or "") for k in ("orig_icao", "dest_icao"))
            a, b = a["country"] if a else "?", b["country"] if b else "?"
            if a + "-" + b not in p["routes"].split(","):        # 本物の API も向きを区別する（2026-12-25 に確認）
                # 見本では、目的地が空の便も混ざって返ることにする（選ばれないことを確かめるため）
                return r.get("dest_icao") is None and "?" in (a, b)
        return True


# ───────────── 中継の本体 ─────────────

class Relay:
    def __init__(self, cfg, api, airports, clock=time.time, log=print):
        self.cfg, self.api, self.airports, self.clock, self.log = cfg, api, airports, clock, log
        self.family = {t: fam for fam, types in cfg["families"].items() for t in types}
        self.state = self._load_state()

    # ── 控え（追っている便・使ったクレジット）。いつも上書きで、履歴は持たない
    def _load_state(self):
        s = read_json(self.cfg["state"]) or {}
        saved = parse_iso(s.get("saved")) or 0
        if self.clock() - saved > KEEP_DAYS * 86400:
            s = {}
        s.setdefault("credits", {"day": "", "used": 0})
        s.setdefault("lastPositions", 0)
        s.setdefault("flights", {})
        s.setdefault("lastSearch", {})
        s.setdefault("reverse", {})
        return s

    def _save(self):
        self.state["saved"] = iso(self.clock())
        write_json(self.cfg["state"], self.state)

    # ── クレジット。1 日（UTC）の上限を超えうる呼び出しはしない
    def used_today(self):
        day = iso(self.clock())[:10]
        c = self.state["credits"]
        if c["day"] != day:
            c["day"], c["used"] = day, 0
        return c["used"]

    def _call(self, kind, params):
        """位置 API を呼ぶ。上限か失敗で呼べなかったときは None"""
        if self.clock() < self.state.get("retryAt", 0):
            return None
        worst = COST[kind] * int(params["limit"])
        used = self.used_today()
        if used + worst > self.cfg["dailyCreditCap"]:
            self.log("今日の上限に届くため呼びません（使用 %d / 上限 %d）" % (used, self.cfg["dailyCreditCap"]))
            return None
        try:
            rows = self.api.positions(kind, params)
        except ApiError as e:
            if e.spent:
                self.state["credits"]["used"] += worst
            if e.status in (401, 402, 403):
                self._save()
                raise
            self.log("問い合わせに失敗: %s" % e)
            # すぐ頼み直すと、時間切れが続いたときに 1 日の上限を使い切ってしまう。5 分、10 分、20 分…と間を空ける
            n = self.state["failures"] = self.state.get("failures", 0) + 1
            self.state["retryAt"] = self.clock() + 60 * min(5 * 2 ** (n - 1), self.cfg["intervalMinutes"])
            return None
        self.state["failures"] = 0
        spent = max(1, COST[kind] * len(rows))
        self.state["credits"]["used"] += spent
        self.log("%s: %d 機, %d クレジット（今日 %d）" % (kind, len(rows), spent, self.state["credits"]["used"]))
        return rows

    # ── 1 回ぶんの仕事
    def tick(self):
        now = self.clock()
        self._update_positions(now)
        for route in self.cfg["routes"]:
            f = self.state["flights"].get(route["id"])
            if f and now < self._landing(f)[1] + self.cfg["arrivedHoldMinutes"] * 60:
                continue                                        # 飛んでいるか、着いたばかり
            if now - self.state["lastSearch"].get(route["id"], 0) >= self.cfg["searchRetryMinutes"] * 60:
                self._search(route, now)
        self._save()
        out = self.build_output(now)
        write_json(self.cfg["output"], out)
        return out

    # ── 着陸はワールドが自分で行う（API は使わない）。空港まで LANDING_KM に近づいたら、速さを落としていって着く。
    # 中継の仕事は、近づくころに位置を 1 回確かめて渡すことと、着いたころに次の便を探すことだけ
    def _landing(self, f):
        """着陸に入る時刻と、着く時刻。最後に渡した位置から、ワールド（FlightTracker.cs の BuildPath）と同じ考え方で出す"""
        ts, eta = parse_iso(f["ts"]) or 0, parse_iso(f["eta"])
        slow = TOUCHDOWN_KT * KNOT_MS / 1000.0                  # km/秒
        v = max(f["gspeed"], TOUCHDOWN_KT) * KNOT_MS / 1000.0
        left = distance_km(f["lat"], f["lon"], f["destLat"], f["destLon"])
        run = min(left, LANDING_KM)
        sec = (left - run) / v
        if sec > STALE_SEC and eta:
            rest = left - run - v * STALE_SEC
            aim = eta - ts - STALE_SEC - 2 * run / (v + slow)
            v = min(max(rest / max(aim, 1.0), v * 0.5), v * 1.3)
            sec = STALE_SEC + rest / v
        return ts + sec, ts + sec + 2 * run / (v + slow)

    def _handed_over(self, f, now):
        """あとはワールドに任せてよいか。もう着陸に入ったか、その直前に位置を確かめ終えた"""
        start = self._landing(f)[0]
        return now >= start or f["checked"] >= start - self.cfg["lastCheckMinutes"] * 60 - 300

    def _due(self, f, now, regular):
        """位置を確かめる時期か。定期（intervalMinutes ごと）のほかに、着陸に入る lastCheckMinutes 前にも 1 回"""
        lead = self.cfg["lastCheckMinutes"] * 60
        if self._handed_over(f, now) or now - f["checked"] < lead:
            return False
        return regular or now >= self._landing(f)[0] - lead

    def _update_positions(self, now):
        # 決まった時刻に動かしても数秒のずれで 1 回飛ばさないよう、30 秒のゆとりを持たせる
        regular = now - self.state["lastPositions"] >= self.cfg["intervalMinutes"] * 60 - 30
        active = [f for f in self.state["flights"].values() if self._due(f, now, regular)]
        if not active:
            return
        full = regular and any(now - f["lastFull"] >= self.cfg["fullEveryHours"] * 3600 for f in active)
        kind = "full" if full else "light"
        # 同じコールサインが 2 機返っても目当ての便を取りこぼさないよう、少し多めに頼む
        rows = self._call(kind, {"callsigns": ",".join(f["callsign"] for f in active), "limit": len(active) + 2})
        if rows is None:
            return
        if regular:
            self.state["lastPositions"] = now
        by_id = {r.get("fr24_id"): r for r in rows}
        for f in active:
            f["checked"] = now
            r = by_id.get(f["fr24_id"])
            if r is None or int(r.get("gspeed") or 0) < 50:
                # 電波の届かない所で消えることも、予測より早く着いてしまうこともある。どちらも、最後の位置から予測で進めて着かせる
                self.log("%s: 使える位置が無いので、予測で進めます" % f["callsign"])
            else:
                self._take_position(f, r)
            if r and full:
                f["lastFull"] = now
                eta = parse_iso(r.get("eta"))
                if eta:
                    f["eta"] = iso(eta)
                dest = self.airports.get(r.get("dest_icao") or r.get("dest_iata") or "")
                if dest and dest["icao"] != f["dest"]:      # 行き先の変更
                    f["dest"], f["destLat"], f["destLon"] = dest["icao"], dest["lat"], dest["lon"]
            if self._handed_over(f, now):
                self.log("%s: まもなく着陸。あとはワールドに任せます（%s に着くのは %s ごろ）" % (f["callsign"], f["dest"], iso(self._landing(f)[1])))

    @staticmethod
    def _take_position(f, r):
        f["lat"], f["lon"] = float(r["lat"]), float(r["lon"])
        for k in ("track", "alt", "gspeed", "vspeed"):
            f[k] = int(r.get(k) or 0)
        f["ts"] = iso(parse_iso(r.get("timestamp")) or 0)

    # ── 便探し
    # API の routes は向きを区別し、1 回に 15 組まで。両方向を一度には頼めないので、探すたびに向きを入れ替える
    # また、API は古い便（もうすぐ着く便）から返す傾向があるので、まず出発側の空域（areas）にいる便だけを頼む
    def search_params(self, route, reverse, near_origin=True):
        pairs = ["-".join(reversed(p.split("-"))) for p in route["pairs"]] if reverse else route["pairs"]
        params = {"categories": "P", "aircraft": ",".join(self.family), "routes": ",".join(pairs),
                  "altitude_ranges": self.cfg["altitudeRange"], "limit": self.cfg["searchLimit"]}
        if near_origin:
            params["bounds"] = route["areas"][1 if reverse else 0]
        return params

    def _search(self, route, now):
        first = self.state["reverse"].get(route["id"], False)
        # 空の応答は 1 クレジットで済むので、見つかるまで順に試す: 出発側にいる便 → 逆向き → 空域の指定なし → 逆向き
        for near_origin, reverse in ((True, first), (True, not first), (False, first), (False, not first)):
            rows = self._call("full", self.search_params(route, reverse, near_origin))
            if rows is None:
                return
            if rows:
                break
        self.state["reverse"][route["id"]] = not reverse
        self.state["lastSearch"][route["id"]] = now
        previous = self.state["flights"].get(route["id"])       # 着いた便は、次が見つかるまでそのまま見せておく
        best, best_km = None, 0.0
        for r in rows:
            if previous and r.get("fr24_id") == previous["fr24_id"]:
                continue
            f = self._candidate(route, r, now)
            if f is None:
                continue
            km = distance_km(f["lat"], f["lon"], f["destLat"], f["destLon"])
            if km > best_km:
                best, best_km = f, km
        if best is None:
            self.log("%s: 条件に合う便がありません" % route["id"])
            return
        self.state["flights"][route["id"]] = best
        self.log("%s: %s（%s, %s→%s, 残り %d km）" % (route["id"], best["callsign"], best["type"], best["orig"], best["dest"], best_km))

    def _candidate(self, route, r, now):
        """選べる便なら控えの形に直す。機種・目的地・コールサイン・空港の位置が分からない便は選ばない"""
        family = self.family.get(r.get("type"))
        orig = self.airports.get(r.get("orig_icao") or r.get("orig_iata") or "")
        dest = self.airports.get(r.get("dest_icao") or r.get("dest_iata") or "")
        if not (family and orig and dest and r.get("callsign") and r.get("fr24_id")):
            return None
        a, b = orig["country"], dest["country"]
        if a + "-" + b not in route["pairs"] and b + "-" + a not in route["pairs"]:
            return None
        eta = parse_iso(r.get("eta"))
        f = {"fr24_id": r["fr24_id"], "state": "enroute", "callsign": r["callsign"], "flight": r.get("flight") or "",
             "type": r["type"], "family": family,
             "orig": orig["icao"], "origLat": orig["lat"], "origLon": orig["lon"],
             "dest": dest["icao"], "destLat": dest["lat"], "destLon": dest["lon"],
             "eta": iso(eta) if eta else None, "lastFull": now, "checked": now}
        self._take_position(f, r)
        return f

    # ── 書き出し。ワールドに要る項目だけにする
    PUBLIC = ("state", "callsign", "flight", "type", "family", "orig", "origLat", "origLon", "dest", "destLat", "destLon",
              "lat", "lon", "track", "alt", "gspeed", "vspeed", "ts", "eta")

    def build_output(self, now):
        routes = []
        for route in self.cfg["routes"]:
            f = self.state["flights"].get(route["id"])
            item = {"id": route["id"]}
            if f is None:
                item["state"] = "none"
            else:
                item.update((k, f[k]) for k in self.PUBLIC)
            routes.append(item)
        return {"v": 1, "generated": iso(now), "credit": self.cfg["credit"], "routes": routes}


# ───────────── コマンド ─────────────

def cmd_sample(cfg, args):
    fleet = read_json(os.path.join(HERE, "samples", "fleet.json"))
    airports = load_airports()
    now = [parse_iso(fleet["frames"][0]["at"])]
    cfg = dict(cfg, output=os.path.join(HERE, "samples", "flights.sample.json"), state=os.path.join(HERE, "state", "sample_state.json"))
    if os.path.exists(cfg["state"]):
        os.remove(cfg["state"])
    relay = Relay(cfg, SampleApi(fleet, lambda: now[0], airports), airports, clock=lambda: now[0])
    relay.tick()
    print("書き出し: " + cfg["output"])
    return 0


def cmd_live(cfg, args, api):
    relay = Relay(cfg, api, load_airports())
    if args.command == "once":
        relay.tick()
        print("書き出し: " + cfg["output"])
        return 0
    print("動かし続けます（止めるときは Ctrl+C）。書き出し: " + cfg["output"])
    while True:
        relay.tick()
        time.sleep(60)


def cmd_probe(cfg, args, api):
    """応答の形だけを見る。項目の名前と型、出発地と目的地の国だけを表示し、応答は保存しない"""
    ledger = os.path.join(HERE, "state", "probe_credits.json")
    used = (read_json(ledger) or {"used": 0})["used"]
    worst = COST[args.endpoint] * args.limit
    if used + worst > PROBE_CAP:
        print("形の確認に使ってよい %d クレジットを超えるため呼びません（使用 %d）" % (PROBE_CAP, used))
        return 1
    params = {"limit": args.limit}
    for key in ("routes", "callsigns", "categories", "aircraft", "bounds"):
        if getattr(args, key):
            params[key] = getattr(args, key)
    if args.altitude:
        params["altitude_ranges"] = args.altitude
    try:
        rows = api.positions(args.endpoint, params)
        spent = max(1, COST[args.endpoint] * len(rows))
    except ApiError as e:
        write_json(ledger, {"used": used + (worst if e.spent else 0)})
        raise
    write_json(ledger, {"used": used + spent})
    print("%d 機, %d クレジット（形の確認の合計 %d）" % (len(rows), spent, used + spent))
    airports = load_airports()
    for i, r in enumerate(rows):
        if i == 0:
            print("項目: " + ", ".join("%s:%s" % (k, type(v).__name__) for k, v in r.items()))
        a, b = (airports.get(r.get(k) or "") for k in ("orig_icao", "dest_icao"))
        age = time.time() - (parse_iso(r.get("timestamp")) or 0)
        print("  %s → %s（%s → %s） %s alt=%s gspeed=%s track=%s source=%s 位置は %d 秒前 eta=%s" % (
            r.get("orig_icao"), r.get("dest_icao"), a["country"] if a else "表に無い", b["country"] if b else "表に無い",
            r.get("type"), r.get("alt"), r.get("gspeed"), r.get("track"), r.get("source"), age, "あり" if r.get("eta") else "なし"))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description="FR24 の便を追って flights.json を書き出す")
    p.add_argument("command", choices=["once", "loop", "sample", "usage", "probe"])
    p.add_argument("--endpoint", choices=["full", "light"], default="full")
    p.add_argument("--routes")
    p.add_argument("--callsigns")
    p.add_argument("--categories")
    p.add_argument("--aircraft")
    p.add_argument("--altitude")
    p.add_argument("--bounds", help="北,南,西,東")
    p.add_argument("--limit", type=int, default=1)
    args = p.parse_args(argv)
    cfg = load_config()
    if args.command == "sample":
        return cmd_sample(cfg, args)
    token = load_token(cfg)
    if not token:
        print("鍵がありません。環境変数 FR24_API_TOKEN か、local.json の tokenFile を用意してください。")
        return 2
    api = LiveApi(token)
    try:
        if args.command == "usage":
            for row in api.usage().get("data", []):
                print("  %s  %s 回  %s クレジット" % (row.get("endpoint"), row.get("request_count"), row.get("credits")))
            return 0
        if args.command == "probe":
            return cmd_probe(cfg, args, api)
        return cmd_live(cfg, args, api)
    except ApiError as e:
        hint = {401: "鍵が正しくないか期限切れです", 402: "クレジットが足りません", 403: "この契約では使えないか、手前の防御ではじかれました",
                429: "呼びすぎです（usage は 1 分に 1 回まで）"}
        print("止めました: %s %s" % (e, hint.get(e.status, "")))
        return 3
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
