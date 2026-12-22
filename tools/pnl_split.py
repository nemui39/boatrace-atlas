"""Attribute settled, actually purchased tickets. Never publish model logs."""
import itertools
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
    except (OSError, subprocess.TimeoutExpired):
        pass  # Missing records remain unclassified, never inferred as base.
    return directory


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
