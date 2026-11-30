"""Genera tráfico realista contra la API para poblar métricas, logs y trazas en OpenObserve.

    python scripts/generar_trafico.py --url http://3.19.115.122 --minutos 5

Cada ciclo: health, login, listar usuarios, CRUD completo de un usuario temporal, consultas con
errores controlados (401, 404, 409, 400) y, ocasionalmente, el endpoint de demostración que lanza
una excepción (500). Solo usa la biblioteca estándar.
"""
import argparse
import json
import os
import random
import time
import urllib.error
import urllib.request
import uuid


def call(base, method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{base}{path}", method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            return res.status, json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except (urllib.error.URLError, TimeoutError):
        return 0, {}


def ciclo(base, email, password, prob_error):
    stats = {}

    def hit(*args, **kwargs):
        status, data = call(base, *args, **kwargs)
        stats[status] = stats.get(status, 0) + 1
        return status, data

    hit("GET", "/api/health")
    _, data = hit("POST", "/api/auth/login", {"email": email, "password": password})
    token = (data.get("data") or {}).get("token")
    if not token:
        return stats
    for _ in range(random.randint(1, 4)):
        hit("GET", "/api/users", token=token)
    hit("GET", "/api/auth/me", token=token)

    temp = f"trafico-{uuid.uuid4().hex[:8]}@test.com"
    _, created = hit("POST", "/api/users", {"name": "Usuario Tráfico", "email": temp, "password": "secreto123"},
                     token=token)
    uid = (created.get("data") or {}).get("id")
    if uid:
        hit("GET", f"/api/users/{uid}", token=token)
        hit("PUT", f"/api/users/{uid}", {"name": "Usuario Tráfico Editado"}, token=token)
        hit("DELETE", f"/api/users/{uid}", token=token)

    # Errores controlados (4xx)
    hit("GET", "/api/users")                                                      # 401 sin token
    hit("GET", "/api/users/999999", token=token)                                 # 404
    hit("POST", "/api/auth/login", {"email": email, "password": "incorrecta"})   # 401
    hit("POST", "/api/auth/register", {"name": "X", "email": "malo", "password": "1"})  # 400
    if random.random() < prob_error:
        hit("GET", "/api/demo/error")                                            # 500 (excepción)
    return stats


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--url", default=os.getenv("APP_URL", "http://localhost"))
    p.add_argument("--minutos", type=float, default=3)
    p.add_argument("--email", default=os.getenv("ADMIN_EMAIL", "admin@sa.com"))
    p.add_argument("--password", default=os.getenv("ADMIN_PASSWORD", "Admin123!"))
    p.add_argument("--prob-error", type=float, default=0.15, help="probabilidad de llamar /api/demo/error por ciclo")
    p.add_argument("--pausa", type=float, default=1.0, help="segundos entre ciclos")
    args = p.parse_args()

    fin = time.time() + args.minutos * 60
    total, ciclos = {}, 0
    while time.time() < fin:
        for status, n in ciclo(args.url.rstrip("/"), args.email, args.password, args.prob_error).items():
            total[status] = total.get(status, 0) + n
        ciclos += 1
        if ciclos % 20 == 0:
            print(f"{ciclos} ciclos | statusCode: {dict(sorted(total.items()))}", flush=True)
        time.sleep(args.pausa)
    print(f"Fin: {ciclos} ciclos | statusCode: {dict(sorted(total.items()))}")


if __name__ == "__main__":
    main()
