"""Dựng dữ liệu cho tab "Quy trình chạy" từ dữ liệu thật của một lần chạy.

Nguồn dữ liệu và ánh xạ sang lambdatune/ (file:dòng):
  Card 1 Sinh prompt
    cặp join, V(p)  : extract_conditions compress_query_plans.py:89 -> [cặp, tần suất, chi phí]; V(p) là
                      cond[2] = node.cost_estim (join_collector.py:112-114), group_join_conditions :29
    Giữ/Bỏ          : kết quả optimize_with_dependencies (ilp_solver.py:160-182)
    ngân sách B     : token_budget (compress_query_plans.py:254, mặc định sys.maxsize). Trọng số ILP là SỐ KÝ TỰ của
                      khóa join (ilp_solver.py:87,104), lõi không đếm token -> hiển thị đúng như vậy
    prompt          : print(prompt) gpt4.py:139
  Card 2 LLM sinh k cấu hình : file configs/config_*.json {prompt, response.commands} (compress_query_plans.py:278)
  Card 3 Chọn theo vòng timeout
    cửa sổ từng cấu hình : dòng "Trying config" :198 ... "Config ... succeeded!" :302 / "exceeded timeout" :297
    vòng            : lõi KHÔNG đếm vòng (rounds_ran không tăng, configuration_selector.py:130,160); suy ra từ dòng
                      "New config order" :362
    giây từng truy vấn : reports.json round_completed_query_times (:331); truy vấn bị ngắt = round_query_execution_time
                      trừ tổng đã xong
    thời gian tạo index: lõi chỉ ghi TỔNG theo vòng (round_index_creation_time :317). Từng đoạn được ƯỚC LƯỢNG từ mốc
                      thời gian đọc các dòng log (khoảng giữa hai dòng "Running query" trừ giây truy vấn)
    "Bỏ qua"        : lõi không có trạng thái này nên không hiển thị
  Card 4 Thứ tự truy vấn : sort_query_clusters configuration_selector.py:88 (gọi :206); chi phí DP
    compute_optimal_order query_order_dp.py:121; chi phí "trước" = compute_order_cost query_order_dp.py:197 trên thứ tự
    nhóm gốc (lõi có hàm này nhưng không gọi). Do worker bọc hàm ghi lại (ui/worker.py install_probes).
"""
from __future__ import annotations

import collections
import glob
import json
import os
import re
import time

import events

_CFG_RE = re.compile(r"_(\d+)_(\d{9,})\.json$")
_SETTING_RE = re.compile(r"^\s*(ALTER\s+SYSTEM\s+SET|SET)\b", re.IGNORECASE)
_INDEX_RE = re.compile(r"^\s*CREATE\s+(UNIQUE\s+)?INDEX\b", re.IGNORECASE)
UNLIMITED = 2 ** 62  # sys.maxsize và các giá trị cùng cỡ coi là "không giới hạn"
LOG_KEEP = 60


def build(state: dict, run_dir: str, k: int, n_queries: int, cores, ram_gb, dbms: str, queries: list | None = None,
          initial_timeout: float = 10.0, timeout_interval: float = 10.0) -> dict:
    status = state["status"]
    reports = _read_reports(run_dir)
    rounds = _card3_rounds(state["windows"], reports, n_queries)
    card3_status = status[3]
    cards = {
        1: _card1(state, dbms, ram_gb, cores),
        2: _card2(state, run_dir, k),
        3: {"status": card3_status, "rounds": rounds, "initial_timeout": initial_timeout,
            "timeout_interval": timeout_interval},
        4: _card4(state, card3_status),
    }
    snippets = {q: " ".join(sql.split())[:110] for q, sql in (queries or [])}  # đoạn đầu câu SQL thật, cho tooltip
    return {"cards": cards, "log": _log(state["events"]), "k": k, "n_queries": n_queries, "snippets": snippets}


# --------------------------------------------------------------------------- card 1

def _card1(state: dict, dbms: str, ram_gb, cores) -> dict:
    ilp, cond = state["ilp"], state["conditions"]
    out = {"status": state["status"][1], "n_conditions": len(cond) if cond is not None else None,
           "pairs": None, "budget": None, "compressed": None, "prompt": None}
    if ilp:
        selected = ilp["selected"]
        rows = []
        for left, pairs in ilp["grouped"].items():
            kept = set(selected.get(left, []))
            for right, value in pairs:
                rows.append({"pair": f"{left} = {right}", "v": float(value), "kept": right in kept})
        rows.sort(key=lambda r: -r["v"])
        # Trọng số ILP: mỗi khóa trái và mỗi khóa phải đều nặng len(khóa trái) (ilp_solver.py:87,104)
        used = sum(len(left) * (1 + len(rights)) for left, rights in selected.items() if rights)
        budget = ilp["budget"]
        out["pairs"] = rows
        out["budget"] = {"B": budget, "used": used, "unlimited": budget >= UNLIMITED}
        out["compressed"] = [f"{left}: {', '.join(rights)}" for left, rights in selected.items() if rights]
    if state["prompt"]:
        join_lines = []
        if ilp:
            # đúng định dạng gpt4.py:124: f"{cond}: {join_conditions[cond]}" (list in theo repr của Python)
            join_lines = [f"{left}: {rights}" for left, rights in ilp["selected"].items()]
        out["prompt"] = {"text": state["prompt"], "dst": (dbms or "").lower(), "memory": f"{ram_gb}GB",
                         "cores": str(cores), "join_lines": join_lines}
    return out


# --------------------------------------------------------------------------- card 2

def _card2(state: dict, run_dir: str, k: int) -> dict:
    found = {}
    for path in glob.glob(os.path.join(run_dir, "configs", "*.json")):
        m = _CFG_RE.search(os.path.basename(path))
        if not m:
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue  # file đang được ghi dở: lần làm mới sau sẽ đọc được
        resp = data.get("response") or {}
        raw_commands = resp.get("commands", []) if isinstance(resp, dict) else []
        commands = [c.strip() for c in raw_commands if isinstance(c, str) and c.strip()]
        settings = [c for c in commands if _SETTING_RE.match(c)]
        indexes = [c for c in commands if _INDEX_RE.match(c)]
        other = [c for c in commands if not _SETTING_RE.match(c) and not _INDEX_RE.match(c)]
        found[int(m.group(1))] = {
            "id": os.path.basename(path)[:-5],
            "n_commands": len(commands),
            "n_settings": len(settings),
            "n_indexes": len(indexes),
            "n_other": len(other),
            "first_setting": settings[0] if settings else None,
            "commands": commands,
            "settings": settings,
            "indexes": indexes,
            "other": other,
        }
    received, calls = state["configs_received"], state["llm_calls"]
    cells = []
    for i in range(k):
        if i in found:
            cells.append(dict(found[i], i=i + 1, state="done"))
        elif state["status"][2] == events.RUNNING and i == received and calls > received:
            cells.append({"i": i + 1, "state": "running"})
        else:
            cells.append({"i": i + 1, "state": "pending"})
    return {"status": state["status"][2], "cells": cells}


# --------------------------------------------------------------------------- card 3

def _read_reports(run_dir: str) -> list:
    path = os.path.join(run_dir, "out", "reports.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _card3_rounds(windows: list, reports: list, n_queries: int) -> list:
    used: set = set()
    rows_by_round: dict = collections.OrderedDict()
    for i, w in enumerate(windows):
        entry = None
        if i < len(reports) and i not in used and reports[i]["config_id"] == w["config_id"]:
            used.add(i)
            entry = reports[i]
        else:
            for j, cand in enumerate(reports):
                if j not in used and cand["config_id"] == w["config_id"]:
                    used.add(j)
                    entry = cand
                    break
        rows_by_round.setdefault(w["round"], []).append(_window_row(w, entry, n_queries))

    rounds = []
    for n, rows in rows_by_round.items():
        measured = [r for r in rows if r["state"] == "done"]
        longest = max((r["seg_total"] for r in measured), default=0.0)
        timeouts = [r["timeout"] for r in measured if r["timeout"] is not None and r["timeout"] <= 1.5 * longest]
        axis = max([longest] + timeouts) if measured else 0.0
        first_timeout = next((r["timeout"] for r in rows if r["timeout"] is not None), None)
        if first_timeout is None:
            first_budget = next((r["budget_left"] for r in rows if r.get("budget_left") is not None), None)
            first_timeout = first_budget
        rounds.append({"n": n, "timeout": first_timeout, "axis_max": axis, "rows": rows})
    # "Tốt nhất hiện tại" chỉ có MỘT cấu hình: chạy hết workload với total_query_execution_time nhỏ nhất cho tới lúc này
    # (tiêu chí của lõi, configuration_selector.py:299-306). Cấu hình từng dẫn đầu rồi bị vượt thì không còn nhãn.
    finished = [r for rd in rounds for r in rd["rows"] if r["state"] == "done" and r["completed"]]
    current_best = min(finished, key=lambda r: r["query_time"], default=None)
    for rd in rounds:
        for r in rd["rows"]:
            r["best"] = r is current_best
    return rounds


def _window_row(w: dict, e: dict | None, n_queries: int) -> dict:
    from events import config_label
    row = {"config_id": w["config_id"], "label": config_label(w["config_id"]), "round": w["round"],
           "state": "running", "timeout": None, "segments": [], "seg_total": 0.0, "best": False,
           "completed": None, "from": None, "to": None, "total": n_queries, "idx_est": None, "idx_report": None,
           "alpha": None, "current_query": None, "budget_left": None, "estimated": False}
    if e is None:
        last = w["queries"][-1] if w["queries"] else None
        row["current_query"] = last["q"] if last else None
        row["budget_left"] = last["budget"] if last else None
        return row

    done_times = e.get("round_completed_query_times") or {}
    cut_time = 0.0 if e["completed"] else max(0.0, e["round_query_execution_time"] - sum(done_times.values()))
    segments = []
    qs, t_end = w["queries"], w["t_end"]
    if qs and t_end is not None:
        for j, qj in enumerate(qs):
            t_next = qs[j + 1]["t"] if j + 1 < len(qs) else t_end
            name = qj["q"]
            in_done = name in done_times
            dur = done_times[name] if in_done else cut_time
            created = [f"{ix['name']} ({ix['table']}.{ix['column']})" for ix in w["indexes"] if ix["query"] == name]
            if created:  # tạo index lười: ngay trước truy vấn cần dùng
                segments.append({"kind": "index", "s": max(0.0, (t_next - qj["t"]) - dur), "q": name,
                                 "indexes": created})
            segments.append({"kind": "query" if in_done else "cut", "s": dur, "q": name})
        row["estimated"] = True
    else:  # không có mốc thời gian: chỉ có tổng thời gian tạo index, vị trí không rõ
        for name, dur in done_times.items():
            segments.append({"kind": "query", "s": dur, "q": name})
        if not e["completed"] and cut_time > 0:
            segments.append({"kind": "cut", "s": cut_time, "q": None})
        if e["round_index_creation_time"] > 0:
            segments.append({"kind": "index", "s": e["round_index_creation_time"], "q": None, "indexes": [],
                             "aggregate": True})

    idx_est = sum(s["s"] for s in segments if s["kind"] == "index")
    best = e["best_execution_time"]
    row.update(
        state="done", timeout=e["timeout"], alpha=e.get("alpha"), completed=bool(e["completed"]), segments=segments,
        seg_total=sum(s["s"] for s in segments), idx_est=idx_est, idx_report=e["round_index_creation_time"],
        to=e["queries_completed_total"], **{"from": e["queries_completed_total"] - e["round_completed_queries"]},
        best=bool(e["completed"] and e["total_query_execution_time"] <= best + 1e-9),
        query_time=e["total_query_execution_time"])
    return row


# --------------------------------------------------------------------------- card 4

def _card4(state: dict, stage3_status: str) -> dict:
    rows = []
    multi_round = any(w["round"] > 1 for w in state["windows"])
    for w in state["windows"]:
        rec = w["order"]
        if rec is None:
            continue
        original, optimized = rec["original"], rec["optimized"]
        pos_orig = {q: i for i, q in enumerate(original)}
        moved = [q for i, q in enumerate(optimized) if pos_orig.get(q) != i]
        by_id = {c["id"]: c for c in rec["clusters"]}
        groups = [{"id": cid, "queries": by_id[cid]["queries"], "n_indexes": len(by_id[cid]["indexes"])}
                  for cid in rec["cluster_order"] if cid in by_id]
        dp = rec.get("dp")
        cost, note = None, None
        if dp:
            before, after = dp["before"], dp["after"]
            cost = {"before": before, "after": after, "check": dp.get("check"),
                    "pct": (before - after) / before * 100 if before > 0 else None}
        elif len(rec["clusters"]) <= 1:
            note = f"chỉ có {len(rec['clusters'])} nhóm truy vấn nên lõi không chạy quy hoạch động"
        else:
            note = "không có dữ liệu"
        from events import config_label
        rows.append({"label": config_label(w["config_id"]) + (f" · vòng {w['round']}" if multi_round else ""),
                     "original": original, "optimized": optimized, "moved": moved, "groups": groups,
                     "cost": cost, "note": note})
    return {"status": stage3_status, "rows": rows}


# --------------------------------------------------------------------------- nhật ký

def _log(evs: list) -> list:
    keep = [e for e in evs if e["type"] != "info"][-LOG_KEEP:]
    return [{"time": time.strftime("%H:%M:%S", time.localtime(e["t"])), "stage": e["stage"], "type": e["type"],
             "text": e["text"]} for e in keep]
