from datetime import datetime, timedelta
import logging
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import text
from app.config import engine

logger = logging.getLogger("ManifestAPI.Database")

# Normalisasi server_loc dari terminal_master -> nilai SOURCE di TBL_TACTIVITIES
SERVER_LOC_NORMALIZATION: Dict[str, str] = {
    "FING": "FIN",
}


def _normalize_server(raw_srv: Any) -> str:
    srv = str(raw_srv or "").strip().upper()
    if not srv:
        return ""
    return SERVER_LOC_NORMALIZATION.get(srv, srv)


def _normalize_node(raw_node: Any) -> str:
    node = str(raw_node or "").strip().upper()
    if not node:
        return ""
    if node.isdigit():
        return str(int(node))
    return node


def _parse_datetime(raw_dt: Any) -> Optional[datetime]:
    if isinstance(raw_dt, datetime):
        return raw_dt
    if isinstance(raw_dt, str):
        cleaned = raw_dt.strip()[:19]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(cleaned, fmt)
            except ValueError:
                continue
    return None


def _format_in_clause(values: Set[str]) -> str:
    return ", ".join(f"'{v.replace(chr(39), chr(39)*2)}'" for v in sorted(values))


def _get_manifest_terminals(
    conn,
    company_id: int = 1111,
    tag: str = "manifest",
) -> Tuple[Dict[Tuple[str, str], str], Set[str], Set[str]]:
    tag_clean = (tag or "manifest").strip().lower()
    if not tag_clean:
        return {}, set(), set()

    q_term = text("""
        SELECT
            UPPER(TRIM(COALESCE(terminal_id, ''))) AS terminal_id,
            UPPER(TRIM(COALESCE(server_loc, ''))) AS server_loc,
            UPPER(TRIM(COALESCE(node_id, ''))) AS node_id,
            UPPER(TRIM(COALESCE(direction, ''))) AS direction,
            LOWER(TRIM(COALESCE(tags, ''))) AS tags
        FROM `db-hr`.`terminal_master`
        WHERE CAST(company_id AS CHAR) = :company_id
          AND UPPER(TRIM(COALESCE(direction, ''))) IN ('IN', 'OUT')
          AND LOWER(TRIM(COALESCE(tags, ''))) LIKE :tag_like
        ORDER BY id ASC
    """)
    rows = conn.execute(
        q_term,
        {"company_id": str(company_id), "tag_like": f"%{tag_clean}%"},
    ).mappings().fetchall()

    pair_direction_map: Dict[Tuple[str, str], str] = {}
    filter_servers: Set[str] = set()
    filter_terminals: Set[str] = set()

    for r in rows:
        direction = str(r.get("direction") or "").strip()
        if direction not in ("IN", "OUT"):
            continue

        srv_norm = _normalize_server(r.get("server_loc"))
        node_norm = _normalize_node(r.get("node_id") or r.get("terminal_id"))
        if not srv_norm or not node_norm:
            continue

        pair = (srv_norm, node_norm)
        if pair not in pair_direction_map:
            pair_direction_map[pair] = direction
        filter_servers.add(srv_norm)
        filter_terminals.add(node_norm)

    return pair_direction_map, filter_servers, filter_terminals

def _fetch_tactivities_by_terminals(
    conn,
    pair_direction_map: Dict[Tuple[str, str], str],
    filter_servers: Set[str],
    filter_terminals: Set[str],
    target_date: str,
    company_id: int = 1111,
) -> List[Dict[str, Any]]:
    """
    Filter data `db-worksync`.`TBL_TACTIVITIES` berdasarkan pre-selection
    server (`SOURCE`) dan terminal (`TERMINAL_ID`).
    """
    if not pair_direction_map or not filter_servers or not filter_terminals:
        return []

    srv_in_clause = _format_in_clause(filter_servers)
    term_in_clause = _format_in_clause(filter_terminals)

    target_dt = datetime.strptime(target_date, "%Y-%m-%d")
    start_dt = target_dt.strftime("%Y-%m-%d 00:00:00")
    end_dt = (target_dt + timedelta(days=1)).strftime("%Y-%m-%d 08:59:59")

    q_trans = text(f"""
        SELECT
            CARD_ID AS card_id,
            CLOCKING_DATE AS clock_in_time,
            UPPER(TRIM(COALESCE(TERMINAL_ID, ''))) AS terminal_id,
            UPPER(TRIM(COALESCE(SOURCE, ''))) AS source_server
        FROM `db-worksync`.`TBL_TACTIVITIES`
        WHERE COMPANY_ID = :company_id
          AND CLOCKING_DATE >= :start_dt
          AND CLOCKING_DATE <= :end_dt
          AND UPPER(TRIM(COALESCE(SOURCE, ''))) IN ({srv_in_clause})
          AND UPPER(TRIM(COALESCE(TERMINAL_ID, ''))) IN ({term_in_clause})
    """)

    rows = conn.execute(
        q_trans,
        {"company_id": company_id, "start_dt": start_dt, "end_dt": end_dt},
    ).mappings().fetchall()

    taps: List[Dict[str, Any]] = []
    for row in rows:
        srv_key = _normalize_server(row.get("source_server"))
        term_key = _normalize_node(row.get("terminal_id"))
        if not srv_key or not term_key:
            continue

        direction = pair_direction_map.get((srv_key, term_key))
        if direction not in ("IN", "OUT"):
            continue

        tap_time = _parse_datetime(row.get("clock_in_time"))
        if tap_time is None:
            continue

        calc_date = (
            (tap_time - timedelta(days=1)).strftime("%Y-%m-%d")
            if direction == "OUT" and tap_time.hour <= 8
            else tap_time.strftime("%Y-%m-%d")
        )
        if calc_date != target_date:
            continue

        card_str = str(row.get("card_id") or "").strip()
        if not card_str:
            continue

        taps.append({
            "card_id": card_str,
            "clock_in_time": tap_time,
            "direction": direction,
            "terminal_id": f"{srv_key}-{term_key}",
        })

    return taps


def _load_employee_and_cc_maps(
    conn,
    card_set: Set[str],
) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, Dict[str, Any]]]:
    """Ambil master cost center dan karyawan aktif (TETAP + OS)."""
    card_in_clause = _format_in_clause(card_set)

    occ_rows = conn.execute(text("""
        SELECT id, cost_center, org_name
        FROM `db-hr`.`org_cost_center`
        ORDER BY id ASC
    """)).mappings().fetchall()

    cc_by_id: Dict[str, str] = {}
    cc_by_code: Dict[str, str] = {}
    for r in occ_rows:
        r_id = str(r["id"]).strip() if r.get("id") is not None else ""
        r_code = str(r["cost_center"]).strip() if r.get("cost_center") is not None else ""
        r_name = str(r["org_name"]).strip() if r.get("org_name") else ""
        if r_id and r_name:
            cc_by_id[r_id] = r_name
        if r_code and r_code not in cc_by_code and r_name:
            cc_by_code[r_code] = r_name

    tetap_rows = conn.execute(text(f"""
        SELECT
            card_no,
            employee_id,
            employee_name,
            cost_center,
            'CRS' AS sub_company_name,
            'TETAP' AS worker_category
        FROM `db-hr`.`vw_master_karyawan`
        WHERE card_no IN ({card_in_clause})
    """)).mappings().fetchall()

    os_rows = conn.execute(text(f"""
        SELECT
            card_number AS card_no,
            CAST(employee_code AS CHAR) AS employee_id,
            employee_name,
            org_cc_id,
            cost_center_id AS cost_center,
            sub_company_name,
            'OS' AS worker_category
        FROM `db-hr`.`vw_master_os_active`
        WHERE card_number IN ({card_in_clause})
    """)).mappings().fetchall()

    emp_map: Dict[str, Dict[str, Any]] = {}
    for r in tetap_rows:
        if r.get("card_no"):
            emp_map[str(r["card_no"]).strip()] = dict(r)
    for r in os_rows:
        if r.get("card_no"):
            emp_map[str(r["card_no"]).strip()] = dict(r)

    return cc_by_id, cc_by_code, emp_map


def fetch_active_clocking_data(tag: str = "manifest", target_date: str = None) -> Dict[str, Any]:
    if not target_date:
        target_date = datetime.now().strftime("%Y-%m-%d")

    try:
        # Zero-Zombie Connection Policy: koneksi langsung ditutup saat keluar blok with
        with engine.connect() as conn:
            pair_direction_map, filter_servers, filter_terminals = _get_manifest_terminals(
                conn, company_id=1111, tag=tag
            )
            if not pair_direction_map:
                return {"data": [], "source": "database", "error": None, "date": target_date}

            valid_taps = _fetch_tactivities_by_terminals(
                conn=conn,
                pair_direction_map=pair_direction_map,
                filter_servers=filter_servers,
                filter_terminals=filter_terminals,
                target_date=target_date,
                company_id=1111,
            )
            if not valid_taps:
                return {"data": [], "source": "database", "error": None, "date": target_date}

            card_set = {t["card_id"] for t in valid_taps}
            cc_by_id, cc_by_code, emp_map = _load_employee_and_cc_maps(conn, card_set)

            emp_taps: Dict[str, Dict[str, Any]] = {}
            for tap in valid_taps:
                emp_data = emp_map.get(tap["card_id"])
                if not emp_data:
                    continue

                emp_id = str(emp_data.get("employee_id") or tap["card_id"]).strip()
                tap_time: datetime = tap["clock_in_time"]
                direction: str = tap["direction"]

                if emp_id not in emp_taps:
                    emp_taps[emp_id] = {
                        "emp_data": emp_data,
                        "min_in": None,
                        "max_in": None,
                        "max_out": None,
                    }

                if direction == "IN":
                    if emp_taps[emp_id]["min_in"] is None or tap_time < emp_taps[emp_id]["min_in"]:
                        emp_taps[emp_id]["min_in"] = tap_time
                    if emp_taps[emp_id]["max_in"] is None or tap_time > emp_taps[emp_id]["max_in"]:
                        emp_taps[emp_id]["max_in"] = tap_time
                elif direction == "OUT":
                    if emp_taps[emp_id]["max_out"] is None or tap_time > emp_taps[emp_id]["max_out"]:
                        emp_taps[emp_id]["max_out"] = tap_time

            grouped: Dict[str, Dict[str, Any]] = {}
            for emp_id, data in emp_taps.items():
                min_in = data["min_in"]
                latest_in = data["max_in"]
                latest_out = data["max_out"]

                if latest_in is None:
                    continue
                if latest_out is not None and latest_in <= latest_out:
                    continue

                emp_data = data["emp_data"]
                worker_type = emp_data.get("worker_category", "TETAP")
                raw_cc = str(emp_data.get("cost_center") or "").strip()
                raw_org_cc_id = str(emp_data.get("org_cc_id") or "").strip()
                sub_company = str(emp_data.get("sub_company_name") or "").strip()

                matched_name = ""
                if worker_type == "OS":
                    if raw_org_cc_id and raw_org_cc_id in cc_by_id:
                        matched_name = cc_by_id[raw_org_cc_id]
                    elif raw_cc and raw_cc in cc_by_code:
                        matched_name = cc_by_code[raw_cc]
                else:
                    if raw_cc and raw_cc in cc_by_code:
                        matched_name = cc_by_code[raw_cc]

                if matched_name:
                    clean_name = matched_name
                elif sub_company and sub_company.lower() not in ("none", "null", "", "-"):
                    clean_name = sub_company
                elif raw_cc:
                    clean_name = raw_cc
                else:
                    clean_name = "UNASSIGNED"

                if clean_name not in grouped:
                    grouped[clean_name] = {
                        "cost_center_id": clean_name,
                        "cost_center_code": raw_cc,
                        "cost_center_name": clean_name,
                        "employees": [],
                    }

                grouped[clean_name]["employees"].append({
                    "department": clean_name,
                    "id": emp_id,
                    "name": str(emp_data.get("employee_name") or "UNKNOWN"),
                    "clock_in": min_in.strftime("%d-%b-%Y %H:%M"),
                })

            for cc in grouped.values():
                cc["employees"].sort(key=lambda x: x["id"])

            sorted_grouped = sorted(grouped.values(), key=lambda x: x["cost_center_name"])
            return {"data": sorted_grouped, "source": "database", "error": None, "date": target_date}

    except Exception as e:
        logger.error("DB Fetch Error: %s", str(e), exc_info=True)
        return {"data": [], "source": "database_error", "error": str(e), "date": target_date}


def add_manual_attendance(emp_id: str, name: str, dept: str, reason: str, officer: str) -> dict:
    clean_emp_id = emp_id.strip()
    clean_name = name.strip().upper()
    clean_dept = dept.strip().upper()
    clean_reason = reason.strip()

    insert_sql = text("""
        INSERT INTO `manifest_manual_attendance`
        (employee_id, employee_name, department, reason, input_by, created_at, expired_at)
        VALUES (:emp_id, :name, :dept, :reason, :officer, NOW(), DATE_ADD(NOW(), INTERVAL 8 HOUR))
    """)

    count_sql = text("""
        SELECT COUNT(*) AS total_count
        FROM `manifest_manual_attendance`
        WHERE employee_id = :emp_id
    """)

    try:
        with engine.begin() as conn:
            conn.execute(insert_sql, {
                "emp_id": clean_emp_id,
                "name": clean_name,
                "dept": clean_dept,
                "reason": clean_reason,
                "officer": officer,
            })
            total_times = conn.execute(count_sql, {"emp_id": clean_emp_id}).scalar() or 1

        logger.info(f"Manual entry: {clean_emp_id} - {clean_name} (Ke-{total_times}x) by {officer}")
        return {"success": True, "times_count": total_times}
    except Exception as e:
        logger.error(f"Gagal menambah manual attendance: {e}", exc_info=True)
        return {"success": False, "times_count": 0, "error": str(e)}