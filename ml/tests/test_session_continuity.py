"""Сверка реконструкции C5′ с опубликованными срезами и независимым подсчётом."""

import json
import unittest
from collections import Counter, defaultdict
from itertools import combinations
from math import comb
from pathlib import Path

from tools.incident_intelligence.evidence import link_sessions
from tools.incident_intelligence.identity import digest
from tools.incident_intelligence.validation import observations, reconstruction_study

REPORT = Path(__file__).resolve().parents[2] / "docs/architecture/incident-intelligence"


def corrected_report():
    report = json.loads((REPORT / "c5-prime.json").read_bytes())
    note = (REPORT / "session-correction.md").read_text(encoding="utf-8")
    delta = json.loads(note.split("```json\n", 1)[1].split("```", 1)[0])
    report["sessions"]["S6"]["base"]["proposed"] = delta["sessions"]["S6"]["base"]["proposed"]
    report["S4_before_gap_check"].update(delta["S4_before_gap_check"])
    return report


class SessionContinuity(unittest.TestCase):
    def test_s6_pairs(self):
        events, truth = observations(6)
        grants = {digest(e) for e in events if e.get("session")}
        links = link_sessions(events, grants)
        self.assertEqual(links.keys(), truth.keys())
        groups = {key: link["group"] for key, link in links.items()}
        pairs = Counter()
        for a, b in combinations(truth, 2):
            joined = groups[a] is not None and groups[a] == groups[b]
            pairs[truth[a] == truth[b], joined] += 1
        self.assertEqual(sum(pairs.values()), 12720)
        self.assertEqual(
            pairs, {(True, True): 18, (True, False): 702, (False, False): 12000}
        )
        self.assertEqual(sum(g is not None for g in groups.values()), 27)

    def test_session_report(self):
        report = corrected_report()
        study = reconstruction_study()
        self.assertEqual(study.keys(), {f"S{i}" for i in range(8)})
        self.assertEqual(study.keys(), report["sessions"].keys())
        for mode, saved in report["sessions"].items():
            with self.subTest(mode=mode):
                rows = study[mode]
                base = rows["0"]
                self.assertEqual(base["states"], saved["base_states"])
                self.assertEqual(
                    [base["correct_unknown"], base["without_anchors"]],
                    saved["base_unknown"],
                )
                self.assertEqual(rows.keys(), saved["loss"].keys())
                for cut, row in rows.items():
                    result = row["proposed"]
                    counts = result["counts"]
                    actual = [
                        row["missing"],
                        counts["tp"],
                        counts["fp"],
                        counts["fn"],
                        result["recovered"],
                        result["fragmented"],
                    ]
                    self.assertEqual(actual, saved["loss"][cut], cut)
                for method in ("identifier", "connection", "time", "c2", "proposed"):
                    self.assertEqual(base[method]["f1"], saved["base"][method], method)

    def test_s4_before_gap_check(self):
        report = corrected_report()
        before = report["S4_before_gap_check"]
        self.assertEqual(before.keys(), report["sessions"]["S4"]["loss"].keys())
        events, truth = observations(4)
        for cut, saved in before.items():
            with self.subTest(cut=cut):
                if cut.isdigit():
                    kept = events[160 * int(cut) // 100 :]
                else:
                    start = {"start": 0, "middle": 4, "end": 8}[cut]
                    kept = [e for e in events if e["minute"] not in (start, start + 1)]
                # В S4 до исправления достаточно обеих границ задачи.
                # В соседних задачах разные пользователи, явных ключей нет.
                tasks = defaultdict(list)
                for event in kept:
                    tasks[truth[event["id"]]].append(event.get("boundary"))
                total = tp = best = split = 0
                for boundaries in tasks.values():
                    n = len(boundaries)
                    total += comb(n, 2)
                    if "login" in boundaries and "logout" in boundaries:
                        tp += comb(n, 2)
                        best += n
                    else:
                        best += 1
                        split += n > 1
                self.assertEqual([160 - len(kept), tp, 0, total - tp, best, split], saved)
