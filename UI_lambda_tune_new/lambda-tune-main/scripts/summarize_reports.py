"""In bảng tóm tắt từ reports.json do run_lambdatune.py ghi ra, và chỉ ra cấu hình tốt nhất.

run_lambdatune.py không tự in cấu hình tốt nhất, nên dùng script này:

    python scripts/summarize_reports.py ./ket_qua_chay_thu
"""
import json
import os
import sys


def main(out_dir: str) -> int:
    path = os.path.join(out_dir, "reports.json")
    if not os.path.exists(path):
        print(f"Không thấy {path}")
        return 1

    with open(path, encoding="utf-8") as f:
        reports = json.load(f)

    # Một config có thể xuất hiện ở nhiều round, lấy bản ghi cuối cùng của mỗi config.
    latest = {}
    for r in reports:
        latest[r["config_id"]] = r

    print(f"{'config':<16} {'xong':<5} {'query':>7} {'index':>9} {'t_index':>9} {'t_query':>9}")
    for config_id, r in latest.items():
        short = "..." + config_id[-13:]
        index = f"{r['num_indexes_created_total']}/{r['num_indexes_total']}"
        print(f"{short:<16} {str(r['completed']):<5} {r['queries_completed_total']:>4}/22 {index:>9} "
              f"{r['round_index_creation_time']:>8.2f}s {r['total_query_execution_time']:>8.2f}s")

    done = [r for r in latest.values() if r["completed"]]
    if not done:
        print("\nKhông có cấu hình nào chạy hết workload (tăng max_rounds hoặc timeout).")
        return 2

    best = min(done, key=lambda r: r["total_query_execution_time"])
    print(f"\nCấu hình tốt nhất: {best['config_id']}")
    print(f"Tổng thời gian query: {best['total_query_execution_time']:.2f}s")
    print(f"File cấu hình: <thư mục --configs>/{best['config_id']}.json")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)
    sys.exit(main(sys.argv[1]))
