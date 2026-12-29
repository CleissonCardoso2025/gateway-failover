# Gateway Failover

Serviço de infraestrutura de alta disponibilidade (Active/Passive HTTP Failover) construído com **HAProxy**, **Docker Compose** e **Traefik (Dokploy)** para intermediar requisições HTTP entre o **n8n** e uma API externa acessível por dois provedores de internet com IPs públicos fixos.

O **n8n** passa a apontar exclusivamente para um único endereço HTTPS:

```text
https://gateway.polclinicacuidar.com.br
```

Quando o provedor principal cai ou a API deixa de responder corretamente em Camada 7 (HTTP), o gateway redireciona automaticamente o tráfego para o provedor secundário e retorna ao principal assim que ele se estabiliza — de forma 100% transparente para o n8n.

---

## 1. Arquitetura

```text
                                 ┌──────────────────────────────────────────────────────┐
                                 │                  VPS Hostinger (Dokploy)             │
                                 │                                                      │
 ┌─────────┐   HTTPS (:443)      │  ┌─────────────────┐  Rede Docker   ┌─────────────┐ │     HTTP (:9000)      ┌────────────────────────────┐
 │   n8n   │ ──────────────────► │  │     Traefik     │ ─────────────► │   HAProxy   │ │ ────────────────────► │ Provedor Principal (Ativo) │
 └─────────┘  X-Gateway-API-Key  │  │ (TLS / Let's    │   Interna      │   (:8080)   │ │    (Prioridade 1)     │   45.166.71.164:9000       │
                                 │  │  Encrypt :443)  │  (Sem porta    │             │ │                       └────────────────────────────┘
                                 │  └─────────────────┘   pública)     │ HealthCheck │ │     HTTP (:9000)      ┌────────────────────────────┐
                                 │                                     │ HTTP L7 3s  │ │ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ► │ Provedor Secundário (Bkp)  │
                                 │                                     └─────────────┘ │    (Failover Auto)    │   191.242.71.164:9000      │
                                 └──────────────────────────────────────────────────────┘                       └────────────────────────────┘
```

### Decisões de arquitetura e segurança

- **Sem conflito na porta 443:** o `docker-compose.yml` **não** publica portas no host (`ports` não é usado). O Traefik gerenciado pelo Dokploy recebe todo o tráfego HTTPS na porta `443`, termina o TLS (Let's Encrypt) e encaminha internamente pela rede Docker configurável (`DOKPLOY_NETWORK`) para a porta interna do HAProxy (`8080`).
- **Sem proxy público aberto:** toda requisição exige o cabeçalho `X-Gateway-API-Key` validado em modo *fail-closed* (`strcmp` exato contra `GATEWAY_API_KEY`). Se a chave estiver ausente, incorreta, duplicada ou se `GATEWAY_API_KEY` não estiver configurada, o gateway responde `401 Unauthorized`.
- **Zero vazamento de credenciais:** o cabeçalho `X-Gateway-API-Key` é removido antes de encaminhar a requisição à API do cliente, preservando intacto qualquer cabeçalho `Authorization` exigido pela própria API destino. Nenhuma chave ou query string é registrada nos logs.
- **Container endurecido e leve:** imagem oficial `haproxy:2.8-alpine` em modo `read_only`, `cap_drop: [ALL]`, `no-new-privileges:true`, teto de `128 MB` de RAM e `0.50` CPU.

---

## 2. Funcionamento do Failover

| Regra | Comportamento configurado |
|---|---|
| **Monitoramento contínuo** | Ambos os IPs (`PRIMARY_SERVER` e `BACKUP_SERVER`) são monitorados continuamente a cada `3s` (`HEALTH_CHECK_INTERVAL`). |
| **Health Check HTTP real (Camada 7)** | Executa uma requisição HTTP real parametrizável (`HEALTH_CHECK_METHOD`, `HEALTH_CHECK_PATH`, `HEALTH_CHECK_HOST`) e valida o código HTTP via regex (`HEALTH_CHECK_EXPECT_STATUS`). **Não presume** que `GET /` retorna `200` e **não** se limita a testar porta TCP aberta. |
| **Detecção de queda (`fall 3`)** | Uma origem só é marcada como `DOWN` após **3 falhas consecutivas** (~9s), evitando trocas por oscilações pontuais. |
| **Failover automático** | Assim que `primary` entra em `DOWN` após 3 falhas consecutivas, o HAProxy ativa imediatamente o servidor `backup` (`191.242.71.164:9000`). Enquanto o servidor ativo está saudável, `retries 2` com `retry-on conn-failure` absorve falhas pontuais de abertura de conexão TCP sem duplicar requisições já enviadas. |
| **Recuperação com anti-flapping (`rise 2`)** | Quando o provedor principal volta a responder com status esperado, exige **2 verificações consecutivas bem-sucedidas** (~6s) antes de voltar a `UP`. |
| **Retorno automático (failback)** | Com `option http-server-close`, assim que `primary` volta a `UP`, a requisição seguinte já retorna automaticamente para o principal sem interromper requisições em andamento no backup. |
| **Preservação integral da requisição** | Preserva `GET`, `POST`, `PUT`, `DELETE`, `PATCH`, query strings, path, corpo e cabeçalhos (inclusive `Authorization` da API destino). |
| **Proteção em timeout** | Timeouts de resposta não são reenviados ao backup (evitando duplicação de `POST`/`PUT`/`DELETE`); o gateway retorna `504 Gateway Timeout` em JSON e registra `term_state: "sH--"` nos logs. Se os health checks também entrarem em timeout (`HEALTH_CHECK_TIMEOUT`), após 3 falhas o failover é acionado automaticamente. |

---

## 3. Estrutura do Repositório

```text
gateway-failover/
├── docker-compose.yml           # Definição do serviço compatível com Dokploy/Traefik
├── haproxy/
│   └── haproxy.cfg              # Proxy reverso, autenticação fail-closed, health check L7 e logs
├── tests/
│   └── test_failover.py         # Bateria automatizada com os 9 testes obrigatórios contra HAProxy real
├── .env.example                 # Modelo de variáveis de ambiente (sem credenciais reais)
├── .gitignore                   # Impede versionamento de .env, chaves e logs
├── README.md                    # Documentação principal
└── docs/
    └── instalacao-dokploy.md    # Passo a passo completo de implantação no Dokploy e migração do n8n
```

---

## 4. Configuração de Variáveis de Ambiente

Copie `.env.example` para `.env` (em ambiente local) ou cadastre as variáveis na aba **Environment** do Dokploy:

| Variável | Padrão | Obrigatória | Descrição |
|---|---|---|---|
| `PRIMARY_SERVER` | `45.166.71.164:9000` | Sim | IP e porta do provedor principal (prioridade 1). |
| `BACKUP_SERVER` | `191.242.71.164:9000` | Sim | IP e porta do provedor secundário (backup automático). |
| `GATEWAY_API_KEY` | *(vazio)* | **Sim** | Chave secreta exigida no cabeçalho `X-Gateway-API-Key`. Gere com `openssl rand -hex 32`. |
| `HEALTH_CHECK_INTERVAL` | `3s` | Não | Intervalo entre verificações de saúde. |
| `FAIL_THRESHOLD` | `3` | Não | Falhas consecutivas para marcar uma origem como `DOWN`. |
| `RECOVERY_THRESHOLD` | `2` | Não | Sucessos consecutivos para considerar uma origem recuperada (`UP`). |
| `HEALTH_CHECK_METHOD` | `GET` | Não | Método HTTP do health check (`GET`, `HEAD`, `OPTIONS`, etc.). |
| `HEALTH_CHECK_PATH` | `/health` | Não | Endpoint real da API do cliente usado para checar disponibilidade. |
| `HEALTH_CHECK_EXPECT_STATUS` | `^200$` | Não | Regex do(s) código(s) HTTP saudáveis (ex.: `^200$`, `^(200\|204)$`, `^(200\|401)$`). |
| `HEALTH_CHECK_HOST` | `localhost` | Não | Cabeçalho `Host` enviado na requisição HTTP/1.1 de health check. |
| `HEALTH_CHECK_TIMEOUT` | `2s` | Não | Tempo máximo de resposta de cada verificação de saúde. |
| `GATEWAY_DOMAIN` | `gateway.polclinicacuidar.com.br` | Não | Domínio público configurado no Traefik. |
| `DOKPLOY_NETWORK` | `dokploy-network` | Não | Nome exato da rede Docker externa do Dokploy (confirme com `docker network ls`). |
| `HAPROXY_PORT` | `8080` | Não | Porta interna do HAProxy na rede Docker. |
| `TRAEFIK_ENABLE` | `true` | Não | Habilita labels do Traefik no compose (`false` se gerenciar o domínio pela aba *Domains* do Dokploy). |
| `TRAEFIK_HTTPS_ENTRYPOINT` | `websecure` | Não | Entrypoint HTTPS (porta 443) do Traefik. |
| `TRAEFIK_CERT_RESOLVER` | `letsencrypt` | Não | CertResolver TLS do Traefik no Dokploy. |
| `CLIENT_NAME` | `polclinica-cuidar` | Não | Identificador único do cliente nos nomes de router/service do Traefik. |
| `TIMEOUT_CONNECT` | `5s` | Não | Timeout para estabelecer conexão TCP com a origem. |
| `TIMEOUT_CLIENT` | `30s` | Não | Timeout de inatividade do cliente (Traefik/n8n). |
| `TIMEOUT_SERVER` | `30s` | Não | Timeout aguardando resposta da API de origem (retorna `504` se excedido). |
| `TIMEOUT_HTTP_REQUEST` | `10s` | Não | Timeout para recebimento completo dos cabeçalhos HTTP. |
| `TIMEOUT_HTTP_KEEP_ALIVE` | `10s` | Não | Tempo de manutenção de conexões keep-alive. |
| `TIMEOUT_QUEUE` | `10s` | Não | Tempo máximo em fila aguardando slot de conexão. |

> **Dica para `HEALTH_CHECK_PATH` e `HEALTH_CHECK_EXPECT_STATUS`:** antes de subir em produção, teste no terminal do VPS qual endpoint da API responde rapidamente sem efeitos colaterais:
> ```bash
> curl -i --max-time 5 http://45.166.71.164:9000/health
> ```
> Se a API não possuir `/health` público, mas retornar `401 Unauthorized` de forma rápida em um endpoint como `/api/v1/status`, você pode configurar `HEALTH_CHECK_PATH=/api/v1/status` e `HEALTH_CHECK_EXPECT_STATUS=^(200|401)$` — assim o gateway confirma que o servidor da API está vivo em Camada 7.

---

## 5. Como Executar Localmente

### 5.1. Subindo o container localmente (com Docker)

1. Crie o arquivo `.env` a partir do exemplo e defina uma `GATEWAY_API_KEY`:
   ```bash
   cp .env.example .env
   openssl rand -hex 32
   # Cole a chave gerada em GATEWAY_API_KEY dentro do arquivo .env
   ```
2. Em ambiente local (sem Dokploy), crie a rede configurada em `DOKPLOY_NETWORK` (se ainda não existir):
   ```bash
   docker network create dokploy-network
   ```
3. Valide o compose e inicie o serviço (para testar localmente na porta `127.0.0.1:8080` sem alterar o `docker-compose.yml` de produção, passe um override temporário ou teste via `docker exec`):
   ```bash
   docker compose config
   docker compose up -d
   docker compose logs -f
   ```
4. Verifique a saúde interna do container:
   ```bash
   docker compose exec gateway-failover wget -qO- http://127.0.0.1:8404/healthz
   docker compose exec gateway-failover wget -qO- http://127.0.0.1:8404/readyz
   ```

### 5.2. Executando a bateria automatizada dos 9 testes obrigatórios

Em Linux ou WSL2 com `haproxy` e `python3` instalados:

```bash
python3 tests/test_failover.py
```

O script sobe dois servidores HTTP reais (simulando principal e secundário), inicia o **HAProxy real** com o arquivo `haproxy/haproxy.cfg` do repositório e valida todos os 9 cenários obrigatórios (dois provedores ativos, falha L7/TCP do principal, failover automático para backup, histerese de recuperação `rise 2`, failback automático, preservação de `GET`/`POST`/`PUT`/`DELETE`, preservação de parâmetros/cabeçalhos sem vazamento da API key, autenticação fail-closed e timeouts).

---

## 6. Como Publicar no GitHub

1. Verifique que `.env` **não** existe ou está ignorado pelo `.gitignore`:
   ```bash
   git init
   git branch -M main
   git status
   ```
2. Faça o commit inicial:
   ```bash
   git add .
   git commit -m "feat: implementa Gateway Failover com HAProxy, Docker Compose e Dokploy"
   ```
3. Crie um repositório (preferencialmente **privado**) no GitHub, conecte o remoto e envie:
   ```bash
   git remote add origin https://github.com/CleissonCardoso2025/gateway-failover.git
   git push -u origin main
   ```

---

## 7. Implantação no Dokploy e Domínio no Traefik

O passo a passo completo — incluindo verificação da rede externa no VPS Hostinger, cadastro das variáveis no Dokploy, configuração do DNS `gateway.polclinicacuidar.com.br`, configuração do Traefik sem conflitos na porta 443 e migração segura dos workflows no n8n — está documentado em:

➡️ **[docs/instalacao-dokploy.md](docs/instalacao-dokploy.md)**

---

## 8. Como Configurar o n8n

Em cada node **HTTP Request** que hoje aponta para o IP fixo do cliente:

1. Substitua a base da URL:
   - **Antes:** `http://45.166.71.164:9000/seu-endpoint`
   - **Depois:** `https://gateway.polclinicacuidar.com.br/seu-endpoint`
2. Adicione o cabeçalho de autenticação do gateway:
   - **Nome do cabeçalho:** `X-Gateway-API-Key`
   - **Valor:** a mesma chave configurada em `GATEWAY_API_KEY` no Dokploy.
   - *(Recomendado: salve como credencial reutilizável do tipo **Header Auth** no n8n, ou adicione no bloco **Send Headers** caso o node já utilize outro tipo de Authentication como Bearer/Basic para a API do cliente).*
3. Mantenha inalterados o método HTTP (`GET`/`POST`/`PUT`/`DELETE`), os query parameters, o body e o cabeçalho `Authorization` da API do cliente.

Consulte a seção detalhada de migração no n8n em [docs/instalacao-dokploy.md](docs/instalacao-dokploy.md#7-procedimento-para-substituir-os-enderecos-no-n8n).

---

## 9. Como Testar a Queda de um Provedor

### Teste controlado em produção/homologação (sem derrubar o roteador do cliente)

1. Acompanhe os logs em tempo real no Dokploy (aba **Logs**) ou via SSH no VPS:
   ```bash
   docker logs -f $(docker ps -qf "ancestor=haproxy:2.8-alpine")
   ```
2. **Simular queda do principal:** na aba **Environment** do Dokploy, altere temporariamente `PRIMARY_SERVER` para um IP/porta inacessível (ex.: `127.0.0.1:9999`) ou bloqueie a saída no VPS durante o teste, e faça **Redeploy** (ou teste em ambiente de staging).
3. Observe nos logs:
   - Falhas consecutivas do health check (`1/3`, `2/3`, `3/3`).
   - Transição: `Server api_backend/primary is DOWN ... Running on backup`.
4. Dispare uma requisição autenticada:
   ```bash
   curl -i -H "X-Gateway-API-Key: SUA_CHAVE_AQUI" https://gateway.polclinicacuidar.com.br/SEU_ENDPOINT
   ```
   Nos logs JSON aparecerá `"provider":"backup"`.
5. **Simular recuperação do principal:** restaure `PRIMARY_SERVER=45.166.71.164:9000` (ou remova o bloqueio), aguarde 2 verificações consecutivas (~6s) e observe nos logs:
   - `Server api_backend/primary is UP ... 1 active and 1 backup servers online`.
   - Nova requisição registra `"provider":"primary"`.
6. **Validar bloqueio sem chave:**
   ```bash
   curl -i https://gateway.polclinicacuidar.com.br/SEU_ENDPOINT
   ```
   Deve retornar `HTTP/2 401` com `{"error":"unauthorized","message":"API key ausente ou invalida"}`.

---

## 10. Como Visualizar e Interpretar os Logs

### Onde visualizar

- **Pelo Dokploy:** Projeto → Serviço `gateway-failover` → aba **Logs**.
- **Via SSH no VPS:**
  ```bash
  docker ps --filter "ancestor=haproxy:2.8-alpine"
  docker logs -f --tail 100 <CONTAINER_ID>
  ```

### Exemplos reais de eventos registrados

1. **Requisição atendida pelo provedor principal (ou secundário):**
   ```json
   {"ts":"29/Dec/2026:20:45:10.123","event":"http_request","client_ip":"172.18.0.2","method":"POST","path":"/v1/agendamentos","status":200,"provider":"primary","backend":"api_backend","term_state":"--","retries":0,"bytes":312,"connect_ms":14,"response_ms":42,"total_ms":56}
   ```
   - `provider`: indica qual provedor respondeu (`primary`, `backup` ou `<NOSRV>` quando bloqueado com 401 ou ambos fora).
   - `path`: registra apenas o caminho sem query string (protege tokens passados na URL).
   - `term_state`: `--` indica sucesso; `sH` indica timeout do servidor (`504`); `SC` indica falha de conexão; `PR` indica bloqueio de segurança (`401`).

2. **Falha no Health Check (resposta HTTP inesperada ou erro de conexão):**
   ```text
   Health check for server api_backend/primary failed, reason: Layer7 wrong status, code: 503, info: "HTTP status check returned code <3C>503<3E>", check duration: 12ms, status: 2/3 UP.
   ```

3. **Queda confirmada e ativação do secundário:**
   ```text
   Server api_backend/primary is DOWN, reason: Layer7 wrong status, code: 503, check duration: 11ms. 0 active and 1 backup servers left. Running on backup.
   ```

4. **Recuperação do principal e retorno automático:**
   ```text
   Health check for server api_backend/primary succeeded, reason: Layer7 check passed, code: 200, check duration: 9ms, status: 1/2 DOWN.
   Server api_backend/primary is UP, reason: Layer7 check passed, code: 200, check duration: 8ms. 1 active and 1 backup servers online.
   ```

---

## 11. Preparação para Múltiplos Clientes

O projeto não contém IPs, domínios ou chaves fixadas no código. Para atender um novo cliente futuramente, basta criar um novo serviço **Compose** no Dokploy apontando para o **mesmo repositório GitHub**, informando variáveis distintas na aba **Environment**:

- `CLIENT_NAME=cliente-b`
- `GATEWAY_DOMAIN=gateway-clienteb.seudominio.com.br`
- `PRIMARY_SERVER=<IP1>:<PORTA>`
- `BACKUP_SERVER=<IP2>:<PORTA>`
- `HEALTH_CHECK_PATH=<ENDPOINT_DO_CLIENTE_B>`
- `HEALTH_CHECK_EXPECT_STATUS=<REGEX_STATUS>`
- `GATEWAY_API_KEY=<NOVA_CHAVE_EXCLUSIVA>`

Cada cliente executará isolado em seu próprio container leve (~15–30 MB de RAM), com chave própria, domínio HTTPS próprio e logs independentes.
