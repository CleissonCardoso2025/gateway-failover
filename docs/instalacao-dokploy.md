# Guia de Instalação e Implantação no Dokploy (VPS Hostinger)

Este guia detalha o passo a passo completo para colocar o **Gateway Failover** em produção no **Dokploy**, com HTTPS automático via **Traefik** na porta `443`, versionamento no **GitHub** e integração com o **n8n**.

---

## 1. Pré-requisitos no VPS Hostinger e DNS

### 1.1. Configurar o apontamento DNS

No painel de DNS do domínio `polclinicacuidar.com.br`, crie um registro **Tipo A**:

| Tipo | Nome / Host | Destino / Valor | Proxy (se usar Cloudflare) |
|---|---|---|---|
| `A` | `gateway` | `<IP_PUBLICO_DO_VPS_HOSTINGER>` | **DNS Only (nuvem cinza)** durante emissão inicial do certificado |

Aguarde a propagação e valide no terminal:

```bash
nslookup gateway.polclinicacuidar.com.br
```

### 1.2. Confirmar o nome exato da rede Docker do Dokploy/Traefik

Acesse o VPS Hostinger via SSH e execute:

```bash
docker network ls
```

Identifique a rede em que o container do **Traefik** está conectado (no Dokploy padrão, normalmente é `dokploy-network`). Para ter 100% de certeza, inspecione o container do Traefik:

```bash
docker inspect $(docker ps -qf "name=traefik") --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}'
```

Anote o nome exato retornado — você irá informá-lo na variável `DOKPLOY_NETWORK`.

### 1.3. Confirmar entrypoint e certresolver do Traefik

Ainda via SSH no VPS, verifique rapidamente os parâmetros do Traefik no Dokploy:

```bash
docker inspect $(docker ps -qf "name=traefik") --format '{{json .Args}}'
```

No Dokploy padrão, os valores são:
- Entrypoint HTTPS (porta 443): `websecure`
- CertResolver Let's Encrypt: `letsencrypt`

Se no seu VPS os nomes forem diferentes, basta ajustar `TRAEFIK_HTTPS_ENTRYPOINT` e `TRAEFIK_CERT_RESOLVER` nas variáveis de ambiente.

### 1.4. Validar o endpoint real de Health Check da API do cliente

Antes do deploy, teste a partir do próprio VPS qual endpoint e qual status HTTP os dois provedores do cliente respondem:

```bash
curl -i --max-time 5 http://45.166.71.164:9000/health
curl -i --max-time 5 http://191.242.71.164:9000/health
```

> **Importante:** se `/health` retornar `404`, teste o endpoint real de status da API (ex.: `/api/status`, `/ping`, `/v1/health`). Caso a API não tenha rota pública sem autenticação, escolha uma rota leve somente leitura que retorne `401` quando a aplicação está no ar e configure `HEALTH_CHECK_EXPECT_STATUS=^(200|401)$`. **Nunca presuma `GET / -> 200` sem validar antes.**

---

## 2. Publicar o Código no GitHub

Na sua máquina local, dentro da pasta do projeto:

```bash
git init
git branch -M main
git status
```

Confirme no `git status` que **não** existe nenhum arquivo `.env` listado para commit. Em seguida:

```bash
git add .
git commit -m "feat: adiciona projeto Gateway Failover pronto para Dokploy"
git remote add origin https://github.com/CleissonCardoso2025/gateway-failover.git
git push -u origin main
```

> Recomenda-se criar o repositório como **Privado** no GitHub.

---

## 3. Conectar o Repositório no Dokploy

O repositório é compatível tanto com **Compose** (`docker-compose.yml`, recomendado) quanto com **Application** (`Dockerfile`):

### Modo A: Compose (Recomendado)

1. Acesse o painel web do **Dokploy**.
2. Crie (ou abra) um Projeto, por exemplo: **Infraestrutura**.
3. Clique em **Create Service** → selecione **Compose** (Docker Compose).
4. Nomeie o serviço como `gateway-failover`.
5. Na aba **General** → **Provider**:
   - Selecione **GitHub** (ou **Git**).
   - Escolha o repositório `gateway-failover`.
   - Branch: `main`.
   - Compose Path: `./docker-compose.yml`.
   - Clique em **Save**.

### Modo B: Application (Build via `Dockerfile`)

Caso você já tenha criado o serviço como **Application** no Dokploy:

1. Na aba **General** → **Build Type**, selecione **Dockerfile** (`Dockerfile Path: Dockerfile`).
2. Na aba **Environment**, informe `GATEWAY_API_KEY` e demais variáveis desejadas (ex.: `HEALTH_CHECK_PATH`, `HEALTH_CHECK_EXPECT_STATUS`).
3. Na aba **Domains**, adicione o domínio `gateway.polclinicacuidar.com.br` apontando para a **Container Port `8080`** com **HTTPS (Let's Encrypt)** ativado.
4. Clique em **Deploy**.

---

## 4. Configurar Variáveis de Ambiente no Dokploy

Primeiro, gere uma chave secreta forte (64 caracteres hexadecimais):

```bash
openssl rand -hex 32
```

No Dokploy, abra a aba **Environment** do serviço `gateway-failover` e cole as variáveis abaixo (substituindo `GATEWAY_API_KEY`, `HEALTH_CHECK_PATH`, `HEALTH_CHECK_EXPECT_STATUS` e `DOKPLOY_NETWORK` pelos valores confirmados nos passos anteriores):

```env
CLIENT_NAME=polclinica-cuidar
GATEWAY_DOMAIN=gateway.polclinicacuidar.com.br
DOKPLOY_NETWORK=dokploy-network
HAPROXY_PORT=8080

TRAEFIK_ENABLE=true
TRAEFIK_HTTPS_ENTRYPOINT=websecure
TRAEFIK_CERT_RESOLVER=letsencrypt

PRIMARY_SERVER=45.166.71.164:9000
BACKUP_SERVER=191.242.71.164:9000

HEALTH_CHECK_INTERVAL=3s
FAIL_THRESHOLD=3
RECOVERY_THRESHOLD=2
HEALTH_CHECK_METHOD=GET
HEALTH_CHECK_PATH=/health
HEALTH_CHECK_EXPECT_STATUS=^200$
HEALTH_CHECK_HOST=localhost
HEALTH_CHECK_TIMEOUT=2s

GATEWAY_API_KEY=COLE_AQUI_A_CHAVE_GERADA_COM_OPENSSL

TIMEOUT_CONNECT=5s
TIMEOUT_CLIENT=30s
TIMEOUT_SERVER=30s
TIMEOUT_HTTP_REQUEST=10s
TIMEOUT_HTTP_KEEP_ALIVE=10s
TIMEOUT_QUEUE=10s
```

Clique em **Save**.

---

## 5. Configurar o Domínio no Traefik (Sem Conflito de Porta 443)

Como o Traefik do Dokploy já ocupa as portas `80` e `443` do VPS, o container do HAProxy **não abre nenhuma porta no host** — ele recebe tráfego apenas pela rede interna `DOKPLOY_NETWORK` na porta `8080`.

Escolha **APENAS UMA** das duas abordagens abaixo (nunca ambas ao mesmo tempo, para evitar duplicação de roteadores no Traefik):

### Opção A (Recomendada — já pronta no `docker-compose.yml`)

- Mantenha `TRAEFIK_ENABLE=true` nas variáveis de ambiente.
- **Não** crie nenhum domínio adicional na aba **Domains** do Dokploy.
- Ao clicar em **Deploy**, o Traefik detecta automaticamente as labels do container, emite o certificado TLS Let's Encrypt para `gateway.polclinicacuidar.com.br` e encaminha `HTTPS :443 -> HAProxy :8080`.

### Opção B (Gerenciar domínio pela UI do Dokploy)

Se você prefere centralizar os domínios na aba **Domains** do Dokploy:

1. Defina `TRAEFIK_ENABLE=false` na aba **Environment**.
2. Vá na aba **Domains** → **Add Domain**:
   - **Service Name:** `gateway-failover`
   - **Host:** `gateway.polclinicacuidar.com.br`
   - **Path:** `/`
   - **Container Port:** `8080`
   - **HTTPS:** Ativado (`Let's Encrypt`)
3. Salve e clique em **Deploy**.

---

## 6. Deploy e Validação Pós-Implantação

1. No Dokploy, clique em **Deploy**.
2. Acompanhe a aba **Logs** e confirme que:
   - O HAProxy iniciou sem erros de configuração.
   - Não há alertas de `primary is DOWN` nem `backup is DOWN` (se houver, revise `HEALTH_CHECK_PATH` e `HEALTH_CHECK_EXPECT_STATUS` ou verifique firewall do cliente liberando o IP do VPS Hostinger na porta `9000`).
3. Teste a **segurança (deve retornar 401 sem a chave)**:
   ```bash
   curl -i https://gateway.polclinicacuidar.com.br/
   ```
   Resultado esperado:
   ```text
   HTTP/2 401
   content-type: application/json
   {"error":"unauthorized","message":"API key ausente ou invalida"}
   ```
4. Teste uma **requisição autenticada** para uma rota válida da API do cliente:
   ```bash
   curl -i \
     -H "X-Gateway-API-Key: SUA_GATEWAY_API_KEY" \
     https://gateway.polclinicacuidar.com.br/SUA_ROTA_DA_API
   ```
   Confirme nos logs do Dokploy a entrada JSON com `"provider":"primary"` e o status retornado pela API.
5. Verifique a saúde interna do container via SSH (opcional):
   ```bash
   CONTAINER_ID=$(docker ps -qf "ancestor=haproxy:2.8-alpine")
   docker exec "$CONTAINER_ID" wget -qO- http://127.0.0.1:8404/healthz
   docker exec "$CONTAINER_ID" wget -qO- http://127.0.0.1:8404/readyz
   ```
6. Confirme que a porta interna `8080` **não** está exposta na interface pública do VPS:
   ```bash
   docker ps --format "table {{.Names}}\t{{.Ports}}" | grep gateway
   ```
   A coluna `PORTS` deve exibir apenas `8080/tcp` (interno), **nunca** `0.0.0.0:8080->8080/tcp`.

---

## 7. Procedimento para Substituir os Endereços no n8n

Siga este roteiro para migrar seus workflows sem tempo de inatividade:

### 7.1. Se o node HTTP Request NÃO usa autenticação própria da API do cliente

1. No n8n, vá em **Credentials** → **Add Credential** → **Header Auth**.
2. Nomeie como `Gateway Failover - Polclinica Cuidar`:
   - **Name:** `X-Gateway-API-Key`
   - **Value:** `<sua GATEWAY_API_KEY>`
3. Em cada node **HTTP Request**:
   - Em **URL**, substitua `http://45.166.71.164:9000` (ou `http://191.242.71.164:9000`) por:
     ```text
     https://gateway.polclinicacuidar.com.br
     ```
     Exemplo:
     - Antes: `http://45.166.71.164:9000/api/v1/pacientes?ativo=true`
     - Depois: `https://gateway.polclinicacuidar.com.br/api/v1/pacientes?ativo=true`
   - Em **Authentication**, selecione **Generic Credential Type** → **Header Auth** → `Gateway Failover - Polclinica Cuidar`.

### 7.2. Se o node HTTP Request JÁ usa autenticação própria (ex.: Bearer Token / Basic Auth da API do cliente)

> O gateway **preserva** o cabeçalho `Authorization` da API do cliente e **remove** apenas o cabeçalho `X-Gateway-API-Key` antes de encaminhar.

1. Mantenha a configuração atual de **Authentication** (credencial da API do cliente) intacta.
2. Ative a opção **Send Headers** no node **HTTP Request** e adicione:
   - **Name:** `X-Gateway-API-Key`
   - **Value:** `<sua GATEWAY_API_KEY>` (ou referencie uma variável global do n8n, ex.: `{{ $vars.GATEWAY_FAILOVER_API_KEY }}`).
3. Em **URL**, substitua `http://45.166.71.164:9000` por `https://gateway.polclinicacuidar.com.br`.

### 7.3. Validação pós-migração no n8n

1. Execute manualmente um workflow de leitura (`GET`) e confirme resposta `200` e `"provider":"primary"` nos logs do Dokploy.
2. Execute um fluxo de escrita (`POST`/`PUT`) em registro de teste e confirme preservação de corpo, parâmetros e cabeçalhos.
3. Ative todos os workflows migrados.

---

## 8. Hardening Adicional Opcional (Restrição por IP no Traefik)

Se o seu n8n possui IP fixo (ou roda no mesmo VPS Hostinger) e você quiser adicionar uma segunda camada de proteção além de `X-Gateway-API-Key`, é possível restringir por IP no próprio Traefik adicionando labels de middleware `ipAllowList` no serviço (consultando o IP de saída do n8n antes de aplicar para evitar bloqueio acidental):

```yaml
- "traefik.http.middlewares.gateway-allowlist.ipallowlist.sourcerange=<IP_DO_N8N>/32"
- "traefik.http.routers.gateway-${CLIENT_NAME:-polclinica-cuidar}.middlewares=gateway-allowlist"
```

---

## 9. Atualização Contínua pelo GitHub

Sempre que precisar alterar parâmetros ou atualizar o projeto:
- **Mudança apenas de variáveis** (ex.: troca de IP, troca de API key, ajuste de endpoint de health check): altere na aba **Environment** do Dokploy e clique em **Redeploy** (não exige commit).
- **Mudança em `haproxy.cfg` ou `docker-compose.yml`:** faça `git push origin main` no GitHub e clique em **Deploy** no Dokploy (ou ative **Auto Deploy** por webhook do GitHub no Dokploy).
