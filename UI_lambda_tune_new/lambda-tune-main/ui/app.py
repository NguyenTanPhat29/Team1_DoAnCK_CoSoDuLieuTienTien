"""Giao diện web cơ bản cho λ-Tune (Streamlit, 1 trang, 3 khối).

Chạy:  streamlit run ui/app.py
"""
import html as _html
import importlib
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

import flow_view  # noqa: E402
import runner  # noqa: E402

LOG_TAIL = 300  # số dòng log hiển thị; toàn bộ log nằm ở ui/runs/<id>/run.log
STATUS_LABEL = {
    "running": "Đang chạy",
    "paused": "Tạm dừng — chờ bạn bấm tiếp tục",
    "done": "Xong",
    "cancelled": "Đã dừng",
    "error": "Lỗi",
}

st.set_page_config(page_title="λ-Tune", layout="wide")  # 4 ô giai đoạn cần bề ngang
st.session_state.setdefault("step_mode", True)

# Streamlit đọc lại app.py mỗi lần chạy nhưng module runner có thể còn là bản cũ trong bộ nhớ nếu server đã chạy
# từ trước khi sửa mã. Khi đó app.py bản mới gặp KeyError vì get_run() bản cũ thiếu khóa. Nạp lại nếu lệch phiên bản.
RUNNER_API = 6  # phải khớp runner.API_VERSION
if getattr(runner, "API_VERSION", None) != RUNNER_API:
    for _dep in ("events", "flow", "flow_view"):  # runner phụ thuộc các module này: nạp lại chúng trước
        if _dep in sys.modules:
            importlib.reload(sys.modules[_dep])
    importlib.reload(runner)
if getattr(runner, "API_VERSION", None) != RUNNER_API:
    st.error("Module `runner` trong bộ nhớ không khớp với `app.py`. Dừng server (Ctrl+C) rồi chạy lại "
             "`streamlit run ui\\app.py`.")
    st.stop()
st.title("λ-Tune")
st.caption("Sinh cấu hình DB (index và tham số hệ thống) bằng LLM rồi đo trên DB thật để chọn cấu hình tốt nhất.")


# ----------------------------------------------------------------------------- khối 1: đầu vào

def _natural_key(name: str):
    """Khóa sắp xếp tự nhiên theo số trong tên file (vd. 1.sql, 2.sql, ..., 10.sql)."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def _ends_with_semicolon(sql: str) -> bool:
    cleaned = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    cleaned = re.sub(r"--[^\n]*", " ", cleaned)
    return cleaned.rstrip().endswith(";")


def _load_sql_files(uploader_key: str):
    uploaded = st.session_state.get(uploader_key)
    if not uploaded:
        return
    files = uploaded if isinstance(uploaded, list) else [uploaded]
    sql_files = sorted(
        (f for f in files if f.name.lower().endswith(".sql")),
        key=lambda f: _natural_key(f.name),
    )
    if not sql_files:
        st.session_state["loaded_sql_info"] = "Không tìm thấy file .sql nào trong mục vừa tải lên."
        return

    parts = []
    loaded_names = []
    multi = len(sql_files) > 1
    for f in sql_files:
        # utf-8-sig: file lưu bởi Windows PowerShell 5.1 hoặc Notepad cũ có BOM, nếu giữ lại sẽ hỏng từ khóa đầu.
        text = f.getvalue().decode("utf-8-sig", errors="replace").strip()
        if not text:
            continue
        if not _ends_with_semicolon(text):
            text += ";"
        parts.append(f"-- {f.name}\n{text}" if multi else text)
        loaded_names.append(f.name)

    if parts:
        st.session_state["workload"] = "\n\n".join(parts)
        preview = ", ".join(loaded_names[:5]) + (f", ... (+{len(loaded_names) - 5})" if len(loaded_names) > 5 else "")
        st.session_state["loaded_sql_info"] = f"Đã nạp {len(loaded_names)} file .sql: {preview}"
    else:
        st.session_state["loaded_sql_info"] = "Các file .sql tải lên đều trống."


@st.cache_data(show_spinner=False)
def _hardware():
    return runner.detect_hardware()


settings = runner.read_settings()
try:
    default_cores, default_ram = _hardware()
except Exception as e:  # noqa: BLE001
    st.error(f"Không dò được phần cứng: {e}")
    st.stop()

active = runner.active_run_id()
run_id = active or st.session_state.get("run_id")
busy = active is not None

st.header("1. Đầu vào")

upload_mode = st.segmented_control(
    "Cách tải file SQL",
    options=["directory", "files"],
    default="directory",
    format_func=lambda m: ":material/folder_open: Tải cả thư mục .sql" if m == "directory" else ":material/upload_file: Chọn file .sql",
    selection_mode="single",
    label_visibility="collapsed",
    disabled=busy,
    key="sql_upload_mode",
) or "directory"

if upload_mode == "directory":
    st.file_uploader(
        "Tải thư mục chứa các file .sql",
        type=["sql"],
        accept_multiple_files="directory",
        key="sql_dir",
        disabled=busy,
        on_change=_load_sql_files,
        args=("sql_dir",),
        help="Chọn một thư mục trên máy; hệ thống tự lọc tất cả file .sql (kể cả thư mục con), sắp xếp theo thứ tự tự nhiên và gộp vào ô Workload.",
    )
else:
    st.file_uploader(
        "Tải một hoặc nhiều file .sql",
        type=["sql"],
        accept_multiple_files=True,
        key="sql_files",
        disabled=busy,
        on_change=_load_sql_files,
        args=("sql_files",),
    )

if st.session_state.get("loaded_sql_info"):
    st.caption(st.session_state["loaded_sql_info"])

workload = st.text_area("Workload (các câu SELECT, kết thúc bằng dấu ;)", key="workload", height=220,
                        placeholder="select ... from ... where ...;\nselect ... from ... where ...;")

c1, c2 = st.columns(2)
cores = c1.number_input("Số core CPU", min_value=1, max_value=4096, value=int(default_cores), step=1,
                        help="Mặc định là số luồng của máy (lambdatune.utils.detect_cpu_cores).")
ram_gb = c2.number_input("RAM (GB)", min_value=1, max_value=65536, value=int(default_ram), step=1,
                         help="Mặc định là RAM của máy. Nếu DB chạy trong Docker, nhập RAM cấp cho Docker "
                              "để LLM không đề xuất bộ nhớ vượt mức đó.")

dbms = st.selectbox("DBMS", runner.SUPPORTED_DBMS)
st.caption("MySQL chưa dùng được: mysqldriver.py của λ-Tune thiếu các hàm mà các bước chọn cấu hình và nén prompt gọi tới.")

def _preview_timeouts(init_s: float, factor: float, n_rounds: int = 4) -> str:
    """Xem trước chuỗi timeout theo từng vòng (cấp số nhân init_s * factor^(i-1))."""
    vals = []
    cur = float(init_s)
    for i in range(1, n_rounds + 1):
        vals.append(f"Vòng {i}: {cur:,.4g}s" if cur >= 1000 else f"Vòng {i}: {cur:g}s")
        cur *= float(factor)
    return "Xem trước các vòng timeout: " + " → ".join(vals) + " → ..."


k = st.number_input("Số cấu hình k", min_value=1, max_value=10, value=5, step=1, disabled=busy,
                    help="Tương ứng tham số --num-configs / num_configs của λ-Tune.")

t1, t2 = st.columns(2)
initial_timeout = t1.number_input(
    "Timeout ban đầu ở GĐ3 (giây)",
    min_value=1.0,
    max_value=3600.0,
    value=10.0,
    step=1.0,
    format="%.1f",
    disabled=busy,
    help="Thời gian giới hạn cho vòng đánh giá đầu tiên (initial_time_out_seconds).",
)
timeout_interval = t2.number_input(
    "Hệ số bước nhảy timeout (α)",
    min_value=1.5,
    max_value=100.0,
    value=10.0,
    step=0.5,
    format="%.1f",
    disabled=busy,
    help="Sau mỗi vòng chưa có cấu hình hoàn thành, timeout được nhân với hệ số này (timeout_interval).",
)
st.caption(_preview_timeouts(initial_timeout, timeout_interval))

with st.expander("Nâng cao"):
    db = st.text_input("Tên database", value="tpch",
                       help="DB đích. Các bảng mà workload dùng phải có trong DB này.")
    user = st.text_input("User DB (để trống = dùng user trong config.ini)", value="")
    st.markdown(
        f"- Máy chủ DB: `{settings['host']}:{settings['port']}` (từ `lambdatune/resources/config.ini`)\n"
        f"- Container Docker để restart: `{settings['docker_container'] or '(không đặt)'}`\n"
        f"- Model LLM: `{settings['llm'] or '(chưa đặt)'}`\n"
        f"- Khóa API và mật khẩu DB đọc từ biến môi trường (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, "
        f"`LAMBDATUNE_DB_PASSWORD`) hoặc `config.ini`; giao diện không hiển thị chúng.")

if busy and st.session_state.get("run_id") != active:
    st.info("Đang có một lần chạy khác trên máy chủ này; hiển thị tiến trình của nó bên dưới.")

step_mode = st.toggle(
    "Chạy từng bước (tự dừng sau mỗi giai đoạn để xem và bấm tiếp tục)",
    key="step_mode",
    disabled=busy,
    help="Khi bật, hệ thống sẽ tự dừng sau GĐ1 (Sinh prompt) và GĐ2 (Gọi LLM) để bạn kiểm tra rồi bấm chạy tiếp; "
         "sau khi đánh giá xong (GĐ3 / Card 4) sẽ tự động tổng hợp kết quả luôn.",
)

if st.button("Chạy", type="primary", icon=":material/play_arrow:", disabled=busy):
    try:
        runner.split_workload(workload)  # báo lỗi workload trước khi kiểm tra DB và LLM
        problems = runner.check_ready(db.strip(), user.strip() or None)
        if problems:
            for p in problems:
                st.error(p)
        else:
            st.session_state["run_id"] = runner.start_run({
                "workload": workload, "cores": cores, "ram_gb": ram_gb, "dbms": dbms, "k": k,
                "db": db.strip(), "user": user.strip(), "step_mode": bool(step_mode),
                "initial_timeout": float(initial_timeout), "timeout_interval": float(timeout_interval)})
            st.rerun()
    except (ValueError, RuntimeError) as e:
        st.error(str(e))


# ----------------------------------------------------------------------------- khối 2: tiến trình

# Chỉ đổi màu nền hoặc chữ, không animation. Cú pháp màu của st.markdown, không cần HTML.
STAGE_BADGE = {"pending": ":gray[chờ]", "running": ":orange-background[đang chạy]",
               "done": ":green-background[xong]", "error": ":red-background[lỗi]"}


def _md_escape(text: str) -> str:
    """Dòng dữ liệu lấy từ log: vô hiệu hóa ký tự markdown để hiện đúng nguyên văn."""
    return re.sub(r"([\\`*_\[\]<>$~])", r"\\\1", text)


def render_stage_bar(stages: dict):
    """4 ô giai đoạn. Mỗi dòng dưới ô là dữ liệu thật rút từ log (ui/events.py), không có thì để trống."""
    for col, i in zip(st.columns(4), (1, 2, 3, 4)):
        s = stages[i]
        with col.container(border=True):
            st.markdown(f"**GĐ{i}. {s['name']}**")
            st.markdown(STAGE_BADGE[s["status"]])
            for line in s["lines"]:
                st.caption(_md_escape(line))


def render_log(lines: list):
    """Hộp log tự neo ở cuối. flex-direction: column-reverse làm trình duyệt giữ thanh cuộn ở dòng mới nhất
    mà không cần JavaScript; vì vậy các dòng được đưa vào theo thứ tự đảo. Mọi dòng đều được escape."""
    if not lines:
        st.caption("(chưa có log)")
        return
    rows = "".join(f'<div style="flex-shrink:0">{_html.escape(ln) or "&nbsp;"}</div>' for ln in reversed(lines))
    st.html('<div style="height:320px;overflow-y:auto;display:flex;flex-direction:column-reverse;'
            'font-family:ui-monospace,Consolas,monospace;font-size:12px;line-height:1.35;white-space:pre-wrap;'
            'word-break:break-all;border:1px solid rgba(128,128,128,.4);border-radius:4px;padding:6px">'
            f'{rows}</div>')


def render_step_controls(rid: str, r: dict, key_prefix: str):
    """Thanh nút Tiếp tục / Dừng hẳn khi quy trình đang tạm dừng giữa các bước."""
    if r.get("status") != "paused":
        return
    after_s = r.get("paused_after")
    next_s = r.get("next_stage")
    stages = r.get("stages") or {}
    after_name = stages.get(after_s, {}).get("name", f"Bước {after_s}")
    next_name = stages.get(next_s, {}).get("name", f"Bước {next_s}")
    overrides: dict | None = None
    with st.container(border=True):
        st.markdown(
            f":material/pause_circle: **Đã xong GĐ{after_s}: {after_name}.** "
            f"Bạn có thể xem kết quả bước vừa rồi bên dưới, sau đó bấm nút để chạy tiếp."
        )
        if next_s == 3:
            t_key = f"s3_timeout_{rid}"
            i_key = f"s3_interval_{rid}"
            st.session_state.setdefault(t_key, float(r.get("initial_timeout", 10.0)))
            st.session_state.setdefault(i_key, float(r.get("timeout_interval", 10.0)))
            ver_key = f"s3_ver_{key_prefix}_{rid}"
            other = "flow" if key_prefix == "progress" else "progress"
            other_ver_key = f"s3_ver_{other}_{rid}"
            ver = st.session_state.get(ver_key, 0)
            w_t_key = f"{key_prefix}_s3_t_{rid}_{ver}"
            w_i_key = f"{key_prefix}_s3_i_{rid}_{ver}"

            def _sync_timeout(wk=w_t_key, tk=t_key, ovk=other_ver_key):
                st.session_state[tk] = float(st.session_state[wk])
                st.session_state[ovk] = st.session_state.get(ovk, 0) + 1

            def _sync_interval(wk=w_i_key, ik=i_key, ovk=other_ver_key):
                st.session_state[ik] = float(st.session_state[wk])
                st.session_state[ovk] = st.session_state.get(ovk, 0) + 1

            st.caption("Review / điều chỉnh tham số timeout trước khi chạy GĐ3:")
            col_t, col_i = st.columns(2)
            cur_t = float(col_t.number_input(
                "Timeout ban đầu (giây)",
                min_value=1.0,
                max_value=3600.0,
                value=float(st.session_state[t_key]),
                step=1.0,
                format="%.1f",
                key=w_t_key,
                on_change=_sync_timeout,
            ))
            cur_i = float(col_i.number_input(
                "Hệ số bước nhảy (α)",
                min_value=1.5,
                max_value=100.0,
                value=float(st.session_state[i_key]),
                step=0.5,
                format="%.1f",
                key=w_i_key,
                on_change=_sync_interval,
            ))
            st.session_state[t_key] = cur_t
            st.session_state[i_key] = cur_i
            st.caption(_preview_timeouts(cur_t, cur_i))
            overrides = {"initial_timeout": cur_t, "timeout_interval": cur_i}

        with st.container(horizontal=True):
            if st.button(
                f"Chạy tiếp GĐ{next_s}: {next_name}",
                type="primary",
                icon=":material/skip_next:",
                key=f"{key_prefix}_continue_{rid}_{after_s}",
            ):
                runner.resume_run(rid, overrides=overrides)
                st.rerun(scope="app")
            if st.button(
                "Dừng hẳn",
                icon=":material/stop:",
                key=f"{key_prefix}_cancel_{rid}_{after_s}",
            ):
                runner.cancel_run(rid)
                st.rerun(scope="app")


def render_progress(rid: str):
    started_running = runner.get_run(rid)["status"] == "running"

    @st.fragment(run_every=2 if started_running else None)
    def _frag():
        r = runner.get_run(rid)
        if started_running and r["status"] != "running":
            st.rerun(scope="app")  # dựng lại cả trang trước khi vẽ widget mới (nút tiếp tục / kết quả)
        st.markdown(f"Trạng thái: **{STATUS_LABEL.get(r['status'], r['status'])}**")
        if r["status"] == "error":
            st.error(r["error"])
        elif r["status"] == "cancelled":
            st.warning("Quy trình đã được dừng theo yêu cầu của bạn.")
        if r.get("stages"):  # lần chạy không tồn tại (vd. registry đã bị nạp lại) thì không có dữ liệu giai đoạn
            render_stage_bar(r["stages"])
        if r["status"] == "paused":
            render_step_controls(rid, r, key_prefix="progress")
        elif r["status"] == "running":
            if st.button("Dừng hẳn", icon=":material/stop:", key=f"progress_stop_running_{rid}"):
                runner.cancel_run(rid)
                st.rerun(scope="app")
        lines = r["log"]
        render_log(lines[-LOG_TAIL:])
        if len(lines) > LOG_TAIL:
            st.caption(f"Hiển thị {LOG_TAIL} dòng cuối. Log đầy đủ: {r.get('run_dir', '')}")

    _frag()


st.header("2. Tiến trình")
if run_id:
    render_progress(run_id)
else:
    st.caption("Chưa có lần chạy nào.")


# ----------------------------------------------------------------------------- khối 3: kết quả

def render_results(res: dict):
    configs, best_id = res["configs"], res["best_id"]
    names = {c["id"]: c["name"] for c in configs}

    if best_id:
        st.success(f"**Tốt nhất:** {names[best_id]}  ({best_id})")
    else:
        st.warning("Không chọn được cấu hình tốt nhất.")
    st.markdown(f"**Tiêu chí chọn:** {res['criterion']}")
    st.markdown("**Lý do chọn**")
    for reason in res["reasons"]:
        st.markdown(f"- {reason}")

    rows = []
    for c in configs:
        m = c["metrics"]
        rows.append({
            "Cấu hình": c["name"],
            "Trạng thái": "Tốt nhất" if c["id"] == best_id else ("Hoàn thành" if m["completed"] else "Không hoàn thành"),
            "Query xong": f"{m['queries_done']}/{m['queries_total']}",
            "Thời gian query (s)": round(m["query_time_s"], 2),
            "Thời gian tạo index (s)": round(m["index_time_s"], 2),
            "Index tạo/đề xuất": f"{m['indexes_created']}/{m['indexes_total']}",
            "Số round": m["rounds"],
        })
    # Không dùng DataFrame.style: pandas 3.x cần jinja2>=3.1.6 mà requirements.txt ghim Jinja2==3.1.4.
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")

    for c in configs:
        is_best = c["id"] == best_id
        title = f"{c['name']}" + ("  [Tốt nhất]" if is_best else "")
        with st.expander(title, expanded=is_best):
            st.caption(c["id"])
            if c["commands"]:
                st.code("\n".join(c["commands"]), language="sql")  # có nút sao chép ở góc phải khối code
            else:
                st.caption("Không đọc được danh sách lệnh của cấu hình này.")


# ----------------------------------------------------------------------------- tab "Quy trình chạy"

_CARD_BADGE = {
    "pending": ("Chờ", ":material/schedule:", "gray"),
    "running": ("Đang chạy", ":material/autorenew:", "orange"),
    "done": ("Xong", ":material/check:", "green"),
    "error": ("Lỗi", ":material/error:", "red"),
}


@st.dialog("Chi tiết cấu hình LLM trả về", width="large", icon=":material/code:")
def _show_config_dialog(cell: dict):
    st.markdown(f"**Mẫu #{cell['i']}** · `{cell['id']}`")
    commands = cell.get("commands") or []
    settings_cmds = cell.get("settings") or []
    index_cmds = cell.get("indexes") or []
    other_cmds = cell.get("other") or []

    options = ["all", "settings", "indexes"]
    if other_cmds:
        options.append("other")
    labels = {
        "all": f"Tất cả ({len(commands)})",
        "settings": f"Tham số ({len(settings_cmds)})",
        "indexes": f"CREATE INDEX ({len(index_cmds)})",
        "other": f"Lệnh khác ({len(other_cmds)})",
    }
    group = st.segmented_control(
        "Nhóm lệnh",
        options=options,
        default="all",
        format_func=lambda k: labels[k],
        selection_mode="single",
        label_visibility="collapsed",
        key=f"dlg_filter_{cell['id']}",
    ) or "all"

    if group == "other":
        st.caption(
            "Các lệnh không bắt đầu bằng ALTER SYSTEM SET / SET hoặc CREATE INDEX — "
            "nên kiểm tra kỹ trước khi tiếp tục sang GĐ3."
        )

    items = {
        "all": commands,
        "settings": settings_cmds,
        "indexes": index_cmds,
        "other": other_cmds,
    }[group]
    if items:
        st.code("\n".join(items), language="sql")
    else:
        st.caption("Không có lệnh nào trong nhóm này.")


def render_card2_native(c: dict, rid: str):
    """Card 2 dựng bằng widget native của Streamlit để mỗi mẫu có nút mở hộp thoại xem SQL."""
    title, desc = flow_view.CARDS[2]
    b_label, b_icon, b_color = _CARD_BADGE.get(c["status"], _CARD_BADGE["pending"])
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            st.markdown(f"**2. {title}**", width="content")
            st.badge(b_label, icon=b_icon, color=b_color)
        st.caption(desc)

        cells = c.get("cells") or []
        cols_per_row = 4
        for start in range(0, len(cells), cols_per_row):
            row_cells = cells[start:start + cols_per_row]
            cols = st.columns(cols_per_row)
            for col, cell in zip(cols, row_cells):
                st_cell = cell["state"]
                c_label, c_icon, c_color = _CARD_BADGE.get(st_cell, _CARD_BADGE["pending"])
                if st_cell == "running":
                    c_label = "Đang gọi LLM"
                with col.container(border=True, height="stretch", vertical_alignment="distribute"):
                    with st.container(gap="xsmall"):
                        with st.container(
                            horizontal=True,
                            horizontal_alignment="distribute",
                            vertical_alignment="center",
                        ):
                            st.markdown(f"**Mẫu #{cell['i']}**", width="content")
                            st.badge(c_label, icon=c_icon, color=c_color)
                        if st_cell == "done":
                            st.caption(cell["id"])
                            other_txt = f" · Lệnh khác: **{cell['n_other']}**" if cell["n_other"] else ""
                            st.markdown(
                                f"Tham số: **{cell['n_settings']}** · CREATE INDEX: **{cell['n_indexes']}**{other_txt}"
                            )
                            if cell.get("first_setting"):
                                preview = cell["first_setting"]
                                if len(preview) > 64:
                                    preview = preview[:61] + "..."
                                st.caption(f"ALTER/SET đầu: `{preview}`")
                        else:
                            st.caption(
                                "Đã gửi prompt, đang chờ phản hồi."
                                if st_cell == "running"
                                else "Chưa nhận được cấu hình này."
                            )
                    if st_cell == "done":
                        if st.button(
                            f"Xem cấu hình ({cell['n_commands']})",
                            icon=":material/code:",
                            key=f"view_cfg_{rid}_{cell['i']}",
                            width="stretch",
                        ):
                            _show_config_dialog(cell)


def render_flow(rid: str):
    """4 card: sinh prompt, LLM sinh k cấu hình, chọn theo vòng timeout, thứ tự truy vấn; cuối cùng là nhật ký.
    Làm mới mỗi 2 giây khi lần chạy còn đang chạy. Dữ liệu dựng ở ui/flow.py, HTML ở ui/flow_view.py."""
    running = runner.get_run(rid)["status"] == "running"

    @st.fragment(run_every=2 if running else None)
    def _frag():
        r = runner.get_run(rid)
        if running and r["status"] != "running":
            st.rerun(scope="app")
        model = runner.get_flow(rid)
        if model is None:
            st.caption("Không có dữ liệu cho lần chạy này.")
            return
        st.caption("Mọi số liệu lấy từ log và file kết quả thật của lần chạy này. Phần nào lõi không có thì ghi "
                   "\"không có dữ liệu\".")
        cards = model["cards"]
        snippets = model.get("snippets") or {}
        paused_after = r.get("paused_after") if r["status"] == "paused" else None

        st.html(flow_view.render_card1(cards[1]))
        if paused_after == 1:
            render_step_controls(rid, r, key_prefix="flow")

        render_card2_native(cards[2], rid)
        if paused_after == 2:
            render_step_controls(rid, r, key_prefix="flow")

        st.html(flow_view.render_card3(cards[3], snippets))
        st.html(flow_view.render_card4(cards[4], snippets))

        st.html(flow_view.render_log(model["log"]))

    _frag()


st.header("3. Kết quả")
tab_result, tab_flow = st.tabs(["Kết quả", "Quy trình chạy"])

with tab_result:
    final = runner.get_run(run_id) if run_id else None
    if final and final["status"] == "done":
        render_results(final["result"])
    else:
        st.caption("Chưa có kết quả.")

with tab_flow:
    if run_id:
        render_flow(run_id)
    else:
        st.caption("Chưa có lần chạy nào.")
