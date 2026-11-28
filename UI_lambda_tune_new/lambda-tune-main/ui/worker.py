"""Tiến trình con chạy λ-Tune cho giao diện.

Lý do tồn tại: lambdatune/run_lambdatune.py chỉ nhận workload qua --benchmark (tpch/tpcds/job),
không nhận SQL tùy ý. File này gọi đúng các hàm lõi mà run_lambdatune.py gọi, theo cùng thứ tự và
cùng tham số, chỉ khác là danh sách query lấy từ file params.json do giao diện ghi ra.

    python ui/worker.py <đường_dẫn_params.json>

Mọi dòng log in ra stdout; giao diện đọc từng dòng. Thoát với mã khác 0 nếu có lỗi.
"""
import json
import logging
import os
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    P = json.load(f)

if P["root"] not in sys.path:
    sys.path.insert(0, P["root"])

# Các import này giống run_lambdatune.py:12-19.
from lambdatune.utils import get_dbms_driver, configure_llm, get_llm  # noqa: E402
from lambdatune.config_selection.configuration_selector import ConfigurationSelector  # noqa: E402
from lambdatune.prompt_generator.compress_query_plans import get_configurations_with_compression  # noqa: E402

_MAX_LINE = 800


class _TruncatingFormatter(logging.Formatter):
    """Rút gọn bản ghi log quá dài. Lõi in cả báo cáo JSON (hàng trăm tham số DB) ở mức INFO."""

    def format(self, record):
        s = super().format(record)
        if len(s) > _MAX_LINE:
            return s[:_MAX_LINE] + f" ... [đã rút gọn, bản ghi gốc {len(s)} ký tự]"
        return s


def _setup_logging():
    # configuration_selector.py:20 gọi logging.basicConfig(DEBUG) lúc import; cấu hình lại sau đó.
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_TruncatingFormatter("%(levelname)s:%(name)s:%(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in ("httpx", "httpcore", "LiteLLM", "litellm", "openai"):
        logging.getLogger(name).setLevel(logging.WARNING)


def ui(msg):
    print(f"[ui] {msg}", flush=True)


def emit_data(record: dict) -> None:
    """Kênh dữ liệu nội bộ: một dòng JSON trên stdout. ui/events.py nhận và không đưa vào hộp log."""
    print("[ui-data] " + json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str), flush=True)


def wait_for_continue(after_stage: int, next_stage: int) -> dict:
    """Khi chạy từng bước: phát sự kiện tạm dừng và chờ tín hiệu 'continue'/'abort' từ runner qua stdin."""
    if not P.get("step_mode"):
        return {}
    sys.stdout.flush()
    emit_data({"kind": "pause", "after_stage": after_stage, "next_stage": next_stage})
    line = sys.stdin.readline()
    if not line:
        raise SystemExit(2)
    cmd = line.strip()
    if cmd == "abort":
        ui("người dùng đã dừng quy trình")
        raise SystemExit(2)
    overrides: dict = {}
    if cmd.startswith("continue "):
        try:
            parsed = json.loads(cmd[len("continue "):])
            if isinstance(parsed, dict):
                overrides = parsed
        except ValueError:
            pass
    emit_data({"kind": "resume", "stage": next_stage})
    return overrides


def install_probes(workload_ids: list) -> None:
    """Bọc các hàm của lõi để ghi lại giá trị trung gian và hỗ trợ dừng từng bước. KHÔNG sửa file nào của lõi và
    không đổi kết quả: mỗi hàm bọc gọi hàm gốc với đúng tham số rồi trả về đúng kết quả đó.

      extract_conditions (compress_query_plans.py:89)  -> cặp join [cặp, tần suất, chi phí plan]
      ILPSolver.optimize_with_dependencies (ilp_solver.py:108) -> đầu vào (V(p)), ngân sách B, cặp được giữ
      gpt4.get_response (gpt4.py:43)                   -> điểm dừng giữa GĐ1 (sinh prompt) và GĐ2 (gọi LLM)
      ConfigurationSelector.sort_query_clusters (configuration_selector.py:88) -> nhóm truy vấn, thứ tự gốc/tối ưu
      compute_optimal_order (query_order_dp.py:121)    -> chi phí DP; chi phí "trước" tính bằng compute_order_cost
                                                          (query_order_dp.py:197, lõi có sẵn nhưng không gọi)
    """
    import lambdatune.config_selection.configuration_selector as cs
    import lambdatune.llm.gpt4 as gpt4_mod
    import lambdatune.prompt_generator.compress_query_plans as cqp
    from lambdatune.config_selection.query_order_dp import compute_order_cost
    from lambdatune.prompt_generator.ilp_solver import ILPSolver

    orig_extract = cqp.extract_conditions

    def extract_conditions(driver, queries):
        conditions = orig_extract(driver, queries)
        emit_data({"kind": "conditions", "pairs": [[c[0], c[1], c[2]] for c in conditions]})
        return conditions

    cqp.extract_conditions = extract_conditions

    orig_optimize = ILPSolver.optimize_with_dependencies

    def optimize_with_dependencies(self, conditions, token_budget):
        selected = orig_optimize(self, conditions, token_budget)
        emit_data({"kind": "ilp", "budget": token_budget,
                   "grouped": {left: [[right, value] for right, value in pairs] for left, pairs in conditions.items()},
                   "selected": {left: list(rights) for left, rights in selected.items()}})
        return selected

    ILPSolver.optimize_with_dependencies = optimize_with_dependencies

    llm_call_count = 0
    orig_get_response = gpt4_mod.get_response

    def get_response_hook(text: str, temperature: float = 0.2):
        nonlocal llm_call_count
        llm_call_count += 1
        if llm_call_count == 1:
            wait_for_continue(after_stage=1, next_stage=2)
        return orig_get_response(text, temperature=temperature)

    gpt4_mod.get_response = get_response_hook

    dp_capture: dict = {}
    orig_dp = cs.compute_optimal_order

    def compute_optimal_order(queries, index_dependencies, cost_map, frequency=None):
        input_order = list(queries)
        cost, order = orig_dp(queries, index_dependencies, cost_map, frequency)
        dp_capture.update(
            input_order=input_order, order=list(order), after=cost,
            before=compute_order_cost(input_order, index_dependencies, cost_map, frequency),
            check=compute_order_cost(list(order), index_dependencies, cost_map, frequency),
            costs={str(index): value for index, value in cost_map.items()},
            deps={str(cid): sorted(str(i) for i in index_dependencies[cid]) for cid in input_order})
        return cost, order

    cs.compute_optimal_order = compute_optimal_order

    orig_sort = cs.ConfigurationSelector.sort_query_clusters

    def sort_query_clusters(self, clusters):
        dp_capture.clear()
        info = [{"id": c.get_cluster_id(), "queries": list(c.get_queries()),
                 "indexes": sorted(str(i) for i in c.get_indexes())} for c in clusters]
        ordered = orig_sort(self, clusters)
        optimized = [q for c in ordered for q in c.get_queries()]
        present = set(optimized)
        emit_data({"kind": "order", "clusters": info, "cluster_order": [c.get_cluster_id() for c in ordered],
                   "original": [q for q in workload_ids if q in present], "optimized": optimized,
                   "dp": dict(dp_capture) or None})
        return ordered

    cs.ConfigurationSelector.sort_query_clusters = sort_query_clusters


def main():
    _setup_logging()

    queries = [tuple(q) for q in P["queries"]]  # [(query_id, sql)] như get_tpch_queries()
    run_dir = P["run_dir"]
    cfg_dir = os.path.join(run_dir, "configs")
    out_dir = os.path.join(run_dir, "out")
    system = P["dbms"]  # "POSTGRES"

    # Ranh giới GĐ1: lõi không in dòng nào khi bắt đầu nén workload (xem ui/events.py).
    ui(f"bắt đầu: {len(queries)} query, k={P['k']}, {P['cores']} core, {P['ram_gb']} GB RAM, "
       f"DB '{P['db']}', LLM {get_llm()}")

    install_probes([q[0] for q in queries])

    configure_llm(api_key=None)  # run_lambdatune.py:78 (khóa lấy từ biến môi trường hoặc config.ini)

    driver = get_dbms_driver(system, db=P["db"], user=P.get("user") or None,
                             password=os.environ.get("LAMBDATUNE_DB_PASSWORD") or None)

    get_configurations_with_compression(output_dir_path=cfg_dir,
                                        driver=driver,
                                        queries=queries,
                                        target_db=system.lower(),
                                        benchmark="custom",
                                        memory_gb=P["ram_gb"],
                                        num_cores=P["cores"],
                                        num_configs=P["k"],
                                        indexes_only=False)

    initial_timeout = float(P.get("initial_timeout", 10))
    timeout_interval = float(P.get("timeout_interval", 10))
    overrides = wait_for_continue(after_stage=2, next_stage=3)
    if overrides.get("initial_timeout") is not None:
        initial_timeout = float(overrides["initial_timeout"])
    if overrides.get("timeout_interval") is not None:
        timeout_interval = float(overrides["timeout_interval"])
    ui(f"tham số GĐ3: timeout ban đầu = {initial_timeout:g}s, bước nhảy ×{timeout_interval:g}")

    configurations = ConfigurationSelector.load_configs(cfg_dir, system=system)

    # Tham số giống run_lambdatune.py:126-141 (timeout và bước nhảy lấy từ giao diện).
    selector = ConfigurationSelector(configs=configurations,
                                     driver=driver,
                                     queries=queries,
                                     enable_query_scheduler=True,
                                     create_all_indexes_first=False,
                                     create_indexes=True,
                                     drop_indexes=True,
                                     reset_command="ALTER SYSTEM RESET ALL;",
                                     initial_time_out_seconds=initial_timeout,
                                     timeout_interval=timeout_interval,
                                     max_rounds=5,
                                     benchmark_name="custom",
                                     system=system,
                                     adaptive_timeout=True,
                                     output_dir=out_dir)
    selector.select_configuration()
    # Ranh giới kết thúc GĐ3: lõi không in dòng nào khi chọn xong (select_configuration trả về None).
    ui("select_configuration() đã trả về")


if __name__ == "__main__":
    main()
