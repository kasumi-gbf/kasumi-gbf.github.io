#!/usr/bin/env python3
"""グラブル古戦場サポートアプリ (ローカルWebサーバー・依存ライブラリなし)

機能:
  - ライブダッシュボード: 自団vs相手の毎時Day分・時速・リード (gbfdata)
  - 相手スカウト分析: 団名/団IDから過去実績・速度プロファイル・勝率目安

起動:  python3 /Applications/gbf/webapp/server.py   → http://localhost:8930
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", 8930))   # Render等のPaaSはPORT環境変数を渡す
BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
GBF = "https://gbfdata.com/api"
OURS_NAME = "霞桜団"
OURS_GID = 1147615
OURS_UID = 3052899        # 個ランの時刻毎を先読みする本人(Laphis)
OPP_FILE = "/Applications/gbf/honsen_opponent.txt"
HOURS = [f"{h:02d}:00" for h in range(8, 24)] + ["24:00"]

# gbfdataが1リクエストで返せる最大件数(1000は不可)。団・個人とも500順位ぶんまとめて見る
PAGE = 500
MAX_RANK = 200500   # gbfdataの個人ランキングの深度上限(これ以降はデータが無い)
# 開催回セレクタの下限。これより古い回はgbfdataの収録に欠けが多く、
# 選んでも中身が揃わないので一覧に出さない
MIN_RAID = 67


def hour_label(t):
    """時刻の表示。日をまたいだ25:00〜30:00は 1時〜6時 と表す(24:00はそのまま24時)。
    gbfdataは予選の深夜を25:00〜30:00表記で返すが、画面上は実際の時計に合わせる"""
    h = int(t.split(":")[0])
    return f"{h - 24 if h > 24 else h}時"

# 団員(霞桜団)のGN/ユーザーID。個ランでの名前検索(users/search)を省いて即取得できる
# 出典: ゲームの団員一覧(2026-12-29時点の30名。ジータ脱退→ぬうたろう加入。09-30: Zako脱退→Cloud加入、皇杞枢は陽見恵凪に改名)
MEMBERS = [
    ("Laphis", 3052899), ("明蓮", 2090466), ("ibls", 2722700),
    ("ノイン", 8884374), ("ジーク", 4148920), ("yamato", 1240007),
    ("クラシック１", 3767386), ("えりゅ", 10408332), ("Ryan", 10219632), ("きぃ", 929001), ("はりま", 204160),
    ("幼女新撰組", 9727079), ("nao", 12607435), ("藤城真香", 27769761),
    ("さくらえび", 7628906), ("カノン", 16101483), ("だよだよめん", 6710599),
    ("すなっ", 3557547), ("D.N", 2569839),
    ("ルルフォン", 1490546), ("ねろそーす", 3740709), ("紅蘭", 16483149),
    ("陽見恵凪", 22967234), ("しびー", 23600641), ("風色幻想", 25557296),
    ("レン", 12275867), ("じゅりこ", 38776098), ("さとう", 31919490), ("Cloud", 4734544),
    ("ぬうたろう", 10983562),
]

_cache = {}
_cache_lock = threading.Lock()
# エントリ数上限(超えたら古い順に捨てる)。1件およそ110KB なので上限×110KB が概ねの上限メモリ。
# 時刻毎モード1回分(約18時刻×数ページ)を保持できないと2回目もキャッシュが効かない
CACHE_MAX = 1200
# 先読みで温めたURL。他の団員を何人も検索しても本人ぶんが押し出されないよう削除対象から外す
_pinned = set()
PIN_MAX = 600
NEG_TTL = 600     # 取得失敗(404や一時エラー)を覚えておく秒数。無駄な再取得を防ぐ
CTYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
          ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
          ".png": "image/png", ".ico": "image/x-icon", ".svg": "image/svg+xml"}
_pin_on = False


def _cache_put(url, now, data):
    """保存時に上限を超えたら古い順に削除(メモリ肥大の防止)。
    先読み済み(_pinned)のURLは残して、本人の時刻毎が常にキャッシュ命中で返るようにする"""
    with _cache_lock:
        _cache[url] = (now, data)
        if _pin_on and len(_pinned) < PIN_MAX:
            _pinned.add(url)
        if len(_cache) > CACHE_MAX:
            over = len(_cache) - CACHE_MAX
            old = sorted(_cache, key=lambda k: _cache[k][0])
            for k in (k for k in old if k not in _pinned):
                _cache.pop(k, None)
                over -= 1
                if over <= 0:
                    break


def get(url, ttl=180, slim=None):
    """GET with in-memory TTL cache.
    slim: レスポンスを保存前に間引く関数(巨大なランキングJSONをそのまま持たない)"""
    now = time.time()
    with _cache_lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < (ttl if hit[1] is not None else NEG_TTL):
            return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        data = json.loads(urllib.request.urlopen(req, timeout=25).read())
    except Exception:
        # 失敗も短時間キャッシュする。未収録の時刻(404)を毎回取り直すと、
        # 1画面で十数リクエストが毎回無駄になる(予選の19時で実測6.5秒)。
        # 一時的な失敗から復帰できるようTTLは短くしておく
        _cache_put(url, now, None)
        return None
    if slim:
        try:
            data = slim(data)
        except Exception:
            pass
    _cache_put(url, now, data)
    return data


def gbf_today():
    """古戦場の「今日」(JST・5時未満はまだ前日扱い)"""
    now = datetime.now(timezone(timedelta(hours=9)))
    if now.hour < 5:
        now -= timedelta(days=1)
    return now.date().isoformat()


def day_ttl(date):
    """確定した過去日のランキングは変化しないので長期キャッシュ(2時間)。当日は短め"""
    return 7200 if (date and date < gbf_today()) else 180


def _slim_guilds(d):
    """キャッシュ保存前に必要項目だけ残す(1件38KB→大幅圧縮)"""
    return {"data": [{"guild_id": x.get("guild_id"), "name": x.get("name"),
                      "point": x.get("point"), "rank": x.get("rank")}
                     for x in (d or {}).get("data") or []],
            "snapshots": (d or {}).get("snapshots") or []}


def rankings_page(raid, date, rank, time_=None, per_page=PAGE):
    q = {"raid_number": raid, "day": date, "rank": max(1, rank), "per_page": per_page}
    if time_:
        q["time"] = time_
    d = get(f"{GBF}/guilds/rankings?" + urllib.parse.urlencode(q),
            ttl=day_ttl(date), slim=_slim_guilds)
    return (d or {}).get("data") or []


def find_guild(raid, date, time_, gid=None, name=None, hint=300, max_pages=8):
    """rankingsから団を探す(hint近傍→拡張)。(point, rank, name, gid) or None
    1ページ500順位ぶんなので max_pages=8 で hint の前後およそ±2000位をカバーする"""
    base = ((hint - 1) // PAGE) * PAGE + 1
    order, tried = [base], set()
    for dd in range(PAGE, 24000, PAGE):
        order += [base + dd, base - dd]
    for s in order:
        if s < 1 or s > 30000 or s in tried:
            continue
        tried.add(s)
        for x in rankings_page(raid, date, s, time_):
            if (gid and x.get("guild_id") == gid) or (name and x.get("name") == name):
                return x["point"], x["rank"], x["name"], x["guild_id"]
        if len(tried) >= max_pages:
            break
    return None


def search_guild_by_name(name):
    """gbfdata全団検索API(/api/guilds/search)で同名団を全件取得。
    開催不参加や3000位圏外の団も拾える(イベントランキング走査では見つからない団も対応)。
    完全一致と部分一致を分けて返す。"""
    d = get(f"{GBF}/guilds/search?" + urllib.parse.urlencode({"q": name}), ttl=1800)
    data = (d or {}).get("data") or []
    exacts = [{"guild_id": g["guild_id"], "name": g["name"]} for g in data if g.get("name") == name]
    partial = [{"guild_id": g["guild_id"], "name": g["name"]} for g in data if g.get("name") != name]
    return exacts, partial[:8]


def raid_final_rank(rows, raid):
    """historiesから当該開催の最終(最大day_of)総合順位。不参加ならNone"""
    ev = [x for x in rows if x["raid_number"] == raid]
    if not ev:
        return None
    return max(ev, key=lambda x: x["day_of"])["rank"]


def prev_contrib(rows, raid, cur_do):
    """マッチング基準の前日貢献度(億)。本戦1日目=予選計、本戦2日目以降=前日の当日分"""
    ev = {r["day_of"]: r for r in rows if r["raid_number"] == raid}
    if cur_do in (5, 6, 7) and (cur_do - 1) in ev:
        return round(ev[cur_do - 1]["today_point"] / 1e8, 1)
    y = ev.get(1, {}).get("today_point", 0) + ev.get(2, {}).get("today_point", 0)
    return round(y / 1e8, 1) if y else None


def pages(urls, ttl):
    """複数ページを並列取得して元の順で返す。Renderは0.1CPUで往復も遅いため、
    数ページを逐次で待つとそれだけで数秒かかる(config が6.2秒→約1秒に改善)"""
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(urls)))) as ex:
        return list(ex.map(lambda u: get(u, ttl=ttl), urls))


def guild_histories(gid):
    rows = []
    for d in pages([f"{GBF}/guilds/{gid}/histories?page={pg}" for pg in range(1, 8)], 3600):
        data = (d or {}).get("data") or []
        if not data:
            break
        rows += data
    return rows


def guild_members(gid, raid=None, day=None):
    """公開している団の団員一覧と貢献度。非公開の団は404が返るので None。
    gbfdataの団員一覧は団が公開設定にしている場合のみ登録されている
    (上位団ほど非公開が多い)。dayを省くとその回の最新日が返る"""
    q = {}
    if raid:
        q["raid_number"] = raid
    if day:
        q["day"] = day
    url = f"{GBF}/guilds/{gid}/members" + ("?" + urllib.parse.urlencode(q) if q else "")
    d = get(url, ttl=day_ttl(day) if day else 900)
    if not d:
        return None
    rows = []
    for x in d.get("data") or []:
        r = x.get("ranking") or {}
        pt = r.get("point")
        rows.append({"user_id": x.get("user_id"), "name": x.get("name"),
                     "point": round(pt / 1e8, 1) if pt is not None else None,
                     "rank": r.get("rank"), "level": r.get("level")})
    rows.sort(key=lambda r: (r["point"] is None, -(r["point"] or 0)))
    known = [r["point"] for r in rows if r["point"] is not None]
    return {"rows": rows, "context": d.get("ranking_context") or {},
            "count": len(rows), "ranked": len(known),
            "total": round(sum(known), 1) if known else None,
            "top5": round(sum(sorted(known, reverse=True)[:5]), 1) if known else None}


def meta_for(raid=None):
    """開催情報(raid番号と日程表)。raid指定で過去回、無指定で最新回。
    古い回はborders APIに日程が無いため自団historiesから再構成する。"""
    url = f"{GBF}/users/borders" + (f"?raid_number={raid}" if raid else "")
    d = get(url, ttl=600)
    meta = (d or {}).get("meta") or {}
    latest = meta.get("latest_raid_number")
    rn = raid or latest or meta.get("raid_number")
    sched = meta.get("schedules") or []
    if not sched and rn:
        sched = [{"raid_number": rn, "day": r["day"], "day_of": r["day_of"]}
                 for r in sorted(guild_histories(OURS_GID), key=lambda x: x.get("day", ""))
                 if r["raid_number"] == rn]
    if not latest:
        d2 = get(f"{GBF}/users/borders", ttl=600)
        latest = ((d2 or {}).get("meta") or {}).get("latest_raid_number") or rn
    # gbfdataの latest_raid_number は開催初日になっても前回のまま残ることがある
    # (2026-09-21 18:58 時点で84回の日程は返るのに latest=83)。次回の日程が既に
    # 始まっていれば、それを最新として扱う(指定なしの表示と回一覧が今回に切り替わる)
    if latest:
        nx = _next_raid_started(latest)
        if nx:
            latest = nx["raid"]
            if not raid:
                rn, sched = nx["raid"], nx["schedules"]
    return {"raid": rn, "latest": latest, "schedules": sched}


def _next_raid_started(latest):
    """latest+1 の日程が返り、その初日が今日(JST)以前なら {"raid","schedules"}、それ以外は None"""
    d = get(f"{GBF}/users/borders?raid_number={latest + 1}", ttl=600)
    sched = ((d or {}).get("meta") or {}).get("schedules") or []
    if not sched:
        return None
    today = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")   # RenderはUTC
    if min(x["day"] for x in sched) <= today:
        return {"raid": latest + 1, "schedules": sched}
    return None


def raid_arg(q):
    v = (q.get("raid", [""])[0] or "").strip()
    return int(v) if v.isdigit() else None


def hourly_series(raid, date, base_point, gid, hint, with_rank=False):
    """1日分の毎時Day分series {time: 億}。with_rank=True なら (series, {time: 順位}) を返す。
    以前は時刻を1つずつ順に見て順位を引き継いでいたが、17時刻ぶんの往復を直列に待つため
    Render(0.1CPU・高レイテンシ)では1日あたり数秒かかっていた。団の順位は1日で大きく動かないので
    同じhintで並列に引き、取れなかった時刻だけ実測値の近傍で引き直す(個ランと同じ考え方)"""
    out, ranks = {}, {}

    def one(t):
        return t, find_guild(raid, date, t, gid=gid, hint=hint)

    with ThreadPoolExecutor(max_workers=8) as ex:
        for t, r in ex.map(one, HOURS):
            if r:
                out[t] = round((r[0] - base_point) / 1e8, 1)
                ranks[t] = r[1]
    miss = [t for t in HOURS if t not in out]
    if miss and ranks:                       # 実測できた順位の平均を起点に取り直す
        h2 = int(sum(ranks.values()) / len(ranks))

        def retry(t):
            return t, find_guild(raid, date, t, gid=gid, hint=h2, max_pages=12)

        with ThreadPoolExecutor(max_workers=8) as ex:
            for t, r in ex.map(retry, miss):
                if r:
                    out[t] = round((r[0] - base_point) / 1e8, 1)
                    ranks[t] = r[1]
    return (out, ranks) if with_rank else out


def day_base(hist_rows, raid, date):
    """dateの前日(=直前day_of)終了累計をhistoriesから"""
    ev = sorted([r for r in hist_rows if r["raid_number"] == raid], key=lambda r: r["day_of"])
    prev = None
    for r in ev:
        if r["day"] < date:
            prev = r
        elif r["day"] == date:
            break
    return prev["point"] if prev else 0


# ---------- API handlers ----------

def api_config(q):
    opp = ""
    if os.path.exists(OPP_FILE):
        opp = open(OPP_FILE).read().strip().splitlines()[0].strip() if open(OPP_FILE).read().strip() else ""
    m = meta_for(raid_arg(q))
    # 参加履歴に加え、最新回・選択中の回は必ず一覧に含める(開催直後で
    # まだ自団の履歴行が無くてもタブに出るように)。
    rset = {x["raid_number"] for x in guild_histories(OURS_GID)}
    rset |= {r for r in (m["raid"], m["latest"]) if r}
    # 第66回以前はgbfdataの収録に欠けが多く、選んでも中身が揃わないので出さない
    raids = sorted((r for r in rset if r >= MIN_RAID), reverse=True)
    return {"ours": OURS_NAME, "opponent": opp, "raid": m["raid"], "latest": m["latest"],
            "raids": raids, "schedules": m["schedules"],
            # 保存済みの対戦相手。画面が日付を選んだときに相手欄を自動で埋める。
            # サーバ側では従来どおり opp の明示指定を必須にしておく(黙って別の団を集計しない)
            "opponents": opp_for_raid(m["raid"]),
            "members": [{"name": n, "uid": u} for n, u in MEMBERS]}


def ratio_winprob(r, k=3.5):
    """貢献度比から勝率(0〜1)。比の3.5乗のロジスティックで、格差が大きいほど極端に振る。
    r=1→50%, 1.2→65%, 1.5→81%, 0.8→31%, 0.5→8%, 0.13(団1位級)→1%未満"""
    if not r or r <= 0:
        return 0.01
    try:
        p = r ** k
    except OverflowError:
        return 0.99
    return min(0.99, max(0.01, p / (1 + p)))


BANDS = [("朝", 8, 11), ("昼", 12, 16), ("夕", 17, 20), ("夜", 21, 24)]


def time_pattern(cum):
    """時刻毎累積(億)から時間帯配分と型を判定。
    朝型=朝に集中 / 夜型=夕夜に集中 / 終盤型=夜だけ跳ねる / 持久型=一日中平坦"""
    sp, prev = {}, 0
    for t in HOURS:
        v = cum.get(t)
        if v is not None:
            sp[t] = v - prev
            prev = v
    if not sp:
        return None
    band = {b[0]: 0.0 for b in BANDS}
    for t, v in sp.items():
        hh = int(t.split(":")[0])
        for name, lo, hi in BANDS:
            if lo <= hh <= hi:
                band[name] += max(0.0, v)
                break
    total = sum(band.values())
    if total <= 0:
        return None
    pct = {k: v / total * 100 for k, v in band.items()}
    # 4分割なので均等=25%。そこからの偏りで判定する
    if pct["夜"] >= 32:
        label, desc = "終盤型", "夜(21〜24時)に一気に伸ばす"
    elif pct["朝"] >= 33:
        label, desc = "朝型", "朝(8〜11時)に稼いで先行する"
    elif pct["夕"] + pct["夜"] >= 52:
        label, desc = "夜型", "夕方以降に追い上げる"
    elif max(pct.values()) - min(pct.values()) <= 12:
        label, desc = "持久型", "時速は控えめだが一日中走り続ける"
    elif pct["昼"] >= 33:
        label, desc = "日中型", "日中(12〜16時)に安定して走る"
    else:
        label, desc = "標準型", "特定の時間帯に偏りが少ない"
    return {"label": label, "desc": desc, "total": round(total, 1),
            "pct": {k: round(v) for k, v in pct.items()},
            "rest_ratio": {k: round(v / 100, 3) for k, v in pct.items()}}


def pattern_series(raid, date, gid, hint):
    """行動パターン用の1日ぶん series。07:00時点を基準にするので本戦・予選どちらの日でも
    「8時台からの時間帯配分」になる(予選2日目の0〜7時ぶんが朝に混ざらない)"""
    b = find_guild(raid, date, "07:00", gid=gid, hint=hint, max_pages=12)
    if not b:
        return {}
    return hourly_series(raid, date, b[0], gid, b[1])


def day1_pattern_series(raid, m, hist, gid, default_hint):
    """本戦1日目には前日実績が無いので前回の本戦4日目で代用する(2026-09-18 ユーザー指定)。
    前回不参加・圏外で取れなければ今回の予選2日目に落とす。戻り値は (series, 判定元ラベル)"""
    def rank_of(rn, day_of, default):
        rk = [r["rank"] for r in hist if r["raid_number"] == rn and r.get("day_of") == day_of]
        return rk[0] if rk else default

    try:
        pm = meta_for(raid - 1)
        d4 = [x["day"] for x in pm["schedules"] if x.get("day_of") == 7]
    except Exception:
        d4 = []
    if d4:
        sr = pattern_series(raid - 1, d4[0], gid, rank_of(raid - 1, 7, default_hint))
        if sr:
            return sr, "前回本戦4日目"
    y2 = [x["day"] for x in m["schedules"] if x.get("day_of") == 2]
    if y2:
        sr = pattern_series(raid, y2[0], gid, rank_of(raid, 2, default_hint))
        if sr:
            return sr, "予選2日目"
    return {}, None


def _speeds(series):
    sp, prev = {}, 0
    for t in HOURS:
        if t in series:
            sp[t] = round(series[t] - prev, 1)
            prev = series[t]
    return sp


def api_live(q):
    m = meta_for(raid_arg(q))
    raid = m["raid"]
    date = q.get("date", [None])[0]
    battle = [s for s in m["schedules"] if s.get("day_of", 0) >= 4]
    if not date:
        date = battle[-1]["day"] if battle else time.strftime("%Y-%m-%d")
    day_label = {s["day"]: f"本戦{s['day_of'] - 3}日目" for s in battle}
    past_n = int(q.get("past", ["0"])[0])
    past_dates = [s["day"] for s in battle if s["day"] < date][-past_n:] if past_n else []
    opp_q = (q.get("opp", [None])[0] or "").strip()
    if not opp_q:
        return {"error": "相手団情報を入力してください（団名 または 団ID）"}

    ours_hist = guild_histories(OURS_GID)
    cur_do = next((s["day_of"] for s in m["schedules"] if s["day"] == date), 99)
    opp_gid, opp_name = None, opp_q
    if re.fullmatch(r"\d{3,9}", opp_q):
        # 団ID直接指定(名前検索不要・確実)
        opp_gid = int(opp_q)
        rows = guild_histories(opp_gid)
        if rows:
            opp_name = rows[0].get("name", opp_q)
    elif opp_q:
        founds, partial = search_guild_by_name(opp_q)
        cand_src = founds if founds else partial
        if len(cand_src) > 1:
            # 同名団(または部分一致)が複数 → 前日(予選)貢献度と総合順位で選ばせる
            cands = []
            for g in cand_src:
                gh = guild_histories(g["guild_id"])
                cands.append({"gid": g["guild_id"], "name": g["name"],
                              "prev": prev_contrib(gh, raid, cur_do), "rank": raid_final_rank(gh, raid)})
            cands.sort(key=lambda c: (c["prev"] is None, c["rank"] is None, c["rank"] or 0))
            return {"candidates": cands, "prev_label": "予選(計)" if cur_do <= 4 else f"本戦{cur_do - 4}日目"}
        elif cand_src:
            opp_gid = cand_src[0]["guild_id"]
            opp_name = cand_src[0]["name"]
        else:
            return {"error": f"「{opp_q}」が見つかりません。団名を正確に入力するか、団IDで指定してください"}
    opp_hist = guild_histories(opp_gid) if opp_gid else []
    if not opp_hist:
        return {"error": f"「{opp_name}」は第{raid}回に参加していないため表示できません（団IDが正しいかご確認ください）"}

    # historiesの各日最終rankを探索起点に使う(どの順位帯の団でも高速・確実)。
    # 朝の順位は前日最終に近いので「対象日より前の直近日のrank」を優先。
    def hint_for(rows, d, default):
        days = sorted([(r["day"], r["rank"]) for r in rows if r["raid_number"] == raid])
        prev = [rk for dy, rk in days if dy < d]
        same = [rk for dy, rk in days if dy == d]
        # 過去日(確定済み)は、その日自身の確定順位を優先する。前日(インターバル等)の
        # 順位を使うと、その日大きく順位を上げた団で全時刻とも探索に失敗することがあった
        # (Gloriaが本戦1日目にインターバル8068位→793位まで動き、前日ヒントでは
        #  ±2000位ほどの探索網に一度も入らずopp側が丸ごと空になった。2026-09-25発見)
        return same[0] if same else (prev[-1] if prev else default)

    # 前日基準(Day分)を保証: historiesに前日が無ければ前日24:00ランキングから補完
    # (基準0のまま計算すると総貢献度が混ざり日次リードが狂うため)
    sched_days = sorted(s["day"] for s in m["schedules"])

    def base_for(hist, gid, d, hint):
        b = day_base(hist, raid, d)
        if b == 0 and gid:
            prevs = [x for x in sched_days if x < d]
            if prevs:
                r = find_guild(raid, prevs[-1], "24:00", gid=gid, hint=hint)
                if r:
                    b = r[0]
        return b

    def series_job(hist, gid, d, hint):
        return hourly_series(raid, d, base_for(hist, gid, d, hint), gid, hint)

    # 今日+過去日を並列取得(同じ2団を過去日にも遡って追う)
    jobs = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for d in [date] + past_dates:
            jobs[("ours", d)] = ex.submit(series_job, ours_hist, OURS_GID, d, hint_for(ours_hist, d, 250))
            if opp_gid:
                jobs[("opp", d)] = ex.submit(series_job, opp_hist, opp_gid, d, hint_for(opp_hist, d, 400))
        if cur_do == 4:                      # 本戦1日目は行動パターン用に前回本戦4日目も引く
            jobs[("ypat", "ours")] = ex.submit(day1_pattern_series, raid, m, ours_hist, OURS_GID, 250)
            if opp_gid:
                jobs[("ypat", "opp")] = ex.submit(day1_pattern_series, raid, m, opp_hist, opp_gid, 400)
        res = {k: f.result() for k, f in jobs.items()}

    ours = res.get(("ours", date), {})
    opp = res.get(("opp", date), {})

    # gbfdataは毎時データを直近2回ぶんしか持たない。開催中に見た内容を保存しておかないと
    # 後から追えなくなるので、相手を保存済みの本戦日は自動で写しておく。
    # 書き込みは画面を待たせないよう別スレッドで、増えたときだけ行う(log_save内で判定)
    archived = False
    saved_opp = opp_map().get(f"{raid}|{date}")
    if saved_opp and opp_gid:
        threading.Thread(target=log_save,
                         args=(raid, date, ours, opp, opp_name, opp_gid),
                         daemon=True).start()
    # gbfdataから消えていたら保存済みで代替する
    if not (any(v is not None for v in ours.values()) or any(v is not None for v in opp.values())):
        lg = log_get(raid, date)
        if lg:
            ours = {h: v for h, v in zip(HOURS, lg.get("o") or []) if v is not None}
            opp = {h: v for h, v in zip(HOURS, lg.get("p") or []) if v is not None}
            archived = bool(ours or opp)
    if not (any(v is not None for v in ours.values()) or any(v is not None for v in opp.values())):
        ah = archive_honsen(raid, date)          # 最後はリポジトリ内のアーカイブ(確定した回)
        if ah:
            hrs = ah.get("hours") or (archive_get(raid) or {}).get("hours") or HOURS
            ours = {h: v for h, v in zip(hrs, ah.get("o") or []) if v is not None}
            # 相手は保存した団と同じときだけ使う(別の団を入れたのに保存側の数字を出さない)
            if str(ah.get("opp_gid")) == str(opp_gid):
                opp = {h: v for h, v in zip(hrs, ah.get("p") or []) if v is not None}
            archived = bool(ours or opp)
    past = [{"date": d, "label": day_label.get(d, d),
             "ours": {"cum": res.get(("ours", d), {}), "speed": _speeds(res.get(("ours", d), {}))},
             "opp": {"cum": res.get(("opp", d), {}), "speed": _speeds(res.get(("opp", d), {}))}}
            for d in past_dates]

    # 参考情報: 両団の予選(合計)と対象日より前の本戦日毎貢献度(historiesのtoday_point=公式値)
    # 各行に日程終了時点の団総合順位(historiesのrank)も添える
    lbl = {4: "本戦1日目", 5: "本戦2日目", 6: "本戦3日目", 7: "本戦4日目"}
    o_ev = {x["day_of"]: x["today_point"] / 1e8 for x in ours_hist if x["raid_number"] == raid}
    p_ev = {x["day_of"]: x["today_point"] / 1e8 for x in opp_hist if x["raid_number"] == raid}
    o_rank = {x["day_of"]: x["rank"] for x in ours_hist if x["raid_number"] == raid}
    p_rank = {x["day_of"]: x["rank"] for x in opp_hist if x["raid_number"] == raid}
    # 予選も当日分(1日目/2日目)で表示。本戦は today_point がそのまま当日分
    ylbl = {1: "予選1日目", 2: "予選2日目", 3: "インターバル"}
    ref = []
    for do in (1, 2, 3):
        if do in o_ev or do in p_ev:
            ref.append({"label": ylbl[do],
                        "ours": round(o_ev.get(do, 0), 1),
                        "opp": round(p_ev[do], 1) if do in p_ev else None,
                        "ours_rank": o_rank.get(do), "opp_rank": p_rank.get(do)})
    for do in range(4, cur_do):
        if do in o_ev or do in p_ev:
            ref.append({"label": lbl.get(do, str(do)),
                        "ours": round(o_ev.get(do, 0), 1),
                        "opp": round(p_ev[do], 1) if do in p_ev else None,
                        "ours_rank": o_rank.get(do), "opp_rank": p_rank.get(do)})

    # ---- 相手方針判定(時速ベース) & 行動パターン ----
    # 本日勝率予想は 2026-09-18 にユーザー指定で廃止。残り時間・最高時速・行動パターン・
    # 過去ペースで組む版まで作ったが表示しない判断。復活させるなら dc09bf4 を参照
    forecast = None
    common = [t for t in HOURS if t in ours and t in opp]
    if opp_gid and common:
        hk = common[-1]
        idx = HOURS.index(hk)
        elapsed = idx + 1
        p_now = opp[hk]
        prev_day = past[-1] if past else None
        o_sp, p_sp = _speeds(ours), _speeds(opp)

        # 相手方針: 直近2hの時速 vs 前日同時間帯の時速
        policy = None
        recent = [p_sp[t] for t in common[-2:] if t in p_sp]
        if recent and prev_day:
            y_sp = _speeds(prev_day["opp"]["cum"])
            y_recent = [y_sp[t] for t in common[-2:] if t in y_sp]
            if y_recent and sum(y_recent) > 0:
                pr = sum(recent) / sum(y_recent)
                pct = round(pr * 100)
                today_avg = p_now / max(1, elapsed)
                if idx >= 10 and sum(recent) / len(recent) > 1.3 * today_avg:
                    policy = {"label": "終盤爆発中⚠", "pct": pct, "tone": "bad"}
                elif pct >= 115:
                    policy = {"label": "全開(前日超)", "pct": pct, "tone": "bad"}
                elif pct >= 85:
                    policy = {"label": "通常運転", "pct": pct, "tone": "mid"}
                elif pct >= 55:
                    policy = {"label": "減速(手抜き?)", "pct": pct, "tone": "good"}
                else:
                    policy = {"label": "撤退モード", "pct": pct, "tone": "good"}

        # 時間帯パターン: 前日の丸一日ぶんで判定する。当日の推移で判定すると朝〜夕方は
        # 全団「朝型 朝100%」になり意味が無いので、当日ぶんでは判定しない(2026-09-18)。
        # 本戦1日目は前日が無いので予選2日目(8時以降)で代用する
        o_pat = p_pat = None
        pat_note = None
        src = None                           # どの分岐にも入らない日(過去比較なしの本戦2〜4日目)もある
        if prev_day:
            o_pat = time_pattern(prev_day["ours"]["cum"])
            p_pat = time_pattern(prev_day["opp"]["cum"])
            src = "前日"                     # 「本戦1日目」より「前日」の方が一目で分かる
        elif cur_do == 4:                    # 自団と相手で判定元が違い得る(相手が前回不参加など)
            for key, name in (("ypat", "ours"), ("ypat", "opp")):
                sr, src = res.get((key, name)) or ({}, None)
                pat = time_pattern(sr)
                if pat:
                    pat["src"] = src
                if name == "ours":
                    o_pat = pat
                else:
                    p_pat = pat
            src = None
        else:
            pat_note = "過去比較を「前日」にすると前日の型を表示"
        if src:
            for x in (o_pat, p_pat):
                if x:
                    x["src"] = src
        if not (o_pat or p_pat) and not pat_note:
            pat_note = "前日実績なし"

        forecast = {"policy": policy, "ours_pattern": o_pat, "opp_pattern": p_pat,
                    "pattern_note": pat_note}

    # 過去開催の総合順位推移(最終day_ofのrank)
    # 直近3開催の 予選→本戦1〜4 の総合順位推移
    RK_DAYS = [(2, "予選"), (4, "本1"), (5, "本2"), (6, "本3"), (7, "本4")]
    rk3 = sorted({x["raid_number"] for x in ours_hist} | {x["raid_number"] for x in opp_hist},
                 reverse=True)[:3][::-1]

    def rank_at(rows):
        return {(x["raid_number"], x["day_of"]): x["rank"] for x in rows}
    o_at, p_at = rank_at(ours_hist), rank_at(opp_hist)
    rank_history = []
    for rn in rk3:
        for do, dl in RK_DAYS:
            o, p = o_at.get((rn, do)), p_at.get((rn, do))
            if o is None and p is None:
                continue
            rank_history.append({"label": f"{rn}回{dl}", "raid": rn, "day_of": do,
                                 "ours": o, "opp": p})

    return {"date": date, "raid": raid, "hours": HOURS, "label": day_label.get(date, date),
            "ours": {"name": OURS_NAME, "cum": ours, "speed": _speeds(ours)},
            "opp": {"name": opp_name or "", "gid": opp_gid, "cum": opp, "speed": _speeds(opp)},
            "past": past, "ref": ref, "forecast": forecast, "rank_history": rank_history,
            # gbfdataから消えていて保存済みで代替したか(画面に出典を明示するため)
            "archived": archived}


def _resolve_guild(query, raid, cur_do):
    """団名またはIDを団IDに解決する。同名団が複数なら候補一覧を返す(呼び出し側で判定)。
    観戦(api_watch)・ライブ・サーチで同じ考え方を使い回す"""
    query = (query or "").strip()
    if not query:
        return None, None, None   # gid, name, candidates
    if re.fullmatch(r"\d{3,9}", query):
        gid = int(query)
        rows = guild_histories(gid)
        name = rows[0].get("name", query) if rows else query
        return gid, name, None
    exacts, partial = search_guild_by_name(query)
    cand_src = exacts if exacts else partial
    if len(cand_src) > 1:
        cands = []
        for g in cand_src:
            gh = guild_histories(g["guild_id"])
            cands.append({"gid": g["guild_id"], "name": g["name"],
                          "prev": prev_contrib(gh, raid, cur_do), "rank": raid_final_rank(gh, raid)})
        cands.sort(key=lambda c: (c["prev"] is None, c["rank"] is None, c["rank"] or 0))
        return None, None, cands
    if cand_src:
        return cand_src[0]["guild_id"], cand_src[0]["name"], None
    return None, None, []   # 空リスト=見つからなかった(candidatesと区別)


def api_watch(q):
    """観戦: 霞桜団を介さず、任意の2団の本戦当日ぶん貢献度・時速・総合順位を比較する。
    ライブタブと同じ hourly_series/day_base をそのまま使い回す(計算ロジックは同じ)"""
    raid = raid_arg(q) or meta_for()["raid"]
    m = meta_for(raid)
    battle = [s for s in m["schedules"] if s.get("day_of", 0) >= 4]
    date = (q.get("date", [None])[0] or "").strip()
    if not date:
        date = battle[-1]["day"] if battle else time.strftime("%Y-%m-%d")
    cur_do = next((s["day_of"] for s in m["schedules"] if s["day"] == date), 7)
    day_label = {s["day"]: f"本戦{s['day_of'] - 3}日目" for s in battle}

    a_q = (q.get("a", [""])[0] or "").strip()
    b_q = (q.get("b", [""])[0] or "").strip()
    if not (a_q and b_q):
        return {"error": "2つの団名または団IDを入力してください"}

    gid_a, name_a, cand_a = _resolve_guild(a_q, raid, cur_do)
    if cand_a is not None:
        if not cand_a:
            return {"error": f"「{a_q}」が見つかりません。団名を正確に入力するか、団IDで指定してください"}
        return {"candidates": cand_a, "which": "a", "prev_label": f"本戦{cur_do - 4}日目" if cur_do >= 4 else "予選(計)"}
    gid_b, name_b, cand_b = _resolve_guild(b_q, raid, cur_do)
    if cand_b is not None:
        if not cand_b:
            return {"error": f"「{b_q}」が見つかりません。団名を正確に入力するか、団IDで指定してください"}
        return {"candidates": cand_b, "which": "b", "prev_label": f"本戦{cur_do - 4}日目" if cur_do >= 4 else "予選(計)"}

    hist_a, hist_b = guild_histories(gid_a), guild_histories(gid_b)

    def hint_for(rows, d, default):
        days = sorted([(r["day"], r["rank"]) for r in rows if r["raid_number"] == raid])
        prev = [rk for dy, rk in days if dy < d]
        same = [rk for dy, rk in days if dy == d]
        return same[0] if same else (prev[-1] if prev else default)

    base_a = day_base(hist_a, raid, date)
    base_b = day_base(hist_b, raid, date)
    with ThreadPoolExecutor(max_workers=2) as ex:
        fa = ex.submit(hourly_series, raid, date, base_a, gid_a, hint_for(hist_a, date, 300), True)
        fb = ex.submit(hourly_series, raid, date, base_b, gid_b, hint_for(hist_b, date, 300), True)
        (ser_a, rank_a), (ser_b, rank_b) = fa.result(), fb.result()
    sp_a, sp_b = _speeds(ser_a), _speeds(ser_b)
    common = [t for t in HOURS if t in ser_a and t in ser_b]
    last = common[-1] if common else None

    def peak(sp):
        vals = {t: v for t, v in sp.items() if v is not None}
        return max(vals.items(), key=lambda kv: kv[1]) if vals else (None, None)

    pk_a, pk_b = peak(sp_a), peak(sp_b)
    return {"raid": raid, "date": date, "label": day_label.get(date, date), "hours": HOURS,
            "a": {"gid": gid_a, "name": name_a, "cum": ser_a, "speed": sp_a, "rank": rank_a,
                  "peak": pk_a[1], "peak_time": pk_a[0]},
            "b": {"gid": gid_b, "name": name_b, "cum": ser_b, "speed": sp_b, "rank": rank_b,
                  "peak": pk_b[1], "peak_time": pk_b[0]},
            "lead": (round(ser_a[last] - ser_b[last], 1) if last else None),
            "last": last}


def api_scout(q):
    query = (q.get("q", [""])[0] or "").strip()
    if not query:
        return {"error": "団名または団IDを入力してください"}
    m = meta_for(raid_arg(q))
    raid = m["raid"]
    sched = {s["day_of"]: s["day"] for s in m["schedules"]}
    last_battle_date = sched.get(7) or sched.get(6) or sched.get(5) or sched.get(4)

    # 同名団の絞り込みに使う「前日」の基準。⚠️以前は常に最終日(本戦4日目)を基準にしていて、
    # 開催中(今回なら本戦2日目)でも「本戦3日目」の貢献度を表示していた(未来の存在しない日で、
    # たまたま直近の実データにフォールバックしていた模様)。開催中は今日を、開催期間外
    # (開催前・終了後)は最終日を基準にする
    today = gbf_today()
    cur_do = next((s["day_of"] for s in m["schedules"] if s["day"] == today), None)
    if cur_do is None:
        cur_do = next((s["day_of"] for s in m["schedules"] if s["day"] == last_battle_date), 7)
    gid, gname = None, None
    if re.fullmatch(r"\d{3,9}", query):
        gid = int(query)
        rows = guild_histories(gid)
        if rows:
            gname = rows[0].get("name")
    else:
        exacts, partial = search_guild_by_name(query)
        cand_src = exacts if exacts else partial
        if len(cand_src) > 1:
            cands = []
            for g in cand_src:
                gh = guild_histories(g["guild_id"])
                cands.append({"gid": g["guild_id"], "name": g["name"],
                              "prev": prev_contrib(gh, raid, cur_do), "rank": raid_final_rank(gh, raid)})
            cands.sort(key=lambda c: (c["prev"] is None, c["rank"] is None, c["rank"] or 0))
            return {"candidates": cands, "prev_label": "予選(計)" if cur_do <= 4 else f"本戦{cur_do - 4}日目"}
        elif cand_src:
            gid, gname = cand_src[0]["guild_id"], cand_src[0]["name"]
    if not gid:
        return {"error": f"「{query}」が見つかりません。団名を正確に入力するか、団IDで指定してください"}

    rows = guild_histories(gid)
    if not rows and gname is None:
        return {"error": "履歴が取得できませんでした"}
    gname = gname or rows[0].get("name", f"ID{gid}")

    ours_rows = guild_histories(OURS_GID)

    def event_summary(r):
        ev = {x["day_of"]: x for x in rows if x["raid_number"] == r}
        if not ev:
            return None
        last = ev[max(ev)]
        oev = {x["day_of"]: x for x in ours_rows if x["raid_number"] == r}
        olast = oev[max(oev)] if oev else None
        daily = {do: round(ev[do]["today_point"] / 1e8, 1) for do in sorted(ev)}
        odaily = {do: round(oev[do]["today_point"] / 1e8, 1) for do in sorted(oev)}
        return {"raid": r, "daily": daily,
                "total": round(last["point"] / 1e8, 1), "final_rank": last["rank"],
                "ours_total": round(olast["point"] / 1e8, 1) if olast else None,
                "ours_rank": olast["rank"] if olast else None,
                # 本戦(day_of 4〜7)のみの貢献度
                "honsen": round(sum(v for do, v in daily.items() if do >= 4), 1),
                "ours_honsen": round(sum(v for do, v in odaily.items() if do >= 4), 1) if odaily else None,
                "honsen_days": {do: daily.get(do) for do in range(4, 8) if do in daily},
                "ours_honsen_days": {do: odaily.get(do) for do in range(4, 8) if do in odaily}}

    raids = sorted({x["raid_number"] for x in rows}, reverse=True)
    events = [e for e in (event_summary(r) for r in raids[:6]) if e]

    # 勝率の基準: 直近3開催(現開催含む・両団に本戦データがある回)の本戦日毎平均
    h_raids = sorted({x["raid_number"] for x in rows if x["day_of"] >= 4}
                     & {x["raid_number"] for x in ours_rows if x["day_of"] >= 4},
                     reverse=True)[:3]
    pv = [x["today_point"] / 1e8 for x in rows
          if x["raid_number"] in h_raids and x["day_of"] >= 4]
    past_avg = round(sum(pv) / len(pv), 1) if pv else None

    # 自団との比較
    ours_ev = {x["day_of"]: x for x in ours_rows if x["raid_number"] == raid}
    opp_ev = {x["day_of"]: x for x in rows if x["raid_number"] == raid}
    compare = []
    lbl = {1: "予選1日目", 2: "予選2日目", 3: "インターバル", 4: "本戦1日目", 5: "本戦2日目", 6: "本戦3日目", 7: "本戦4日目"}
    for do in sorted(set(ours_ev) | set(opp_ev)):
        compare.append({"label": lbl.get(do, str(do)),
                        "ours": round(ours_ev[do]["today_point"] / 1e8, 1) if do in ours_ev else None,
                        "opp": round(opp_ev[do]["today_point"] / 1e8, 1) if do in opp_ev else None})

    ours_pv = [x["today_point"] / 1e8 for x in ours_rows
               if x["raid_number"] in h_raids and x["day_of"] >= 4]
    ours_avg = round(sum(ours_pv) / len(ours_pv), 1) if ours_pv else None
    winrate = None
    if past_avg and ours_avg:
        winrate = round(100 * ratio_winprob(ours_avg / past_avg))

    # 勝率の補足は%と同じ基準で数える(本戦の各日・直近3開催)。
    # 総貢献度で数えると予選も含まれ、%(本戦日毎平均)と食い違って見える
    win_days = tot_days = 0
    for r in h_raids:
        oev = {x["day_of"]: x for x in ours_rows if x["raid_number"] == r and x["day_of"] >= 4}
        pev = {x["day_of"]: x for x in rows if x["raid_number"] == r and x["day_of"] >= 4}
        for do in sorted(set(oev) & set(pev)):
            tot_days += 1
            if oev[do]["today_point"] > pev[do]["today_point"]:
                win_days += 1
    win_note = {"raids": len(h_raids), "days": tot_days, "wins": win_days} if tot_days else None

    # 本戦中なら「前日」の両団貢献度(マッチング基準の日)
    prev_day = None
    if 4 <= cur_do <= 7:
        pd = cur_do - 1 if cur_do > 4 else None      # 本戦2日目以降は前日=本戦の前日
        if pd and (pd in ours_ev or pd in opp_ev):
            o = round(ours_ev[pd]["today_point"] / 1e8, 1) if pd in ours_ev else None
            p = round(opp_ev[pd]["today_point"] / 1e8, 1) if pd in opp_ev else None
            prev_day = {"label": lbl.get(pd, str(pd)), "ours": o, "opp": p,
                        "diff": round(o - p, 1) if (o is not None and p is not None) else None}
        elif cur_do == 4:                             # 本戦1日目の前日相当=予選合計
            o = round(sum(ours_ev[d]["today_point"] for d in (1, 2) if d in ours_ev) / 1e8, 1)
            p = round(sum(opp_ev[d]["today_point"] for d in (1, 2) if d in opp_ev) / 1e8, 1) if opp_ev else None
            prev_day = {"label": "予選(計)", "ours": o, "opp": p,
                        "diff": round(o - p, 1) if p is not None else None}

    # 直近3開催の 予選→本戦1〜4 の総合順位推移(ライブと同じ粒度)
    RK_DAYS = [(2, "予選"), (4, "本1"), (5, "本2"), (6, "本3"), (7, "本4")]
    rk3 = sorted({x["raid_number"] for x in ours_rows} | {x["raid_number"] for x in rows},
                 reverse=True)[:3][::-1]
    o_at = {(x["raid_number"], x["day_of"]): x["rank"] for x in ours_rows}
    p_at = {(x["raid_number"], x["day_of"]): x["rank"] for x in rows}
    rank_history = []
    for rn in rk3:
        for do, dl in RK_DAYS:
            o, p = o_at.get((rn, do)), p_at.get((rn, do))
            if o is None and p is None:
                continue
            # raid は画面側が開催回ごとの見出しを作るのに使う(ライブ側と同じ形に揃える)
            rank_history.append({"label": f"{rn}回{dl}", "raid": rn, "ours": o, "opp": p})

    return {"name": gname, "gid": gid, "url": f"https://game.granbluefantasy.jp/#guild/detail/{gid}",
            "events": events, "past_avg": past_avg, "ours_avg": ours_avg,
            "winrate": winrate, "win_note": win_note,
            "compare": compare, "cur_do": cur_do, "prev_day": prev_day,
            "members": guild_members(gid, raid),
            "ours_name": OURS_NAME, "rank_history": rank_history}


def api_scout_speed(q):
    """サーチの時速分析: 本戦各日の 最高時速/平均時速 を両団ぶん(重いので別API)。
    今回開催の本戦1〜4日目のうち終わった日ぶんに加え、前回開催の本戦1〜3日目
    (両団それぞれの過去実績。対戦相手は前回と同じとは限らない)を比較材料として添える。
    ⚠️ gbfdataの団毎時データは2開催ぶんしか残らないため前回までしか遡れない"""
    raid = raid_arg(q) or meta_for()["raid"]
    v = (q.get("gid", [""])[0] or "").strip()
    if not v.isdigit():
        return {"error": "団IDが必要です"}
    gid = int(v)
    m = meta_for(raid)
    days = [(s["day_of"], s["day"]) for s in sorted(m["schedules"], key=lambda s: s["day_of"])
            if s["day_of"] >= 4]
    ours_hist, opp_hist = guild_histories(OURS_GID), guild_histories(gid)
    prev_sched = {s["day_of"]: s["day"] for s in meta_for(raid - 1)["schedules"]}
    # 今回まだ起きていない日程だけ前回の同じ日程で予習する(今回ある日は自団のデータがあるので
    # 前回は不要。本戦1日目時点なら前回本戦2〜4、2日目が終われば前回3〜4だけになる)
    done_dos = {do for do, _ in days if do <= max((x[0] for x in days), default=0)}
    prev_days = [(do, prev_sched[do]) for do in (4, 5, 6, 7)
                 if do in prev_sched and do not in done_dos]

    def hint_of(rows, rn, do, default):
        ev = {x["day_of"]: x for x in rows if x["raid_number"] == rn}
        return (ev.get(do) or ev.get(do - 1) or {}).get("rank") or default

    def stats(item):
        rn, do, date, rows_, g, dflt = item
        ser = hourly_series(rn, date, day_base(rows_, rn, date), g, hint_of(rows_, rn, do, dflt))
        sp = _speeds(ser)
        # 本戦は7時開始なので08:00も7→8時の正当な1時間ぶん(⚠️以前は日始として除外していたが、
        # 開始直後は温存を吐き出す団が多く実際にここが最高時速になることが多い。除外すると
        # 実際の最高値より低い値を「最高時速」として出してしまっていた。ライブ画面側は
        # 2026-09-19頃に同じ理由で修正済みで、こちらは直し忘れていた)
        vals = [v for t, v in sp.items() if v is not None and v > 0]
        if not vals:
            return None
        peak = max(sp.items(), key=lambda kv: (kv[1] if kv[1] is not None else -1))
        return {"max": round(max(vals), 1), "avg": round(sum(vals) / len(vals), 1), "peak_time": peak[0]}

    jobs = []
    for do, date in days:
        jobs.append((raid, do, date, ours_hist, OURS_GID, 250))
        jobs.append((raid, do, date, opp_hist, gid, 400))
    for do, date in prev_days:
        jobs.append((raid - 1, do, date, ours_hist, OURS_GID, 250))
        jobs.append((raid - 1, do, date, opp_hist, gid, 400))
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(stats, jobs))
    out = []
    for i, (do, date) in enumerate(days):
        o, p = res[i * 2], res[i * 2 + 1]
        if o or p:
            out.append({"label": f"本戦{do - 3}", "day_of": do,
                        "ours_max": (o or {}).get("max"), "ours_avg": (o or {}).get("avg"),
                        "opp_max": (p or {}).get("max"), "opp_avg": (p or {}).get("avg")})
    n = len(days)
    for i, (do, date) in enumerate(prev_days):
        o, p = res[n * 2 + i * 2], res[n * 2 + i * 2 + 1]
        if o or p:
            out.append({"label": f"前回本戦{do - 3}", "day_of": do, "prev": True,
                        "ours_max": (o or {}).get("max"), "ours_avg": (o or {}).get("avg"),
                        "opp_max": (p or {}).get("max"), "opp_avg": (p or {}).get("avg")})

    # 前日(マッチング基準の日)の時刻毎比較。本戦1日目が対象なら前日=予選なので日別で返す
    sched = {s["day_of"]: s["day"] for s in m["schedules"]}
    cur_do = max((s["day_of"] for s in m["schedules"] if s["day"] in
                  {x["day"] for x in ours_hist if x["raid_number"] == raid}), default=7)
    prev = None
    pdo = cur_do - 1
    if 4 <= pdo <= 7 and sched.get(pdo):
        pdate = sched[pdo]

        def ser(rows_, g, dflt):
            return hourly_series(raid, pdate, day_base(rows_, raid, pdate), g,
                                 hint_of(rows_, pdo, dflt), with_rank=True)
        with ThreadPoolExecutor(max_workers=2) as ex:
            fo = ex.submit(ser, ours_hist, OURS_GID, 250)
            fp = ex.submit(ser, opp_hist, gid, 400)
            (o_ser, o_rk), (p_ser, p_rk) = fo.result(), fp.result()
        prev = {"mode": "hourly", "label": f"本戦{pdo - 3}日目", "times": HOURS,
                "ours": {"cum": o_ser, "speed": _speeds(o_ser), "rank": o_rk},
                "opp": {"cum": p_ser, "speed": _speeds(p_ser), "rank": p_rk}}
    elif pdo == 3 or cur_do == 4:
        # 前日=予選: 予選1日目/2日目の日別で比較
        oe = {x["day_of"]: x for x in ours_hist if x["raid_number"] == raid}
        pe = {x["day_of"]: x for x in opp_hist if x["raid_number"] == raid}
        rows_ = []
        for do, dl in ((1, "予選1日目"), (2, "予選2日目"), (3, "インターバル")):
            if do in oe or do in pe:
                rows_.append({"label": dl,
                              "ours": round(oe[do]["today_point"] / 1e8, 1) if do in oe else None,
                              "opp": round(pe[do]["today_point"] / 1e8, 1) if do in pe else None})
        if rows_:
            prev = {"mode": "daily", "label": "予選", "rows": rows_}
    return {"raid": raid, "days": out, "ours_name": OURS_NAME, "prev": prev}


def _snapshot_times(raid, date):
    """その予選日の利用可能スナップショット時刻を昇順で返す(20:00〜30:00等)"""
    d = get(f"{GBF}/guilds/rankings?" + urllib.parse.urlencode(
        {"raid_number": raid, "day": date, "rank": 300, "per_page": 1}))
    ts = sorted({s["time"] for s in (d or {}).get("snapshots", [])
                 if s.get("day") == date and s.get("time")},
                key=lambda t: int(t.split(":")[0]))
    return ts


def yosen_series(raid, dates, ours_hint=120):
    """予選(dates=予選1,2日目)を連続タイムラインで 自団cum/rank と 300位cum を収集(並列)"""
    # 予選は「1日目19時開始 〜 2日目24時(翌0時)終了」。gbfdataは20:00〜30:00表記なので
    # 開始19時を先頭に足し、最終日は24:00までに切り詰める(以降の余剰スナップは除外)。
    o_cum, o_rank, b_cum, labels = {}, {}, {}, []
    snaps = []
    for i, date in enumerate(dates):
        real = _snapshot_times(raid, date)
        times = real
        if i == 0 and "19:00" not in times:
            times = ["19:00"] + times      # 1日目の開始19時はgbfdata未収録。軸のために足すだけ
        if i == len(dates) - 1:
            times = [t for t in times if int(t.split(":")[0]) <= 24]
        for t in times:
            key = f"{date} {t}"
            labels.append((key, hour_label(t)))
            snaps.append((key, date, t, t in real))

    def one(item):
        key, date, t, exists = item
        res = {"key": key}
        if not exists:
            return res          # 軸のために足した合成時刻。取得しても404なので省く
                                # (19:00は2日目には実在するので時刻名で判定してはいけない)

        def border():
            # ttl未指定だと既定180秒になり、確定した過去回でも毎回取り直していた
            return get(f"{GBF}/guilds/rankings?" + urllib.parse.urlencode(
                {"raid_number": raid, "day": date, "rank": 300, "per_page": 1, "time": t}),
                ttl=day_ttl(date))

        def ours():
            return find_guild(raid, date, t, gid=OURS_GID, name=OURS_NAME,
                              hint=ours_hint, max_pages=12)

        with ThreadPoolExecutor(max_workers=2) as ex2:   # 2本の通信を直列に待たない
            fb, fo = ex2.submit(border), ex2.submit(ours)
            bd, r = fb.result(), fo.result()
        if bd and bd.get("data"):
            res["b"] = round(bd["data"][0]["point"] / 1e8, 1)
        if r:
            res["o"], res["r"] = round(r[0] / 1e8, 1), r[1]
        return res

    with ThreadPoolExecutor(max_workers=10) as ex:
        for res in ex.map(one, snaps):
            if "b" in res:
                b_cum[res["key"]] = res["b"]
            if "o" in res:
                o_cum[res["key"]], o_rank[res["key"]] = res["o"], res["r"]
    # データが全く無いキー(存在しない19:00等)は除外
    labels = [(k, l) for k, l in labels if k in b_cum or k in o_cum]
    keys = [k for k, _ in labels]

    def speed(cum):
        sp, prev = {}, 0
        for k in keys:
            if k in cum:
                sp[k] = round(cum[k] - prev, 1)
                prev = cum[k]
        return sp
    return {"keys": keys, "labels": [l for _, l in labels],
            "ours": {"cum": o_cum, "rank": o_rank, "speed": speed(o_cum)},
            "border": {"cum": b_cum, "speed": speed(b_cum)}}


# ---------- gbfranking フォールバック(予選) ----------
# 2026-09-21 第84回初日: gbfdataが20時を過ぎても第84回の収集を始めず、予選タブが空のままだった。
# gbfranking(ev084.gbfranking.com)は10分毎に団ランキング2500位ぶんを静的JSON(gzip)で公開して
# いるので、そこから自団と300位を拾って毎時の点を補う。毎時0〜30分の最初のスナップショットを
# 「HH:00」の値として扱う(数分ぶん多めに出るが、gbfdata未収録時のみの代替)。
# 集めた点は予選アーカイブ(ylog)にも保存するので、再起動しても残る。
_gr_points = {}            # raid → {key: {"o": 億, "r": 順位, "b": 億}}
_gr_lock = threading.Lock()


def gr_fetch(raid):
    """gbfrankingの最新団ランキング。{"at": "YYYY-MM-DD HH:MM", "guilds": [...]} or None"""
    import gzip
    url = f"https://ev{raid:03d}.gbfranking.com/guild-data.json.gz"
    now = time.time()
    with _cache_lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < (50 if hit[1] is not None else 60):
            return hit[1]
    try:
        # CDNが最大10分古いものを返す(max-age=600)ので、クエリで毎回取り直す
        req = urllib.request.Request(url + f"?t={int(now)}", headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=25).read()
        d = json.loads(gzip.decompress(raw))
        lk = next(k for k in d if k.startswith("/api/guild/ranking/latest"))
        r = d[lk]
        out = {"at": r.get("after"), "guilds": [
            {"gid": g.get("guild_id"), "rank": g.get("rank"), "point": g.get("score")}
            for g in r.get("guilds") or []]}
    except Exception:
        out = None
    _cache_put(url, now, out)
    return out


def gr_key(sched, at):
    """gbfrankingの時刻(実時間)を予選のキー("予選1日目の日付 HH:00"、深夜は25:00〜30:00)に。
    スナップショットの時刻は 19:55, 20:05, 20:24 のように揃っていないので、毎時0〜30分の
    最初に見えたものをその時刻の値にする(3分毎に見るので実際はほぼ0〜10分)"""
    days = {x["day_of"]: x["day"] for x in sched}
    d1, d2 = days.get(1), days.get(2)
    if not (d1 and d2 and at):
        return None
    date, hm = at.split(" ")
    h, m = int(hm[:2]), int(hm[3:5])
    if m > 30:
        return None
    if date == d1 and h >= 19:
        return f"{d1} {h:02d}:00"
    if date == d2 and h < 7:
        return f"{d1} {h + 24:02d}:00"
    if date == d2 and 7 <= h <= 23:
        return f"{d2} {h:02d}:00"
    if date > d2 and h == 0:
        return f"{d2} 24:00"
    return None


def gr_collect(raid, sched):
    """gbfrankingから1点拾って _gr_points に足す。新しい点が入ったら True"""
    r = gr_fetch(raid)
    if not r:
        return False
    key = gr_key(sched, r["at"])
    if not key:
        return False
    ours = next((g for g in r["guilds"] if g["gid"] == OURS_GID), None)
    b300 = next((g for g in r["guilds"] if g["rank"] == 300), None)
    if not (ours or b300):
        return False
    pt = {}
    if ours and ours["point"] is not None:
        pt["o"], pt["r"] = round(ours["point"] / 1e8, 1), ours["rank"]
    if b300 and b300["point"] is not None:
        pt["b"] = round(b300["point"] / 1e8, 1)
    with _gr_lock:
        cur = _gr_points.setdefault(raid, {})
        if key in cur:
            return False
        cur[key] = pt
    return True


def gr_series(raid):
    """_gr_points を yosen_series と同じ形に(キーは日付→時刻順)"""
    with _gr_lock:
        pts = dict(_gr_points.get(raid) or {})
    if not pts:
        return None
    keys = sorted(pts, key=lambda k: (k.split(" ")[0], int(k.split(" ")[1].split(":")[0])))
    oc = {k: v["o"] for k, v in pts.items() if "o" in v}
    orank = {k: v["r"] for k, v in pts.items() if "r" in v}
    bc = {k: v["b"] for k, v in pts.items() if "b" in v}

    def spd(cum):
        out, prev = {}, 0.0
        for k in keys:
            if k in cum:
                out[k] = round(cum[k] - prev, 1)
                prev = cum[k]
        return out
    return {"keys": keys, "labels": [hour_label(k.split(" ")[1]) for k in keys],
            "ours": {"cum": oc, "rank": orank, "speed": spd(oc)},
            "border": {"cum": bc, "speed": spd(bc)}}


def merge_yosen(base, extra):
    """gbfdataの系列(base)に無いキーを extra(gbfranking/アーカイブ)で補う。速度は結合後に引き直す"""
    if not extra:
        return base
    if not base or not base.get("keys"):
        base = {"keys": [], "labels": [], "ours": {"cum": {}, "rank": {}, "speed": {}},
                "border": {"cum": {}, "speed": {}}}
    keys = set(base["keys"]) | set(extra["keys"])
    keys = sorted(keys, key=lambda k: (k.split(" ")[0], int(k.split(" ")[1].split(":")[0])))
    oc = dict(extra["ours"]["cum"]); oc.update(base["ours"]["cum"])
    orank = dict(extra["ours"].get("rank") or {}); orank.update(base["ours"].get("rank") or {})
    bc = dict(extra["border"]["cum"]); bc.update(base["border"]["cum"])
    keys = [k for k in keys if k in oc or k in bc]

    def spd(cum):
        out, prev = {}, 0.0
        for k in keys:
            if k in cum:
                out[k] = round(cum[k] - prev, 1)
                prev = cum[k]
        return out
    return {"keys": keys, "labels": [hour_label(k.split(" ")[1]) for k in keys],
            "ours": {"cum": oc, "rank": orank, "speed": spd(oc)},
            "border": {"cum": bc, "speed": spd(bc)}}


def pad_yosen_axis(cur, sched):
    """開催中は横軸を予選の全時刻(1日目20〜30時・2日目7〜24時)まで伸ばす。
    序盤は今回の点が数個しか無く、前回の破線と着地予想の線が画面に出なかったため(2026-09-21)"""
    days = {x["day_of"]: x["day"] for x in sched}
    d1, d2 = days.get(1), days.get(2)
    if not (d1 and d2):
        return cur
    full = [f"{d1} {h:02d}:00" for h in range(20, 31)] + [f"{d2} {h:02d}:00" for h in range(7, 25)]
    keys = sorted(set(cur["keys"]) | set(full),
                  key=lambda k: (k.split(" ")[0], int(k.split(" ")[1].split(":")[0])))
    return {**cur, "keys": keys, "labels": [hour_label(k.split(" ")[1]) for k in keys]}


def gr_loop():
    """予選期間中(1日目19時〜2日目終了+1時間)は1分毎にgbfrankingを見て点を集め、
    新しい点が入ったらアーカイブにも書く。期間外は30分毎に日程だけ見直す"""
    while True:
        wait = 1800
        try:
            m = meta_for()
            sched = m["schedules"]
            days = {x["day_of"]: x["day"] for x in sched}
            now = datetime.now(timezone(timedelta(hours=9)))
            if days.get(1) and days.get(2):
                start = datetime.fromisoformat(days[1] + " 19:00").replace(tzinfo=now.tzinfo)
                end = datetime.fromisoformat(days[2] + " 23:59").replace(tzinfo=now.tzinfo) + timedelta(hours=1, minutes=30)
                if start <= now <= end:
                    wait = 60
                    if gr_collect(m["raid"], sched):
                        cur = ylog_get(m["raid"])          # アーカイブ優先(先に見えた点を残す)
                        merged = merge_yosen(cur, gr_series(m["raid"]))
                        ylog_save(m["raid"], merged["keys"], merged["labels"],
                                  merged["ours"]["cum"], merged["border"]["cum"],
                                  merged["ours"].get("rank"))
        except Exception:
            pass
        time.sleep(wait)


ELEM_JA = {"fire": "火有利", "water": "水有利", "earth": "土有利",
           "wind": "風有利", "light": "光有利", "dark": "闇有利"}
WDAY = "月火水木金土日"


def yosen_border_history(raid, n=6):
    """過去n回の予選300位ボーダー(予選最終日の確定値・億)。団チャットの参考用に
    属性・開催日(曜日つき)・前回からの上昇率も添える。
    確定した過去回なので day_ttl で長めにキャッシュされ、実質1回しか取りに行かない。
    上昇率を最古の回にも付けるため、1回多めに取ってから切り詰める"""
    gh = guild_histories(OURS_GID)
    elems = {}
    for x in gh:                                 # 古い回はmetaに属性が無いので履歴から拾う
        if x.get("element"):
            elems.setdefault(x["raid_number"], x["element"])
    # 予選終了時点(day_of=2)の自団の順位と累積貢献度
    ours = {x["raid_number"]: x for x in gh if x["day_of"] == 2}

    def one(r):
        try:
            sc = sorted(meta_for(r)["schedules"], key=lambda x: x["day_of"])
        except Exception:
            return None
        ys = [x for x in sc if x["day_of"] in (1, 2)]
        if not ys:
            return None
        rows = rankings_page(r, ys[-1]["day"], 300, per_page=1)
        if not rows:
            return None
        el = next((x.get("element") for x in sc if x.get("element")), None) or elems.get(r)
        try:
            d = datetime.strptime(ys[0]["day"], "%Y-%m-%d")
            when = f"{d.month}/{d.day}({WDAY[d.weekday()]})"
        except Exception:
            when = ys[0]["day"]
        o = ours.get(r)
        return {"raid": r, "border": round(rows[0]["point"] / 1e8, 1),
                "element": ELEM_JA.get(el, el), "start": ys[0]["day"], "when": when,
                "ours": round(o["point"] / 1e8, 1) if o else None,
                "ours_rank": o["rank"] if o else None}

    rs = [r for r in range(raid - 1, raid - 2 - n, -1) if r > 0]
    with ThreadPoolExecutor(max_workers=7) as ex:
        got = [x for x in ex.map(one, rs) if x]
    got.sort(key=lambda x: -x["raid"])
    for i, x in enumerate(got):                  # 前回(1つ古い回)からの上昇率
        nxt = got[i + 1] if i + 1 < len(got) else None
        x["up"] = (round((x["border"] / nxt["border"] - 1) * 100, 1)
                   if nxt and nxt["border"] else None)
    return got[:n]


def api_yosen(q):
    raid = raid_arg(q) or meta_for()["raid"]
    def yosen_dates(rn):
        sc = meta_for(rn)["schedules"]
        return [s["day"] for s in sorted(sc, key=lambda s: s["day_of"]) if s["day_of"] in (1, 2)]
    # 今回と前回オーバーレイは独立なので同時に集める(直列だと待ち時間が倍になる)
    pdates = yosen_dates(raid - 1)
    with ThreadPoolExecutor(max_workers=2) as ex:
        fc = ex.submit(yosen_series, raid, yosen_dates(raid))
        fp = ex.submit(yosen_series, raid - 1, pdates) if pdates else None
        cur, prev = fc.result(), (fp.result() if fp else None)

    # gbfdataは毎時データを直近2回ぶんしか持たない。開催中に見た内容を保存しておく
    # (本戦と同じセル、キーは「開催回|yosen」)。書き込みは画面を待たせない
    def has(x):
        return bool(x) and bool(x["ours"]["cum"] or x["border"]["cum"])
    archived = pv_archived = False
    # gbfdataに無い時刻は gbfranking(メモリ) → アーカイブ(保存済み) の順で補う。
    # gbfdataが収集を始めていない初日(第84回で発生)でも、ここで予選が表示できる
    # 優先順は gbfdata > アーカイブ > gbfranking(メモリ)。アーカイブには最初に見えた
    # スナップショット(毎時0〜10分ごろ)が残っているので、再起動後に20分遅れの点で
    # 上書きされないようにする
    is_cur = raid >= (meta_for().get("latest") or raid)
    if is_cur:
        gr = gr_series(raid)
        if not gr:                                   # 過去回はgbfdataが揃っているので見ない
            gr_collect(raid, meta_for(raid)["schedules"])
            gr = gr_series(raid)
        cur = merge_yosen(cur, ylog_get(raid))
        cur = merge_yosen(cur, gr)
        cur = merge_yosen(cur, archive_yosen(raid))
        cur = merge_yosen(cur, yosen_seed(raid))     # 固定の確定値(gbfdata収録前の序盤)
        if has(cur):
            cur = pad_yosen_axis(cur, meta_for(raid)["schedules"])
    else:
        if not has(cur):
            cur = merge_yosen(cur, ylog_get(raid))
        cur = merge_yosen(cur, archive_yosen(raid))
        cur = merge_yosen(cur, yosen_seed(raid))
    if has(cur):
        threading.Thread(target=ylog_save,
                         args=(raid, cur["keys"], cur["labels"],
                               cur["ours"]["cum"], cur["border"]["cum"], cur["ours"].get("rank")),
                         daemon=True).start()
    else:                                        # 消えていたら保存済みで代替
        got = ylog_get(raid)
        if got:
            cur, archived = got, True
    if not has(prev):                            # 前回オーバーレイも同様に補える
        got = ylog_get(raid - 1)
        if got:
            prev, pv_archived = got, True
    if prev or archive_yosen(raid - 1) or yosen_seed(raid - 1):   # 前回側もアーカイブと確定値で補う
        prev = merge_yosen(prev, archive_yosen(raid - 1))
        prev = merge_yosen(prev, yosen_seed(raid - 1))

    return {"raid": raid, "keys": cur["keys"], "labels": cur["labels"],
            "ours": cur["ours"], "border": cur["border"],
            "border_history": yosen_border_history(raid),
            "archived": archived, "prev_archived": pv_archived,
            "prev": {"labels": prev["labels"], "ours": prev["ours"], "border": prev["border"]} if prev else None}


# ---------- 個人ランキング(個ラン) ----------
KORAN_LABELS = {1: "予選1日目", 2: "予選2日目", 3: "インターバル", 4: "本戦1日目", 5: "本戦2日目", 6: "本戦3日目", 7: "本戦4日目"}


def user_search(q):
    d = get(f"{GBF}/users/search?q=" + urllib.parse.quote(q), ttl=300)
    return (d or {}).get("data") or []


def user_histories(uid, npages=6):
    rows = []
    for d in pages([f"{GBF}/users/{uid}/histories?page={pg}" for pg in range(1, npages + 1)], 1800):
        data = (d or {}).get("data") or []
        if not data:
            break
        rows += data
    return rows


def border_ttl(raid):
    """個人ボーダー: 現開催は15分、終了した過去回は確定値なので6時間キャッシュ"""
    try:
        lt = meta_for().get("latest")
    except Exception:
        lt = None
    return 900 if (not lt or raid >= lt) else 21600


def user_border_days(raid):
    """個人ボーダー rank:2000/100000 の day_of別 日終了累積(億)。pointは通算累積。
    {target_rank: {day_of: 億}}"""
    d = get(f"{GBF}/users/borders?raid_number={raid}", ttl=border_ttl(raid))
    out = {}
    for s in (d or {}).get("data") or []:
        by = {}
        for pt in s.get("points") or []:
            do, p = pt.get("day_of"), pt.get("point")
            if do is not None and p is not None:
                by[do] = round(p / 1e8, 1)  # 時刻昇順なので最後=その日終了(30:00/24:00)
        out[s.get("target_rank")] = by
    return out


def user_border_hourly(raid, date):
    """個人ボーダー rank:2000/100000 の指定日の時刻毎累積(億)。{target_rank: {time: 億}}"""
    d = get(f"{GBF}/users/borders?raid_number={raid}", ttl=border_ttl(raid))
    out = {2000: {}, 100000: {}}
    for s in (d or {}).get("data") or []:
        tr = s.get("target_rank")
        if tr not in out:
            continue
        for pt in s.get("points") or []:
            if pt.get("day") == date and pt.get("time") and pt.get("point") is not None:
                out[tr][pt["time"]] = round(pt["point"] / 1e8, 1)
    return out


_ufound = {}      # (raid,date,time,uid) -> 探索結果。ページを覚えるより桁違いに小さく、
                  # 再表示が即座に返る(500件のdictを持たないのでメモリも減る)


def find_user(raid, date, time_, uid, hint=3000, max_pages=12):
    """個人rankingsから uid を探す(hint近傍→外側へ拡張)。(point億, rank, hourly_point) or None
    1ページ500順位ぶんなので max_pages=12 で hint の前後およそ±3000位をカバーする。
    ページは _probe_page で「uidの文字列を含むページだけ解析」する。時刻ごとにURLが
    変わるためページを覚えても再利用が効かず、解析コストだけが残っていたため"""
    ck = (raid, date, time_, uid)
    if ck in _ufound:
        return _ufound[ck]
    base = ((hint - 1) // PAGE) * PAGE + 1
    order, tried = [base], set()
    for dd in range(PAGE, 40000, PAGE):
        order += [base + dd, base - dd]
    for s in order:
        if s < 1 or s > MAX_RANK or s in tried:
            continue
        tried.add(s)
        hit = _probe_page(raid, date, time_, s, uid)
        if hit:
            with _cache_lock:
                if len(_ufound) > 20000:
                    _ufound.clear()
                _ufound[ck] = hit
            return hit
        if len(tried) >= max_pages:
            break
    return None


def _probe_page(raid, date, time_, rank, uid):
    """総なめ1ページぶん。本文を丸ごとJSONにせず、uidの文字列が入っているページだけ解析する。
    Renderは0.1CPUで、500件×数十ページのJSON解析が支配的なコストになる
    (実測: json.loads 1.2ms 対 部分一致 0.002ms)。
    needleは終端文字を付けない=別IDに前方一致して余分に解析することはあっても、
    取りこぼしは起きない側に倒している"""
    q = {"raid_number": raid, "day": date, "rank": max(1, rank), "per_page": PAGE}
    if time_:
        q["time"] = time_
    url = f"{GBF}/users/rankings?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0",
                                              "Accept": "application/json"})
    try:
        raw = urllib.request.urlopen(req, timeout=25).read()
    except Exception:
        return None
    if ('"user_id":%d' % uid).encode() not in raw:
        return None
    try:
        data = (json.loads(raw) or {}).get("data") or []
    except Exception:
        return None
    for x in data:
        if x.get("user_id") == uid and x.get("point") is not None:
            return round(x["point"] / 1e8, 1), x["rank"], x.get("hourly_point")
    return None


def find_user_sweep(raid, date, time_, uid, hint=1, chunk=24):
    """順位が読めない時刻用の総なめ。hint近傍を先に見て外側へ広げ、深度上限まで到達する。
    find_user はページを1枚ずつ順に見るので枚数が多いと逐次通信で遅い。ここは
    chunk枚ずつ並列に見て、見つかった時点で打ち切る。
    _probe_page が本文を丸ごと解析しないので、ページ数を増やしても軽い
    (下位の団員は10万位付近まで沈むことがあり、上限を60000位にすると取りこぼす)"""
    base = ((max(1, hint) - 1) // PAGE) * PAGE + 1
    order, seen = [], set()
    for s in [base] + [base + d for dd in range(PAGE, MAX_RANK, PAGE) for d in (dd, -dd)]:
        if 1 <= s <= MAX_RANK and s not in seen:
            seen.add(s)
            order.append(s)

    def probe(s):
        return _probe_page(raid, date, time_, s, uid)

    ck = (raid, date, time_, uid)
    if ck in _ufound:
        return _ufound[ck]
    for i in range(0, len(order), chunk):
        with ThreadPoolExecutor(max_workers=8) as ex:
            for hit in ex.map(probe, order[i:i + chunk]):
                if hit:                    # _probe_page が億に変換済み(再変換しない)
                    with _cache_lock:
                        _ufound[ck] = hit
                    return hit
    return None


def _slim_uhourly(d):
    """時刻毎の一括取得は1MB近い。必要な4項目だけ残してキャッシュに置く"""
    return {"users": [{"user_id": u.get("user_id"),
                       "points": [{"day": p.get("day"), "time": p.get("time"),
                                   "point": p.get("point"), "rank": p.get("rank")}
                                  for p in (u.get("points") or [])]}
                      for u in (d.get("users") or [])]}


def user_hourly_points(raid, uid):
    """本人の時刻毎(累積・順位)を {日付: {時刻: (億, 順位)}} で返す。

    users/borders は user_ids に複数IDを渡せて、指定した人全員の時刻毎が
    1リクエストで返る。近傍探索(find_user)は1人で20〜60秒かかるが、こちらは数秒。
    ⚠️ 団員なら30名まとめて1本のURLにする。誰か1人を取れば全員ぶんが温まり、
       他の団員の検索もキャッシュ命中で即返る。
    ⚠️ gbfdataが個人の時刻毎を持つのは直近2回ぶん。古い回はNoneを返すので
       呼び出し側は従来の探索へ落とすこと"""
    ids = [u for _, u in MEMBERS]
    if uid not in ids:
        ids = [uid]
    url = (f"{GBF}/users/borders?raid_number={raid}&ranks=2000"
           f"&user_ids={','.join(str(i) for i in ids)}")
    d = get(url, ttl=180, slim=_slim_uhourly)
    for u in (d or {}).get("users") or []:
        if u.get("user_id") == uid:
            out = {}
            for pt in u.get("points") or []:
                if pt.get("point") is not None:
                    out.setdefault(pt["day"], {})[pt["time"]] = (
                        round(pt["point"] / 1e8, 1), pt.get("rank"))
            return out or None
    return None


def api_active(q):
    """団員の稼働状況。直近1時間に貢献のあった人数と、その日に貢献のある人数。
    user_hourly_points と同じ一括URL(団員30名ぶん)を読むので、開催中の先読みで
    温まっていれば即返る。予測ではなく、その時点の事実だけを返す"""
    m = meta_for(raid_arg(q))
    raid = m["raid"]
    date = q.get("date", [None])[0]
    if not date:
        battle = [x for x in m["schedules"] if x.get("day_of", 0) >= 4]
        date = battle[-1]["day"] if battle else gbf_today()
    ids = [u for _, u in MEMBERS]
    url = (f"{GBF}/users/borders?raid_number={raid}&ranks=2000"
           f"&user_ids={','.join(str(i) for i in ids)}")
    d = get(url, ttl=180, slim=_slim_uhourly)
    if not d:
        return {"error": "団員の時刻毎を取得できませんでした"}
    name_of = {u: n for n, u in MEMBERS}
    byuid = {u.get("user_id"): u for u in d.get("users") or []}
    # 本戦は7〜24時が稼働時間。25:00以降のスナップショットは見ない
    latest = None
    rows = []
    for uid in ids:
        pts = [pt for pt in (byuid.get(uid) or {}).get("points") or []
               if pt.get("day") == date and pt.get("point") is not None
               and int(pt["time"].split(":")[0]) <= 24]
        pts.sort(key=lambda x: x["time"])
        if not pts:
            rows.append({"uid": uid, "name": name_of.get(uid), "gain_day": None, "gain_last": None})
            continue
        last = pts[-1]
        latest = max(latest or "", last["time"])
        gain_day = (last["point"] - pts[0]["point"]) / 1e8
        gain_last = (last["point"] - pts[-2]["point"]) / 1e8 if len(pts) >= 2 else 0.0
        rows.append({"uid": uid, "name": name_of.get(uid),
                     "gain_day": round(gain_day, 1), "gain_last": round(gain_last, 1)})
    active = [r["name"] for r in rows if r["gain_last"] and r["gain_last"] > 0]
    worked = [r["name"] for r in rows if r["gain_day"] and r["gain_day"] > 0]
    idle = [r["name"] for r in rows if not r["gain_day"]]
    return {"date": date, "hour": hour_label(latest) if latest else None,
            "total": len(ids), "active": len(active), "worked": len(worked),
            "idle_names": idle}


def koran_hourly(raid, date, uid, hint=3000, hint_start=None, day_of=None,
                 base_cum=None, prev_date=None):
    """指定日の 本人 と 2000位/100000位 の時刻毎累積・時速(億)。
    2段階で探す: まず均等に5点(アンカー)だけ広めに探し、残りの時刻はその実測順位を
    前後から補間して狭い範囲だけ見る。全時刻を広く走査するより無駄が減り、並列も保てる。"""
    b = user_border_hourly(raid, date)
    b2000, b100k = b.get(2000, {}), b.get(100000, {})
    # gbfdataがその時刻のスナップショットを持っているか。持っていない時刻(第84回予選
    # 1日目の20・21時など)に本人が見つからないのは「稼ぎ0」ではなく「データ無し」
    covered = set(b2000) | set(b100k)
    # gbfdataが遅れて始まった予選の早い時間帯(第84回は20・21時)を、保存済みの
    # 個人アーカイブで補う。値は確定済みで変わらないため無条件に上書きしてよい
    gr = {k.split(" ", 1)[1]: v for k, v in koran_gr_get(raid).items() if k.startswith(date + " ")}
    for t, row in gr.items():
        if "b2000" in row:
            b2000[t] = row["b2000"]
    times = sorted(set(b2000) | set(b100k), key=lambda t: int(t.split(":")[0]))
    # 本戦(day_of 4〜7)は7〜24時が稼働時間。24時以降は貢献度に反映されないので走査しない
    if day_of and day_of >= 4:
        times = [t for t in times if int(t.split(":")[0]) <= 24]
    # 予選・インターバルは深夜も稼働するため、末尾はボーダーが動いたかで判定して落とす
    # (走査しても増分0が並ぶだけの時刻を削る)
    while len(times) > 1:
        t, pv = times[-1], times[-2]
        if any(x.get(t) is not None and x.get(pv) is not None and x[t] > x[pv]
               for x in (b2000, b100k)):
            break
        times.pop()
    # 個人ボーダーの時刻毎データが無い回(gbfdataの収録は第82回以降)は探索の
    # 起点になる時刻が1つも無い。走査しても全て空振りなので空のまま返す
    # (以前は n=max(1,0)=1 のせいで times[0] を見に行き IndexError になっていた)
    if not times:
        return {"times": [], "labels": [],
                "player": {"cum": {}, "rank": {}, "speed": {}},
                "b2000": {"cum": {}, "speed": {}},
                "b100k": {"cum": {}, "speed": {}}}
    n = len(times)
    p_cum, p_rank, found = {}, {}, {}      # found: 時刻index -> 実測順位

    # まず一括取得を試す。埋まった時刻は下の近傍探索が丸ごと空振りして飛ぶ
    direct = user_hourly_points(raid, uid)
    for i, t in enumerate(times):
        got = (direct or {}).get(date, {}).get(t)
        if not got:                          # gbfdataに無い時刻はアーカイブで補う
            v = gr.get(t, {}).get(str(uid))
            if v:
                got = tuple(v)
        if got:
            p_cum[t], p_rank[t] = got
            found[i] = got[1]

    def lerp_hint(i):
        """i番目の時刻の順位を見積もる。既知アンカーがあれば前後から補間、
        なければ hint_start(前日終了順位)→hint(当日終了順位) の線形補間"""
        lo = max((j for j in found if j <= i), default=None)
        hi = min((j for j in found if j >= i), default=None)
        if lo is not None and hi is not None:
            if lo == hi:
                return found[lo]
            return int(found[lo] + (found[hi] - found[lo]) * (i - lo) / (hi - lo))
        if lo is not None:
            return found[lo]
        if hi is not None:
            return found[hi]
        if hint_start:
            return int(hint_start + (hint - hint_start) * (i + 1) / n)
        return hint

    def scan(idxs, max_pages):
        def one(i):
            return i, find_user(raid, date, times[i], uid,
                                hint=max(1, lerp_hint(i)), max_pages=max_pages)
        with ThreadPoolExecutor(max_workers=8) as ex:
            return list(ex.map(one, idxs))

    def sweep(idxs):
        """総なめは内部でも並列化するので、外側は控えめ(同時接続を増やしすぎない)。
        起点は履歴由来のhintを渡す。下位の団員は10万位付近まで沈むため、
        1位から順に見るより近傍から広げた方が圧倒的に速い"""
        def one(i):
            return i, find_user_sweep(raid, date, times[i], uid, hint=max(1, lerp_hint(i)))
        with ThreadPoolExecutor(max_workers=3) as ex:
            return list(ex.map(one, idxs))

    def take(results):
        for i, r in results:
            if r:
                found[i] = r[1]
                p_cum[times[i]], p_rank[times[i]] = r[0], r[1]

    # gbfdataに無い時刻は探しても必ず空振りするので走査対象から外す
    skip = {i for i, t in enumerate(times) if t not in covered}
    found_or_skip = lambda i: i in found or i in skip
    anchors = [i for i in sorted({0, n - 1} | {round(n * k / 4) for k in (1, 2, 3)})
               if 0 <= i < n and not found_or_skip(i)]
    if anchors:
        take(scan(anchors, 14))                    # ①アンカーは広めに
    # 履歴由来のhintが当てにならない人(1日で数万位動く中位以下)は、近傍探索を
    # 何周しても当たらずページ解析だけが積み上がる。当たらないと分かった時点で
    # 総なめに切り替える(実測: 無駄な解析356ページ→大幅減)
    if len(found) < 2:
        take(sweep(anchors))
    rest = [i for i in range(n) if not found_or_skip(i)]
    if rest:
        take(scan(rest, 8))                        # ②近傍が近いぶんはこれで当たる
    # ③残りは総なめ。順位は1時間で数万位動くことがあり(急に伸ばすと順位が大幅に上がり、
    #   その後は他人に抜かれて下がっていく)、近傍からの補間では原理的に届かない。
    #   全時刻を総なめすると遅いので、まず数点だけ足場を作り、間は補間で埋める
    rest = [i for i in range(n) if not found_or_skip(i)]
    if rest:
        take(sweep(rest[::max(1, len(rest) // 4)]))
        rest = [i for i in range(n) if not found_or_skip(i)]
        if rest:
            take(scan(rest, 12))
        rest = [i for i in range(n) if not found_or_skip(i)]
        if rest:                                   # 最後の取り残しだけ総なめ
            take(sweep(rest))

    # 取れなかった時刻は「その1時間は稼ぎ0」として直前の値を引き継ぐ。
    # 実測がまだ無い先頭は base_cum(前日終了時点の累積。初日は0)で埋めて「—」を出さない
    # ただしgbfdataにスナップショット自体が無い時刻は不明のまま「—」にする
    # (0で埋めると、次の時刻に数時間ぶんの稼ぎが1時間の時速として出てしまう)
    last_c, last_r = base_cum, None
    for t in times:
        if t not in p_cum and t not in covered:
            continue
        if t in p_cum:
            last_c = p_cum[t]
        elif last_c is not None:
            p_cum[t] = last_c
        if p_rank.get(t) is not None:      # 順位は累積とは別に引き継ぐ
            last_r = p_rank[t]
        elif last_r is not None:
            p_rank[t] = last_r

    def speed(cum, prev0):
        """prev0 = 前日の最終値。これを「1つ前の時刻」として使うことで初回時刻の時速も出る。
        本戦は24時→翌7時に稼ぎが無いので0.0、予選2日目は30時→7時の1時間ぶんが出る。
        初日(day_of=1)はイベント開始前=0からの増分なので累積そのものが時速になる。"""
        sp, prev = {}, prev0
        for t in times:
            if t in cum:
                sp[t] = round(cum[t] - prev, 1) if prev is not None else None
                prev = cum[t]
            else:
                prev = None    # 直前の時刻が欠けている: 差分は数時間ぶんなので時速にしない
        return sp

    if day_of == 1 or not prev_date:       # イベント初日は0からの増分
        pv2 = pv1 = 0.0
        pvp = 0.0
    else:
        pb = user_border_hourly(raid, prev_date)
        pv2, pv1 = _fin(pb.get(2000, {})), _fin(pb.get(100000, {}))
        pvp = base_cum
    return {"times": times, "labels": [hour_label(t) for t in times],
            "player": {"cum": p_cum, "rank": p_rank, "speed": speed(p_cum, pvp)},
            "b2000": {"cum": b2000, "speed": speed(b2000, pv2)},
            "b100k": {"cum": b100k, "speed": speed(b100k, pv1)}}


def _fin(b):
    return b[max(b)] if b else None


# 個人ボーダー最終着地(億)フォールバック。gbfdataが個人ボーダーを収録しない過去回
# (81回以前)の「直近6回の着地」参考用。出典: グランブルーファンタジー.gamewith.jp
# /article/show/91154 (第82・83回はgbfdata実値と一致で検証済み)
# 開催回セレクタは第63回まで遡れ、その6回前=第57回まで要るので第48回まで収録。
# b100kは10万位【勲章】。第76回以前は勲章の順位帯自体が違う(76〜68回=9万位、
# 67〜57回=8万位、56〜50回=7万位、49回以前=5万位)ため2000位のみ収録する。
GW_BORDER_FINAL = {
    83: {"b2000": 502.3, "b100k": 64.6}, 82: {"b2000": 456.3, "b100k": 70.5}, 81: {"b2000": 361.2, "b100k": 50.3},
    80: {"b2000": 234.7, "b100k": 33.1}, 79: {"b2000": 241.4, "b100k": 31.3}, 78: {"b2000": 179.4, "b100k": 23.8},
    77: {"b2000": 219.4, "b100k": 34.7}, 76: {"b2000": 193.0}, 75: {"b2000": 148.6},
    74: {"b2000": 161.3}, 73: {"b2000": 155.1}, 72: {"b2000": 139.3},
    71: {"b2000": 93.3}, 70: {"b2000": 121.9}, 69: {"b2000": 93.1},
    68: {"b2000": 76.7}, 67: {"b2000": 82.3}, 66: {"b2000": 114.4},
    65: {"b2000": 60.1}, 64: {"b2000": 52.7}, 63: {"b2000": 48.1},
    62: {"b2000": 50.8}, 61: {"b2000": 55.6}, 60: {"b2000": 50.1},
    59: {"b2000": 35.1}, 58: {"b2000": 29.4}, 57: {"b2000": 33.5},
    56: {"b2000": 28.5}, 55: {"b2000": 21.8}, 54: {"b2000": 25.7},
    53: {"b2000": 23.6}, 52: {"b2000": 17.2}, 51: {"b2000": 19.8},
    50: {"b2000": 16.2}, 49: {"b2000": 16.3}, 48: {"b2000": 13.4},
}


def koran_past3(uid, raid, hist):
    """各ライン(本人/2000位/10万位)の直近過去6回(raid-1..-6)の最終着地(億)。
    2000位/10万位はgbfdata優先、無ければGameWith履歴(GW_BORDER_FINAL)で補完"""
    raids = [raid - k for k in range(1, 7)]
    out = {"raids": raids, "labels": [f"第{r}回" for r in raids], "player": [], "b2000": [], "b100k": []}
    for r in raids:
        bd = user_border_days(r)
        fb = GW_BORDER_FINAL.get(r, {})
        out["b2000"].append(_fin(bd.get(2000, {})) or fb.get("b2000"))
        out["b100k"].append(_fin(bd.get(100000, {})) or fb.get("b100k"))
        pe = {x["day_of"]: x for x in hist if x["raid_number"] == r}
        out["player"].append(round(pe[max(pe)]["point"] / 1e8, 1) if pe else None)
    return out


def koran_time_proj(raid, do, uid, hint, cur, times, hist, confirmed=False):
    """時点(最新時刻)での前回比較着地予想。前回開催の同day_of・同時刻に揃えて
    現時点値 ×(前回最終 ÷ 前回同時点)で予測。cur={key:{time:億}}
    終了した回は予測せず、その回の最終値をそのまま着地として返す
    (前回開催の個人ボーダーが未収録だと予測できず「—」になってしまうため)"""
    if confirmed:
        bd = user_border_days(raid)
        ev = {x["day_of"]: x for x in hist if x["raid_number"] == raid}
        return {"prev_raid": None, "time": None,
                "player": round(ev[max(ev)]["point"] / 1e8, 1) if ev else None,
                "b2000": _fin(bd.get(2000, {})), "b100k": _fin(bd.get(100000, {}))}
    prev_raid = raid - 1
    pdate = {s["day_of"]: s["day"] for s in meta_for(prev_raid)["schedules"]}.get(do)
    if not pdate:
        return None
    pbh = user_border_hourly(prev_raid, pdate)
    pbd = user_border_days(prev_raid)
    pf = {"b2000": _fin(pbd.get(2000, {})), "b100k": _fin(pbd.get(100000, {}))}
    ph = {x["day_of"]: x for x in hist if x["raid_number"] == prev_raid}
    pfp = round(ph[max(ph)]["point"] / 1e8, 1) if ph else None

    def latest(m):
        return next((t for t in reversed(times) if m.get(t) is not None), None)

    def bproj(key, tr):
        t = latest(cur[key])
        pv = pbh.get(tr, {}).get(t) if t else None
        return round(cur[key][t] * (pf[key] / pv), 1) if (t and pv and pf[key]) else None

    p2, p1 = bproj("b2000", 2000), bproj("b100k", 100000)
    tp = latest(cur["player"])
    pp = None
    if tp and pfp:
        r = find_user(prev_raid, pdate, tp, uid, hint=(ph.get(do) or {}).get("rank") or hint)
        if r and r[0]:
            pp = round(cur["player"][tp] * (pfp / r[0]), 1)
    return {"prev_raid": prev_raid, "time": tp, "player": pp, "b2000": p2, "b100k": p1,
            "vs2000": round(pp - p2, 1) if (pp is not None and p2 is not None) else None,
            "vs100k": round(pp - p1, 1) if (pp is not None and p1 is not None) else None}


KORAN_ALL_MAX = 40      # 1リクエストで見る人数の上限(URLと取得量を抑える)


def api_koran_all(q):
    """一覧の全員をまとめて1画面に出す。

    要は users/borders の user_ids。ここに複数IDを渡すと、指定した人全員の
    時刻毎(順位つき)が1リクエストで返る。団員30名で2.3秒。
    ⚠️ 1人ずつ api_koran を回すと user_histories が人数ぶん走って桁違いに遅い。
    レスポンスは759KBあるので、必要な数字だけに畳んでから画面に返すこと"""
    raid = raid_arg(q) or meta_for()["raid"]
    raw = q.get("uids", [""])[0]
    uids, seen = [], set()
    for tok in raw.split(","):
        tok = tok.strip()
        if tok.isdigit() and int(tok) not in seen:
            seen.add(int(tok))
            uids.append(int(tok))
    if not uids:
        uids = [u for _, u in MEMBERS]
    uids = uids[:KORAN_ALL_MAX]

    url = (f"{GBF}/users/borders?raid_number={raid}&ranks=2000,100000"
           f"&user_ids={','.join(str(u) for u in uids)}")
    d = get(url, ttl=180)
    if not d:
        # gbfdataは個人の時刻毎を直近2回ぶんしか持たない。古い回はここで空が返る
        return {"error": f"第{raid}回の個人データはgbfdataに残っていません"
                         f"（まとめて見られるのは直近2回ぶんです）。"
                         f"個人ごとの日別実績は、上の欄で名前かIDを検索すれば表示できます"}

    def last_pt(points):
        pts = [p for p in (points or []) if p.get("point") is not None]
        return pts[-1] if pts else None

    def by_day(points):
        """day_of別の「その日ぶん」。日終わりの通算累積の差を取る"""
        end = {}
        for p in points or []:
            if p.get("day_of") and p.get("point") is not None:
                end[p["day_of"]] = p["point"]       # 時系列順なので上書きで日終わり
        out, prev = {}, 0
        for do in sorted(end):
            out[do] = round((end[do] - prev) / 1e8, 1)
            prev = end[do]
        return out

    lines = {}
    for sr in d.get("data") or []:
        lp = last_pt(sr.get("points"))
        if lp:
            lines[str(sr.get("target_rank"))] = round(lp["point"] / 1e8, 1)

    byuid = {u.get("user_id"): u for u in (d.get("users") or [])}
    name_of = {u: n for n, u in MEMBERS}
    rows = []
    for uid in uids:
        u = byuid.get(uid) or {}
        lp = last_pt(u.get("points"))
        rows.append({"uid": uid, "name": u.get("name") or name_of.get(uid) or f"ID{uid}",
                     "level": u.get("level"),
                     "cum": round(lp["point"] / 1e8, 1) if lp else None,
                     "rank": lp.get("rank") if lp else None,
                     "days": by_day(u.get("points"))})
    rows.sort(key=lambda r: -(r["cum"] if r["cum"] is not None else -1))

    days = sorted({do for r in rows for do in r["days"]})
    total = round(sum(r["cum"] for r in rows if r["cum"] is not None), 1)
    at = last_pt((d.get("data") or [{}])[0].get("points")) if d.get("data") else None
    return {"raid": raid, "rows": rows, "lines": lines,
            "days": [{"day_of": do, "label": KORAN_LABELS.get(do, f"{do}日目")} for do in days],
            "total": total, "n": len(rows),
            "at": hour_label(at["time"]) if at else None}


def api_koran(q):
    raid = raid_arg(q) or meta_for()["raid"]
    query = (q.get("q", [""])[0] or "").strip()
    if not query:
        return {"error": "プレイヤー名 または ユーザーIDを入力してください"}
    uid, pname = None, None
    if re.fullmatch(r"\d{4,10}", query):
        uid = int(query)
    else:
        # 団員名なら登録済みIDで即解決(users/search を省いて高速化)
        hit = next((u for n, u in MEMBERS if n == query), None) \
            or next((u for n, u in MEMBERS if n.lower() == query.lower()), None)
        if hit:
            uid, pname = hit, next(n for n, u in MEMBERS if u == hit)
        else:
            cands = user_search(query)
            if not cands:
                return {"error": f"「{query}」が見つかりません。名前を正確に入力するか、ユーザーIDで指定してください"}
            if len(cands) > 1:
                return {"candidates": [{"user_id": c["user_id"], "name": c.get("name"),
                                        "rank": (c.get("ranking") or {}).get("rank"),
                                        "point": round(((c.get("ranking") or {}).get("point") or 0) / 1e8, 1)}
                                       for c in cands[:30]]}
            uid, pname = cands[0]["user_id"], cands[0].get("name")

    hist = user_histories(uid)
    ev = {r["day_of"]: r for r in hist if r["raid_number"] == raid}
    if pname is None:
        pname = (hist[0].get("name") if hist else None) or f"ID{uid}"

    # この回が確定(本戦終了)済みか。新しい回が始まっている or 最終日を過ぎていれば確定
    _m = meta_for(raid)
    _last = max((s["day"] for s in _m["schedules"]), default=None)
    _today = (datetime.now(timezone.utc) + timedelta(hours=9)).date().isoformat()
    confirmed = (raid < (_m.get("latest") or raid)) or bool(_last and _today > _last)

    day = (q.get("day", [""])[0] or "").strip()

    # 時刻毎モード(対象日が指定された場合): その日の 本人 vs 2000位/10万位 を1H毎に
    # 日程に無い値(廃止した day=all の古いブックマーク等)は概要(日別)にフォールバック
    _sc = meta_for(raid)["schedules"]
    if day and day in {s["day"] for s in _sc}:
        sched = {s["day"]: s["day_of"] for s in _sc}
        do = sched.get(day)
        hint = (ev.get(do) or {}).get("rank") or 3000
        _pp = (ev.get(do - 1) or {}).get("point")   # 前日終了時点の累積(初日は0)
        _pd = next((s["day"] for s in _sc if s["day_of"] == (do or 0) - 1), None)
        h = koran_hourly(raid, day, uid, hint,
                         hint_start=(ev.get(do - 1) or {}).get("rank"), day_of=do,
                         base_cum=(round(_pp / 1e8, 1) if _pp else 0.0), prev_date=_pd)
        if not h["times"]:
            return {"error": "この日の時刻毎データはgbfdataに未収録です"}
        cur_h = {"player": h["player"]["cum"], "b2000": h["b2000"]["cum"], "b100k": h["b100k"]["cum"]}
        h["proj"] = koran_time_proj(raid, do, uid, hint, cur_h, h["times"], hist, confirmed)
        h["past3"] = koran_past3(uid, raid, hist)
        h.update({"mode": "hourly", "name": pname, "user_id": uid, "raid": raid, "date": day,
                  "label": KORAN_LABELS.get(do, ""), "confirmed": confirmed})
        return h

    borders = user_border_days(raid)
    b2000, b100k = borders.get(2000, {}), borders.get(100000, {})
    if not ev and not (b2000 or b100k):
        return {"error": "この回の個人データはgbfdataに未収録です（古い開催回では個人の記録が残っていません）"}

    cur_player = {do: round(ev[do]["point"] / 1e8, 1) for do in ev}
    cur_rank = {do: ev[do]["rank"] for do in ev}
    # gbfdataの histories(日別確定値) は開催中の当日ぶんが更新されるまで数時間ラグがある
    # (ボーダー3本は毎時の users/borders から取るので当日でも新しい)。ボーダー側に
    # 値があるのに本人だけ無い日は、同じ毎時APIから本人の最新時刻を拾って埋める
    missing_do = (set(b2000) | set(b100k)) - set(cur_player)
    if missing_do:
        hp = user_hourly_points(raid, uid) or {}
        day_of_date = {s["day_of"]: s["day"] for s in meta_for(raid)["schedules"]}
        for do in missing_do:
            pts = hp.get(day_of_date.get(do)) or {}
            if pts:
                last_t = sorted(pts, key=lambda t: int(t.split(":")[0]))[-1]
                cur_player[do], cur_rank[do] = pts[last_t]
    rows = []
    for do in sorted(set(ev) | set(b2000) | set(b100k) | set(cur_player)):
        pl = cur_player.get(do)
        v2, v1 = b2000.get(do), b100k.get(do)
        rows.append({"label": KORAN_LABELS.get(do, str(do)), "day_of": do,
                     "player": pl, "rank": cur_rank.get(do),
                     "b2000": v2, "b100k": v1,
                     "vs2000": round(pl - v2, 1) if (pl is not None and v2 is not None) else None,
                     "vs100k": round(pl - v1, 1) if (pl is not None and v1 is not None) else None})

    # 着地見込み: 現時点(各系列の最新day_of)の値 × (前回最終 ÷ 前回同day_of)
    prev_raid = raid - 1
    pborders = user_border_days(prev_raid)
    pev = {r["day_of"]: r for r in hist if r["raid_number"] == prev_raid}
    prev_player = {do: round(pev[do]["point"] / 1e8, 1) for do in pev}
    prev = {"player": prev_player, "b2000": pborders.get(2000, {}), "b100k": pborders.get(100000, {})}
    cur = {"player": cur_player, "b2000": b2000, "b100k": b100k}

    # 基準日は3系列で共通(本人の最新day_of。本人不参加ならボーダー最新)にして整合を取る
    anchor = max(cur_player) if cur_player else max(set(b2000) | set(b100k), default=None)

    def landing(key):
        c, p = cur[key], prev[key]
        if confirmed and c:
            return c[max(c)]            # 終了した回は最終日の値がそのまま着地
        if anchor is None or anchor not in c or not p or anchor not in p or not p[anchor]:
            return None
        pfin = p[max(p)]                # 前回最終
        return round(c[anchor] * (pfin / p[anchor]), 1)

    lp, l2, l1 = landing("player"), landing("b2000"), landing("b100k")
    proj = {"prev_raid": prev_raid, "player": lp, "b2000": l2, "b100k": l1,
            "vs2000": round(lp - l2, 1) if (lp is not None and l2 is not None) else None,
            "vs100k": round(lp - l1, 1) if (lp is not None and l1 is not None) else None,
            "day_of": anchor, "label": KORAN_LABELS.get(anchor, "") if anchor else ""}
    # 予選期間中は「日毎の2点」より「1時間毎の通し」の方が推移が見える。
    # 予選〜インターバル(day_of<=3)の間だけ画面側で使う(本戦が始まったら日毎のまま)
    # ⚠️ ここの hint はこの関数冒頭の時刻毎モード(day指定時)のローカル変数と同名だが別物。
    #    このブランチは day 未指定なので、現在順位(無ければ既定3000)を使う
    yosen_hint = cur_rank.get(anchor) or 3000
    yosen_hourly = (koran_yosen_series(raid, uid, yosen_hint, pad=not confirmed)
                    if anchor is None or anchor <= 3 else None)
    return {"name": pname, "user_id": uid, "url": f"https://gbfdata.com/user/{uid}",
            "raid": raid, "rows": rows, "latest": rows[-1] if rows else None, "proj": proj,
            "yosen_hourly": yosen_hourly,
            "past3": koran_past3(uid, raid, hist), "confirmed": confirmed}


def koran_yosen_series(raid, uid, hint=3000, pad=False):
    """予選(1,2日目)を通しで1時間毎の 本人 と 英雄(2000位)・10万位 の累積(億)。
    団の予選タブと同じ考え方の個人版。user_hourly_points と users/borders の
    ボーダー系列はどちらも raid 指定だけで全期間ぶんが1回のリクエストで返るので、
    日をまたいでも新たな探索は要らない(直近2回ぶんのみ・古い回は None)。
    pad=True(開催中)なら横軸を予選の全時刻(1日目20〜30時・2日目7〜24時)まで伸ばす。
    予選は19時開始だが、gbfdataの収録が遅れて始まる回があり(第84回で発生)、
    そのとき軸が実データの初出時刻からしか始まらず短く見えるため"""
    m = meta_for(raid)
    sch = {s["day_of"]: s["day"] for s in m["schedules"]}
    d1, d2 = sch.get(1), sch.get(2)
    if not (d1 and d2):
        return None
    d = get(f"{GBF}/users/borders?raid_number={raid}", ttl=border_ttl(raid))
    b2000, b100k = {}, {}
    for s in (d or {}).get("data") or []:
        tr = s.get("target_rank")
        if tr not in (2000, 100000):
            continue
        tgt = b2000 if tr == 2000 else b100k
        for pt in s.get("points") or []:
            if pt.get("day") in (d1, d2) and pt.get("time") and pt.get("point") is not None:
                tgt[f"{pt['day']} {pt['time']}"] = round(pt["point"] / 1e8, 1)
    hp = user_hourly_points(raid, uid) or {}
    p_cum, p_rank = {}, {}
    for date in (d1, d2):
        for t, (cum, rank) in (hp.get(date) or {}).items():
            p_cum[f"{date} {t}"], p_rank[f"{date} {t}"] = cum, rank
    # gbfdataが遅れて始まった早い時間帯(第84回は20・21時)を保存済みアーカイブで補う。
    # 10万位はgbfranking(上位1万人まで)にも無いため対象外(英雄ラインと本人のみ)
    if pad:
        for k, row in koran_gr_get(raid).items():
            if "b2000" in row and k not in b2000:
                b2000[k] = row["b2000"]
            v = row.get(str(uid))
            if v and k not in p_cum:
                p_cum[k], p_rank[k] = v[0], v[1]
    if not (p_cum or b2000 or b100k):
        return None
    keys = set(p_cum) | set(b2000) | set(b100k)
    if pad:
        keys |= {f"{d1} {h:02d}:00" for h in range(20, 31)} | {f"{d2} {h:02d}:00" for h in range(7, 25)}
    keys = sorted(keys, key=lambda k: (k.split(" ")[0], int(k.split(" ")[1].split(":")[0])))

    def spd(cum):
        # 欠けた時刻の次は差分が数時間ぶんになるので時速を出さない(—)
        out, prev = {}, 0.0
        for k in keys:
            if k in cum:
                out[k] = round(cum[k] - prev, 1) if prev is not None else None
                prev = cum[k]
            else:
                prev = None
        return out
    return {"keys": keys, "labels": [hour_label(k.split(" ")[1]) for k in keys],
            "player": {"cum": p_cum, "rank": p_rank, "speed": spd(p_cum)},
            "b2000": {"cum": b2000, "speed": spd(b2000)},
            "b100k": {"cum": b100k, "speed": spd(b100k)}}


def _prewarm_once(m, raid, members):
    """先読み1回分。members に渡した団員の履歴だけ取得する"""
    oh = guild_histories(OURS_GID)                     # ①自団の日別実績
    get(f"{GBF}/users/borders?raid_number={raid}", ttl=900)   # ②英雄(2000位)/10万位ボーダー(全期間の時刻毎を含む)
    # ③団員全員の時刻毎(累積・順位)を1リクエストで温める。user_ids に30名まとめて
    #   渡すので、これ1本で誰の個ランを開いてもキャッシュ命中で返る
    user_hourly_points(raid, OURS_UID)
    # ④一括取得が無い回(直近2回より前)に備えて、本人ぶんは従来の探索でも温めておく
    _prewarm_koran_day(m, raid, OURS_UID)
    for r in range(raid - 1, raid - 7, -1):            # 直近6回の着地(過去回は確定値なので長期キャッシュ)
        if r > 0:
            get(f"{GBF}/users/borders?raid_number={r}", ttl=21600)
    for _, uid in members:                             # ⑤団員の個人履歴
        user_histories(uid)
    # ⑥開催中は当日の推移も(本戦=自団の時刻毎 / 予選=300位ボーダーと自団)
    today = gbf_today()
    do = {sc["day"]: sc["day_of"] for sc in m["schedules"]}.get(today)
    if do and do >= 4:
        hint = next((x["rank"] for x in oh
                     if x["raid_number"] == raid and x["day_of"] == do - 1), 250)
        hourly_series(raid, today, day_base(oh, raid, today), OURS_GID, hint)
    elif do in (1, 2):
        for t in _snapshot_times(raid, today):
            rankings_page(raid, today, 300, t, per_page=1)
            find_guild(raid, today, t, gid=OURS_GID, name=OURS_NAME, hint=120, max_pages=12)


def _prewarm_koran_day(m, raid, uid):
    """個ランの時刻毎(1H)で最初に開かれる日=当日(開催終了後は最終日)だけを先読みする。
    全期間モードを廃止したので7日ぶん温める必要はなく、gbfdataへの負荷も約1/7になる。
    api_koran と同じ経路を通すので、開いたときはキャッシュ命中で返る。
    この間に取得したURLは _pinned に入れ、他の団員を検索しても押し出されないようにする"""
    global _pin_on
    scs = sorted(m["schedules"], key=lambda s: s["day_of"])
    today = gbf_today()
    sc = next((s for s in scs if s["day"] == today), None) or (scs[-1] if scs else None)
    if not sc:
        return
    ev = {r["day_of"]: r for r in user_histories(uid) if r["raid_number"] == raid}
    do = sc["day_of"]
    hint = (ev.get(do) or ev.get(do - 1) or {}).get("rank") or 3000
    pp = (ev.get(do - 1) or {}).get("point")
    pd = next((s["day"] for s in scs if s["day_of"] == do - 1), None)
    with _cache_lock:
        _pinned.clear()          # 前回ぶんは作り直す(同じURLを取り直すので取りこぼさない)
    _pin_on = True
    try:
        koran_hourly(raid, sc["day"], uid, hint,
                     hint_start=(ev.get(do - 1) or {}).get("rank"), day_of=do,
                     base_cum=(round(pp / 1e8, 1) if pp else 0.0), prev_date=pd)
    finally:
        _pin_on = False


def prewarm_loop():
    """gbfdataは毎時更新。更新直後に主要データを先読みしてキャッシュに載せ、
    ユーザーが開いたときの待ち時間を減らす。
    起動直後に団員全員ぶんを温め、以降は毎時4分に6名ずつローテーション
    (30名を毎時取り直すとgbfdataへの負荷が高いため)。"""
    idx = 0
    try:                                               # 起動直後: 全員ぶんを1回
        m0 = meta_for()
        if m0.get("raid"):
            _prewarm_once(m0, m0["raid"], MEMBERS)
    except Exception:
        pass
    while True:
        try:
            now = datetime.now(timezone(timedelta(hours=9)))
            nxt = now.replace(minute=4, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(hours=1)
            time.sleep(max(30, (nxt - now).total_seconds()))
            m = meta_for()
            raid = m.get("raid")
            if not raid:
                continue
            batch = MEMBERS[idx:idx + 6] or MEMBERS[:6]
            idx = (idx + 6) % len(MEMBERS)
            _prewarm_once(m, raid, batch)
        except Exception:
            time.sleep(60)


# ---------------------------------------------------------------------------
# サーバが持つ共有状態(対戦相手・毎時ログ)
#
# 団員全員の画面に同じものを出したいので、状態はサーバ側で持つ。
# 書き換えは団長だけができるようパスワードで照合する。
#
# Renderの無料プランは15分アイドルで停止し、書いたファイルは消える。
# そこで永続化は既存のスプレッドシート(GAS)へ委ねる。
# パスワードもGASのURLも公開リポジトリには置けないので、すべて環境変数から読む。
# 未設定なら「誰も書き換えられない」側に倒す。
#
# キーは「開催回|日付」。本戦は1日1試合なので相手名は要らない。
# キーに開催回が入るので保存先は1枚で全開催回を賄える。開催回ごとに作り直す
# 記録用シートではなく、恒久的なシート(団員DBなど)を GAS_SSID に指定すること。
# そうすれば次回以降この環境変数を触る必要がない。
# 環境変数名 RETREAT_PW / GAS_SHEET="撤退" は撤退フラグ時代の名残。
# Render側の設定を触らずに済むよう、名前はそのままにしてある。
# ---------------------------------------------------------------------------
RETREAT_PW = os.environ.get("RETREAT_PW", "")
GAS_URL = os.environ.get("GAS_URL", "")
GAS_SSID = os.environ.get("GAS_SSID", "")
GAS_SHEET = os.environ.get("GAS_SHEET", "撤退")
GAS_CELL_OPP = os.environ.get("GAS_CELL_OPP", "A2")   # 対戦相手の保存先
GAS_CELL_LOG = os.environ.get("GAS_CELL_LOG", "A3")   # 本戦の毎時ログ(同じタブの別セル)
GAS_CELL_KORAN = os.environ.get("GAS_CELL_KORAN", "A4")   # 個ランの予選早期アーカイブ(こらんアプリと共用)
GAS_TTL = 60                          # スプレッドシートを読み直す間隔(秒)
# 対戦相手。本戦は1日1試合なのでキーは「開催回|日付」
_opp = {"at": 0.0, "map": None}       # map: {"83|2026-06-24": {"gid":..,"name":..}}
_opp_lock = threading.Lock()
# 本戦の毎時ログ。gbfdataは毎時データを直近2回ぶんしか持たないので、
# 開催中に見た内容をこちらへ写しておかないと後から追えなくなる。
# 時刻の並びはHOURSで固定なので保存せず、値の配列だけを持つ(1日約400バイト)
_log = {"at": 0.0, "map": None}       # map: {"83|2026-06-24": {"o":[..],"p":[..],"n":..,"g":..}}
_log_lock = threading.Lock()


def _gas(payload, timeout=25):
    """GAS Web Appへのリクエスト。未設定なら None を返し、呼び出し側で握りつぶす"""
    if not (GAS_URL and GAS_SSID):
        return None
    body = json.dumps({"ssid": GAS_SSID, "sheet": GAS_SHEET, **payload}).encode()
    req = urllib.request.Request(GAS_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        return json.load(urllib.request.urlopen(req, timeout=timeout))
    except Exception:
        return None


_koran_gr_cache = {}
_koran_gr_lock = threading.Lock()


def koran_gr_get(raid):
    """個ランの予選早期(gbfdata未収録の20・21時など)を補う個人アーカイブ。
    別セッションで一度だけgbfrankingから抽出・保存した小さいJSON(団員DBの
    「撤退」タブA4、こらんアプリと共用)を読むだけ。読み取り専用・値は確定済みで
    変わらないためプロセス内キャッシュを無期限に使い回してよい。
    ただし読めなかったときは覚えない(起動直後のGAS遅延で空を掴むと、再起動まで
    20・21時が出なくなっていた。2026-09-30)"""
    with _koran_gr_lock:
        if raid in _koran_gr_cache:
            return _koran_gr_cache[raid]
    try:
        d = _gas({"read": f"{GAS_CELL_KORAN}:{GAS_CELL_KORAN}"})
        if not (d and d.get("status") == "ok"):
            return {}
        raw = ((d.get("values") or [[""]])[0] or [""])[0]
        m = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("{") else {}
        out = m.get(f"{raid}|koran_gr") or {}
    except Exception:
        return {}
    with _koran_gr_lock:
        _koran_gr_cache[raid] = out
    return out


def opp_map():
    """保存済みの対戦相手。撤退フラグと同じくTTLの間はメモリのものを使う"""
    now = time.time()
    with _opp_lock:
        if _opp["map"] is not None and now - _opp["at"] < GAS_TTL:
            return _opp["map"]
    d = _gas({"read": f"{GAS_CELL_OPP}:{GAS_CELL_OPP}"})
    m = {}
    if d and d.get("status") == "ok":
        raw = ((d.get("values") or [[""]])[0] or [""])[0]
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                m = {k: v for k, v in json.loads(raw).items() if isinstance(v, dict)}
            except Exception:
                m = {}
    with _opp_lock:
        if d is None and _opp["map"] is not None:   # GAS未設定/失敗なら持っている値を捨てない
            return _opp["map"]
        _opp["map"], _opp["at"] = m, now
        return m


# ---------- 確定した回の団データ(リポジトリ内ファイル) ----------
# gbfdataは毎時データを直近2回ぶんしか持たず、シートのアーカイブ(A3)も書き戻しで欠けることが
# あるため、終わった回は tools/archive_raid.py で archive/raid-NNN.json に書き出してコミットし、
# ここを最後のよりどころにする(予選の毎時・本戦各日の自団/相手の毎時・対戦相手)
ARCHIVE_DIR = os.path.join(BASE, "archive")
_archive_cache = {}


def archive_get(raid):
    if raid in _archive_cache:
        return _archive_cache[raid]
    path = os.path.join(ARCHIVE_DIR, f"raid-{int(raid):03d}.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = None
    _archive_cache[raid] = d
    return d


def archive_yosen(raid):
    """アーカイブの予選を yosen_series と同じ形に(merge_yosenで不足分だけ補う用)"""
    y = (archive_get(raid) or {}).get("yosen")
    if not y or not y.get("k"):
        return None
    ks = y["k"]
    oc = {k: v for k, v in zip(ks, y.get("o") or []) if v is not None}
    orank = {k: v for k, v in zip(ks, y.get("r") or []) if v is not None}
    bc = {k: v for k, v in zip(ks, y.get("b") or []) if v is not None}
    return {"keys": ks, "labels": y.get("l") or [hour_label(k.split(" ")[1]) for k in ks],
            "ours": {"cum": oc, "rank": orank, "speed": {}}, "border": {"cum": bc, "speed": {}}}


def archive_honsen(raid, date):
    return ((archive_get(raid) or {}).get("honsen") or {}).get(date)


def opp_for_raid(raid):
    """その開催回の {日付: {gid, name}}。画面が相手欄を自動で埋めるのに使う"""
    pre = f"{raid}|"
    out = {k[len(pre):]: v for k, v in opp_map().items() if k.startswith(pre)}
    for d, h in ((archive_get(raid) or {}).get("honsen") or {}).items():
        if d not in out and h.get("opp_gid"):
            out[d] = {"gid": str(h["opp_gid"]), "name": h.get("opp_name") or ""}
    return out


def log_map():
    """保存済みの毎時ログ。撤退・相手と同じくTTLの間はメモリのものを使う"""
    now = time.time()
    with _log_lock:
        if _log["map"] is not None and now - _log["at"] < GAS_TTL:
            return _log["map"]
    d = _gas({"read": f"{GAS_CELL_LOG}:{GAS_CELL_LOG}"})
    m = {}
    if d and d.get("status") == "ok":
        raw = ((d.get("values") or [[""]])[0] or [""])[0]
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                m = {k: v for k, v in json.loads(raw).items() if isinstance(v, dict)}
            except Exception:
                m = {}
    with _log_lock:
        if d is None and _log["map"] is not None:
            return _log["map"]
        _log["map"], _log["at"] = m, now
        return m


def _measured(arr):
    return sum(1 for v in (arr or []) if v is not None)


def log_save(raid, date, ours, opp, opp_name, opp_gid):
    """毎時ログを追記。取れた時刻数が保存済みより増えたときだけ書く。
    画面を待たせないよう別スレッドから呼ぶこと"""
    key = f"{raid}|{date}"
    o = [ours.get(h) for h in HOURS]
    p = [opp.get(h) for h in HOURS]
    if not (_measured(o) or _measured(p)):
        return
    m = dict(log_map())
    old = m.get(key)
    if old and _measured(old.get("o")) >= _measured(o) and _measured(old.get("p")) >= _measured(p):
        return                                   # 増えていないので書かない
    m[key] = {"o": o, "p": p, "n": opp_name or "", "g": str(opp_gid or "")}
    saved = _gas({"cell": GAS_CELL_LOG, "value": json.dumps(m, ensure_ascii=False,
                                                            separators=(",", ":"))})
    if saved and saved.get("status") == "ok":
        with _log_lock:
            _log["map"], _log["at"] = m, time.time()


def log_get(raid, date):
    return log_map().get(f"{raid}|{date}")


def ylog_save(raid, keys, labels, ours_cum, border_cum, ours_rank=None):
    """予選の毎時ログ。本戦と同じセルにキー「開催回|yosen」で入れる。
    予選のキーは "2026-06-21 20:00" 形式で本戦の "HH:00" と違い、時刻の並びも
    回によって変わるので、keys と表示用の labels を一緒に持つ。
    自団の順位("r")も持つ(予選は29点なので量は気にならない)。

    ⚠️ 保存は常に「旧キー ∪ 新キー」の和集合に対する by-key マージにする。
    2026-09-21、呼び出し元(gbfranking巡回 or 画面のリクエスト)ごとに渡す keys が
    違う(パディング済みの全時刻 / 実測分だけの部分集合)ため、渡された keys の範囲
    でしか値を引き継がない実装だと、古いキーが新しい keys に含まれないだけで
    アーカイブの "k" 配列ごとその時刻が消えてしまい、20・21時が繰り返し失われた。
    和集合にすれば、どの呼び出し元が先でも既知の値は絶対に減らない"""
    key = f"{raid}|yosen"
    new_o = dict(zip(keys, [ours_cum.get(k) for k in keys]))
    new_b = dict(zip(keys, [border_cum.get(k) for k in keys]))
    new_r = dict(zip(keys, [(ours_rank or {}).get(k) for k in keys]))
    if not (_measured(list(new_o.values())) or _measured(list(new_b.values()))):
        return
    m = dict(log_map())
    old = m.get(key)
    if old:
        old_keys = old.get("k") or []
        old_o = dict(zip(old_keys, old.get("o") or []))
        old_b = dict(zip(old_keys, old.get("b") or []))
        old_r = dict(zip(old_keys, old.get("r") or []))
        all_keys = sorted(set(old_keys) | set(keys),
                          key=lambda k: (k.split(" ")[0], int(k.split(" ")[1].split(":")[0])))
        o = [new_o.get(k) if new_o.get(k) is not None else old_o.get(k) for k in all_keys]
        b = [new_b.get(k) if new_b.get(k) is not None else old_b.get(k) for k in all_keys]
        r = [new_r.get(k) if new_r.get(k) is not None else old_r.get(k) for k in all_keys]
        if (_measured(old.get("o")) >= _measured(o) and _measured(old.get("b")) >= _measured(b)
                and _measured(old.get("r")) >= _measured(r)):
            return
        lbs = [hour_label(k.split(" ")[1]) for k in all_keys]
    else:
        all_keys, lbs = list(keys), list(labels)
        o = [new_o.get(k) for k in all_keys]
        b = [new_b.get(k) for k in all_keys]
        r = [new_r.get(k) for k in all_keys]
    m[key] = {"k": all_keys, "l": lbs, "o": o, "b": b, "r": r}
    saved = _gas({"cell": GAS_CELL_LOG, "value": json.dumps(m, ensure_ascii=False,
                                                            separators=(",", ":"))})
    if saved and saved.get("status") == "ok":
        with _log_lock:
            _log["map"], _log["at"] = m, time.time()


def ylog_get(raid):
    """保存済みの予選を yosen_series と同じ形に戻す"""
    lg = log_map().get(f"{raid}|yosen")
    if not lg or not lg.get("k"):
        return None
    ks = lg["k"]
    lbs = lg.get("l") or ks
    oc = {k: v for k, v in zip(ks, lg.get("o") or []) if v is not None}
    bc = {k: v for k, v in zip(ks, lg.get("b") or []) if v is not None}
    orank = {k: v for k, v in zip(ks, lg.get("r") or []) if v is not None}
    # 順位の保存を始める前(第84回 20時)に取れていた順位。アーカイブに無ければ補う
    for k, v in _YOSEN_RANK_SEED.get(raid, {}).items():
        orank.setdefault(k, v)
    if not (oc or bc):
        return None

    def spd(cum):                      # 時速は累積の差。先頭は開始(=0)からの増分
        out, prev = {}, 0.0
        for k in ks:
            if k in cum:
                out[k] = round(cum[k] - prev, 1)
                prev = cum[k]
        return out
    return {"keys": ks, "labels": lbs,
            "ours": {"cum": oc, "speed": spd(oc), "rank": orank},
            "border": {"cum": bc, "speed": spd(bc)}}


# 第84回 20:05のgbfrankingスナップショットで見えた順位。順位をアーカイブに入れる前だったので
# ここで補う(第84回が終わったら消してよい)
_YOSEN_RANK_SEED = {84: {"2026-09-21 20:00": 244}}

# gbfdataが収録を始める前の予選序盤(第84回は1日目20・21時)の確定値。出典はgbfrankingの
# 公開履歴(nmotsu/gbfrankingdata-ev084 の guild-data.json.gz、20:05/21:05のスナップショット。
# 22:07はgbfdataの22時と完全一致を確認済み)。アーカイブ(A3)はシート全体の書き戻しで
# 予選キーが落ちることがあり、2026-10-04に20・21時が消えていたため、ここに固定で持つ。
# 値: (霞桜団の累積億, 団順位, 300位ボーダー累積億)
_YOSEN_SEED = {84: {"2026-09-21 20:00": (6.1, 244, 5.5), "2026-09-21 21:00": (18.9, 141, 12.5)}}


def yosen_seed(raid):
    """_YOSEN_SEED を yosen_series と同じ形に(merge_yosenで不足分だけ補う用)"""
    sd = _YOSEN_SEED.get(raid)
    if not sd:
        return None
    keys = sorted(sd, key=lambda k: (k.split(" ")[0], int(k.split(" ")[1].split(":")[0])))
    return {"keys": keys, "labels": [hour_label(k.split(" ")[1]) for k in keys],
            "ours": {"cum": {k: sd[k][0] for k in keys}, "rank": {k: sd[k][1] for k in keys}, "speed": {}},
            "border": {"cum": {k: sd[k][2] for k in keys}, "speed": {}}}


def api_opponent(data):
    """対戦相手の保存(POST)。誤った相手で全員の画面が狂わないよう撤退と同じパスワードで守る"""
    if not RETREAT_PW:
        return {"error": "サーバにパスワードが設定されていません（環境変数 RETREAT_PW）"}, 503
    if not hmac.compare_digest(str(data.get("pw", "")), RETREAT_PW):
        return {"error": "パスワードが違います"}, 403
    raid, date = data.get("raid"), data.get("date")
    if not (raid and date):
        return {"error": "開催回と日付が必要です"}, 400
    key = f"{raid}|{date}"
    gid, name = str(data.get("gid") or "").strip(), str(data.get("name") or "").strip()
    m = dict(opp_map())
    if gid:
        m[key] = {"gid": gid, "name": name}
    else:
        m.pop(key, None)                            # 空で送れば削除
    saved = _gas({"cell": GAS_CELL_OPP, "value": json.dumps(m, ensure_ascii=False)})
    with _opp_lock:
        _opp["map"], _opp["at"] = m, time.time()
    return {"status": "ok", "raid": raid, "date": date, "gid": gid, "name": name,
            "persisted": bool(saved and saved.get("status") == "ok")}, 200


# ---------------------------------------------------------------------------
# 高難易度ボード・アンケート(団員がログインなしで書き込む共有データ)
# 撤退タブの1セルにJSONを丸ごと置く(1セル5万文字まで)。書き込むのはこのサーバ1台
# だけなので、ロック内で「読む→変える→保存」すれば同時書き込みでも取りこぼさない。
# 団員名は団員シートのDBタブA列から読むので、公開リポジトリには名前を書かない。
# ---------------------------------------------------------------------------
GAS_CELL_BOARD = os.environ.get("GAS_CELL_BOARD", "A5")
GAS_CELL_SURVEY = os.environ.get("GAS_CELL_SURVEY", "A6")
MEMBER_SHEET = os.environ.get("MEMBER_SHEET", "DB")
MEMBER_RANGE = os.environ.get("MEMBER_RANGE", "A3:A80")
MEMBER_TTL = 600
BLOB_LIMIT = 45000
QUESTS = ("versa", "luci", "tengen")
ATTRS = ("fire", "water", "earth", "wind", "dark", "light")
_members = {"at": 0.0, "list": None}
_members_lock = threading.Lock()


def member_list():
    now = time.time()
    with _members_lock:
        if _members["list"] is not None and now - _members["at"] < MEMBER_TTL:
            return _members["list"]
    d = _gas({"sheet": MEMBER_SHEET, "read": MEMBER_RANGE})
    names = []
    if d and d.get("status") == "ok":
        for row in d.get("values") or []:
            v = str((row or [""])[0]).strip()
            if v == "合計":
                break
            if v and v not in names:
                names.append(v)
    with _members_lock:
        if not names:                      # 取得失敗は覚えない(空を10分使い回すと誰も回答できない)
            return _members["list"] or []
        _members["list"], _members["at"] = names, now
        return names


class _Blob:
    def __init__(self, cell):
        self.cell, self.data, self.at = cell, None, 0.0
        self.lock = threading.Lock()

    def _load(self):
        if self.data is not None and time.time() - self.at < GAS_TTL:
            return self.data
        d = _gas({"read": f"{self.cell}:{self.cell}"})
        if not (d and d.get("status") == "ok"):
            if self.data is not None:
                return self.data
            raise RuntimeError("保存先に接続できませんでした。時間をおいて再度お試しください")
        raw = ((d.get("values") or [[""]])[0] or [""])[0]
        # 壊れたJSONを空として扱うと次の保存で全データが消えるので、読めなければ止める
        m = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
        self.data, self.at = m, time.time()
        return m

    def get(self):
        with self.lock:
            return self._load()

    def update(self, fn):
        with self.lock:
            m = json.loads(json.dumps(self._load()))
            fn(m)
            s = json.dumps(m, ensure_ascii=False, separators=(",", ":"))
            if len(s) > BLOB_LIMIT:
                raise ValueError("保存容量の上限に達しました。古いアンケートを削除してください")
            saved = _gas({"cell": self.cell, "value": s})
            if not (saved and saved.get("status") == "ok"):
                raise RuntimeError("保存に失敗しました。時間をおいて再度お試しください")
            self.data, self.at = m, time.time()
            return m


_board = _Blob(GAS_CELL_BOARD)
_survey = _Blob(GAS_CELL_SURVEY)


def _now_iso():
    return datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%dT%H:%M")


def _text(v, limit):
    s = str(v or "").strip()
    if len(s) > limit:
        raise ValueError(f"{limit}文字以内で入力してください")
    return s


def api_board(q):
    return {"members": member_list(), "board": _board.get()}


def api_board_post(data):
    quest = data.get("quest")
    if quest not in QUESTS:
        return {"error": "クエストが不正です"}, 400
    if data.get("reset"):
        # そのクエストの日程と全属性の参加者・コメントを消す。誤操作に備えて直前の内容を
        # m["b"][quest] に1世代だけ残し、"undo" で戻せるようにする
        def fn(m):
            ent = {k: v for k, v in (m.get("e") or {}).items() if k.startswith(quest + "|")}
            m.setdefault("b", {})[quest] = {"s": (m.get("s") or {}).get(quest, ""), "e": ent, "t": _now_iso()}
            (m.get("s") or {}).pop(quest, None)
            for k in ent:
                m["e"].pop(k, None)
    elif data.get("undo"):
        def fn(m):
            bk = (m.get("b") or {}).pop(quest, None)
            if not bk:
                return
            if bk.get("s"):
                m.setdefault("s", {})[quest] = bk["s"]
            m.setdefault("e", {}).update(bk.get("e") or {})
    elif "schedule" in data:
        date = _text(data.get("schedule"), 60)

        def fn(m):
            m.setdefault("s", {})[quest] = date
    else:
        attr = data.get("attr")
        if attr not in ATTRS:
            return {"error": "属性が不正です"}, 400
        name, memo = _text(data.get("name"), 30), _text(data.get("memo"), 80)

        def fn(m):
            e = m.setdefault("e", {})
            if name or memo:
                e[f"{quest}|{attr}"] = {"n": name, "m": memo, "t": _now_iso()}
            else:
                e.pop(f"{quest}|{attr}", None)
    return {"status": "ok", "board": _board.update(fn)}, 200


# アンケートは完全匿名で、回答者の名前は受け取らない。団員向けの応答には質問と選択肢だけを載せ、
# 票数と各回答の内容・コメント(名前なし)は管理パスワードを持つ人にだけ返す。SURVEY_PW を設定すれば撤退・対戦相手用の
# RETREAT_PW と分けられる(団長だけが結果を見る運用にできる)。
SURVEY_PW = os.environ.get("SURVEY_PW", "") or RETREAT_PW
# rows があるアンケートは「日ごとに選ぶ」形式。rows の各項目(本戦1日目など)について options から1つずつ選び、
# 票の c は rows と同じ長さの選択肢番号のリストになる
_SURVEY_META = ("id", "title", "desc", "options", "rows", "multi", "closed", "created")


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _survey_public(s):
    return {k: s.get(k) for k in _SURVEY_META}


def _survey_detail(s):
    # 回答は名前を持たない。キーはリセット用の識別子で、回答時刻の順に並べて返す
    n = len(s.get("options", []))
    if s.get("rows"):
        counts = [[0] * n for _ in s["rows"]]
        for v in s.get("votes", {}).values():
            for r, i in enumerate(v.get("c", [])[:len(counts)]):
                if isinstance(i, int) and 0 <= i < n:
                    counts[r][i] += 1
    else:
        counts = [0] * n
        for v in s.get("votes", {}).values():
            for i in v.get("c", []):
                if 0 <= i < n:
                    counts[i] += 1
    votes = sorted(s.get("votes", {}).items(), key=lambda kv: kv[1].get("t", ""))
    return {**_survey_public(s), "counts": counts,
            "votes": [{"k": key, **{k: v.get(k) for k in ("c", "m", "t")}} for key, v in votes]}


def api_surveys(q):
    return {"surveys": [_survey_public(s) for s in _survey.get().get("list", [])]}


def _find_survey(m, sid):
    for s in m.get("list", []):
        if s.get("id") == sid:
            return s
    raise LookupError("アンケートが見つかりません")


def api_survey_vote(data):
    """回答者の名前は持たない。初回の回答で合言葉(token)を発行し、変更・取り消しにはそれを求める。
    画面は合言葉をブラウザに保存するので、端末ごとに1回答で、回答した端末からなら変更できる"""
    sid = str(data.get("id") or "")
    comment = _text(data.get("comment"), 200)
    choices, token, cancel = data.get("choices") or [], str(data.get("token") or ""), bool(data.get("cancel"))
    if not isinstance(choices, list):
        return {"error": "選択肢が不正です"}, 400
    issued = {}

    def fn(m):
        s = _find_survey(m, sid)
        if s.get("closed"):
            raise PermissionError("このアンケートは締め切られています")
        votes = s.setdefault("votes", {})
        key = None
        if token:
            th = _token_hash(token)
            key = next((k for k, v in votes.items() if hmac.compare_digest(v.get("h", ""), th)), None)
        if cancel:
            if not key:
                raise LookupError("まだ回答していません")
            votes.pop(key)
            return
        n = len(s.get("options", []))
        if s.get("rows"):
            picked = choices
            if len(picked) != len(s["rows"]) or not all(isinstance(c, int) and 0 <= c < n for c in picked):
                raise ValueError("すべての項目で選択肢を選んでください")
        else:
            picked = sorted({c for c in choices if isinstance(c, int) and 0 <= c < n})
            if not picked:
                raise ValueError("選択肢を選んでください")
            if not s.get("multi") and len(picked) > 1:
                raise ValueError("選択肢は1つだけ選んでください")
        if key:
            h = votes[key]["h"]
        else:
            issued["token"] = secrets.token_urlsafe(16)
            h = _token_hash(issued["token"])
            key = secrets.token_hex(6)
        votes[key] = {"c": picked, "m": comment, "t": _now_iso(), "h": h}
    m = _survey.update(fn)
    return {"status": "ok", "token": issued.get("token") or token,
            "surveys": [_survey_public(s) for s in m.get("list", [])]}, 200


def api_survey_admin(data):
    if not SURVEY_PW:
        return {"error": "サーバにパスワードが設定されていません（環境変数 SURVEY_PW）"}, 503
    if not hmac.compare_digest(str(data.get("pw", "")), SURVEY_PW):
        return {"error": "パスワードが違います"}, 403
    action, sid = data.get("action"), str(data.get("id") or "")
    if action == "detail":
        lst = _survey.get().get("list", [])
        return {"status": "ok", "surveys": [_survey_public(s) for s in lst],
                "detail": [_survey_detail(s) for s in lst]}, 200
    if action == "create":
        title, desc = _text(data.get("title"), 80), _text(data.get("desc"), 400)
        opts = [_text(o, 60) for o in (data.get("options") or []) if str(o or "").strip()]
        rows = [_text(r, 40) for r in (data.get("rows") or []) if str(r or "").strip()]
        if not title or not 2 <= len(opts) <= 10:
            return {"error": "タイトルと2〜10個の選択肢を入力してください"}, 400
        if data.get("grid") and not 1 <= len(rows) <= 10:
            return {"error": "日ごとに選ぶ形式では、項目を1〜10個入力してください"}, 400
        new = {"id": format(int(time.time() * 1000), "x"), "title": title, "desc": desc,
               "options": opts, "multi": bool(data.get("multi")) and not rows, "closed": False,
               "created": _now_iso(), "votes": {}}
        if rows:
            new["rows"] = rows

        def fn(m):
            m.setdefault("list", []).insert(0, new)
    elif action in ("close", "reopen"):
        def fn(m):
            _find_survey(m, sid)["closed"] = action == "close"
    elif action == "delete":
        def fn(m):
            _find_survey(m, sid)
            m["list"] = [s for s in m["list"] if s.get("id") != sid]
    elif action == "reset_vote":
        key = str(data.get("key") or "")

        def fn(m):
            if _find_survey(m, sid).get("votes", {}).pop(key, None) is None:
                raise LookupError("その回答はありません")
    else:
        return {"error": "操作が不正です"}, 400
    lst = _survey.update(fn).get("list", [])
    return {"status": "ok", "surveys": [_survey_public(s) for s in lst],
            "detail": [_survey_detail(s) for s in lst]}, 200


ROUTES = {"/api/config": api_config, "/api/live": api_live,
          "/api/scout": api_scout, "/api/yosen": api_yosen, "/api/koran": api_koran,
          "/api/scout_speed": api_scout_speed, "/api/koran_all": api_koran_all,
          "/api/active": api_active, "/api/watch": api_watch,
          "/api/board": api_board, "/api/surveys": api_surveys}


# ---- 起こし続け(Render無料枠のスリープ対策) ----
# 外部監視(cron-job.org)の到達状況を /pinglog で確認できるよう、起動時刻と
# 直近の /ping 受信時刻を覚えておく(スリープで再起動すると消える＝起きていた区間が分かる)
JST = timezone(timedelta(hours=9))
BOOT_AT = datetime.now(JST)
_PING_LOG = []          # [(時刻文字列, UA先頭)]
KEEPALIVE_HOURS = range(7, 23)   # JST 7:00〜22:59 は自分でも起こし続ける


def keepalive_loop():
    """起きている間は自分の公開URLを10分毎に叩き、7〜23時のスリープを防ぐ。
    外向き→Renderの入口経由で戻るので「受信トラフィック」として数えられる。
    スリープ中は止まっているので、朝いちばんの起床は外部監視か最初の来訪者に任せる"""
    url = os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return
    while True:
        time.sleep(600)
        if datetime.now(JST).hour in KEEPALIVE_HOURS:
            try:
                urllib.request.urlopen(urllib.request.Request(
                    url.rstrip("/") + "/ping", headers={"User-Agent": "self-keepalive"}),
                    timeout=30).read()
            except Exception:
                pass


class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 の持続的接続にする(Render等のプロキシが接続を再利用しても
    # no-server にならないように)。全レスポンスで Content-Length を送ること。
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        # 対戦相手の団に見つかりにくいよう、検索エンジンに載せない(APIの応答も含めて全部)
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        super().end_headers()

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    POSTS = {"/api/opponent": api_opponent, "/api/board": api_board_post,
             "/api/survey_vote": api_survey_vote, "/api/survey_admin": api_survey_admin}

    def do_POST(self):
        handler = self.POSTS.get(urllib.parse.urlparse(self.path).path)
        if not handler:
            self._json({"error": "not found"}, 404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4096:                       # 1回の送信は数十〜数百文字なので上限を切る
                self._json({"error": "too large"}, 413)
                return
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                data = {}
            body, code = handler(data)
        except (ValueError, TypeError) as e:
            body, code = {"error": str(e)}, 400
        except PermissionError as e:
            body, code = {"error": str(e)}, 403
        except LookupError as e:
            body, code = {"error": str(e)}, 404
        except Exception as e:
            body, code = {"error": str(e)}, 500
        self._json(body, code)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/pinglog":
            body = json.dumps({"boot": BOOT_AT.strftime("%m/%d %H:%M:%S"),
                               "pings": _PING_LOG[-40:]}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/ping":
            _PING_LOG.append((datetime.now(JST).strftime("%m/%d %H:%M:%S"),
                              (self.headers.get("User-Agent") or "")[:40]))
            del _PING_LOG[:-200]
            # 外部の起こし続け監視(cron-job.org)用。応答が大きいと
            # 「output too large」で失敗扱い→ジョブ自動停止になるため最小応答にする
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if parsed.path in ROUTES:
            try:
                body = json.dumps(ROUTES[parsed.path](urllib.parse.parse_qs(parsed.query)),
                                  ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
            except Exception as e:
                body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # static
        path = "/index.html" if parsed.path == "/" else parsed.path
        f = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if f.startswith(STATIC) and os.path.isfile(f):
            # 拡張子ごとのContent-Type。既定のoctet-streamのままだとブラウザが
            # ファビコンを画像として扱わず表示されない
            ctype = CTYPES.get(os.path.splitext(f)[1].lower(), "application/octet-stream")
            data = open(f, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


if __name__ == "__main__":
    print(f"グラブル古戦場サポート  →  http://localhost:{PORT}")
    threading.Thread(target=prewarm_loop, daemon=True).start()
    threading.Thread(target=gr_loop, daemon=True).start()
    threading.Thread(target=keepalive_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
