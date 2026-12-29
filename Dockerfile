FROM haproxy:2.8-alpine

# Valores padrão para execução via Dokploy Application (Dockerfile).
# Todos os parâmetros podem ser sobrescritos na aba "Environment" do Dokploy.
# GATEWAY_API_KEY NÃO tem valor padrão (fail-closed: bloqueia com 401 até ser definida).
ENV PRIMARY_SERVER=45.166.71.164:9000 \
    BACKUP_SERVER=191.242.71.164:9000 \
    HEALTH_CHECK_INTERVAL=3s \
    FAIL_THRESHOLD=3 \
    RECOVERY_THRESHOLD=2 \
    HEALTH_CHECK_METHOD=GET \
    HEALTH_CHECK_PATH=/health \
    HEALTH_CHECK_EXPECT_STATUS=^200$ \
    HEALTH_CHECK_HOST=localhost \
    HEALTH_CHECK_TIMEOUT=2s \
    HAPROXY_PORT=8080 \
    TIMEOUT_CONNECT=5s \
    TIMEOUT_CLIENT=30s \
    TIMEOUT_SERVER=30s \
    TIMEOUT_HTTP_REQUEST=10s \
    TIMEOUT_HTTP_KEEP_ALIVE=10s \
    TIMEOUT_QUEUE=10s

COPY haproxy/haproxy.cfg /usr/local/etc/haproxy/haproxy.cfg

# Porta interna do HAProxy (roteada pelo Traefik/Dokploy; não expor diretamente à internet)
EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8404/healthz >/dev/null 2>&1 || exit 1
