"""HTML cho tab "Quy trình chạy". Một cột, style nội tuyến tối thiểu, không animation, không thư viện UI.

Quy ước trình bày:
  - mọi giá trị động đều qua html.escape;
  - không dùng màu làm cách phân biệt duy nhất: luôn kèm chữ hoặc ký hiệu (○ ◐ ✓ ✕ ★ ↔ ✗), kiểu gạch chân/viền;
  - màu dùng rgba trong suốt để đọc được trên cả nền sáng và nền tối của Streamlit;
  - bảng và thanh dài nằm trong khung cuộn ngang nên dưới 800px vẫn đọc được.
"""
from __future__ import annotations

import html
import re

BORDER = "1px solid rgba(128,128,128,.45)"
GREEN = "rgba(46,160,67,.80)"
AMBER = "rgba(210,153,34,.90)"
RED = "rgba(218,54,51,.90)"
BLUE = "rgba(56,139,253,.85)"
TRACK = "rgba(128,128,128,.18)"
HATCH = (f"repeating-linear-gradient(45deg,{AMBER} 0,{AMBER} 4px,rgba(210,153,34,.30) 4px,rgba(210,153,34,.30) 8px)")

_BADGES = {"pending": ("○", "Chờ", "rgba(128,128,128,.25)"), "running": ("◐", "Đang chạy", "rgba(210,153,34,.45)"),
           "done": ("✓", "Xong", "rgba(46,160,67,.45)"), "error": ("✕", "Lỗi", "rgba(218,54,51,.50)")}

CARDS = {
    1: ("Sinh prompt", "Chọn các cặp cột join có V(p) lớn nhất trong ngân sách B (ILP dạng ba lô có ràng buộc phụ thuộc) "
                       "rồi điền vào mẫu prompt."),
    2: ("LLM sinh k cấu hình", "Gửi prompt cho LLM k lần (temperature 0.2) để nhận k cấu hình gồm tham số hệ thống "
                               "và CREATE INDEX."),
    3: ("Chọn cấu hình theo vòng timeout", "Thử từng cấu hình trên DB, index tạo ngay trước truy vấn cần dùng; timeout "
                                           "đầu 10s, nhân 10 sau mỗi vòng; dừng ở vòng đầu tiên có cấu hình chạy hết "
                                           "workload."),
    4: ("Thứ tự truy vấn", "Trước khi chạy mỗi cấu hình, lõi sắp xếp các nhóm truy vấn bằng quy hoạch động để chi phí "
                           "tạo index kỳ vọng nhỏ nhất."),
}
NO_DATA = '<span style="opacity:.75">không có dữ liệu</span>'


def _snip(snippets: dict, q) -> str:
    text = snippets.get(q)
    return f" — {text}…" if text else ""


def esc(x) -> str:
    return html.escape(str(x), quote=True)


def badge(status: str, text: str | None = None) -> str:
    sym, label, bg = _BADGES.get(status, _BADGES["pending"])
    return (f'<span style="display:inline-block;padding:1px 8px;border-radius:10px;border:{BORDER};background:{bg};'
            f'font-size:.85em;white-space:nowrap">{sym} {esc(text or label)}</span>')


def card(num: int, status: str, body: str, desc_override: str | None = None) -> str:
    title, desc = CARDS[num]
    if desc_override is not None:
        desc = desc_override
    return (f'<div style="border:{BORDER};border-radius:8px;padding:12px 14px;margin:0 0 16px 0">'
            f'<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px">'
            f'<span style="display:inline-flex;align-items:center;justify-content:center;width:1.7em;height:1.7em;'
            f'border:2px solid currentColor;border-radius:50%;font-weight:700">{num}</span>'
            f'<strong style="font-size:1.1em">{esc(title)}</strong>{badge(status)}</div>'
            f'<div style="margin:6px 0 10px 0;opacity:.8;font-size:.92em">{esc(desc)}</div>{body}</div>')


def _h(text: str) -> str:
    return f'<div style="font-weight:700;margin:12px 0 4px 0">{esc(text)}</div>'


def _muted(text: str) -> str:
    return f'<div style="opacity:.75;font-size:.85em;margin:2px 0">{esc(text)}</div>'


def _pre(text_html: str, max_h: int = 260) -> str:
    return (f'<pre style="white-space:pre-wrap;word-break:break-word;border:{BORDER};border-radius:4px;padding:8px;'
            f'margin:0;font-size:.85em;max-height:{max_h}px;overflow:auto">{text_html}</pre>')


def _table(headers: list, rows_html: str, max_h: int | None = None) -> str:
    wrap = "overflow-x:auto;" + (f"max-height:{max_h}px;overflow-y:auto;" if max_h else "")
    ths = "".join(f'<th style="text-align:left;padding:4px 8px;border-bottom:{BORDER};white-space:nowrap">{esc(h)}</th>'
                  for h in headers)
    return (f'<div style="{wrap}"><table style="border-collapse:collapse;width:100%;font-size:.9em">'
            f'<thead><tr>{ths}</tr></thead><tbody>{rows_html}</tbody></table></div>')


# --------------------------------------------------------------------------- card 1

_MARK_DST = "background:rgba(56,139,253,.35);color:inherit;border-bottom:2px solid;font-weight:700"
_MARK_JOIN = "background:rgba(46,160,67,.25);color:inherit;border-bottom:2px dashed"
_MARK_SPEC = "background:rgba(210,153,34,.35);color:inherit;border-bottom:2px dotted;font-weight:700"


def _prompt_html(p: dict) -> str:
    join_lines = set(p["join_lines"])
    out = []
    for line in p["text"].split("\n"):
        e = esc(line)
        if line in join_lines:
            e = f'<mark title="join_conditions: khối join đã nén" style="{_MARK_JOIN}">{e}</mark>'
        else:
            if p["dst"]:
                e = e.replace(f"for {esc(p['dst'])} to optimize",
                              f'for <mark title="dst_system" style="{_MARK_DST}">{esc(p["dst"])}</mark> to optimize', 1)
            for key, value in (("memory", p["memory"]), ("cores", p["cores"])):
                e = re.sub(rf"({key}: )({re.escape(esc(value))})",
                           rf'\1<mark title="system_specs.{key}" style="{_MARK_SPEC}">\2</mark>', e)
        out.append(e)
    return "\n".join(out)


def _prompt_legend() -> str:
    return (f'<div style="font-size:.85em;margin:4px 0 8px 0;display:flex;flex-wrap:wrap;gap:4px 14px">'
            f'<span>Chú giải:</span>'
            f'<span><mark style="{_MARK_DST}">nền đậm, gạch liền</mark> tên hệ quản trị (dst_system)</span>'
            f'<span><mark style="{_MARK_JOIN}">gạch đứt</mark> khối join đã nén (join_conditions)</span>'
            f'<span><mark style="{_MARK_SPEC}">gạch chấm</mark> thông số máy (system_specs)</span></div>')


def render_card1(c: dict) -> str:
    parts = []
    if c["pairs"] is None:
        if c["status"] == "pending":
            parts.append(_muted("Chưa bắt đầu."))
        elif c["n_conditions"] is not None:
            parts.append(_muted(f"Đã thu {c['n_conditions']} cặp join từ kế hoạch thực thi; đang chạy ILP."))
        else:
            parts.append(f'<div>Cặp cột join và V(p): {NO_DATA}</div>')
    else:
        pairs = c["pairs"]
        vmax = max((p["v"] for p in pairs), default=0) or 1.0
        n_kept = sum(1 for p in pairs if p["kept"])
        parts.append(_h(f"Cặp cột join ({n_kept}/{len(pairs)} cặp được giữ)"))
        rows = []
        for p in pairs:
            pct = max(0.0, p["v"] / vmax * 100)
            rows.append(
                f'<tr><td style="padding:3px 8px;border-bottom:{BORDER};font-family:monospace;word-break:break-all">'
                f'{esc(p["pair"])}</td>'
                f'<td style="padding:3px 8px;border-bottom:{BORDER};min-width:190px"><div style="display:flex;'
                f'align-items:center;gap:6px"><div style="flex:1;min-width:80px;height:8px;background:{TRACK}">'
                f'<div style="width:{pct:.1f}%;height:8px;background:{BLUE}"></div></div>'
                f'<span style="white-space:nowrap">{p["v"]:,.1f}</span></div></td>'
                f'<td style="padding:3px 8px;border-bottom:{BORDER};white-space:nowrap;font-weight:700">'
                f'{"✓ Giữ" if p["kept"] else "✗ Bỏ"}</td></tr>')
        parts.append(_table(["Cặp cột join", "V(p) = chi phí ước tính của nút join", "Giữ / Bỏ"], "".join(rows), 240))

        b = c["budget"]
        pct = b["used"] / b["B"] * 100 if b["B"] else 0.0
        pct_txt = "≈ 0%" if pct < 0.01 else f"{pct:.1f}%"
        parts.append(_h("Ngân sách B"))
        parts.append(f'<div style="height:12px;border:{BORDER};background:{TRACK}">'
                     f'<div style="width:{min(pct, 100):.2f}%;height:12px;background:{BLUE}"></div></div>')
        parts.append(f'<div style="font-size:.9em;margin-top:4px">Đã dùng <b>{b["used"]:,}</b> / B = '
                     f'<b>{b["B"]:,}</b> ({pct_txt})</div>')
        note = "Trọng số ILP là số ký tự của khóa join; lõi không đếm token."
        if b["unlimited"]:
            note += " B mặc định là sys.maxsize nên ràng buộc ngân sách không bao giờ chặt."
        parts.append(_muted(note))

        parts.append(_h("Workload nén (dạng A: B, C, D)"))
        parts.append(_pre(esc("\n".join(c["compressed"])) if c["compressed"] else esc("(trống)"), 160))

    parts.append(_h("Prompt gửi LLM"))
    if c["prompt"]:
        parts.append(_prompt_legend())
        parts.append(_pre(_prompt_html(c["prompt"]), 340))
    else:
        parts.append(f"<div>{NO_DATA}</div>" if c["status"] != "pending" else _muted("Chưa có prompt."))
    return card(1, c["status"], "".join(parts))


# --------------------------------------------------------------------------- card 2

def render_card2(c: dict) -> str:
    cells = []
    for cell in c["cells"]:
        st = cell["state"]
        head = (f'<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">'
                f'<strong>Mẫu #{cell["i"]}</strong>'
                f'{badge({"done": "done", "running": "running", "pending": "pending"}[st], "Đang gọi LLM" if st == "running" else None)}'
                f'</div>')
        if st == "done":
            other = f" · lệnh khác: <b>{cell['n_other']}</b>" if cell["n_other"] else ""
            first = esc(cell["first_setting"]) if cell["first_setting"] else NO_DATA
            body = (f'<div style="font-family:monospace;font-size:.76em;word-break:break-all;opacity:.8;margin:4px 0" '
                    f'title="{esc(cell["id"])}">{esc(cell["id"])}</div>'
                    f'<div style="font-size:.9em">Tham số: <b>{cell["n_settings"]}</b> · CREATE INDEX: '
                    f'<b>{cell["n_indexes"]}</b>{other}</div>'
                    f'<div style="font-family:monospace;font-size:.8em;word-break:break-all;margin-top:4px">'
                    f'<span style="opacity:.7">ALTER/SET đầu: </span>{first}</div>')
        else:
            body = _muted("Chưa nhận được cấu hình này." if st == "pending" else "Đã gửi prompt, đang chờ phản hồi.")
        cells.append(f'<div style="border:{BORDER};border-radius:6px;padding:8px;min-width:0">{head}{body}</div>')
    grid = ('<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:8px">'
            + "".join(cells) + "</div>")
    return card(2, c["status"], grid)


# --------------------------------------------------------------------------- card 3

def _legend3() -> str:
    def sw(style, text=""):
        return (f'<span style="display:inline-flex;align-items:center;justify-content:center;width:18px;height:12px;'
                f'border:{BORDER};{style}">{text}</span>')
    return ('<div style="display:flex;flex-wrap:wrap;gap:4px 16px;font-size:.85em;margin:0 0 6px 0">'
            f'<span>{sw(f"background:{GREEN}")} Truy vấn xong</span>'
            f'<span>{sw(f"background-image:{HATCH}")} Tạo index (ước lượng từ mốc log)</span>'
            f'<span>{sw(f"background:{RED};color:#fff;font-size:.7em", "✕")} Truy vấn bị ngắt</span>'
            f'<span>┆ mốc timeout của cấu hình</span></div>')


def _bar(row: dict, axis: float, snippets: dict) -> str:
    segs = []
    for s in row["segments"]:
        w = (s["s"] / axis * 100) if axis else 0
        if s["kind"] == "query":
            style, text = f"background:{GREEN}", ""
            tip = f"Truy vấn {s['q']}: {s['s']:.2f} s (xong)" + _snip(snippets, s["q"])
        elif s["kind"] == "cut":
            style, text = f"background:{RED};color:#fff;font-size:.7em", "✕"
            tip = f"Truy vấn {s['q'] or '?'}: {s['s']:.2f} s (bị ngắt do hết ngân sách thời gian)" + _snip(snippets, s["q"])
        else:
            style, text = f"background-image:{HATCH}", ""
            if s.get("aggregate"):
                tip = f"Tạo index: tổng {s['s']:.2f} s (lõi chỉ ghi tổng, không rõ từng đoạn)"
            else:
                tip = (f"Tạo index trước {s['q']}: {s['s']:.2f} s (ước lượng). "
                       f"Index: {', '.join(s['indexes'])}")
        segs.append(f'<div title="{esc(tip)}" style="flex:0 0 {w:.3f}%;min-width:2px;overflow:hidden;text-align:center;'
                    f'border-right:1px solid rgba(0,0,0,.35);{style}">{text}</div>')
    marker = ""
    if row["timeout"] is not None and axis and row["timeout"] <= axis:
        marker = (f'<div title="timeout {row["timeout"]:.1f} s" style="position:absolute;left:{row["timeout"] / axis * 100:.3f}%;'
                  f'top:-3px;bottom:-3px;border-left:2px dashed currentColor"></div>')
    return (f'<div style="position:relative;display:flex;height:20px;background:{TRACK};border:{BORDER}">'
            f'{"".join(segs)}{marker}</div>')


def _axis(axis: float) -> str:
    ticks = "".join(f"<span>{axis * p / 4:.3g}s</span>" for p in range(5))
    return (f'<div style="overflow-x:auto"><div style="min-width:420px;display:flex;justify-content:space-between;'
            f'font-size:.78em;opacity:.8;border-top:{BORDER};margin-top:2px">{ticks}</div></div>')


def _row3(row: dict, axis: float, snippets: dict) -> str:
    if row["state"] == "running":
        q = f"query {esc(row['current_query'])}, ngân sách còn lại {row['budget_left']:.1f}s" if row["current_query"] else "đang chuẩn bị"
        result = f"◐ Đang chạy: {q}"
        bar = ""
    else:
        if row["completed"]:
            result = f"✓ Hoàn thành {row['from']}→{row['to']}/{row['total']} truy vấn"
        else:
            result = (f"✕ Bị ngắt (vượt timeout {row['timeout']:.1f}s): {row['from']}→{row['to']}/{row['total']} truy vấn")
        result = esc(result) if row["completed"] is not None else result
        bar = f'<div style="overflow-x:auto"><div style="min-width:420px;padding:3px 0">{_bar(row, axis, snippets)}</div></div>'
    best = (' <span style="font-weight:700;border:2px solid currentColor;border-radius:4px;padding:0 6px">'
            "★ Tốt nhất hiện tại</span>") if row["best"] else ""
    est = ""
    if row["state"] == "done" and row["estimated"]:
        est = _muted(f"Tạo index: ước lượng {row['idx_est']:.2f}s; lõi ghi nhận tổng {row['idx_report']:.2f}s. "
                     f"timeout áp dụng {row['timeout']:.1f}s.")
    return (f'<div style="margin:8px 0 10px 0"><div style="display:flex;flex-wrap:wrap;gap:4px 12px;align-items:baseline">'
            f'<strong>{esc(row["label"])}</strong>'
            f'<span style="font-family:monospace;font-size:.76em;opacity:.7;word-break:break-all">{esc(row["config_id"])}</span>'
            f'<span>{result}</span>{best}</div>{bar}{est}</div>')


def render_card3(c: dict, snippets: dict) -> str:
    parts = [_legend3()]
    if not c["rounds"]:
        parts.append(_muted("Chưa có cấu hình nào được đánh giá." if c["status"] == "pending" else "không có dữ liệu"))
    for r in c["rounds"]:
        t = f"{r['timeout']:.1f}s" if r["timeout"] is not None else "không có dữ liệu"
        parts.append(f'<div style="font-weight:700;margin:14px 0 2px 0;border-bottom:{BORDER};padding-bottom:2px">'
                     f'Vòng {r["n"]}, timeout {esc(t)} <span style="font-weight:400;opacity:.75;font-size:.85em">'
                     f'(timeout của cấu hình đầu vòng)</span></div>')
        for row in r["rows"]:
            parts.append(_row3(row, r["axis_max"], snippets))
        if r["axis_max"]:
            parts.append(_axis(r["axis_max"]))
            parts.append(_muted("Trục thời gian (giây), cùng một thang cho mọi cấu hình trong vòng."))
    init_t = float(c.get("initial_timeout", 10))
    step = float(c.get("timeout_interval", 10))
    desc = (f"Thử từng cấu hình trên DB, index tạo ngay trước truy vấn cần dùng; timeout đầu {init_t:g}s, "
            f"nhân {step:g} sau mỗi vòng; dừng ở vòng đầu tiên có cấu hình chạy hết workload.")
    return card(3, c["status"], "".join(parts), desc_override=desc)


# --------------------------------------------------------------------------- card 4

def _chips(order: list, ref_pos: dict, moved: set, snippets: dict) -> str:
    out = []
    for i, q in enumerate(order):
        if q in moved:
            tip = f"{q} đổi chỗ: vị trí gốc {ref_pos[q] + 1} → vị trí mới {i + 1}" + _snip(snippets, q)
            style = f"border:2px solid currentColor;background:rgba(210,153,34,.40);font-weight:700"
            label = f"↔ {esc(q)}"
        else:
            tip = f"{q}: vị trí {i + 1}, không đổi" + _snip(snippets, q)
            style = f"border:{BORDER}"
            label = esc(q)
        out.append(f'<span title="{esc(tip)}" style="display:inline-block;padding:1px 7px;margin:2px 3px 2px 0;'
                   f'border-radius:10px;font-family:monospace;font-size:.85em;{style}">{label}</span>')
    return "".join(out)


def render_card4(c: dict, snippets: dict) -> str:
    parts = [_muted("↔ và viền đậm: truy vấn bị đổi chỗ so với thứ tự gốc. Chi phí index kỳ vọng = trung bình theo vị trí "
                    "của tổng chi phí index đã phải tạo (đơn vị: số dòng bảng), tính theo nhóm truy vấn bằng "
                    "compute_order_cost của lõi.")]
    if not c["rows"]:
        parts.append(_muted("Chưa có dữ liệu thứ tự truy vấn." if c["status"] == "pending" else "không có dữ liệu"))
    for r in c["rows"]:
        orig_pos = {q: i for i, q in enumerate(r["original"])}
        moved = set(r["moved"])
        if r["cost"]:
            cost = r["cost"]
            if cost["pct"] is None:
                delta = "không có dữ liệu để tính % (chi phí gốc = 0)"
            elif abs(cost["pct"]) < 0.05:
                delta = "giảm 0% (không đổi)"
            else:
                delta = f"giảm {cost['pct']:.1f}%"
            cost_html = (f'<div>Chi phí index kỳ vọng: <b>{cost["before"]:,.0f}</b> → <b>{cost["after"]:,.0f}</b> '
                         f'({esc(delta)})</div>')
        else:
            cost_html = f'<div>Chi phí index kỳ vọng: {NO_DATA} ({esc(r["note"])})</div>'
        groups = " · ".join(f'[{esc(", ".join(g["queries"]))}] {g["n_indexes"]} index' for g in r["groups"])
        parts.append(
            f'<div style="border-top:{BORDER};padding:8px 0">'
            f'<strong>{esc(r["label"])}</strong>'
            f'<div style="margin-top:4px"><span style="opacity:.75">Thứ tự gốc:</span> {_chips(r["original"], orig_pos, set(), snippets)}</div>'
            f'<div><span style="opacity:.75">Thứ tự tối ưu:</span> {_chips(r["optimized"], orig_pos, moved, snippets)}</div>'
            f'{cost_html}'
            f'<div style="opacity:.75;font-size:.85em">Nhóm theo thứ tự tối ưu: {groups}</div></div>')
    return card(4, c["status"], "".join(parts))


# --------------------------------------------------------------------------- nhật ký

def render_log(entries: list) -> str:
    title = _h("Nhật ký (60 dòng cuối)")
    if not entries:
        return title + _muted("Chưa có sự kiện.")
    rows = "".join(
        f'<div style="flex-shrink:0"><span style="opacity:.7">{esc(e["time"])}</span> '
        f'<span style="opacity:.7">[GĐ{e["stage"]}]</span> {esc(e["text"])}</div>' for e in reversed(entries))
    # column-reverse giữ thanh cuộn ở dòng mới nhất mà không cần JavaScript (nên dòng được đưa vào theo thứ tự đảo)
    return (title + f'<div style="height:220px;overflow-y:auto;display:flex;flex-direction:column-reverse;'
                    f'font-family:ui-monospace,Consolas,monospace;font-size:12px;line-height:1.4;white-space:pre-wrap;'
                    f'word-break:break-word;border:{BORDER};border-radius:4px;padding:6px">{rows}</div>')


def render_all(model: dict) -> list:
    c = model["cards"]
    snippets = model.get("snippets") or {}
    return [render_card1(c[1]), render_card2(c[2]), render_card3(c[3], snippets), render_card4(c[4], snippets),
            render_log(model["log"])]
