"""Crea (o recrea) en OpenObserve los dashboards y las alertas del proyecto.

    OPENOBSERVE_URL=http://<IP_EC2>:5080 OPENOBSERVE_USER=... OPENOBSERVE_PASSWORD=... \
        python scripts/openobserve_setup.py

Dashboards (RF-05 / RF-06 / criterio 3):
  1. SA - Vista general        pipeline + trazas + CPU/RAM/ancho de banda/temperatura en una sola pantalla
  2. SA - Infraestructura EC2  CPU, RAM, ancho de banda, temperatura y disco
  3. SA - Aplicación           latencia, peticiones/s, tasa de error y statusCode por endpoint, logs y excepciones
  4. SA - Pipeline CI/CD       ejecuciones, despliegues y pruebas fallidas

Nota: OpenObserve guarda los nombres de métricas en minúsculas (node_memory_memavailable_bytes).
Solo usa la biblioteca estándar.
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.request

URL = os.getenv("OPENOBSERVE_URL", "http://localhost:5080").rstrip("/")
ORG = os.getenv("OPENOBSERVE_ORG", "default")
USER = os.getenv("OPENOBSERVE_USER", "admin@sa.com")
PASSWORD = os.getenv("OPENOBSERVE_PASSWORD", "Complexpass#123")
AUTH = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()

NET = 'device!~"lo|veth.*|docker.*|br-.*"'
CPU = ('100 * (1 - sum(rate(node_cpu_seconds_total{mode="idle"}[2m])) '
       '/ sum(rate(node_cpu_seconds_total[2m])))')
RAM = "100 * (1 - node_memory_memavailable_bytes / node_memory_memtotal_bytes)"
DISK = ('100 * (1 - node_filesystem_avail_bytes{mountpoint="/"} '
        '/ node_filesystem_size_bytes{mountpoint="/"})')
RX = f"sum(rate(node_network_receive_bytes_total{{{NET}}}[2m]))"
TX = f"sum(rate(node_network_transmit_bytes_total{{{NET}}}[2m]))"
TEMP = "max(node_temperature_celsius)"
RPS = "sum by (http_method, http_route) (rate(app_requests[2m]))"
P95 = "histogram_quantile(0.95, sum by (le, http_route) (rate(app_request_duration_bucket[5m])))"
ERR = ("100 * sum by (http_route) (rate(app_errors[5m])) "
       "/ sum by (http_route) (rate(app_requests[5m]))")
BY_STATUS = "sum by (http_status_code) (rate(app_requests[2m]))"
RPS_TOTAL = "sum(rate(app_requests[2m]))"
RPS_METHOD = "sum by (http_method) (rate(app_requests[2m]))"
AVG_LAT = ("sum by (http_route) (rate(app_request_duration_sum[5m])) "
           "/ sum by (http_route) (rate(app_request_duration_count[5m]))")
CPU_MODE = 'avg by (mode) (rate(node_cpu_seconds_total{mode=~"user|system|iowait|steal|softirq"}[2m])) * 100'
MEM_USED = "node_memory_memtotal_bytes - node_memory_memavailable_bytes"
SWAP_USED = "node_memory_swaptotal_bytes - node_memory_swapfree_bytes"
DISK_R = "sum(rate(node_disk_read_bytes_total[2m]))"
DISK_W = "sum(rate(node_disk_written_bytes_total[2m]))"
NET_DEV_RX = f"sum by (device) (rate(node_network_receive_bytes_total{{{NET}}}[2m]))"
NET_DEV_TX = f"sum by (device) (rate(node_network_transmit_bytes_total{{{NET}}}[2m]))"
UPTIME_H = "(node_time_seconds - node_boot_time_seconds) / 3600"
TCP_EST = "node_netstat_tcp_currestab"


def request(method, path, body=None):
    req = urllib.request.Request(
        f"{URL}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": AUTH, "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            raw = res.read().decode()
            return res.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


# ----------------------------------------------------------------- paneles
class Layout:
    """Acomoda paneles en una rejilla de 48 columnas (la de OpenObserve)."""

    def __init__(self):
        self.x = self.y = self.row_h = 0
        self.i = 0

    def place(self, w, h):
        if self.x + w > 48:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        self.i += 1
        pos = {"x": self.x, "y": self.y, "w": w, "h": h, "i": self.i}
        self.x += w
        self.row_h = max(self.row_h, h)
        return pos


def _fields(stream, stream_type, x=(), y=()):
    def col(name, color=None):
        return {"label": name, "alias": name, "column": name, "color": color,
                "aggregationFunction": None, "isDerived": False}
    return {
        "stream": stream, "stream_type": stream_type,
        "x": [col(c) for c in x], "y": [col(c, "#5960b2") for c in y], "z": [], "breakdown": [],
        "filter": {"filterType": "group", "logicalOperator": "AND", "conditions": []},
    }


def promql(layout, title, queries, unit="default", typ="line", w=24, h=9, desc="", legend="", decimals=2):
    """queries: lista de (expr, leyenda) o una sola expr."""
    if isinstance(queries, str):
        queries = [(queries, legend)]
    return {
        "id": f"Panel_{layout.i + 1}", "type": typ, "title": title, "description": desc,
        "config": {"show_legends": True, "legends_position": "bottom", "unit": unit, "decimals": decimals,
                   "axis_border_show": False, "connect_nulls": True},
        "queryType": "promql",
        "queries": [{
            "query": expr, "vrlFunctionQuery": "", "customQuery": True,
            "fields": _fields(expr.split("(")[-1].split("{")[0].split("[")[0].strip() or "metrics", "metrics"),
            "config": {"promql_legend": lg, "layer_type": "scatter", "weight_fixed": 1, "limit": 0,
                       "min": 0, "max": 100, "time_shift": []},
        } for expr, lg in queries],
        "layout": layout.place(w, h),
        "htmlContent": "", "markdownContent": "", "customChartContent": "",
    }


def sql(layout, title, query, stream, stream_type="logs", columns=(), typ="table", x=(), y=(), w=24, h=9,
        desc="", decimals=None):
    if typ == "table":
        x, y = columns, ()
    elif typ == "metric":
        x, y = (), columns
    return {
        "id": f"Panel_{layout.i + 1}", "type": typ, "title": title, "description": desc,
        "config": {"show_legends": True, "legends_position": "bottom", "unit": "default",
                   "decimals": decimals if decimals is not None else (0 if typ in ("table", "metric") else 2),
                   "wrap_table_cells": True},
        "queryType": "sql",
        "queries": [{
            "query": query, "vrlFunctionQuery": "", "customQuery": True,
            "fields": _fields(stream, stream_type, x, y),
            "config": {"promql_legend": "", "layer_type": "scatter", "weight_fixed": 1, "limit": 0,
                       "min": 0, "max": 100, "time_shift": []},
        }],
        "layout": layout.place(w, h),
        "htmlContent": "", "markdownContent": "", "customChartContent": "",
    }


def dashboard(title, description, panels, period="30m"):
    return {
        "version": 5, "title": title, "description": description,
        "defaultDatetimeDuration": {"type": "relative", "relativeTimePeriod": period, "startTime": 0, "endTime": 0},
        "tabs": [{"tabId": "default", "name": "Default", "panels": panels}],
        "variables": {"list": [], "showDynamicFilters": False},
    }


# --------------------------------------------------------------- queries SQL
HTTP = "FROM \"default\" WHERE event = 'http_request'"
IS_ERR = "CASE WHEN http_status_code >= 400 THEN 1 ELSE 0 END"

# Aplicación (logs estructurados por petición)
Q_TOTAL_REQ = f"SELECT count(*) AS peticiones {HTTP}"
Q_ERR_PCT = f"SELECT round(100.0 * sum({IS_ERR}) / count(*), 2) AS pct_error {HTTP}"
Q_5XX = "SELECT count(*) AS errores_5xx FROM \"default\" WHERE event = 'http_request' AND http_status_code >= 500"
# Nota: OpenObserve rechaza round() sobre una única agregación (avg/max); se usa sum/count o sin round.
Q_AVG_MS = f"SELECT round(sum(duration_ms) / count(*), 2) AS promedio_ms {HTTP}"
Q_P95_MS = f"SELECT approx_percentile_cont(duration_ms, 0.95) AS p95_ms {HTTP}"
Q_ENDPOINTS = (
    "SELECT http_method, http_route, count(*) AS peticiones, round(avg(duration_ms), 2) AS promedio_ms, "
    "round(approx_percentile_cont(duration_ms, 0.95), 2) AS p95_ms, round(max(duration_ms), 2) AS max_ms, "
    f"sum({IS_ERR}) AS errores, round(100.0 * sum({IS_ERR}) / count(*), 2) AS pct_error "
    f"{HTTP} GROUP BY http_method, http_route ORDER BY peticiones DESC")
Q_ENDPOINTS_COLS = ("http_method", "http_route", "peticiones", "promedio_ms", "p95_ms", "max_ms", "errores",
                    "pct_error")
Q_REQ_TIME = (
    "SELECT histogram(_timestamp) AS tiempo, "
    "sum(CASE WHEN http_status_code < 400 THEN 1 ELSE 0 END) AS exito_2xx, "
    "sum(CASE WHEN http_status_code >= 400 AND http_status_code < 500 THEN 1 ELSE 0 END) AS cliente_4xx, "
    "sum(CASE WHEN http_status_code >= 500 THEN 1 ELSE 0 END) AS servidor_5xx "
    f"{HTTP} GROUP BY tiempo ORDER BY tiempo")
Q_LAT_TIME = (
    "SELECT histogram(_timestamp) AS tiempo, round(avg(duration_ms), 2) AS promedio_ms, "
    "round(approx_percentile_cont(duration_ms, 0.95), 2) AS p95_ms, round(max(duration_ms), 2) AS max_ms "
    f"{HTTP} GROUP BY tiempo ORDER BY tiempo")
Q_STATUS_LOGS = (f"SELECT CAST(http_status_code AS VARCHAR) AS status_code, count(*) AS peticiones {HTTP} "
                 "GROUP BY status_code ORDER BY status_code")
Q_SEVERITY_TIME = (
    "SELECT histogram(_timestamp) AS tiempo, "
    "sum(CASE WHEN severity = 'INFO' THEN 1 ELSE 0 END) AS info, "
    "sum(CASE WHEN severity = 'WARNING' OR severity = 'WARN' THEN 1 ELSE 0 END) AS warning, "
    "sum(CASE WHEN severity = 'ERROR' THEN 1 ELSE 0 END) AS error "
    "FROM \"default\" GROUP BY tiempo ORDER BY tiempo")
Q_BUSINESS = ("SELECT event AS evento, count(*) AS total FROM \"default\" WHERE event IN ('login_ok', "
              "'login_failed', 'user_registered', 'user_created', 'user_updated', 'user_deleted') "
              "GROUP BY event ORDER BY total DESC")
Q_EXCEPTIONS = ("SELECT _timestamp, severity, exception_type, body, trace_id FROM \"default\" "
                "WHERE event = 'unhandled_exception' ORDER BY _timestamp DESC LIMIT 50")
Q_ERROR_REQS = ("SELECT _timestamp, http_method, http_route, http_status_code, duration_ms, client_ip, trace_id "
                "FROM \"default\" WHERE event = 'http_request' AND http_status_code >= 400 "
                "ORDER BY _timestamp DESC LIMIT 100")
Q_REQUEST_LOGS = ("SELECT _timestamp, http_method, http_route, http_status_code, duration_ms, client_ip, trace_id "
                  f"{HTTP} ORDER BY _timestamp DESC LIMIT 100")
Q_REQUEST_COLS = ("_timestamp", "http_method", "http_route", "http_status_code", "duration_ms", "client_ip",
                  "trace_id")

# Trazas (duration en microsegundos)
Q_TRACES = ("SELECT _timestamp, operation_name, http_status_code, round(duration / 1000.0, 3) AS duracion_ms, "
            "trace_id, span_id, reference_parent_span_id AS span_padre FROM \"default\" "
            "ORDER BY _timestamp DESC LIMIT 200")
Q_TRACES_COLS = ("_timestamp", "operation_name", "http_status_code", "duracion_ms", "trace_id", "span_id",
                 "span_padre")
Q_SLOW = ("SELECT _timestamp, operation_name, http_status_code, round(duration / 1000.0, 2) AS duracion_ms, "
          "trace_id FROM \"default\" WHERE http_route IS NOT NULL ORDER BY duration DESC LIMIT 20")
Q_DB = ("SELECT db_operation, db_statement, count(*) AS ejecuciones, round(avg(duration) / 1000.0, 3) AS prom_ms, "
        "round(max(duration) / 1000.0, 3) AS max_ms FROM \"default\" WHERE db_system IS NOT NULL "
        "GROUP BY db_operation, db_statement ORDER BY ejecuciones DESC LIMIT 30")
Q_SPANS_OP = ("SELECT operation_name, count(*) AS spans, round(avg(duration) / 1000.0, 3) AS prom_ms "
              "FROM \"default\" GROUP BY operation_name ORDER BY spans DESC LIMIT 15")
Q_TRACE_COUNT = "SELECT count(DISTINCT trace_id) AS trazas FROM \"default\""
Q_DB_SPANS = "SELECT count(*) AS consultas_sql FROM \"default\" WHERE db_system IS NOT NULL"

# Pipeline CI/CD
Q_PIPELINE = ("SELECT _timestamp, event, status, commit_short, branch, actor, tests_passed, tests_failed, "
              "message FROM \"cicd_pipeline\" ORDER BY _timestamp DESC LIMIT 50")
Q_PIPELINE_COLS = ("_timestamp", "event", "status", "commit_short", "branch", "actor", "tests_passed",
                   "tests_failed", "message")
Q_RUNS = "SELECT count(*) AS ejecuciones FROM \"cicd_pipeline\" WHERE event = 'tests'"
Q_SUCCESS_PCT = ("SELECT round(100.0 * sum(CASE WHEN status = 'success' THEN 1 ELSE 0 END) / count(*), 1) "
                 "AS pct_exito FROM \"cicd_pipeline\" WHERE event = 'tests'")
Q_DEPLOY_OK = ("SELECT count(*) AS despliegues FROM \"cicd_pipeline\" "
               "WHERE event = 'deploy' AND status = 'success'")
Q_BLOCKED = "SELECT count(*) AS bloqueados FROM \"cicd_pipeline\" WHERE event = 'deploy_blocked'"
Q_PIPELINE_STATUS = ("SELECT status, count(*) AS ejecuciones FROM \"cicd_pipeline\" WHERE event = 'tests' "
                     "GROUP BY status")
Q_EVENTS = "SELECT event, count(*) AS total FROM \"cicd_pipeline\" GROUP BY event ORDER BY total DESC"
Q_TESTS_PER_RUN = ("SELECT concat(CAST(run_number AS VARCHAR), '-', commit_short) AS ejecucion, "
                   "tests_passed AS aprobadas, tests_failed AS fallidas FROM \"cicd_pipeline\" "
                   "WHERE event = 'tests' ORDER BY _timestamp")
Q_RUN_DETAIL = ("SELECT _timestamp, run_number, commit_short, commit_message, branch, actor, suite_backend, "
                "suite_e2e, status, tests_total, tests_passed, tests_failed, tests_duration_s, run_url "
                "FROM \"cicd_pipeline\" WHERE event = 'tests' ORDER BY _timestamp DESC LIMIT 50")
Q_RUN_DETAIL_COLS = ("_timestamp", "run_number", "commit_short", "commit_message", "branch", "actor",
                     "suite_backend", "suite_e2e", "status", "tests_total", "tests_passed", "tests_failed",
                     "tests_duration_s", "run_url")
Q_DEPLOYS = ("SELECT _timestamp, event, status, commit_short, actor, message, run_url FROM \"cicd_pipeline\" "
             "WHERE event IN ('deploy', 'deploy_blocked') ORDER BY _timestamp DESC LIMIT 50")
Q_FAILED_TESTS = ("SELECT _timestamp, commit_short, suite, test_name, test_message FROM \"cicd_tests\" "
                  "WHERE test_status = 'failed' ORDER BY _timestamp DESC LIMIT 50")
Q_SLOW_TESTS = ("SELECT test_name, round(avg(test_duration_s), 3) AS segundos FROM \"cicd_tests\" "
                "GROUP BY test_name ORDER BY segundos DESC LIMIT 15")
Q_TESTS_SUITE = ("SELECT suite, sum(CASE WHEN test_status = 'passed' THEN 1 ELSE 0 END) AS aprobadas, "
                 "sum(CASE WHEN test_status = 'failed' THEN 1 ELSE 0 END) AS fallidas FROM \"cicd_tests\" "
                 "GROUP BY suite")


def build_dashboards():
    dashboards = []
    temp_desc = "source=sensor si la instancia expone sensores; source=estimado (a partir del CPU) si no."

    # 1) Vista general: criterio de aceptación 3 en una sola pantalla
    lay = Layout()
    overview = "Pipeline CI/CD, trazas HTTP y recursos de la EC2 en una sola pantalla (criterio 3)"
    dashboards.append(dashboard("SA - Vista general", overview, [
        promql(lay, "CPU (%)", CPU, "percent", typ="gauge", w=8, h=7),
        promql(lay, "RAM (%)", RAM, "percent", typ="gauge", w=8, h=7),
        promql(lay, "Temperatura (°C)", TEMP, "celsius", typ="metric", decimals=1, w=8, h=7, desc=temp_desc),
        sql(lay, "Peticiones HTTP", Q_TOTAL_REQ, "default", typ="metric", columns=("peticiones",), w=8, h=7),
        sql(lay, "Tasa de error (%)", Q_ERR_PCT, "default", typ="metric", columns=("pct_error",), decimals=2, w=8, h=7),
        sql(lay, "Despliegues exitosos", Q_DEPLOY_OK, "cicd_pipeline", typ="metric", columns=("despliegues",),
            w=8, h=7),
        promql(lay, "Uso de CPU (%)", CPU, "percent", w=12, h=8, legend="CPU"),
        promql(lay, "Memoria RAM (%)", RAM, "percent", w=12, h=8, legend="RAM"),
        promql(lay, "Ancho de banda (bytes/s)", [(RX, "Entrada RX"), (TX, "Salida TX")], "bps", w=12, h=8),
        promql(lay, "Temperatura (°C)", [("node_temperature_celsius", "{source}")], "celsius", w=12, h=8),
        sql(lay, "Registros de ejecución del pipeline", Q_PIPELINE, "cicd_pipeline", columns=Q_PIPELINE_COLS,
            w=48, h=9),
        sql(lay, "Trazas de las peticiones HTTP (span HTTP y spans SQL hijos)", Q_TRACES, "default", "traces",
            columns=Q_TRACES_COLS, w=48, h=10),
    ], period="6h"))

    # 2) Infraestructura EC2 (RF-05)
    lay = Layout()
    dashboards.append(dashboard("SA - Infraestructura EC2", "Consumo de recursos de la instancia EC2 (node-exporter)", [
        promql(lay, "CPU (%)", CPU, "percent", typ="gauge", w=8, h=7),
        promql(lay, "RAM (%)", RAM, "percent", typ="gauge", w=8, h=7),
        promql(lay, "Disco usado (%)", DISK, "percent", typ="gauge", w=8, h=7),
        promql(lay, "Temperatura (°C)", TEMP, "celsius", typ="metric", decimals=1, w=8, h=7, desc=temp_desc),
        promql(lay, "Tiempo encendida (horas)", UPTIME_H, "default", typ="metric", w=8, h=7),
        promql(lay, "Conexiones TCP activas", TCP_EST, "default", typ="metric", w=8, h=7),
        promql(lay, "Uso de CPU total (%)", CPU, "percent", legend="CPU"),
        promql(lay, "CPU por modo (%)", CPU_MODE, "percent", typ="area-stacked", legend="{mode}",
               desc="user, system, iowait, steal y softirq"),
        promql(lay, "Carga del sistema (load average)", [("node_load1", "1 min"), ("node_load5", "5 min"),
                                                         ("node_load15", "15 min")], "default"),
        promql(lay, "Memoria RAM (bytes)", [(MEM_USED, "Usada"), ("node_memory_cached_bytes", "Caché"),
                                            ("node_memory_buffers_bytes", "Buffers"),
                                            ("node_memory_memfree_bytes", "Libre"),
                                            ("node_memory_memtotal_bytes", "Total")], "bytes"),
        promql(lay, "Ancho de banda total (bytes/s)", [(RX, "Entrada RX"), (TX, "Salida TX")], "bps"),
        promql(lay, "Ancho de banda por interfaz (bytes/s)", [(NET_DEV_RX, "RX {device}"),
                                                              (NET_DEV_TX, "TX {device}")], "bps"),
        promql(lay, "Temperatura (°C)", [("node_temperature_celsius", "{source}")], "celsius", desc=temp_desc),
        promql(lay, "Swap usado (bytes)", [(SWAP_USED, "Swap usado"), ("node_memory_swaptotal_bytes", "Total")],
               "bytes"),
        promql(lay, "Disco: lectura y escritura (bytes/s)", [(DISK_R, "Lectura"), (DISK_W, "Escritura")], "bps",
               w=48),
    ]))

    # 3) Aplicación (RF-04): métricas, logs y trazas por endpoint
    lay = Layout()
    dashboards.append(dashboard("SA - Aplicación", "Métricas, logs y trazas de los endpoints (OpenTelemetry/OTLP)", [
        sql(lay, "Peticiones", Q_TOTAL_REQ, "default", typ="metric", columns=("peticiones",), w=8, h=6),
        sql(lay, "Tasa de error (%)", Q_ERR_PCT, "default", typ="metric", columns=("pct_error",), decimals=2, w=8, h=6),
        sql(lay, "Errores 5xx", Q_5XX, "default", typ="metric", columns=("errores_5xx",), w=8, h=6),
        sql(lay, "Latencia promedio (ms)", Q_AVG_MS, "default", typ="metric", columns=("promedio_ms",),
            decimals=2, w=8, h=6),
        sql(lay, "Latencia p95 (ms)", Q_P95_MS, "default", typ="metric", columns=("p95_ms",), decimals=2, w=8, h=6),
        sql(lay, "Trazas registradas", Q_TRACE_COUNT, "default", "traces", typ="metric", columns=("trazas",),
            w=8, h=6),
        sql(lay, "Resumen por endpoint (peticiones, latencia promedio/p95/máx, errores)", Q_ENDPOINTS, "default",
            columns=Q_ENDPOINTS_COLS, w=48, h=9),
        promql(lay, "Peticiones por segundo por endpoint", RPS, "default", legend="{http_method} {http_route}"),
        promql(lay, "Peticiones por segundo por método", [(RPS_METHOD, "{http_method}"), (RPS_TOTAL, "Total")],
               "default"),
        promql(lay, "Latencia p95 por endpoint (ms)", P95, "milliseconds", legend="{http_route}"),
        promql(lay, "Latencia promedio por endpoint (ms)", AVG_LAT, "milliseconds", legend="{http_route}"),
        promql(lay, "Tasa de error HTTP por endpoint (%)", ERR, "percent", legend="{http_route}"),
        promql(lay, "Peticiones por statusCode (por segundo)", BY_STATUS, "default", typ="bar",
               legend="{http_status_code}"),
        sql(lay, "Peticiones en el tiempo por tipo de respuesta", Q_REQ_TIME, "default", typ="line",
            x=("tiempo",), y=("exito_2xx", "cliente_4xx", "servidor_5xx")),
        sql(lay, "Tiempo de respuesta en el tiempo (ms)", Q_LAT_TIME, "default", typ="line",
            x=("tiempo",), y=("promedio_ms", "p95_ms", "max_ms")),
        sql(lay, "Total por statusCode", Q_STATUS_LOGS, "default", typ="bar", x=("status_code",),
            y=("peticiones",), w=16),
        sql(lay, "Logs por nivel en el tiempo", Q_SEVERITY_TIME, "default", typ="bar", x=("tiempo",),
            y=("info", "warning", "error"), w=16),
        sql(lay, "Eventos de negocio (login, registro, CRUD)", Q_BUSINESS, "default", typ="pie", x=("evento",),
            y=("total",), w=16),
        sql(lay, "Excepciones del sistema", Q_EXCEPTIONS, "default",
            columns=("_timestamp", "severity", "exception_type", "body", "trace_id"), w=48, h=8),
        sql(lay, "Peticiones con error (4xx / 5xx)", Q_ERROR_REQS, "default", columns=Q_REQUEST_COLS, w=48, h=9),
        sql(lay, "Últimas peticiones (endpoint, statusCode, tiempo de respuesta, timestamp)", Q_REQUEST_LOGS,
            "default", columns=Q_REQUEST_COLS, w=48, h=10),
        sql(lay, "Consultas SQL a PostgreSQL (desde las trazas)", Q_DB, "default", "traces",
            columns=("db_operation", "db_statement", "ejecuciones", "prom_ms", "max_ms"), w=48, h=9),
        sql(lay, "Spans por operación", Q_SPANS_OP, "default", "traces", typ="h-bar", x=("operation_name",),
            y=("spans",), w=24, h=9),
        sql(lay, "Peticiones más lentas (trazas)", Q_SLOW, "default", "traces",
            columns=("_timestamp", "operation_name", "http_status_code", "duracion_ms", "trace_id"), w=24, h=9),
        sql(lay, "Trazas (span por petición y por consulta SQL)", Q_TRACES, "default", "traces",
            columns=Q_TRACES_COLS, w=48, h=10),
    ]))

    # 4) Pipeline CI/CD (RF-03)
    lay = Layout()
    dashboards.append(dashboard("SA - Pipeline CI/CD", "Resultados de GitHub Actions enviados por API HTTP/JSON", [
        sql(lay, "Ejecuciones de pruebas", Q_RUNS, "cicd_pipeline", typ="metric", columns=("ejecuciones",),
            w=12, h=6),
        sql(lay, "Éxito de las pruebas (%)", Q_SUCCESS_PCT, "cicd_pipeline", typ="metric",
            columns=("pct_exito",), decimals=2, w=12, h=6),
        sql(lay, "Despliegues exitosos en EC2", Q_DEPLOY_OK, "cicd_pipeline", typ="metric",
            columns=("despliegues",), w=12, h=6),
        sql(lay, "Despliegues bloqueados", Q_BLOCKED, "cicd_pipeline", typ="metric", columns=("bloqueados",),
            w=12, h=6),
        sql(lay, "Resultado de las pruebas", Q_PIPELINE_STATUS, "cicd_pipeline", typ="pie",
            x=("status",), y=("ejecuciones",), w=16),
        sql(lay, "Eventos del pipeline", Q_EVENTS, "cicd_pipeline", typ="bar", x=("event",), y=("total",), w=16),
        sql(lay, "Pruebas por suite", Q_TESTS_SUITE, "cicd_tests", typ="bar", x=("suite",),
            y=("aprobadas", "fallidas"), w=16),
        sql(lay, "Pruebas aprobadas y fallidas por ejecución", Q_TESTS_PER_RUN, "cicd_pipeline", typ="bar",
            x=("ejecucion",), y=("aprobadas", "fallidas"), w=48),
        sql(lay, "Ejecuciones (commit, rama, usuario, resultado por suite)", Q_RUN_DETAIL, "cicd_pipeline",
            columns=Q_RUN_DETAIL_COLS, w=48, h=10),
        sql(lay, "Despliegues en EC2 (exitosos y bloqueados)", Q_DEPLOYS, "cicd_pipeline",
            columns=("_timestamp", "event", "status", "commit_short", "actor", "message", "run_url"), w=48),
        sql(lay, "Pruebas fallidas", Q_FAILED_TESTS, "cicd_tests",
            columns=("_timestamp", "commit_short", "suite", "test_name", "test_message"), w=48),
        sql(lay, "Pruebas más lentas (segundos)", Q_SLOW_TESTS, "cicd_tests", typ="h-bar", x=("test_name",),
            y=("segundos",), w=48, h=10),
    ], period="7d"))
    return dashboards


def setup_dashboards():
    status, existing = request("GET", f"/api/{ORG}/dashboards")
    if status != 200:
        sys.exit(f"No se pudo consultar OpenObserve ({status}): {existing}")
    by_title = {}
    for item in existing.get("dashboards", []):
        data = item.get("v5") or item.get("v4") or item.get("v3") or {}
        if data.get("title"):
            by_title[data["title"]] = data.get("dashboardId")
    for dash in build_dashboards():
        old = by_title.get(dash["title"])
        if old:
            request("DELETE", f"/api/{ORG}/dashboards/{old}?folder=default")
        status, res = request("POST", f"/api/{ORG}/dashboards?folder=default", dash)
        ok = status == 200
        print(f"[dashboard] {'OK ' if ok else 'ERR'} {dash['title']}" + ("" if ok else f" -> {status} {res}"))


# ------------------------------------------------------------------ alertas
# Destino: webhook HTTP. Por defecto apunta a NGINX dentro de la red de Docker (siempre responde 200),
# así las alertas quedan registradas como enviadas. Para recibirlas en Slack/Discord/etc. definir
# ALERT_WEBHOOK_URL con la URL del webhook antes de correr este script.
WEBHOOK_URL = os.getenv("ALERT_WEBHOOK_URL", "http://nginx/nginx-health")
TEMPLATE = "sa_template"
DESTINATION = "sa_webhook"
TEMPLATE_BODY = json.dumps({
    "text": "Alerta {alert_name} | stream {stream_name} | {alert_type} | filas {alert_count} | "
            "inicio {alert_start_time} | fin {alert_end_time}",
}, ensure_ascii=False)


def _alert(name, description, stream_type, stream_name, *, sql_query=None, promql_expr=None, op=">=",
           value=None, period=5, frequency=1, silence=10):
    if promql_expr:
        condition = {"type": "promql", "sql": None, "promql": promql_expr,
                     "promql_condition": {"column": "value", "operator": op, "value": value}}
    else:
        condition = {"type": "sql", "sql": sql_query, "promql": None, "promql_condition": None}
    condition.update({"conditions": None, "aggregation": None, "vrl_function": None, "multi_time_range": []})
    return {
        "name": name, "description": description, "enabled": True, "is_real_time": False,
        "stream_type": stream_type, "stream_name": stream_name,
        "query_condition": condition,
        # Se dispara si la consulta devuelve >= 1 fila/serie en la ventana de "period" minutos
        "trigger_condition": {"period": period, "operator": ">=", "threshold": 1, "frequency": frequency,
                              "frequency_type": "minutes", "silence": silence, "cron": "", "timezone": "UTC"},
        "destinations": [DESTINATION], "context_attributes": {}, "row_template": "", "tz_offset": 0,
    }


ALERTS = [
    _alert("sa_pipeline_fallido", "Una ejecución del pipeline terminó con pruebas fallidas o despliegue bloqueado",
           "logs", "cicd_pipeline",
           sql_query="SELECT _timestamp, event, commit_short, branch, actor FROM \"cicd_pipeline\" "
                     "WHERE status = 'failure'", period=5),
    _alert("sa_errores_5xx", "3 o más respuestas 5xx / excepciones de la API en 5 minutos",
           "logs", "default",
           sql_query="SELECT count(*) AS errores FROM \"default\" WHERE severity = 'ERROR' "
                     "HAVING count(*) >= 3", period=5),
    _alert("sa_cpu_alta", "CPU de la EC2 por encima de 80 %", "metrics", "node_cpu_seconds_total",
           promql_expr=CPU, op=">=", value=80, period=5),
    _alert("sa_ram_alta", "Memoria RAM de la EC2 por encima de 85 %", "metrics", "node_memory_memtotal_bytes",
           promql_expr=RAM, op=">=", value=85, period=5),
    _alert("sa_temperatura_alta", "Temperatura de la EC2 por encima de 70 °C", "metrics", "node_temperature_celsius",
           promql_expr=TEMP, op=">=", value=70, period=5),
    _alert("sa_latencia_alta", "Latencia p95 de algún endpoint por encima de 1000 ms", "metrics",
           "app_request_duration_bucket", promql_expr=P95, op=">=", value=1000, period=5),
]


def setup_alerts():
    status, res = request("POST", f"/api/{ORG}/alerts/templates",
                          {"name": TEMPLATE, "body": TEMPLATE_BODY, "type": "http"})
    if status != 200:  # ya existe: se actualiza
        request("PUT", f"/api/{ORG}/alerts/templates/{TEMPLATE}",
                {"name": TEMPLATE, "body": TEMPLATE_BODY, "type": "http"})
    destination = {"name": DESTINATION, "url": WEBHOOK_URL, "method": "post", "template": TEMPLATE,
                   "headers": {}, "skip_tls_verify": False, "type": "http"}
    status, res = request("POST", f"/api/{ORG}/alerts/destinations", destination)
    if status != 200:
        request("PUT", f"/api/{ORG}/alerts/destinations/{DESTINATION}", destination)
    print(f"[alertas] destino webhook -> {WEBHOOK_URL}")

    status, existing = request("GET", f"/api/v2/{ORG}/alerts")
    current = {a["name"]: a["alert_id"] for a in (existing.get("list", []) if status == 200 else [])}
    for alert in ALERTS:
        if alert["name"] in current:
            request("DELETE", f"/api/v2/{ORG}/alerts/{current[alert['name']]}")
        status, res = request("POST", f"/api/v2/{ORG}/alerts?folder=default", alert)
        ok = status == 200
        print(f"[alerta]    {'OK ' if ok else 'ERR'} {alert['name']}" + ("" if ok else f" -> {status} {res}"))


if __name__ == "__main__":
    setup_dashboards()
    setup_alerts()
