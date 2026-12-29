#!/usr/bin/env python3
"""flights を 10 分おきに動かす時計（.github/workflows/clock.yml）。GitHub の中だけで回る。

  python clock.py next      待ち時間が明けたら呼ばれる。次の自分と、flights を呼ぶ
  python clock.py restart   まれに動く GitHub の予約から呼ばれる。時計が途切れていたら、つなぎ直す

10 分の待ち時間は、置き場の Settings → Environments → clock の Wait timer。待っている間は、機械を使わない。
待ち時間が効いていないと（環境を作り忘れたとき、置き場をプライベートにしたとき）、休みなく回り続けてしまう。
そこで、呼ばれてから MIN_WAIT 秒たっていなければ、次の自分を呼ばずに終わる。
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

MIN_WAIT = 300
TRIES = 5
PAUSE = 10          # 混んでいるときに待つ秒数。回を重ねるごとに延ばす


def call(method, path, body=None):
    """GitHub に 1 つ頼む。混んでいるときは、間をあけて頼み直す"""
    env = os.environ
    url = f"{env['GITHUB_API_URL']}/repos/{env['GITHUB_REPOSITORY']}/actions/workflows/{path}"
    headers = {"Authorization": "Bearer " + env["GH_TOKEN"], "Accept": "application/vnd.github+json",
               "User-Agent": "flights-clock"}
    data = None if body is None else json.dumps(body).encode()
    for i in range(1, TRIES + 1):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, headers, method=method), timeout=30) as r:
                raw = r.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if i == TRIES or not (e.code in (403, 429) or e.code >= 500):
                raise
        except OSError:
            if i == TRIES:
                raise
        time.sleep(PAUSE * i)


def go():
    """次の自分を先に呼ぶ。flights が呼べなくても、時計は途切れない"""
    call("POST", "clock.yml/dispatches", {"ref": "main", "inputs": {"called_at": str(int(time.time()))}})
    call("POST", "flights.yml/dispatches", {"ref": "main"})
    call("PUT", "clock.yml/enable")         # 公開の置き場の予約は、60 日動きがないと止まる。動いている印を付け直す
    print("次の回と flights を呼びました")
    return 0


def next_run():
    waited = time.time() - float(os.environ.get("CALLED_AT") or 0)      # 手で始めたときは空
    if waited < MIN_WAIT:
        print(f"待ち時間が効いていません（{waited:.0f} 秒しかたっていない）。回り続けないように、ここで止めます")
        return 1
    return go()


def restart():
    runs = call("GET", "clock.yml/runs?event=workflow_dispatch&per_page=20")["workflow_runs"]
    if any(r["status"] != "completed" for r in runs):
        print("時計は動いています")
        return 0
    print("時計が途切れていたので、つなぎ直します")
    return go()


if __name__ == "__main__":
    sys.exit({"next": next_run, "restart": restart}[sys.argv[1]]())
