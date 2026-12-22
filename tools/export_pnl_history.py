#!/usr/bin/env python3
"""実弾の収益の履歴を sub から読み取り専用で吸い出し、data/pnl_history.json を作る(収益曲線のページ pnl.html 用)。

期間と粒度:
  - 2026-05-31〜09-25: 日ごとの報告(data/live/<日>/micro_live/portfolio_live_report.json)の買い方ごとの精算額。
    紙上の買い方(名前に no_send)は除く。買った額と精算済みの額が合わない日は incomplete を付ける。
  - 2026-09-26〜前日: seedavg10 の束の日ごとの購入記録(live_state/days)をレースごとに公式の払戻で精算する。
    払戻は束の payouts/<日>.parquet、無い日は公式の払戻コマンド(stack2tan)で結果 JSON から計算する。
    返還(返還艇を含む券・不成立)は買った額にも払戻にも入れない(台帳の純損益と一致する)。
  - 当日はページが data/live_today.json の暫定の損益を足す(ここでは出さない)。
資金の額(残高・台帳の額)は公開データに入れない。損益・買った額・払戻だけを出す。

usage: /home/nemui/stack2tan/.venv/bin/python tools/export_pnl_history.py  (parquet を読むので pandas のある venv で)
"""
import datetime
import itertools
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pnl_split

SUB = "sub"
REPO = Path(__file__).resolve().parent.parent
CACHE = Path("/tmp/botrace_pnl_cache")
STACK = Path("/home/nemui/stack2tan")
PY = STACK / ".venv/bin/python"
LIVE = "/home/sub/stack2tan/data/live"
STATE = "/home/sub/m1_seedavg_family_shadow_v1/bundle_20260924b/live_state"
RACE_LEVEL_FROM = "20260926"
OUT = REPO / "data/pnl_history.json"
MILESTONES = REPO / "tools/pnl_milestones.json"
KUMI = ["".join(map(str, p)) for p in itertools.permutations(range(1, 7), 3)]  # = stack2tan.ids.ALL_KUMIS_3TAN
VENUES = ["桐生", "戸田", "江戸川", "平和島", "多摩川", "浜名湖", "蒲郡", "常滑", "津", "三国", "びわこ", "住之江",
          "尼崎", "鳴門", "丸亀", "児島", "宮島", "徳山", "下関", "若松", "芦屋", "福岡", "唐津", "大村"]
# 日ごとの報告の買い方の名前 → 公開の呼び名(本番の中身は出さない)
SLEEVE_LABEL = {
    "t3w6": "T3W6", "t3w6_lateflow": "T3W6 LATE", "condthird_blend020": "CONDTHIRD", "condthird_component_jc": "CONDTHIRD JC",
    "condthird_sigma4_laneproj": "SIGMA4", "t3w6_calB": "CAL-B", "market_rank_kl_delta015": "KL",
    "family_ens_w070_delta005": "CHAMPION", "union3_formal_kl_projection_delta015": "UNION",
}


def rsync(args):
    subprocess.run(["rsync", "-a", "--timeout=60", *args], check=False, capture_output=True)


def pull():
    CACHE.mkdir(parents=True, exist_ok=True)
    rsync([f"{SUB}:{STATE}/days", f"{SUB}:{STATE}/payouts", str(CACHE)])
    rsync(["--include=*/", "--include=micro_live/portfolio_live_report.json", "--exclude=*", "--prune-empty-dirs",
           f"{SUB}:{LIVE}/", str(CACHE / "reports")])


def report_days(until):
    out = []
    for f in sorted((CACHE / "reports").glob("2026*/micro_live/portfolio_live_report.json")):
        day = f.parts[-3]
        if day >= until:
            continue
        try:
            d = json.load(open(f))
        except (OSError, ValueError):
            continue
        stake = settled = payout = subs = 0
        engines = []
        for s in d.get("sleeves") or []:
            name = s.get("name") or ""
            t = s.get("today") or {}
            if "no_send" in name or not (t.get("submitted_stake_yen") or 0):
                continue
            stake += t.get("submitted_stake_yen") or 0
            settled += t.get("settled_stake_yen") or 0
            payout += t.get("settled_payout_yen") or 0
            subs += t.get("n_submissions") or 0
            engines.append(SLEEVE_LABEL.get(name, name.upper()))
        if not stake:
            continue
        out.append({"d": day, "src": "day", "stake": settled, "payout": payout, "pnl": payout - settled,
                    "bets": subs, "engines": engines, "incomplete": settled != stake,
                    "unsettled": stake - settled})
    return out


def official(day, races):
    """公式の払戻コマンドでレースごとの払戻を出す。結果 JSON は sub から写す。"""
    rdir = CACHE / "results" / day
    rdir.mkdir(parents=True, exist_ok=True)
    rsync([f"{SUB}:/home/sub/stack2tan/data/json/{day[:4]}/{day[4:6]}/{day[6:]}/*_raceresult.json", str(rdir)])
    req = {"races": [{"race_id": r["race_id"], "results_dir": str(rdir),
                      "bets": [{"k": KUMI[i], "stake": a} for i, a in zip(r["idx120"], r["amounts"])]} for r in races]}
    p = subprocess.run([str(PY), str(STACK / "scripts/v5/official_race_payouts_cli_v1.py")], input=json.dumps(req),
                       capture_output=True, text=True, timeout=600)
    return json.loads(p.stdout) if p.returncode == 0 else None


def race_days(today):
    import pandas as pd  # stack2tan の venv にだけある
    days, races = [], []
    for f in sorted((CACHE / "days").glob("*.json")):
        day = f.stem
        if day < RACE_LEVEL_FROM or day >= today:
            continue
        bought = [r for r in json.load(open(f)).get("races", []) if r.get("status") == "submitted"]
        if not bought:
            continue
        pf = CACHE / "payouts" / f"{day}.parquet"
        P = pd.read_parquet(pf) if pf.exists() else None
        cli = None if P is not None else official(day, bought)
        if P is None and cli is None:
            print("skip (no payouts):", day, file=sys.stderr)
            continue
        directory = pnl_split.sync_logs(day, CACHE, SUB, [r["race_id"] for r in bought])
        dst = dpay = dhit = dn = 0
        for r in bought:
            rid = r["race_id"]
            _, jcd, rno = rid.split("_")
            gross = int(sum(r["amounts"]))
            if P is not None:
                rows = P[P.race_id == rid]
                if rows.empty:
                    continue
                head = rows.iloc[0]
                refund = set(str(x) for x in (head.refund_boats if head.has_refund and head.refund_boats is not None else []))
                stake = pay = hits = 0
                best = None
                for i, a in zip(r["idx120"], r["amounts"]):
                    k = KUMI[i]
                    if head.status != "ok" or any(c in refund for c in k):
                        continue  # 返還(不成立・返還艇を含む券)は買った額にも払戻にも入れない
                    stake += a
                    for _, w in rows.iterrows():
                        if w.win_kumi == k:
                            pay += a // 100 * int(w.payout_yen); hits += 1; best = (k, int(w.payout_yen), int(w["pop"]) if w["pop"] == w["pop"] else None)
                win = head.win_kumi if head.status == "ok" else None
            else:
                c = cli.get(rid) or {}
                if c.get("pending"):
                    continue
                # コマンドの払戻は返還分を含むので、返還の額は分けられない。買った額をそのまま入れる(台帳と同じ扱い)
                stake, pay, hits, best, win = gross, int(c.get("payout", 0)), int(c.get("hits", 0)), None, None
            rec = {"id": rid, "v": VENUES[int(jcd) - 1], "r": int(rno), "t": r.get("deadline_min"),
                   "n": len(r["idx120"]), "s": stake, "p": pay}
            if hits:
                rec["h"] = hits
            if best:
                rec["k"], rec["o"], rec["pop"] = best[0], round(best[1] / 100, 1), best[2]
            if win:
                rec["w"] = win
            if day >= pnl_split.START:
                settlement = None
                if P is not None:
                    wins = {w.win_kumi: (int(w.payout_yen), int(w["pop"]) if pd.notna(w["pop"]) else None)
                            for _, w in rows.iterrows()} if head.status == "ok" else {}
                    settlement = wins, refund
                bets = [(KUMI[i], a) for i, a in zip(r["idx120"], r["amounts"])]
                rec["parts"] = pnl_split.split(directory, rid, bets, stake, pay, hits,
                                               CACHE / "results" / day, settlement)
            races.append(rec)
            dst += stake; dpay += pay; dhit += 1 if hits else 0; dn += len(r["idx120"])
        days.append({"d": day, "src": "race", "stake": dst, "payout": dpay, "pnl": dpay - dst, "bets": dn,
                     "hit_races": dhit, "races": sum(1 for x in races if x["id"].startswith(day)),
                     "engines": ["LIVE"], "incomplete": False, "unsettled": 0})
    return days, races


def main():
    now = datetime.datetime.now()
    today = now.strftime("%Y%m%d")
    pull()
    days, races = race_days(today)
    daily = report_days(RACE_LEVEL_FROM) + days
    milestones = json.load(open(MILESTONES)) if MILESTONES.exists() else []
    out = {"generated_at": now.strftime("%Y-%m-%d %H:%M:%S"), "race_level_from": RACE_LEVEL_FROM,
           "daily": daily, "races": races, "milestones": milestones}
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(OUT)
    print(f"days={len(daily)} races={len(races)} pnl={sum(d['pnl'] for d in daily):,}")


if __name__ == "__main__":
    main()
