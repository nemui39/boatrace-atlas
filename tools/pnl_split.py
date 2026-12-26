"""Attribute settled, actually purchased tickets. Never publish model logs."""
import itertools
import os
import tempfile
from collections import Counter
import json
import re
import subprocess
from pathlib import Path

START = "20261222"
KUMI = ["".join(p) for p in itertools.permutations("123456", 3)]


def sync_logs(day, cache, sub, ids, live=False):
    directory = cache / "s5" / day
    if day < START or not re.fullmatch(r"\d{8}", day):
        return directory
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if live or any(not (directory / (rid + ".json")).is_file() for rid in ids):
            subprocess.run(["rsync", "-az", "--timeout=10", "--include=*.json", "--exclude=*",
                            f"{sub}:/home/sub/s2_live_service/live/{day}/s5/", str(directory) + "/"],
                           capture_output=True, timeout=15)
        _cache_retained(day, directory, sub, ids)
    except (OSError, subprocess.TimeoutExpired):
        pass  # Missing records remain unclassified, never inferred as base.
    return directory


def _retained_ids(log_text, day):
    """Both positive decisions must agree. A missing S5 response alone proves nothing."""
    parent = Counter()
    retain = Counter()
    for line in log_text.splitlines():
        if line.startswith("v39d {"):
            try:
                d = json.loads(line[5:])
                ids = d["ids"]
                if (isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], str)
                        and d["reason"].startswith("retain v38r9 ")):
                    parent[ids[0]] += 1
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
        m = re.fullmatch(r"S5 retain parent \['(" + day + r"_\d{2}_\d{2})'\] ValueError parent fallback", line)
        if m:
            retain[m[1]] += 1
    return {r for r in retain if retain[r] == parent[r] == 1}


def _orders(folder, rid):
    """Confirm this exact race and the proposal, without retaining private ledger data."""
    name = rid + ".json"
    if any(os.path.lexists(folder / d / name) for d in ("s5", "v38r10")):
        return None
    r, p = (json.loads((folder / k / name).read_bytes()) for k in ("races", "proposals"))
    if not (r["contract"] == "s2_candidate_a_v1" and r["status"] == "done"
            and r["proposal_push_rc"] == 0 and p["runner"] == "s2_sub_runner_v1"
            and r["race_id"] == p["race_id"] == rid
            and r["forward_eligible"] is p["forward_eligible"] is True
            and r["scale"] == p["scale"] == {"live": 0, "A": 20, "I30": 0}
            and r["tickets_A"] == p["tickets_A"]
            and r["stake_real_ledger"] == p["stake_real_ledger"]):
        return None
    st = r["stake_real_ledger"]
    amounts = {}
    if st["status"] != "bought":
        return None
    for t in st["tickets"]:
        i, a = t["idx120"], t["amount"]
        if not (type(i) is int and 0 <= i < 120 and t["in_A"] is True and
                type(a) is int and a > 0 and a % 100 == 0 and KUMI[i] not in amounts):
            return None
        amounts[KUMI[i]] = a
    if not amounts or len(amounts) != len(p["tickets_A"]) or st["stake"] != sum(amounts.values()):
        return None
    for t in p["tickets_A"]:
        i = t["idx120"]
        if not (type(i) is int and 0 <= i < 120 and t["race_id"] == rid and
                t["kumi"] == KUMI[i] and KUMI[i] in amounts):
            return None
    if len({t["kumi"] for t in p["tickets_A"]}) != len(amounts):
        return None
    return amounts


def _cache_retained(day, directory, sub, ids):
    # Isolated per attempt. Never put invented records into the S5 directory.
    if day < "20261226":
        return
    marker = directory / ".retained"
    needed = sorted({r for r in ids if isinstance(r, str) and re.fullmatch(day + r"_\d{2}_\d{2}", r)
                     and not os.path.lexists(directory / (r + ".json"))
                     and not os.path.lexists(marker / (r + ".json"))})
    if not needed:
        return
    marker.mkdir(mode=0o700, exist_ok=True)
    if marker.resolve() != marker.absolute() or marker.stat().st_mode & 0o077:
        return
    with tempfile.TemporaryDirectory(dir=marker) as tmp:
        # Only the daily log and the named decisions for the otherwise unassigned races.
        patterns = ["--include=/daily.log"]
        for part in ("races", "proposals", "s5", "v38r10"):
            patterns.append(f"--include=/{part}/")
        patterns += [f"--include=/*/{r}.json" for r in needed]
        x = subprocess.run(["rsync", "-rz", "--timeout=7", *patterns, "--exclude=*",
                            f"{sub}:/home/sub/s2_live_service/live/{day}/", tmp + "/"],
                           capture_output=True, timeout=10)
        if x.returncode:
            return
        folder = Path(tmp)
        both = _retained_ids((folder / "daily.log").read_text(encoding="utf-8", errors="replace"), day)
        for r in needed:
            if r not in both:
                continue
            try:
                amounts = _orders(folder, r)
                if not amounts:
                    continue
                path = folder / "ok"
                path.write_text(json.dumps(dict(contract="confirmed_parent_v1", race_id=r, amounts=amounts)))
                path.replace(marker / (r + ".json"))
            except (KeyError, AttributeError, ValueError, TypeError, IndexError, OSError):
                continue


def _retained_labels(directory, rid, bets):
    proof = directory / ".retained" / (rid + ".json")
    if proof.resolve() != proof.absolute() or proof.parent.stat().st_mode & 0o077:
        raise ValueError("unexpected evidence path")
    m = json.loads(proof.read_text())
    if (directory.name != rid[:8] or rid[:8] < "20261226" or m["contract"] != "confirmed_parent_v1"
            or m["race_id"] != rid or not bets or m["amounts"] != dict(bets)):
        raise ValueError("retention evidence does not match purchase")
    if any(k not in KUMI or type(a) is not int or a <= 0 or a % 100 for k, a in bets):
        raise ValueError("bad purchase")
    return {k: "base" for k, _ in bets}


def from_result(directory, rid):
    _, j, n = rid.split("_")
    data = json.loads((directory / f"venue_{j}_race_{n}_raceresult.json").read_text())["maindata"]
    wins = {}
    for row in data["infolist3t"]:
        k = row["winno"].replace("-", "")
        if k in KUMI:
            wins[k] = (int(re.sub(r"\D", "", str(row["dividend"]))), None)
    return wins, {str(x) for x in data.get("returnlist") or []}


def split(directory, rid, bets, stake, payout, hits, result_dir=None, settlement=None):
    try:
        if not re.fullmatch(r"\d{8}_\d\d_\d\d", rid):
            return None
        if os.path.lexists(directory / (rid + ".json")):
            log = json.loads((directory / (rid + ".json")).read_text())
            if log["race_id"] != rid or log["mode"] not in ("shadow", "enabled"):
                return None
            base = log["base"]
            extra = [x["idx120"] for x in log["extra"]]
            ids = base + extra
            if any(type(i) is not int or not 0 <= i < 120 for i in ids) or len(set(ids)) != len(ids):
                return None
            if any(x["race_id"] != rid or x["kumi"] != KUMI[x["idx120"]] for x in log["extra"]):
                return None
            labels = {KUMI[i]: "base" for i in base}
            if log["mode"] == "enabled":
                labels.update({KUMI[i]: "s5" for i in extra})
        else:
            labels = _retained_labels(directory, rid, bets)
        if len({k for k, a in bets}) != len(bets):
            return None
        groups = {}
        for k, a in bets:
            groups.setdefault(labels[k], []).append((k, a))
        # With a single group the existing settlement is authoritative.
        if len(groups) == 1 and settlement is None and not hits:
            return {next(iter(groups)): dict(n=len(bets), s=stake, p=payout, h=0)}
        wins, refunds = settlement if settlement is not None else from_result(result_dir, rid)
        parts = {}
        for key, tickets in groups.items():
            part = parts[key] = dict(n=len(tickets), s=0, p=0, h=0)
            for k, a in tickets:
                if not wins or refunds.intersection(k):
                    if settlement is None:  # today's feed and CLI include refunds in gross
                        part["s"] += a
                        part["p"] += a
                    continue
                part["s"] += a
                if k in wins:
                    price, pop = wins[k]
                    part["p"] += a // 100 * price
                    part["h"] += 1
                    part.update(k=k, o=price / 100, pop=pop)
        if all(sum(p[field] for p in parts.values()) == total for field, total in
               (("n", len(bets)), ("s", stake), ("p", payout), ("h", hits))):
            return parts
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    return None
