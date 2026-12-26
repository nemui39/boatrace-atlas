#!/usr/bin/env python3
"""sub PC の当日ライブログを rsync で吸い出し、data/live_today.json を生成する。
読み取り専用 (sub 側には一切書き込まない)。

usage: python3 tools/export_live_today.py [YYYYMMDD]
"""
import datetime
import json
import os
import re
import subprocess
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pnl_split

SUB = "sub"
REMOTE = "/home/sub/stack2tan/data/live"
REPO = Path(__file__).resolve().parent.parent
CACHE = Path("/tmp/botrace_live_cache")
STACK = Path("/home/nemui/stack2tan")
# 実弾micro_liveから外れても、診断表示だけ継続するshadowエンジン。
# bets_finalは公開側で無効化し、賭金・収支へは混ぜない。
DISPLAY_ONLY_ENGINES = set()
# 構成腕はUnionの内訳として扱い、実額は共通運用キーで一度だけ集計する。
PUBLIC_LIVE_ENGINES = {"union3_formal_kl_projection_delta015"}
UNION_SOURCE_DIRS = (
    "union3_formal_kl_projection_source_v1", "union3_v1_1_source_v1",
    "union4_v1_1_source_v1", "union5_v1_1_source_v1", "union6_mid50_100_source_v1",
)
UNION_DISPATCH_DIRS = (
    "union3_formal_kl_projection_delta015_dispatch", "union3_v1_1_dispatch",
    "union4_v1_1_dispatch", "union5_v1_1_dispatch", "union6_mid50_100_dispatch",
)
# seedavg10(10種平均 family、2026-09-26〜実弾)。束は sub の m1_seedavg_family_shadow_v1/<bundle>/ にあり、
# live.enabled のある束だけを公開する。出力(outputs)・dispatch受領票・admission(実掛金)を読み取り専用で取る。
KUMI_ORDER_120 = ["".join(map(str, p)) for p in __import__("itertools").permutations(range(1, 7), 3)]  # = stack2tan.ids.ALL_KUMIS_3TAN
SEEDAVG_ENGINE = "seedavg10"
SEEDAVG_LABEL = "SEEDAVG10"
# 10/16〜: 同じ束で 3 系統合算・予測価格の掛金(v3)。有効化ファイルの名前で判定し、内訳は公開しない。
SEEDAVG_ENABLE_FILES = {"live.enabled": "SEEDAVG10", "live_a_i30.enabled": "LIVE v2",
                        "live_a_i30_predprice.enabled": "LIVE v3", "live_a_i30_predprice_refill.enabled": "LIVE v4"}
SEEDAVG_ROOT = "/home/sub/m1_seedavg_family_shadow_v1"


def strategy_label(contract):
    for prefix, label in (("union6_mid50_100", "UNION6"), ("union5_v1_1", "UNION5 v1.1"), ("union4_v1_1", "UNION4 v1.1"),
                          ("union3_v1_1", "UNION3 v1.1"), ("union3_formal", "UNION3")):
        if str(contract).startswith(prefix):
            return label
    return None


def dispatch_paths(day, eng):
    names = UNION_DISPATCH_DIRS if eng in PUBLIC_LIVE_ENGINES else (f"{eng}_dispatch",)
    return [p for name in names for p in sorted((day / "micro_live" / name).glob("*.json"))]
# 推論artifactのdir名が "<eng>_bets" でないエンジン
BETS_DIR_ALIAS = {"market_rank_kl_delta015": "market_rank_kl_delta015_forward_shadow_bets",
                  # 正式チャンピオン(family_ens_w070 δ0.05): source artifact→dispatcher実弾化
                  "family_ens_w070_delta005": "formal_champion_forward_source_v1/artifacts",
                  "union3_formal_kl_projection_delta015":
                      "union3_active_source/artifacts"}
# 無送信shadow形式のartifactを実弾ディスパッチする系(KL): 上位キー由来の指標
KL_META_KEYS = ("roi_role", "maturity_decision_use", "band_counts",
                "decision", "forward_eligibility", "projection", "runtime_snapshot")


def adapt_formal_champion(d):
    """正式チャンピオンのsource artifactをKL型(120配列+bets_final)へ正規化する。
    decision.candidate_bets(死亡済み残差候補)は送信禁止なので一切使わない。"""
    dec = d.get("decision")
    if not isinstance(dec, dict) or "formal_bets" not in dec or d.get("ev_120"):
        return d
    inp, prob = d.get("input") or {}, d.get("probability") or {}
    ko, od, pf = inp.get("kumi_order_120"), inp.get("odds_120"), prob.get("p0_decision")
    if not (ko and od and pf) or len(pf) != len(od):
        return d
    d["kumi_order_120"], d["odds_120"], d["p_final_120"] = ko, od, pf
    d["p_market_120"] = prob.get("market120")
    d["ev_120"] = [p * o for p, o in zip(pf, od)]
    d["bets_final"] = dec.get("formal_bets") or []
    d["band_counts"] = dec.get("band_counts")
    # 指標一覧へは正式側の集計だけ出す(死亡済み候補の名前を画面に出さない)
    d["decision"] = {k: v for k, v in dec.items() if not k.startswith("candidate")}
    d["_gate_no_ticket"] = "fc_no_ticket"
    return d


def probability_arm(key, label, probabilities, odds, kumis, ev_values=None, top_n=10):
    """1腕の120確率面を、公開用の上位確率と最大EVへ圧縮する。"""
    if not all(isinstance(values, list) and len(values) == 120
               for values in (probabilities, odds, kumis)):
        return None
    ev = ev_values if isinstance(ev_values, list) and len(ev_values) == 120 else [
        float(p) * float(o) for p, o in zip(probabilities, odds)
    ]
    if not all(isinstance(value, (int, float)) for value in ev):
        return None
    top = sorted(range(120), key=lambda idx: float(probabilities[idx]), reverse=True)[:top_n]
    imax = max(range(120), key=lambda idx: float(ev[idx]))
    return {
        "key": key,
        "label": label,
        "top": [{
            "k": str(kumis[idx]).replace("-", ""),
            "p": round(float(probabilities[idx]), 7),
            "o": round(float(odds[idx]), 1),
            "ev": round(float(ev[idx]), 4),
        } for idx in top],
        "max": {
            "k": str(kumis[imax]).replace("-", ""),
            "p": round(float(probabilities[imax]), 7),
            "o": round(float(odds[imax]), 1),
            "ev": round(float(ev[imax]), 4),
        },
    }


def adapt_union3(d, formal=None, kl015=None):
    """Union3/Union4/Union5 sourceを公開表示用へ正規化する。

    Union4はUnion3 v1.1へA4klを加えた券集合和であり、
    構成腕を独立戦略として集計しない。
    """
    if not isinstance(d.get("components"), dict):
        return d
    comp = d["components"]
    d["_strategy_label"] = strategy_label(d.get("contract"))
    proj = comp.get("projection") or {}
    ev = proj.get("ev_projection_120")
    kumis = d.get("kumi_order_120") or []
    odds = d.get("odds_120") or []
    arms = []
    if isinstance(formal, dict):
        arm = probability_arm(
            "formal", "正式チャンピオン",
            (formal.get("probability") or {}).get("p0_decision"),
            (formal.get("input") or {}).get("odds_120"),
            (formal.get("input") or {}).get("kumi_order_120"),
        )
        if arm:
            arms.append(arm)
    if isinstance(kl015, dict):
        arm = probability_arm(
            "kl015", "既存KL δ0.15",
            kl015.get("p_final_120"), kl015.get("odds_120"),
            kl015.get("kumi_order_120"), kl015.get("ev_120"),
        )
        if arm:
            arms.append(arm)
    arm = probability_arm(
        "projection015", "新KL射影 δ0.15",
        proj.get("p_projection_decision_120"), odds, kumis, ev,
    )
    if arm:
        arms.append(arm)
    arm = probability_arm(
        "a4kl", "A4kl 先着確率射影 δ0.15",
        comp.get("a4kl_probability_decision_120"), odds, kumis,
        comp.get("a4kl_ev_120"),
    )
    if arm:
        arms.append(arm)
    fifth = d.get("fifth_arm") or {}
    arm = probability_arm("r1pt", "第5腕 合成確率", fifth.get("decision_120"), odds, kumis)
    if arm:
        arm.update({"selected": int(comp.get("r1pt_count") or 0),
                    "added_after_dedup": int(comp.get("r1pt_added_count") or 0)})
        arms.append(arm)
    counts = comp.get("counts") or {}
    additions = comp.get("v1_1_addition_counts") or {}
    dbg = {
        "max_ev_gate": "union3_no_ticket",
        "union3_arms": {
            "formal": int(counts.get("formal") or 0),
            "kl015": int(counts.get("kl015") or 0),
            "projection015": int(counts.get("projection015") or 0),
        },
        "union3_unique_bets": int(d.get("n_bets_final") or len(d.get("bets_final") or [])),
        "union3_overlap_memberships": int(comp.get("overlap_memberships") or 0),
        "union3_v1_1_additions": {
            "formal_ev110": int(additions.get("formal_unused_1_30_ev110") or 0),
            "kl015_ev125": int(additions.get("kl015_unused_1_30_ev125") or 0),
        },
        "union4_v1_1_a4kl": {
            "selected": int(comp.get("a4kl_count") or 0),
            "added_after_dedup": int(comp.get("a4kl_added_count") or 0),
            "overlap": int(comp.get("a4kl_overlap_count") or 0),
        },
    }
    if arms:
        best = max(arms, key=lambda value: value["max"]["ev"])
        dbg.update({
            "max_ev": best["max"]["ev"],
            "max_ev_kumi": best["max"]["k"],
            "max_ev_odds": best["max"]["o"],
            "union3_max_ev_arm": best["label"],
        })
    sixth = d.get("sixth_arm")
    if isinstance(sixth, dict):
        ready = sixth.get("status") == "READY"
        reason = str(sixth.get("reason") or "")
        # Publish only an explicit small status object, never raw traceback/paths.
        d["_sixth_arm"] = {
            "label": "第6腕 50〜100倍の追加ルール",
            "status": "ready" if ready else "hold",
            "status_label": "計算完了" if ready else "追加を保留・Union5のみで判定",
            "reason": "同日先行レースの確定オッズが未取得" if "prior final coverage missing" in reason else ("" if ready else "追加腕の入力・検査条件が未完了"),
            "added": int(sixth.get("added_count") or 0),
        }
    d["debug"] = dbg
    d["_union3_arms"] = arms
    d["_gate_no_ticket"] = "union3_no_ticket"
    return d


def adapt_seedavg10(d, admission=None):
    """seedavg10 の無送信出力(m1_seedavg_family_shadow_v1)を公開表示用(KL型)へ正規化する。
    判定の確率は p_clip_120(市場で切った family 10種平均)、EV は p × round(odds,1)。
    実掛金は dispatcher の admission(③＋目標75%)を使い、送信前は予定額として扱う。"""
    if d.get("contract") != "m1_seedavg_family_shadow_v1":
        return d
    sys.path.insert(0, str(STACK / "src"))
    from stack2tan.ids import ALL_KUMIS_3TAN
    odds = [round(float(o), 1) for o in d.get("odds_120") or []]
    prob = d.get("p_clip_120") or []
    if len(odds) != 120 or len(prob) != 120:
        return d
    kumis = list(ALL_KUMIS_3TAN)
    ev = [float(p) * o for p, o in zip(prob, odds)]
    d["kumi_order_120"], d["odds_120"], d["p_final_120"], d["ev_120"] = kumis, odds, prob, ev
    staked = {b["kumi"]: b for b in (admission or {}).get("bets_final") or []}
    if str((admission or {}).get("contract", "")).startswith("live_a_i30"):
        # v2/v3 は現行以外の券も含むので admission の券を正にする(系統の内訳は出さない)
        d["bets_final"] = [{"kumi": b["kumi"], "odds": b["odds"], "ev": b["ev"], "p_model": b["p_model"],
                            "stake": b["stake"]} for b in admission["bets_final"]]
    else:
        d["bets_final"] = [{"kumi": b["kumi"], "odds": b["odds"], "ev": b["ev"], "p_model": b["p"],
                            "stake": (staked.get(b["kumi"]) or {}).get("stake") or b.get("flat100_reference_yen")}
                           for b in d.get("bets_flat100_reference") or []]
        # 複数系統の運用(LIVE v2〜v4)では、買う券は dispatcher の admission が決める。admission が無い間の
        # 「現行の条件(EV≥1.10)だけ通った券」は送信予定ではないので、予定の買い目として出さない(2026-11-16)。
        d["_reference_only"] = SEEDAVG_LABEL.startswith("LIVE v")
    inv = [1.0 / o if o > 0 else 0.0 for o in odds]
    tot = sum(inv) or 1.0
    arms = [a for a in (
        probability_arm("seedavg10", "10種平均 family", prob, odds, kumis, ev),
        probability_arm("market", "T-4 市場", [x / tot for x in inv], odds, kumis),
    ) if a]
    i0 = max(range(120), key=lambda i: ev[i])
    sv = sorted(ev)
    d["debug"] = {"max_ev": round(ev[i0], 4), "max_ev_kumi": kumis[i0], "max_ev_odds": odds[i0],
                  "ev_median_120": round(sv[60], 4), "ev_p90_120": round(sv[108], 4),
                  "n_odds_in_band": sum(1 for o in odds if o <= 300),
                  "max_ev_gate": "seedavg10_no_ticket", "rule": d.get("rule"),
                  "forward_eligible": bool(d.get("forward_eligible")),
                  "s_values": [float(x) for x in d.get("win6_p") or []]}
    if admission:
        plan = admission.get("plan") or {}
        d["debug"]["plan"] = {"target": plan.get("target"), "wealth_start": plan.get("wealth_start")}
    d["_strategy_label"] = SEEDAVG_LABEL
    d["_union3_arms"] = arms
    d["_gate_no_ticket"] = "seedavg10_no_ticket"
    return d


S2_LIVE = "/home/sub/s2_live_service/live"
FINAL_FETCH_PER_RUN = 6
NONBET_RESULT_FETCH_PER_RUN = 8  # 買っていないレースの結果を 1 回の実行で新しく取りに行く上限(取れた分は results/ にキャッシュ)


def attach_nonbet_results(races, hd, rescache, nmin):
    """買っていないレースにも 3 連単の結果の出目を付ける(2026-11-25)。表示のためだけで、損益・的中・合計には入れない。
    締切 6 分後から取りに行く。キャッシュの無いレースへの取得は 1 回の実行で NONBET_RESULT_FETCH_PER_RUN まで。"""
    budget = NONBET_RESULT_FETCH_PER_RUN
    wins = {}
    for r in races:
        rid = r.get("id")
        if r.get("bets") or r.get("win") or not r.get("deadline") or not rid:
            continue
        if r.get("cancel") or r.get("verdict") == "race_cancelled":
            continue
        if rid not in wins:
            wins[rid] = None
            try:
                h, m = r["deadline"].split(":")
                if nmin < int(h) * 60 + int(m) + 6:
                    continue
            except ValueError:
                continue
            try:
                _, jcd, rno = rid.split("_")
            except ValueError:
                continue
            f = rescache / f"venue_{jcd}_race_{int(rno):02d}_raceresult.json"
            rr = None
            if f.exists():
                try:
                    rr = json.load(open(f))
                except json.JSONDecodeError:
                    rr = None
            if rr is None:
                if budget <= 0:
                    continue
                budget -= 1
                fetch_result(hd, jcd, rno, rescache)
                try:
                    rr = json.load(open(f)) if f.exists() else None
                except json.JSONDecodeError:
                    rr = None
            try:
                win = rr["maindata"]["infolist3t"][0]["winno"]
            except (KeyError, IndexError, TypeError):
                win = None
            if win and re.fullmatch(r"[1-6]-[1-6]-[1-6]", str(win)):
                wins[rid] = win
        if wins[rid]:
            r["win"] = wins[rid]


def attach_a2(day, hd, races, now):
    """本番の A2(11/15〜)の確率・T−4 オッズと、締切後の確定オッズを detail に載せる(読み取りだけ)。

    p120 = A2 の出現率(sub の races/<rid>.npz の p_A)、f120 = 予測価格(fhat)、o120 = そのとき使った T−4 オッズ、m120 = その逆数の正規化、
    c120 = 確定オッズ(公式の finalodds=1 の版だけ。締切の 3 分後から取り、1 回の実行で FINAL_FETCH_PER_RUN 本まで)。
    npz の並びは KUMI_ORDER_120 と同じ(odds_t4 で照合済み)。npz が無いレースは元の表示のまま。
    """
    import numpy as np
    src, fin = day / "s2_races", day / "final_odds3t"
    src.mkdir(exist_ok=True); fin.mkdir(exist_ok=True)
    rsync(f"{SUB}:{S2_LIVE}/{hd}/races/*.npz", src)
    tsrc = day / "s2_oriten_tilt"; tsrc.mkdir(exist_ok=True)
    rsync(f"{SUB}:{S2_LIVE}/{hd}/oriten_tilt/*.npz", tsrc)
    budget = FINAL_FETCH_PER_RUN
    # 11/16: 買った券の「期待と実績」。的中の期待数 = 買った券の出現率の合計、払戻の期待 = 掛金 × 出現率 × 予測価格。
    ex = {"races": 0, "tickets": 0, "stake": 0, "hits": 0.0, "p_zero": 1.0, "payout": 0.0, "settled_races": 0, "settled_hits": 0.0, "actual_hits": 0, "unknown": 0}
    pos120 = {k: i for i, k in enumerate(KUMI_ORDER_120)}
    seen_a2 = False
    for r in races:
        d = r.get("detail")
        if not isinstance(d, dict):
            continue
        f = src / f"{r['id']}.npz"
        pa = od = fh = None
        if f.exists():
            try:
                with np.load(f, allow_pickle=False) as z:
                    pa, od, fh = z["p_A"].astype(float), z["odds_t4"].astype(float), z["fhat"].astype(float)
            except Exception:
                pa = od = fh = None
        # オリジナル展示の後からの補正(本番の買い目はこの確率で決まる。v38r2〜)。記録があるレースは補正後の確率を出す
        tilted = False; ft = tsrc / f"{r['id']}.npz"
        if pa is not None and ft.exists():
            try:
                with np.load(ft, allow_pickle=False) as z:
                    pt = z["p_tilt"].astype(float)
                if pt.shape == (120,) and np.isfinite(pt).all() and abs(float(pt.sum()) - 1.0) < 1e-3:
                    pa, tilted = pt, True
            except Exception:
                pass
        if pa is not None and fh is not None and pa.shape == (120,) and fh.shape == (120,) and od.shape == (120,):
            # 行に出す最大 EV は、本番の買う条件と同じ計算にする(A2 の出現率 × 予測価格、4 分前 300 倍以下)。
            # 現行(確率 × 4 分前のオッズ、線 1.10)の数字は買う条件と関係が無いので出さない(2026-11-16)。
            okv = np.isfinite(pa) & np.isfinite(fh) & (od > 0) & (np.round(od, 1) <= 300)
            seen_a2 = True; r["max_ev_src"] = "A2"
            if okv.any():
                evv = np.where(okv, pa * fh, -np.inf); i0 = int(evv.argmax())
                r["max_ev"], r["max_ev_kumi"] = round(float(evv[i0]), 4), KUMI_ORDER_120[i0]
            else:
                r["max_ev"] = r["max_ev_kumi"] = None
        if r.get("bets") and not r.get("obs"):
            if pa is None or pa.shape != (120,) or any(str(b.get("k")) not in pos120 for b in r["bets"]):
                ex["unknown"] += 1
            else:
                idx = [pos120[str(b["k"])] for b in r["bets"]]; q = float(sum(pa[i] for i in idx))
                ex["races"] += 1; ex["tickets"] += len(idx); ex["stake"] += int(sum(b.get("stake") or 0 for b in r["bets"]))
                ex["hits"] += q; ex["p_zero"] *= max(0.0, 1.0 - q)
                if fh is not None and fh.shape == (120,):
                    ex["payout"] += float(sum((b.get("stake") or 0) * pa[i] * fh[i] for b, i in zip(r["bets"], idx)))
                if r.get("win"):
                    ex["settled_races"] += 1; ex["settled_hits"] += q; ex["actual_hits"] += int(bool(r.get("hit")))
        # 2026-11-18: 買ったレースだけでなく、A2 の記録がある全レースで A2 の確率を出す(買い目なしのレースに現行の確率が出ていた)。現行・I30 の表示は外す
        if pa is not None and pa.shape == (120,) and od.shape == (120,) and np.isfinite(pa).all():
            inv = np.where(od > 0, 1.0 / np.where(od > 0, od, 1.0), 0.0)
            d["p120"] = [round(float(x), 6) for x in pa]
            d["o120"] = [round(float(x), 1) if x > 0 else None for x in od]
            d["m120"] = [round(float(x), 6) for x in inv / (inv.sum() or 1.0)]
            d["t5"] = [{"k": KUMI_ORDER_120[i], "p": round(float(pa[i]), 4)} for i in np.argsort(-pa)[:30]]
            if fh.shape == (120,):  # 予測価格(確定オッズの予測)。A2 の EV = 出現率 × 予測価格(本番の券の ev と一致を確認済み)
                d["f120"] = [round(float(x), 3) if np.isfinite(x) and x > 0 else None for x in fh]  # 3 桁: 画面の EV(推論 × 予測価格)が本番の判定とずれないように(1 桁だと 8.07 → 8.1 で 1.136 が 1.14 に見えた)
            d["psrc"] = "A2+オリ展" if tilted else "A2"
            for k in ("s", "arms", "mev", "mevk", "mevo", "med", "p90"):  # 現行(win6 の強度・腕ごとの確率・現行の計算の EV)は出さない
                d.pop(k, None)
        try:
            _, jcd, rno = r["id"].split("_")
            hh, mm = map(int, str(r.get("deadline") or "").split(":"))
        except ValueError:
            continue
        g = fin / f"venue_{jcd}_race_{int(rno):02d}_odds3t.json"
        if not g.exists() and budget > 0 and (now.hour * 60 + now.minute) - (hh * 60 + mm) >= 3:
            budget -= 1
            sys.path.insert(0, str(STACK / "scripts"))
            try:
                from live_fetch import fetch_odds3t
                x = fetch_odds3t(hd, jcd, int(rno), fin)
                if not x or str(x.get("finalodds")) != "1":
                    g.unlink(missing_ok=True)
            except Exception:
                g.unlink(missing_ok=True)
        if g.exists():
            try:
                lst = json.load(open(g))["maindata"]["odds3tlist"]
                by = {str(x["kumi"]): fnum(x["odds"]) for x in lst}
                d["c120"] = [by.get(k) if (by.get(k) or 0) > 0 else None for k in KUMI_ORDER_120]
            except Exception:
                pass
    if seen_a2:
        # A2 が動いている日は、A2 の記録が無い行(未処理など)に別の計算の EV を出さない
        for r in races:
            if r.get("eng") == SEEDAVG_ENGINE and r.get("max_ev_src") != "A2":
                r["max_ev"] = r["max_ev_kumi"] = None
    for k in ("hits", "p_zero", "settled_hits"):
        ex[k] = round(ex[k], 3)
    ex["payout"] = int(round(ex["payout"]))
    return ex


def bets_dir(eng):
    return BETS_DIR_ALIAS.get(eng, f"{eng}_bets")


def fnum(x, default=None):
    if x is None:
        return default
    s = re.sub(r"[^0-9.\-]", "", str(x))
    try:
        return float(s)
    except ValueError:
        return default


def fetch_result(hd, jcd, rno, cache_dir):
    """結果JSONをキャッシュ優先で取得 (stack2tanのfetch_raceresultを再利用)"""
    f = cache_dir / f"venue_{jcd}_race_{int(rno):02d}_raceresult.json"
    if f.exists():
        try:
            return json.load(open(f))
        except json.JSONDecodeError:
            pass
    sys.path.insert(0, str(STACK / "scripts"))
    try:
        from live_fetch import fetch_raceresult
        return fetch_raceresult(hd, jcd, int(rno), cache_dir)
    except Exception:
        return None


def seedavg_live_bundle():
    """有効化ファイル(SEEDAVG_ENABLE_FILES)のある束のパス(無ければ None)。中身は読まない。表示名も合わせる。"""
    global SEEDAVG_LABEL
    names = " ".join(f"{SEEDAVG_ROOT}/*/{n}" for n in SEEDAVG_ENABLE_FILES)
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", SUB, f"ls -d {names} 2>/dev/null"],
                           capture_output=True, text=True, timeout=12)
    except (subprocess.TimeoutExpired, OSError):
        return None
    paths = [line for line in r.stdout.split() if Path(line).name in SEEDAVG_ENABLE_FILES]
    if not paths:
        return None
    SEEDAVG_LABEL = SEEDAVG_ENABLE_FILES[Path(paths[-1]).name]
    return str(Path(paths[-1]).parent)


def detect_engines(hd, union_live=True, seedavg=None):
    """公開対象の実弾エンジンだけを返す。"""
    r = subprocess.run(
        ["ssh", SUB, f"ls -d {REMOTE}/{hd}/micro_live/*_submissions "
                     f"{REMOTE}/{hd}/micro_live/*_preflight.json "
                     f"{REMOTE}/{hd}/micro_live/*_dispatch "
                     f"{REMOTE}/{hd}/*_bets 2>/dev/null"],
        capture_output=True, text=True)
    live, bets = set(), set()
    for line in r.stdout.split():
        name = Path(line).name
        if name.endswith("_submissions"):
            live.add(name[:-len("_submissions")])
        elif name.endswith("_preflight.json"):
            live.add(name[:-len("_preflight.json")])
        elif name.endswith("_dispatch"):
            live.add(name[:-len("_dispatch")])
        elif name.endswith("_bets"):
            bets.add(name[:-len("_bets")])
    active = (live | bets) & PUBLIC_LIVE_ENGINES
    # 当日最初のartifact生成前も、予定表にUnionの待機行を出す(Unionが実弾で有効な日だけ)。
    if union_live:
        active |= PUBLIC_LIVE_ENGINES
    else:
        active -= PUBLIC_LIVE_ENGINES
    if seedavg:
        active.add(SEEDAVG_ENGINE)
    display_only = (DISPLAY_ONLY_ENGINES & bets) - active
    return sorted(active | display_only), display_only


def _now_hm_minus(dl):
    """締切"HH:MM"から現在までの経過分(締切前なら負)。"""
    try:
        now = datetime.datetime.now()
        h, m = map(int, str(dl).split(":"))
        return (now - now.replace(hour=h, minute=m, second=0,
                                  microsecond=0)).total_seconds() / 60
    except (ValueError, AttributeError):
        return -9999


def rsync(src, dst):
    subprocess.run(["rsync", "-az", "--timeout=20", src, str(dst) + "/"],
                   capture_output=True)


def read_object(path: Path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def active_union_label():
    """Read only enabled strategy names; never expose marker bodies or models."""
    command = "cd /home/sub/stack2tan && for name in union6_mid50_100 union5_v1_1 union4_v1_1 union3_v1_1 union3_formal_kl_projection; do if [ -f config/live_sleeves/${name}_micro_live.enabled ]; then printf '%s' \"$name\"; break; fi; done"
    try:
        result = subprocess.run(["ssh", "-o", "ConnectTimeout=6", SUB, command],
                                capture_output=True, text=True, timeout=12)
        return strategy_label(result.stdout.strip()) if result.returncode == 0 else None
    except (subprocess.TimeoutExpired, OSError):
        return None


def completed_union_sources(day, current_label):
    """Keep strategy caches separate; prefer the newest completed source per race."""
    chosen = {}
    for source in UNION_SOURCE_DIRS:
        for path in sorted((day / "union_source_versions" / source).glob("*.json")):
            row = read_object(path) or {}
            rid = row.get("race_id")
            if not rid:
                continue
            if source == "union5_v1_1_source_v1" and current_label == "UNION6":
                receipt = read_object(day / "micro_live/union5_v1_1_dispatch" / (rid + ".json")) or {}
                # Union6 builds Union5 internally first. Only retain a historical
                # Union5 row when its own dispatcher actually made a decision.
                if receipt.get("status") not in {"submitted", "rule_skip", "blocked", "sender_blocked", "error"}:
                    continue
            chosen[rid] = path
    return [chosen[rid] for rid in sorted(chosen)]


def official_payouts(items):
    """stack2tan の公式払戻コマンドで払戻を計算する。失敗したら None(呼び出し側が簡易計算に戻す)。"""
    if not items:
        return {}
    req = {"races": [{"race_id": r["id"], "results_dir": str(cache), "bets": [{"k": b["k"], "stake": b["stake"]} for b in r["bets"]]}
                     for r, cache in items]}
    try:
        out = subprocess.run([str(STACK / ".venv/bin/python"), str(STACK / "scripts/v5/official_race_payouts_cli_v1.py")],
                             input=json.dumps(req), capture_output=True, text=True, timeout=120)
        return json.loads(out.stdout) if out.returncode == 0 else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None


def settle_simple(r, rr, total):
    """従来の簡易計算(公式コマンドが使えないときだけ)。同着は勝ち番1つだけを見る。"""
    try:
        i3 = rr["maindata"]["infolist3t"][0]
        win = i3["winno"]
        div = int(re.sub(r"[^0-9]", "", i3.get("dividend") or "") or 0)
    except (KeyError, IndexError, TypeError):
        return
    wk = win.replace("-", "")
    if not wk.isdigit():
        r["win"] = win; r["pnl"] = 0; r["prov"] = True; r["cancel"] = True; r["ret"] = sum(b["stake"] for b in r["bets"]); r["hit"] = False
        return
    ret = {str(x) for x in (rr["maindata"].get("returnlist") or [])}
    stake = payout = refunded = 0
    for b in r["bets"]:
        if ret and any(c in ret for c in b["k"]):
            refunded += b["stake"]
            continue
        stake += b["stake"]
        if b["k"] == wk:
            payout += b["stake"] // 100 * div
    r["win"] = win; r["pnl"] = payout - stake; r["prov"] = True; r["hit"] = bool(payout)  # 返還は的中に数えない
    if refunded:
        r["ret"] = refunded
    total["stake"] += stake; total["payout"] += payout; total["pnl"] += payout - stake
    if payout:
        total["hits"] += 1



CANCEL_LINE = re.compile(r"CANCELLED: \w+ jcd=(\d+) rno=(\d+)")


def cancelled_races(day):
    """sub の取得ログ(公式の応答が「該当レースは中止になりました」のときに live_fetch が残す行)から、中止のレース (場, R) を読む。読めなければ空。"""
    try:
        text = (day / 'cancel_status' / 'odds3t_multisnapshot_diagnostics.log').read_text(errors='replace')
    except OSError:
        return set()
    return {(j.zfill(2), int(n)) for j, n in CANCEL_LINE.findall(text)}


def missing_race_rows(races, sched, day, engines, receipts, now):
    """Retain passed deadlines without inventing predictions, purchases or P&L."""
    if SEEDAVG_ENGINE not in engines:
        return []
    seen = {r['id'] for r in races if r['eng'] == SEEDAVG_ENGINE}
    added = []
    cancelled = cancelled_races(day)
    first_off = {}  # 場ごとの、中止の応答があった最初の R。中止が出たら同じ場のそれ以降のレースは全部中止(2026-11-18 ユーザー確認)
    for j, n in cancelled:
        first_off[j] = min(n, first_off.get(j, n))
    for rid, sc in sched.items():
        if rid in seen or (SEEDAVG_ENGINE, rid) in receipts:
            continue
        try:
            deadline = datetime.datetime.strptime(sc['hd'] + ' ' + sc['deadline'], '%Y%m%d %H:%M')
        except (KeyError, TypeError, ValueError):
            continue
        if now < deadline:
            continue
        bi = read_object(day / 'beforeinfo_status' / f"venue_{sc['jcd']}_race_{int(sc['rno']):02d}_beforeinfo.json") or {}
        key = (bi.get('dataheader') or {}).get('datakey') or {}
        same_page = str(key.get('hd')) == str(sc['hd']) and str(key.get('jcd')).zfill(2) == str(sc['jcd']).zfill(2) and str(key.get('rno')) == str(int(sc['rno']))
        absent = sorted({int(t['teino']) for t in (bi.get('maindata') or {}).get('teiinfolist', [])
                         if same_page and str(t.get('absentflag')) == '1' and str(t.get('teino')) in ('1','2','3','4','5','6')})
        reason = ('・'.join(str(n) + '号艇' for n in absent) + 'が欠場。推論・購入の記録はありません。') if absent else '締切を過ぎていますが、推論・購入の記録がありません。理由は未確認です。'
        called_off = (str(sc['jcd']).zfill(2), int(sc['rno'])) in cancelled or sc.get('cancelled') is True or int(sc['rno']) > first_off.get(str(sc['jcd']).zfill(2), 99)  # 予定表の印は、取得が止まった後のレース(夕方の予定表の更新が付ける)も拾う
        if called_off:
            absent = []; reason = 'レースは中止です(公式の応答で確認)。推論・購入の記録はありません。'
        added.append(dict(id=rid, eng=SEEDAVG_ENGINE, strategy_label=SEEDAVG_LABEL, obs=False,
                          venue=sc.get('venue_name'), rno=sc['rno'], deadline=sc['deadline'],
                          verdict='race_cancelled' if called_off else 'withdrawal_skip' if absent else 'missing_processing_record',
                          skip_reason=reason, absent_boats=absent, status_only=True,
                          bets=[], planned_bets=[], win=None, pnl=None, settled=False, detail={}))
    return added


# ランプのプレミア点灯の境目: 当日の損益が資金(プール)の何割を超えたら「たくさん儲かった」とみなすか
LAMP_PREMIUM_POOL_RATIO = 0.05
SEEDAVG_LEDGER = "/home/sub/m1_seedavg_family_shadow_v1/bundle_20260924b/live_state/capital_ledger.json"


def lamp_thresholds(day):
    """sub の資金台帳(読み取りだけ)から、プレミア点灯の境目を円で出す。資金の額そのものは公開データに入れない。
    台帳が読めないときは None(プレミア点灯なし、プラスなら通常の点灯)。"""
    dst = day / "ledger"
    dst.mkdir(exist_ok=True)
    rsync(f"{SUB}:{SEEDAVG_LEDGER}", dst)
    try:
        wealth = int(json.load(open(dst / "capital_ledger.json"))["wealth"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"premium_pnl_yen": None, "pool_ratio": LAMP_PREMIUM_POOL_RATIO}
    return {"premium_pnl_yen": int(round(wealth * LAMP_PREMIUM_POOL_RATIO, -2)), "pool_ratio": LAMP_PREMIUM_POOL_RATIO}


def main():
    hd = sys.argv[1] if len(sys.argv) > 1 else datetime.date.today().strftime("%Y%m%d")
    day = CACHE / hd
    day.mkdir(parents=True, exist_ok=True)
    current_label = active_union_label()
    seedavg = seedavg_live_bundle()
    engines, display_only = detect_engines(hd, union_live=current_label is not None, seedavg=seedavg)
    print("engines:", engines, "display_only:", sorted(display_only))
    rsync(f"{SUB}:{REMOTE}/{hd}/schedule.json", day)
    rsync(f"{SUB}:{REMOTE}/{hd}/morning_status.json", day)
    rsync(f"{SUB}:{REMOTE}/{hd}/venue_*_racecard.json", day / "cards")
    rsync(f"{SUB}:/home/sub/stack2tan/data/json/{hd[:4]}/{hd[4:6]}/{hd[6:]}/"
          f"venue_*_oddstf.json", day / "oddstf")
    rsync(f"{SUB}:{REMOTE}/{hd}/micro_live/", day / "micro_live")
    union_components = day / "union3_components"
    (union_components / "formal").mkdir(parents=True, exist_ok=True)
    (union_components / "kl015").mkdir(parents=True, exist_ok=True)
    rsync(f"{SUB}:{REMOTE}/{hd}/formal_champion_forward_source_v1/artifacts/",
          union_components / "formal")
    rsync(f"{SUB}:{REMOTE}/{hd}/market_rank_kl_delta015_forward_shadow_bets/",
          union_components / "kl015")
    for eng in engines:
        (day / bets_dir(eng)).mkdir(parents=True, exist_ok=True)
        if eng == "union3_formal_kl_projection_delta015":
            # The accounting key stays stable across the in-day v1.1 cutover.
            # Merge old pre-cutover artifacts with v1.1 artifacts so today's
            # already settled/live rows do not disappear from the public page.
            for source in UNION_SOURCE_DIRS:
                target = day / "union_source_versions" / source
                target.mkdir(parents=True, exist_ok=True)
                rsync(f"{SUB}:{REMOTE}/{hd}/{source}/artifacts/", target)
        elif eng == SEEDAVG_ENGINE:
            rsync(f"{SUB}:{seedavg}/outputs/{hd}/", day / bets_dir(eng))
            for sub_dir, local in (("dispatch", day / "micro_live" / f"{eng}_dispatch"),
                                   ("admissions", day / f"{eng}_admissions")):
                local.mkdir(parents=True, exist_ok=True)
                rsync(f"{SUB}:{seedavg}/live_state/{sub_dir}/{hd}/", local)
        else:
            rsync(f"{SUB}:{REMOTE}/{hd}/{bets_dir(eng)}/", day / bets_dir(eng))

    sched = {}
    sp = day / "schedule.json"
    if sp.exists():
        for r in json.load(open(sp)):
            rid = f"{r['hd']}_{r['jcd']}_{int(r['rno']):02d}"
            sched[rid] = r

    # Read-only public status material; no inference or betting operation.
    if SEEDAVG_ENGINE in engines:
        status_dir = day / "beforeinfo_status"
        status_dir.mkdir(exist_ok=True)
        rsync(f"{SUB}:/home/sub/s2_live_service/live/{hd}/live_bi/venue_*_beforeinfo.json", status_dir)
        (day / "cancel_status").mkdir(exist_ok=True)
        rsync(f"{SUB}:{REMOTE}/{hd}/logs/odds3t_multisnapshot_diagnostics.log", day / "cancel_status")

    settle = {}
    total = {"stake": 0, "payout": 0, "pnl": 0, "hits": 0}
    for f in (day / "micro_live").glob("*_capital_settlement.json"):
        try:
            s = json.load(open(f))
        except json.JSONDecodeError:
            continue
        eng = f.name.replace("_capital_settlement.json", "")
        if eng not in engines:
            continue
        for row in s.get("rows", []):
            settle[(eng, row["race_id"])] = row
        total["stake"] += s.get("stake_yen") or 0
        total["payout"] += s.get("payout_yen") or 0
        total["pnl"] += s.get("pnl_yen") or 0
        total["hits"] += sum(1 for r in s.get("rows", []) if r.get("hits"))

    # 実送信レシート(bet-serverが受理した額)が賭金の正
    receipts = {}
    blocked = {}
    for eng in engines:
        for f in (day / "micro_live" / f"{eng}_submissions").glob("*_live.json"):
            try:
                rc = json.load(open(f))
            except json.JSONDecodeError:
                continue
            rid = rc.get("source_race_id") or f.stem.replace("_live", "")
            res = rc.get("result") or {}
            if rc.get("status") != "submitted_success" and res.get("status") != "success":
                # 送信前ガード遮断等: 実弾は出ていないので賭金0として記録
                blocked[(eng, rid)] = rc.get("status") or res.get("status") or "blocked"
                continue
            receipts[(eng, rid)] = {
                b["combo"].replace("-", ""): b["amount"]
                for b in (rc.get("payload") or {}).get("bets", [])}
        # KL型: ディスパッチ受領票(重複除去/締切/sender遮断)
        for f in dispatch_paths(day, eng):
            try:
                dr = json.load(open(f))
            except json.JSONDecodeError:
                continue
            rid = dr.get("race_id") or f.stem
            st, reason = dr.get("status"), str(dr.get("reason") or "")
            if st in ("submitted", "admitted", "already_attempted"):
                continue
            pre = ("union3_" if eng.startswith("union3_") else
                   ("fc_" if eng.startswith("family_ens") else
                    ("sa10_" if eng == SEEDAVG_ENGINE else "kl_")))
            if st == "late_skip":
                blocked.setdefault((eng, rid), pre + "deadline")
            elif "overlap" in reason or "dedup" in reason:
                blocked.setdefault((eng, rid), pre + "overlap")
            elif "deadline" in reason or "remaining" in reason:
                blocked.setdefault((eng, rid), pre + "deadline")
            else:
                blocked.setdefault((eng, rid), pre + str(st))

    races = []
    for eng in engines:
        is_observer = eng in display_only
        paths = completed_union_sources(day, current_label) if eng in PUBLIC_LIVE_ENGINES else sorted((day / bets_dir(eng)).glob("*.json"))
        for f in paths:
            try:
                d = json.load(open(f))
            except json.JSONDecodeError:
                continue
            rid = d.get("race_id", f.stem)
            if not rid or not rid.startswith(hd):
                continue  # 当日以外(朝の試行ログ等)/preflight等の非レースJSONを除外
            formal = read_object(union_components / "formal" / f"{rid}.json")
            kl015 = read_object(union_components / "kl015" / f"{rid}.json")
            if eng == SEEDAVG_ENGINE:
                d = adapt_seedavg10(d, read_object(day / f"{eng}_admissions" / f"{rid}.json"))
            else:
                d = adapt_union3(adapt_formal_champion(d), formal, kl015)
            dbg = d.get("debug") or {}
            if not dbg and isinstance(d.get("ev_120"), list) and d.get("kumi_order_120"):
                # KL型: debug無し。120配列から同等指標を合成
                ev, ko0, od = d["ev_120"], d["kumi_order_120"], d.get("odds_120") or []
                i0 = max(range(len(ev)), key=lambda i: ev[i])
                sv = sorted(ev)
                dbg = {"max_ev": round(ev[i0], 4), "max_ev_kumi": str(ko0[i0]).replace("-", ""),
                       "max_ev_odds": od[i0] if i0 < len(od) else None,
                       "ev_median_120": round(sv[len(sv) // 2], 4),
                       "ev_p90_120": round(sv[int(len(sv) * 0.9)], 4),
                       "n_odds_in_band": None,
                       "max_ev_gate": d.get("_gate_no_ticket", "kl_no_ticket")}
                for k in KL_META_KEYS:
                    if d.get(k) is not None:
                        dbg[k] = d[k]
            row = settle.get((eng, rid), {})
            amts = receipts.get((eng, rid))
            bf = d.get("bets_final") or []
            if amts is not None:
                bets = [{"k": b["kumi"], "o": b.get("odds"),
                         "ev": round(b.get("ev", 0), 2), "stake": amts[b["kumi"]],
                         "pm": round(b["p_model"], 5) if b.get("p_model") else None}
                        for b in bf if b["kumi"] in amts]
                for k, a in amts.items():
                    if not any(x["k"] == k for x in bets):
                        bets.append({"k": k, "o": None, "ev": None, "stake": a})
            else:
                bets = [{"k": b["kumi"], "o": b.get("odds"),
                         "ev": round(b.get("ev", 0), 2),
                         # 実送信後は上のreceipt額で置換される。送信前だけ予定額を表示する。
                         "stake": (b.get("stake_flat100") or b.get("stake") or
                                   b.get("source_shadow_stake")),
                         "pm": round(b["p_model"], 5) if b.get("p_model") else None}
                        for b in bf]
            blk = blocked.get((eng, rid))
            if blk and not bf:
                blk = None  # 券なしレースの受領票は遮断でなく単なる見送り
            if blk and amts is None:
                bets = []  # ガード遮断: 意図買い目はあるが未送信=賭金0
            elif bets and amts is None:
                # 実弾エンジンなのに締切+2分を過ぎてもreceiptが無い=送信未確認。
                # 実額が証明できないので成績へ入れない(送信経路の欠陥検知を兼ねる)
                sc0 = sched.get(rid, {})
                dl0 = sc0.get("deadline")
                if dl0 and _now_hm_minus(dl0) >= 2:
                    bets = []
                    blk = "no_receipt"
            if is_observer:
                bets = []  # shadowの疑似買い目を実弾成績へ混ぜない
            planned = []
            awaiting = False
            if bets and amts is None:
                # Source stake is a research reference, never an actual debit.
                if d.get("_reference_only"):
                    awaiting = True  # dispatcher の判定待ち(現行の条件だけ通過)。送信予定の券ではない
                else:
                    planned = [{k: v for k, v in bet.items() if k != "stake"} for bet in bets]
                bets = []
            # debug全フィールドの自動吸い上げ (スカラー+1段ネスト辞書)
            SKIP = {"max_ev", "max_ev_kumi", "max_ev_odds", "ev_median_120",
                    "ev_p90_120", "n_odds_in_band", "s_values", "ts_mu",
                    "ts_sigma", "weather_wr"}
            extra = {}
            for k, v in dbg.items():
                if k in SKIP:
                    continue
                if isinstance(v, bool) or isinstance(v, (int, str)):
                    extra[k] = str(v)[:60] if isinstance(v, str) else v
                elif isinstance(v, float):
                    extra[k] = round(v, 4)
                elif isinstance(v, dict):
                    for k2, v2 in v.items():
                        if isinstance(v2, bool) or isinstance(v2, (int, str)):
                            extra[f"{k}.{k2}"] = (str(v2)[:60]
                                                  if isinstance(v2, str) else v2)
                        elif isinstance(v2, float):
                            extra[f"{k}.{k2}"] = round(v2, 4)
            pf, ko = d.get("p_final_120"), d.get("kumi_order_120")
            p120 = None
            if pf and ko:
                t5 = [{"k": str(k2).replace("-", ""), "p": round(p2, 4)}
                      for k2, p2 in sorted(zip(ko, pf), key=lambda x: -x[1])[:30]]
                # 120通り全部(標準の辞書順 123,124,…,654 に並べ直す。画面側で確率順に並べる)
                by_k = {str(k2).replace("-", ""): float(p2) for k2, p2 in zip(ko, pf)}
                if len(by_k) == 120:
                    p120 = [round(by_k.get(k3, 0.0), 6) for k3 in KUMI_ORDER_120]
            # 市場の出現率(T-4オッズの逆数を正規化)。p120 と同じ並び
            m120 = None
            od = d.get("odds_120")
            if p120 and ko and isinstance(od, list) and len(od) == 120:
                inv = {str(k2).replace("-", ""): (1.0 / float(o2) if o2 and float(o2) > 0 else 0.0) for k2, o2 in zip(ko, od)}
                tot = sum(inv.values()) or 1.0
                m120 = [round(inv.get(k3, 0.0) / tot, 6) for k3 in KUMI_ORDER_120]
            o120 = None
            if p120 and ko and isinstance(od, list) and len(od) == 120:
                by_o = {str(k2).replace("-", ""): round(float(o2), 1) for k2, o2 in zip(ko, od) if o2 is not None}
                o120 = [by_o.get(k3) for k3 in KUMI_ORDER_120]
            else:
                t5 = [{"k": t["kumi"], "p": round(t["prob"], 4)}
                      for t in d.get("p_final_top5") or []]
            for k in ("candidate", "package_for_day", "gate_score", "day_metric_a",
                      "day_metric_b", "day_metric_combo", "state_mode",
                      "observation_only"):
                v = d.get(k)
                if isinstance(v, bool) or isinstance(v, (int, str)):
                    extra[k] = str(v)[:60] if isinstance(v, str) else v
                elif isinstance(v, float):
                    extra[k] = round(v, 4)
            sc = sched.get(rid, {})
            races.append({
                "id": rid, "eng": eng,
                "strategy_label": d.get("_strategy_label"),
                "obs": is_observer,
                "venue": sc.get("venue_name"), "rno": sc.get("rno"),
                "deadline": sc.get("deadline"),
                "verdict": ("observe" if is_observer else
                            ("blocked:" + blk if (blk and not bets) else
                             ("bet" if bets else ("pending_submission" if planned else
                                                  ("awaiting_dispatch" if awaiting else dbg.get("max_ev_gate", "no_ev")))))),
                "max_ev": dbg.get("max_ev"), "max_ev_kumi": dbg.get("max_ev_kumi"),
                "bets": bets,
                "planned_bets": planned,
                "win": row.get("winno_3t"), "pnl": row.get("pnl_yen"),
                "settled": row.get("status") == "settled",
                "detail": {
                    "s": [round(x, 3) for x in dbg.get("s_values", [])],
                    "mu": [round(x, 1) for x in dbg.get("ts_mu", [])],
                    "sg": [round(x, 2) for x in dbg.get("ts_sigma", [])],
                    "wr": [round(x, 3) for x in dbg.get("weather_wr", [])],
                    "t5": t5,
                    "p120": p120,
                    "m120": m120,
                    "o120": o120,
                    "med": dbg.get("ev_median_120"), "p90": dbg.get("ev_p90_120"),
                    "nb": dbg.get("n_odds_in_band"),
                    "mev": dbg.get("max_ev"), "mevk": dbg.get("max_ev_kumi"),
                    "mevo": dbg.get("max_ev_odds"), "x": extra},
            })
            races[-1]["detail"]["arms"] = d.get("_union3_arms") or []
            if d.get("_sixth_arm"):
                races[-1]["detail"]["sixth_arm"] = d["_sixth_arm"]
    # 暫定精算: 本体settle未反映のBETレースは自前で結果を取得しPnLを仮確定。
    # 払戻は stack2tan の公式払戻(r9 と同じ解析: 不成立=全額返還、出遅れ・フライング等の返還艇を含む券=元返し、同着=複数の払戻)で計算する
    # (scripts/v5/official_race_payouts_cli_v1.py = seedavg10 dispatcher の正式精算と同じ関数)。失敗したときだけ従来の簡易計算に戻す
    rescache = day / "results"
    rescache.mkdir(exist_ok=True)
    now = datetime.datetime.now()
    nmin = now.hour * 60 + now.minute
    due = []
    for r in races:
        if not r["bets"] or r["pnl"] is not None or not r.get("deadline"):
            continue
        h, m = r["deadline"].split(":")
        if nmin < int(h) * 60 + int(m) + 6:  # 結果確定待ち
            continue
        _, jcd, rno = r["id"].split("_")
        rr = fetch_result(hd, jcd, rno, rescache)
        if not rr:
            continue
        due.append((r, rr))
    official = official_payouts([(r, rescache) for r, _ in due])
    for r, rr in due:
        try:
            win = rr["maindata"]["infolist3t"][0]["winno"]
        except (KeyError, IndexError, TypeError):
            win = None
        res = official.get(r["id"]) if official is not None else None
        if res is not None and not res.get("pending"):
            stake = sum(b["stake"] for b in r["bets"]); payout = int(res["payout"])
            r["win"] = win; r["pnl"] = payout - stake; r["prov"] = True; r["official"] = True
            r["hit"] = bool(res.get("hits"))  # 的中 = 買った券が当たった。返還だけで払戻が出たレースは外れ扱い
            if win is not None and not win.replace("-", "").isdigit():
                r["cancel"] = True; r["ret"] = stake
            total["stake"] += stake; total["payout"] += payout; total["pnl"] += payout - stake
            if res.get("hits"): total["hits"] += 1
            continue
        if official is not None:
            continue  # 公式の解析で結果がまだ読めない=未確定のまま
        settle_simple(r, rr, total)

    if hd >= pnl_split.START:
        paid = [r for r in races if not r.get("obs") and r["bets"] and r["pnl"] is not None
                and (r["eng"], r["id"]) in receipts]
        if paid:
            directory = pnl_split.sync_logs(hd, CACHE, SUB, [r["id"] for r in paid], live=True)
            for r in paid:
                bets = list(receipts[r["eng"], r["id"]].items())
                if sorted(bets) != sorted((b["k"], b["stake"]) for b in r["bets"]):
                    continue
                gross = sum(a for k, a in bets)
                count = ((official or {}).get(r["id"]) or {}).get("hits", int(bool(r.get("hit"))))
                r["parts"] = pnl_split.split(directory, r["id"], bets, gross, gross + r["pnl"], count, rescache)

    races.extend(missing_race_rows(races, sched, day, engines, receipts, now))
    races.sort(key=lambda r: (r["deadline"] or "99:99", r["id"], r["eng"]))
    attach_nonbet_results(races, hd, rescache, nmin)
    expect = attach_a2(day, hd, races, datetime.datetime.now())

    # システムランプ: bet-server状態 / 朝バッチ / 推論の鮮度
    sysd = {}
    latest = None
    for eng in engines:
        for f in (day / "micro_live" / f"{eng}_submissions").glob("*_live.json"):
            m = f.stat().st_mtime
            if latest is None or m > latest[0]:
                latest = (m, f)
    # bet-server状態は現在値を直接参照(読み取りGET)。届かない時だけ最新receiptで代替
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=6", SUB,
                            "curl -s --max-time 5 http://localhost:8080/status"],
                           capture_output=True, text=True, timeout=15)
        bs = json.loads(r.stdout) if r.stdout.strip().startswith("{") else {}
        if "logged_in" in bs:
            sysd["bet"] = {"ok": bool(bs.get("logged_in")), "bal": bs.get("balance"),
                           "n": bs.get("today_bets"), "src": "live"}
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        pass
    if "bet" not in sysd and latest:
        try:
            bs = json.load(open(latest[1])).get("bet_server_status") or {}
            sysd["bet"] = {"ok": bool(bs.get("logged_in")), "bal": bs.get("balance"),
                           "src": "receipt"}
        except json.JSONDecodeError:
            pass
    ms = day / "morning_status.json"
    if ms.exists():
        sysd["morning"] = {"ok": True, "t": datetime.datetime.fromtimestamp(
            ms.stat().st_mtime).strftime("%H:%M")}
    newest = 0.0
    for eng in engines:
        paths = completed_union_sources(day, current_label) if eng in PUBLIC_LIVE_ENGINES else (day / bets_dir(eng)).glob("*.json")
        for f in paths:
            newest = max(newest, f.stat().st_mtime)
    if newest:
        sysd["infer_age_min"] = round((time.time() - newest) / 60, 1)

    schedule = [{"id": rid, "v": r.get("venue_name"), "jcd": r["jcd"],
                 "rno": r["rno"], "dl": r.get("deadline")}
                for rid, r in sorted(sched.items(),
                                     key=lambda kv: kv[1].get("deadline") or "99")]
    # 次レース表示用: 出走表(枠/選手/級/勝率/ST)+単勝オッズ
    for s in schedule:
        jcd, rno = s["jcd"], int(s["rno"])
        cf = day / "cards" / f"venue_{jcd}_race_{rno:02d}_racecard.json"
        if cf.exists():
            try:
                tl = json.load(open(cf))["maindata"]["teiinfolist"]
                s["card"] = [{"n": int(t["teino"]),
                              "name": t["racername"].replace("\u3000", " ").strip(),
                              "cls": t["classname"], "win": fnum(t.get("zwinper")),
                              "st": fnum(t.get("avest"))} for t in tl]
            except (KeyError, ValueError, json.JSONDecodeError):
                pass
        tf = day / "oddstf" / f"venue_{jcd}_race_{rno:02d}_oddstf.json"
        if tf.exists():
            try:
                om = json.load(open(tf))["maindata"]
                tans = {e["kumi"]: fnum(e.get("odds")) for e in om.get("oddstlist", [])}
                s["tan"] = [tans.get(str(i)) for i in range(1, 7)]
                s["tan_t"] = om.get("updatetime")
            except (KeyError, json.JSONDecodeError):
                pass

    out = {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date": hd,
        "n_scheduled": len(sched),
        "schedule": schedule,
        "n_processed": len({r["id"] for r in races if not r.get("status_only")}),
        "n_status_only": sum(bool(r.get("status_only")) for r in races),
        "n_bet_races": len({r["id"] for r in races if r["bets"]}),
        "n_bet_tickets": sum(len(r["bets"]) for r in races if not r.get("obs")),  # 買った券の合計(レース数とは別)
        "total": total,
        "expect": expect,
        "lamp": lamp_thresholds(day),
        "sys": sysd,
        "races": races,
        "engine_labels": {**{eng: current_label for eng in PUBLIC_LIVE_ENGINES if current_label},
                          **({SEEDAVG_ENGINE: SEEDAVG_LABEL} if seedavg else {})},
    }
    dst = REPO / "data"
    dst.mkdir(exist_ok=True)
    temporary = dst / f".live_today.{os.getpid()}.tmp"
    with temporary.open("w") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    temporary.replace(dst / "live_today.json")
    print(f"live_today.json: {out['n_processed']} processed / "
          f"{out['n_scheduled']} scheduled, pnl {total['pnl']}")


if __name__ == "__main__":
    main()
