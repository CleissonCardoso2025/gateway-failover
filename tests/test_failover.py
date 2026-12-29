#!/usr/bin/env python3
"""
Suíte de testes end-to-end reais do Gateway Failover contra o HAProxy real.

Valida TODOS os 9 cenários obrigatórios especificados no projeto:
  1. Os dois provedores disponíveis (tráfego exclusivamente no principal)
  2. Principal indisponível (falha HTTP L7 com porta TCP aberta + queda TCP)
  3. Secundário assumindo automaticamente
  4. Principal recuperando (validando histerese: 1 sucesso não oscila; 2 sucessos recuperam)
  5. Retorno automático ao principal (failback imediato sem queda)
  6. Preservação de métodos HTTP: GET, POST, PUT, DELETE (com corpos)
  7. Preservação de query parameters, paths, cabeçalhos customizados e Authorization
     da API destino, garantindo remoção de X-Gateway-API-Key e ausência de vazamento nos logs
  8. Autenticação do gateway (sem chave, chave errada, cabeçalho duplicado, fail-closed
     com GATEWAY_API_KEY vazia e chave válida)
  9. Comportamento diante de timeout (504 JSON sem duplicar POST + failover por timeout
     no health check)
  + Bônus: health check customizado (endpoint != / e status != 200), ambos indisponíveis (503)
    e endpoints internos de liveness/readiness (127.0.0.1:8404).

Uso (em Linux/WSL com `haproxy` e `python3` instalados):
    python3 tests/test_failover.py
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
HAPROXY_CFG = REPO_ROOT / "haproxy" / "haproxy.cfg"


def get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class MockOriginState:
    def __init__(self, name: str, health_path: str = "/api/health", health_status: int = 200):
        self.name = name
        self.health_path = health_path
        self.health_status = health_status
        self.health_delay = 0.0
        self.request_delay = 0.0
        self.health_checks: list[dict[str, Any]] = []
        self.api_requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def reset_counters(self) -> None:
        with self.lock:
            self.health_checks.clear()
            self.api_requests.clear()


class MockOriginServer:
    """Servidor HTTP mock controlável para simular provedor principal ou secundário."""

    def __init__(self, name: str, port: int, health_path: str = "/api/health", health_status: int = 200):
        self.name = name
        self.port = port
        self.state = MockOriginState(name=name, health_path=health_path, health_status=health_status)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._server is not None:
            return

        state = self.state

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass  # silencia stderr do mock server

            def _handle_all(self) -> None:
                path_only = self.path.split("?", 1)[0]
                if path_only == state.health_path:
                    delay = state.health_delay
                    status = state.health_status
                    with state.lock:
                        state.health_checks.append(
                            {
                                "ts": time.time(),
                                "method": self.command,
                                "path": self.path,
                                "host": self.headers.get("Host"),
                                "returned_status": status,
                            }
                        )
                    if delay > 0:
                        time.sleep(delay)
                    body = b"" if status == 204 else json.dumps({"ok": status < 400, "provider": state.name}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if body:
                        self.wfile.write(body)
                    return

                content_length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(content_length) if content_length > 0 else b""
                headers_dict = {k.lower(): v for k, v in self.headers.items()}

                record = {
                    "ts": time.time(),
                    "provider": state.name,
                    "method": self.command,
                    "path": self.path,
                    "headers": headers_dict,
                    "body": raw_body.decode("utf-8", errors="replace"),
                }
                with state.lock:
                    state.api_requests.append(record)

                if state.request_delay > 0:
                    time.sleep(state.request_delay)

                resp_bytes = json.dumps(record).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Origin-Provider", state.name)
                self.send_header("Content-Length", str(len(resp_bytes)))
                self.end_headers()
                self.wfile.write(resp_bytes)

            do_GET = _handle_all
            do_POST = _handle_all
            do_PUT = _handle_all
            do_DELETE = _handle_all
            do_PATCH = _handle_all

        class ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = ReusableThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
            self._thread = None


class HAProxyRunner:
    """Inicia uma instância real do HAProxy com o haproxy.cfg do repositório."""

    def __init__(self, env_overrides: dict[str, str]):
        self.env = os.environ.copy()
        self.env.update(env_overrides)
        self.proc: subprocess.Popen[str] | None = None
        self.logs: list[str] = []
        self._log_lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None

    def validate_config(self) -> None:
        res = subprocess.run(
            ["haproxy", "-c", "-f", str(HAPROXY_CFG)],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise AssertionError(f"haproxy -c falhou:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")

    def start(self) -> None:
        self.validate_config()
        self.proc = subprocess.Popen(
            ["haproxy", "-W", "-db", "-f", str(HAPROXY_CFG)],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        self._reader_thread = threading.Thread(target=self._read_logs, daemon=True)
        self._reader_thread.start()

        # Aguarda porta do gateway ficar pronta
        port = int(self.env["HAPROXY_PORT"])
        deadline = time.time() + 10
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"HAProxy encerrou prematuramente:\n{self.get_logs()}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        raise AssertionError(f"HAProxy não abriu porta {port} a tempo:\n{self.get_logs()}")

    def _read_logs(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for line in self.proc.stdout:
            with self._log_lock:
                self.logs.append(line.rstrip("\n"))

    def get_logs(self) -> str:
        with self._log_lock:
            return "\n".join(self.logs)

    def get_logs_since(self, start_index: int = 0) -> str:
        with self._log_lock:
            return "\n".join(self.logs[start_index:])

    def wait_for_log(self, substring: str, timeout: float = 20.0, start_index: int = 0) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._log_lock:
                for line in self.logs[start_index:]:
                    if substring in line:
                        return line
            time.sleep(0.15)
        raise AssertionError(
            f"Timeout ({timeout}s) aguardando log contendo {substring!r}.\n"
            f"Logs recentes:\n" + "\n".join(self.logs[-30:])
        )

    def log_count(self) -> int:
        with self._log_lock:
            return len(self.logs)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def http_request(
    port: int,
    method: str,
    path: str,
    headers: list[tuple[str, str]] | dict[str, str] | None = None,
    body: str | bytes | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.putrequest(method, path)
        body_bytes = body.encode("utf-8") if isinstance(body, str) else (body or b"")
        has_cl = False
        if isinstance(headers, dict):
            header_items = list(headers.items())
        else:
            header_items = list(headers or [])
        for k, v in header_items:
            if k.lower() == "content-length":
                has_cl = True
            conn.putheader(k, v)
        if body_bytes and not has_cl:
            conn.putheader("Content-Length", str(len(body_bytes)))
        conn.endheaders(body_bytes if body_bytes else None)
        resp = conn.getresponse()
        resp_body = resp.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


def run_all_tests() -> None:
    print("=" * 78)
    print("GATEWAY FAILOVER - BATERIA DE TESTES OBRIGATÓRIOS (HAPROXY REAL)")
    print("=" * 78)

    primary_port = get_free_port()
    backup_port = get_free_port()
    gateway_port = get_free_port()
    api_key = "chave-super-secreta-polclinica-987654321"
    client_auth = "Bearer token-privado-api-cliente-xyz"
    health_path = "/api/v1/health-status"

    primary = MockOriginServer("primary", primary_port, health_path=health_path, health_status=204)
    backup = MockOriginServer("backup", backup_port, health_path=health_path, health_status=204)
    primary.start()
    backup.start()

    base_env = {
        "PRIMARY_SERVER": f"127.0.0.1:{primary_port}",
        "BACKUP_SERVER": f"127.0.0.1:{backup_port}",
        # Usa exatamente os parâmetros do projeto: 3s, fall 3, rise 2
        "HEALTH_CHECK_INTERVAL": "3s",
        "FAIL_THRESHOLD": "3",
        "RECOVERY_THRESHOLD": "2",
        # Endpoint e status customizados (NÃO presume GET / -> 200)
        "HEALTH_CHECK_METHOD": "GET",
        "HEALTH_CHECK_PATH": health_path,
        "HEALTH_CHECK_EXPECT_STATUS": "^(200|204)$",
        "HEALTH_CHECK_HOST": "api.polclinicacuidar.internal",
        "HEALTH_CHECK_TIMEOUT": "1s",
        "GATEWAY_API_KEY": api_key,
        "HAPROXY_PORT": str(gateway_port),
        "TIMEOUT_CONNECT": "2s",
        "TIMEOUT_CLIENT": "10s",
        "TIMEOUT_SERVER": "2s",
        "TIMEOUT_HTTP_REQUEST": "5s",
        "TIMEOUT_HTTP_KEEP_ALIVE": "5s",
        "TIMEOUT_QUEUE": "5s",
    }

    haproxy = HAProxyRunner(base_env)
    results: list[tuple[str, str]] = []

    try:
        haproxy.start()
        # Aguarda primeiro ciclo de health check para validar endpoint customizado
        time.sleep(1.5)

        # ------------------------------------------------------------------
        # TESTE 1: Os dois provedores disponíveis -> prioridade do principal
        # ------------------------------------------------------------------
        print("\n[TESTE 1] Os dois provedores disponíveis...")
        primary.state.reset_counters()
        backup.state.reset_counters()
        for i in range(5):
            status, hdrs, body = http_request(
                gateway_port,
                "GET",
                f"/v1/ping/{i}",
                headers={"X-Gateway-API-Key": api_key},
            )
            assert status == 200, f"Esperado 200, recebido {status}: {body}"
            data = json.loads(body)
            assert data["provider"] == "primary", f"Esperado primary, recebido {data['provider']}"
            assert hdrs.get("x-origin-provider") == "primary"

        assert len(primary.state.api_requests) == 5
        assert len(backup.state.api_requests) == 0
        # Confirma saúde interna em 127.0.0.1:8404
        hz_status, _, hz_body = http_request(8404, "GET", "/healthz")
        rz_status, _, rz_body = http_request(8404, "GET", "/readyz")
        assert hz_status == 200 and '"alive"' in hz_body
        assert rz_status == 200 and '"ready"' in rz_body
        print("  OK: 5/5 requisições atendidas pelo principal; secundário em standby; /healthz e /readyz OK.")
        results.append(("1. Dois provedores disponíveis", "PASSOU"))

        # ------------------------------------------------------------------
        # TESTE 6 & 7: Preservação de GET/POST/PUT/DELETE, query params e headers
        # ------------------------------------------------------------------
        print("\n[TESTE 6 e 7] Preservação de métodos (GET, POST, PUT, DELETE), parâmetros e cabeçalhos...")
        test_cases = [
            ("GET", "/v1/pacientes?ativo=true&pagina=2&segredo_url=nao_logar_123", None),
            ("POST", "/v1/agendamentos?origem=n8n", json.dumps({"paciente": "Maria", "valor": 150})),
            ("PUT", "/v1/agendamentos/99?sync=1", json.dumps({"status": "confirmado"})),
            ("DELETE", "/v1/agendamentos/99?motivo=cancelado", None),
        ]
        for method, path, payload in test_cases:
            req_headers = {
                "X-Gateway-API-Key": api_key,
                "Authorization": client_auth,
                "X-Custom-Header": "valor-customizado-n8n",
                "X-Correlation-Id": f"corr-{method.lower()}-001",
                "Content-Type": "application/json",
            }
            status, _, body = http_request(gateway_port, method, path, headers=req_headers, body=payload)
            assert status == 200, f"{method} falhou com {status}: {body}"
            echoed = json.loads(body)
            assert echoed["method"] == method, f"Método alterado: {echoed['method']} != {method}"
            assert echoed["path"] == path, f"Path/query alterado: {echoed['path']} != {path}"
            assert echoed["body"] == (payload or ""), f"Body alterado: {echoed['body']!r}"
            assert echoed["headers"].get("authorization") == client_auth, "Authorization do cliente não preservado!"
            assert echoed["headers"].get("x-custom-header") == "valor-customizado-n8n"
            assert echoed["headers"].get("x-correlation-id") == f"corr-{method.lower()}-001"
            assert "x-gateway-api-key" not in echoed["headers"], "SEGURANÇA: X-Gateway-API-Key vazou para a API destino!"

        print("  OK: GET, POST, PUT, DELETE, bodies, query strings, Authorization e headers preservados; X-Gateway-API-Key removido antes do upstream.")
        results.append(("6. Preservação de GET, POST, PUT e DELETE", "PASSOU"))
        results.append(("7. Preservação de parâmetros e cabeçalhos", "PASSOU"))

        # ------------------------------------------------------------------
        # TESTE 8: Autenticação do gateway (sem chave, errada, duplicada, válida)
        # ------------------------------------------------------------------
        print("\n[TESTE 8] Autenticação do gateway (sem chave, inválida, duplicada, válida)...")
        before_count = len(primary.state.api_requests)

        # 8a. Sem cabeçalho
        st, _, b = http_request(gateway_port, "GET", "/v1/protegido")
        assert st == 401 and "unauthorized" in b, f"Sem chave deveria retornar 401, veio {st}: {b}"

        # 8b. Chave errada
        st, _, b = http_request(gateway_port, "GET", "/v1/protegido", headers={"X-Gateway-API-Key": "chave-errada"})
        assert st == 401 and "unauthorized" in b, f"Chave errada deveria retornar 401, veio {st}: {b}"

        # 8c. Cabeçalho duplicado (header smuggling)
        st, _, b = http_request(
            gateway_port,
            "GET",
            "/v1/protegido",
            headers=[("X-Gateway-API-Key", "errada"), ("X-Gateway-API-Key", api_key)],
        )
        assert st == 401, f"Cabeçalho duplicado deveria retornar 401, veio {st}: {b}"

        # Nenhuma dessas requisições bloqueadas pode ter chegado à API de origem
        assert len(primary.state.api_requests) == before_count, "Requisição não autenticada chegou ao backend!"

        # 8d. Chave válida
        st, _, b = http_request(gateway_port, "GET", "/v1/protegido", headers={"X-Gateway-API-Key": api_key})
        assert st == 200, f"Chave válida deveria retornar 200, veio {st}: {b}"
        print("  OK: Requisições sem chave, com chave errada ou cabeçalho duplicado bloqueadas com 401; chave válida autorizada.")

        # ------------------------------------------------------------------
        # TESTE 2 e 3: Principal indisponível (Camada 7 HTTP 503 com porta TCP aberta!)
        #              e secundário assumindo automaticamente após 3 falhas (fall=3)
        # ------------------------------------------------------------------
        print("\n[TESTE 2 e 3] Principal falhando em Camada 7 (porta TCP aberta, mas health check retorna 503)...")
        mark = haproxy.log_count()
        primary.state.reset_counters()
        primary.state.health_status = 503  # Porta TCP continua ABERTA, mas API retorna 503!

        # Confirma que 1 falha isolada NÃO derruba imediatamente (evita oscilação)
        haproxy.wait_for_log("Health check for server api_backend/primary failed", timeout=6.0, start_index=mark)
        st, _, b = http_request(gateway_port, "GET", "/v1/check-anti-flap", headers={"X-Gateway-API-Key": api_key})
        assert st == 200 and json.loads(b)["provider"] == "primary", "Oscilação indevida após apenas 1 falha!"

        # Aguarda 3 falhas consecutivas (~9s) -> primary DOWN -> Running on backup
        down_line = haproxy.wait_for_log("Server api_backend/primary is DOWN", timeout=15.0, start_index=mark)
        assert "Running on backup" in down_line, f"Esperado 'Running on backup' no log: {down_line}"
        recent_logs = haproxy.get_logs_since(mark)
        assert "Layer7 wrong status" in recent_logs and "503" in recent_logs, f"Esperado diagnóstico L7 503 nos logs:\n{recent_logs}"
        print(f"  Log failover: {down_line}")

        # Verifica que agora as requisições vão automaticamente para o BACKUP
        backup.state.reset_counters()
        for i in range(4):
            st, hdrs, b = http_request(
                gateway_port,
                "POST",
                f"/v1/durante-queda/{i}",
                headers={"X-Gateway-API-Key": api_key},
                body=json.dumps({"tentativa": i}),
            )
            assert st == 200, f"Backup falhou com {st}: {b}"
            data = json.loads(b)
            assert data["provider"] == "backup", f"Esperado backup, recebido {data['provider']}"
            assert hdrs.get("x-origin-provider") == "backup"

        assert len(backup.state.api_requests) == 4
        print("  OK: Após 3 falhas HTTP consecutivas (fall=3), principal foi marcado DOWN e secundário assumiu 4/4 requisições.")
        results.append(("2. Principal indisponível (HTTP L7 + queda)", "PASSOU"))
        results.append(("3. Secundário assumindo automaticamente", "PASSOU"))

        # ------------------------------------------------------------------
        # TESTE 4 e 5: Principal recuperando (rise=2) e retorno automático ao principal
        # ------------------------------------------------------------------
        print("\n[TESTE 4 e 5] Principal recuperando (rise=2) e retorno automático ao principal...")
        mark = haproxy.log_count()
        primary.state.health_status = 200  # 200 também casa com ^(200|204)$

        # Aguarda 1º sucesso (status 1/2 DOWN -> ainda NÃO deve voltar ao principal!)
        first_ok = haproxy.wait_for_log("Health check for server api_backend/primary succeeded", timeout=8.0, start_index=mark)
        print(f"  1º sucesso detectado: {first_ok}")
        st, _, b = http_request(gateway_port, "GET", "/v1/durante-recuperacao", headers={"X-Gateway-API-Key": api_key})
        assert st == 200 and json.loads(b)["provider"] == "backup", "Voltou ao principal cedo demais (antes de rise=2)!"

        # Aguarda 2º sucesso consecutivo -> Server api_backend/primary is UP
        up_line = haproxy.wait_for_log("Server api_backend/primary is UP", timeout=10.0, start_index=mark)
        print(f"  Log recuperação: {up_line}")

        # Verifica retorno automático ao PRINCIPAL
        primary.state.reset_counters()
        backup.state.reset_counters()
        for i in range(4):
            st, _, b = http_request(
                gateway_port,
                "GET",
                f"/v1/apos-recuperacao/{i}",
                headers={"X-Gateway-API-Key": api_key},
            )
            assert st == 200, f"Falhou após recuperação: {st}: {b}"
            assert json.loads(b)["provider"] == "primary", f"Não retornou ao principal! Veio: {b}"

        assert len(primary.state.api_requests) == 4
        assert len(backup.state.api_requests) == 0
        print("  OK: Histerese rise=2 respeitada; retorno automático ao principal confirmado (4/4 requisições).")
        results.append(("4. Principal recuperando (rise=2)", "PASSOU"))
        results.append(("5. Retorno automático ao principal", "PASSOU"))

        # ------------------------------------------------------------------
        # TESTE EXTRA DE QUEDA TCP BRUSCA (conexão recusada -> fall=3 -> backup)
        # ------------------------------------------------------------------
        print("\n[TESTE EXTRA] Queda TCP brusca do principal (Connection Refused)...")
        mark = haproxy.log_count()
        primary.stop()
        down_tcp = haproxy.wait_for_log("Server api_backend/primary is DOWN", timeout=15.0, start_index=mark)
        recent_tcp_logs = haproxy.get_logs_since(mark)
        assert "Layer4 connection problem" in recent_tcp_logs or "Connection refused" in recent_tcp_logs, (
            f"Esperado erro de conexão Layer4 nos logs:\n{recent_tcp_logs}"
        )
        st, _, b = http_request(gateway_port, "GET", "/v1/queda-tcp-failover", headers={"X-Gateway-API-Key": api_key})
        assert st == 200 and json.loads(b)["provider"] == "backup", f"Backup não assumiu após queda TCP: {st} {b}"
        print(f"  OK: Queda TCP detectada (Layer4 Connection refused), principal DOWN e backup assumiu: {down_tcp}")

        # Ambos fora do ar -> deve retornar 503 JSON limpo e /readyz = 503
        backup.stop()
        haproxy.wait_for_log("Server api_backend/backup is DOWN", timeout=15.0, start_index=mark)
        st, hdrs, b = http_request(gateway_port, "GET", "/v1/ambos-fora", headers={"X-Gateway-API-Key": api_key})
        assert st == 503 and "service_unavailable" in b, f"Esperado 503 JSON, veio {st}: {b}"
        rz_st, _, rz_b = http_request(8404, "GET", "/readyz")
        assert rz_st == 503 and '"degraded"' in rz_b
        print("  OK: Com ambos os provedores fora, gateway retorna 503 JSON e /readyz sinaliza degraded.")

        # Restaura ambos para o teste de timeout
        mark = haproxy.log_count()
        primary.start()
        backup.start()
        haproxy.wait_for_log("Server api_backend/primary is UP", timeout=15.0, start_index=mark)
        haproxy.wait_for_log("Server api_backend/backup is UP", timeout=15.0, start_index=mark)

        # ------------------------------------------------------------------
        # TESTE 9: Comportamento diante de timeout
        # ------------------------------------------------------------------
        print("\n[TESTE 9] Comportamento diante de timeout (resposta lenta + timeout no health check)...")
        # 9a. Timeout na resposta de uma requisição POST (TIMEOUT_SERVER=2s, backend demora 3.2s)
        backup.state.reset_counters()
        primary.state.request_delay = 3.2
        t0 = time.time()
        st, hdrs, b = http_request(
            gateway_port,
            "POST",
            "/v1/operacao-lenta",
            headers={"X-Gateway-API-Key": api_key},
            body=json.dumps({"pagamento": 100}),
            timeout=10.0,
        )
        elapsed = time.time() - t0
        primary.state.request_delay = 0.0
        assert st == 504, f"Esperado 504 Gateway Timeout, recebido {st}: {b}"
        assert "gateway_timeout" in b, f"Corpo 504 inesperado: {b}"
        assert 1.8 <= elapsed <= 3.2, f"Tempo do timeout fora do esperado (2s): {elapsed:.2f}s"
        # Garante que NÃO duplicou o POST no backup!
        assert len(backup.state.api_requests) == 0, "PERIGO: POST com timeout foi duplicado no backup!"
        print(f"  OK (9a): Timeout de resposta retornou HTTP 504 JSON em {elapsed:.2f}s sem duplicar POST no backup.")

        # 9b. Timeout contínuo no Health Check (HEALTH_CHECK_TIMEOUT=1s, backend trava 2.0s)
        mark = haproxy.log_count()
        primary.state.health_delay = 2.0
        down_to = haproxy.wait_for_log("Server api_backend/primary is DOWN", timeout=18.0, start_index=mark)
        recent_to_logs = haproxy.get_logs_since(mark)
        assert "Layer7 timeout" in recent_to_logs, f"Esperado Layer7 timeout nos logs:\n{recent_to_logs}"
        st, _, b = http_request(gateway_port, "GET", "/v1/apos-timeout-hc", headers={"X-Gateway-API-Key": api_key})
        assert st == 200 and json.loads(b)["provider"] == "backup"
        primary.state.health_delay = 0.0
        print(f"  OK (9b): Health check travado marcou principal DOWN por Layer7 timeout e acionou backup: {down_to}")
        results.append(("9. Comportamento diante de timeout", "PASSOU"))

        # ------------------------------------------------------------------
        # VERIFICAÇÃO DE SEGURANÇA DOS LOGS (nenhum token ou query string sensível)
        # ------------------------------------------------------------------
        print("\n[AUDITORIA DE LOGS] Verificando ausência de dados sensíveis e presença de eventos...")
        all_logs = haproxy.get_logs()
        assert api_key not in all_logs, "FALHA DE SEGURANÇA: GATEWAY_API_KEY apareceu nos logs!"
        assert client_auth not in all_logs, "FALHA DE SEGURANÇA: Authorization do cliente apareceu nos logs!"
        assert "nao_logar_123" not in all_logs, "FALHA DE SEGURANÇA: Query string sensível apareceu nos logs!"
        assert '"provider":"primary"' in all_logs, "Logs não registraram requisições no primary!"
        assert '"provider":"backup"' in all_logs, "Logs não registraram requisições no backup!"
        assert '"status":504' in all_logs, "Logs não registraram timeout 504!"
        assert '"status":401' in all_logs, "Logs não registraram bloqueio 401!"
        print("  OK: Zero credenciais/query-strings sensíveis nos logs; todos os eventos de failover e erros registrados.")

    finally:
        haproxy.stop()
        primary.stop()
        backup.stop()

    # ------------------------------------------------------------------
    # TESTE 8e: Fail-closed quando GATEWAY_API_KEY está vazia
    # ------------------------------------------------------------------
    print("\n[TESTE 8e] Verificando modo fail-closed com GATEWAY_API_KEY vazia...")
    empty_key_port = get_free_port()
    p_tmp = MockOriginServer("primary", get_free_port(), health_path=health_path, health_status=200)
    b_tmp = MockOriginServer("backup", get_free_port(), health_path=health_path, health_status=200)
    p_tmp.start()
    b_tmp.start()
    env_empty = dict(base_env)
    env_empty.update(
        {
            "PRIMARY_SERVER": f"127.0.0.1:{p_tmp.port}",
            "BACKUP_SERVER": f"127.0.0.1:{b_tmp.port}",
            "HAPROXY_PORT": str(empty_key_port),
            "GATEWAY_API_KEY": "",
        }
    )
    hp_empty = HAProxyRunner(env_empty)
    try:
        hp_empty.start()
        st1, _, b1 = http_request(empty_key_port, "GET", "/v1/test")
        st2, _, b2 = http_request(empty_key_port, "GET", "/v1/test", headers={"X-Gateway-API-Key": ""})
        assert st1 == 401 and st2 == 401, f"Fail-closed falhou! st1={st1} ({b1}), st2={st2} ({b2})"
        assert len(p_tmp.state.api_requests) == 0 and len(b_tmp.state.api_requests) == 0
        print("  OK: Com GATEWAY_API_KEY vazia, todas as requisições são recusadas com 401 (fail-closed).")
        results.append(("8. Autenticação do gateway (incluindo fail-closed)", "PASSOU"))
    finally:
        hp_empty.stop()
        p_tmp.stop()
        b_tmp.stop()

    print("\n" + "=" * 78)
    print("RESUMO FINAL DOS TESTES OBRIGATÓRIOS")
    print("=" * 78)
    for name, status in sorted(results, key=lambda item: int(item[0].split(".")[0])):
        print(f"  [PASS] {name:<55} {status}")
    print("=" * 78)
    print("TODOS OS 9 TESTES OBRIGATÓRIOS + AUDITORIA DE LOGS PASSARAM COM SUCESSO!")


if __name__ == "__main__":
    try:
        run_all_tests()
    except Exception as exc:
        print(f"\n[FAIL] Erro na execução dos testes: {exc}", file=sys.stderr)
        sys.exit(1)
