#!/usr/bin/env python3
"""GitHub の自動実行（.github/workflows/flights.yml）で 1 回ぶん動かし、ワールドが読む site/flights.json を作る。

  python publish.py

どの便を出すかは、環境変数 FLIGHT_SOURCE で決める。

  sample（何も入れないとき）  見本の便（sky.py）。通信せず、クレジットも使わない
  live                        本物の便。FR24 の許可を得て使う。鍵は環境変数 FR24_API_TOKEN（GitHub の Secrets）

動かした記録は、だれでも見られて、長く残る。本物の便の中身は、記録に出さない。
"""
import os
import sys
import time

import relay as R

SAMPLE_CREDIT = "Sample flights"          # 見本の便は FR24 のデータではないので、FR24 の名前を付けない
ALERT_HOURS = 24                          # 鍵やクレジットの問題で失敗を知らせる間隔。GitHub は失敗のたびにメールを送るので、1 日 1 回にする


def make(source, clock=time.time, api=None, log=print, **over):
    """1 回ぶんの仕事。返り値は 0 = 成功、1 = 人が見たほうがよい失敗"""
    if source not in ("sample", "live"):
        log("FLIGHT_SOURCE は sample か live にしてください")
        return 1
    cfg = dict(R.load_config(), output=os.path.join(R.HERE, "site", "flights.json"), state=os.path.join(R.HERE, "state", source + ".json"))
    cfg.update(over)
    now = clock()
    if source == "sample":
        import sky
        cfg["credit"] = SAMPLE_CREDIT
        relay = R.Relay(cfg, api or sky.Sky(sky.timetable(now), clock), sky.AIRPORTS, clock=clock, log=log)
        relay.tick()
        return 0
    token = os.environ.get("FR24_API_TOKEN", "").strip()
    if not token and api is None:
        log("::error::本物の便を出すには、GitHub の Secrets に FR24_API_TOKEN が要ります")
        return 1
    relay = R.Relay(cfg, api or R.LiveApi(token), R.load_airports(), clock=clock, log=lambda text: None)
    try:
        relay.tick()
    except R.ApiError as e:
        # 前の便をそのまま出し続ける。ワールドは、最後の位置から予測で飛ばす
        R.write_json(cfg["output"], relay.build_output(now))
        loud = now - relay.state.get("alerted", 0) > ALERT_HOURS * 3600
        if loud:
            relay.state["alerted"] = now
            relay._save()
        log("::%s::FR24 に断られました（%s）。401 = 鍵、402 = クレジット、403 = 契約" % ("error" if loud else "warning", e))
        return 1 if loud else 0
    log("便 %d、今日のクレジット %d" % (len(relay.state["flights"]), relay.used_today()))
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(make(os.environ.get("FLIGHT_SOURCE", "").strip().lower() or "sample"))
