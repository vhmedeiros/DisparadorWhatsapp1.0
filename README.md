# Disparador WhatsApp

Envia automaticamente clippings de notícias para grupos de WhatsApp, em horários fixos, a partir de
várias contas. Cada agendamento busca o conteúdo de uma URL no momento do envio, converte o HTML
para texto do WhatsApp e envia para o grupo. Quando não há notícias novas, o envio é pulado.

Roda em Docker na VM A1 (Oracle, ARM64) e é operado por um painel web:
`https://streamlit.vhmedeiros.dev.br`, com usuário e senha.

---

## Arquitetura

```
 navegador ──HTTPS──▶ Caddy (lupa-caddy) ──rede "web"──▶ disparador-painel :8000
                                                          │  FastAPI + APScheduler
                                                          │  SQLite: data/painel/
                                                          ▼  rede interna
                                                    disparador-baileys :3000
                                                          │  Node + Baileys
                                                          │  credenciais: data/baileys/
                                                          ▼
                                                     WhatsApp Web
```

| Container | Função | Exposto |
|---|---|---|
| `disparador-baileys` | Mantém as conexões das contas (Baileys), fila de envio, reconexão automática e alertas de queda | Não. Só na rede interna do Docker |
| `disparador-painel` | Painel web, agendador dos disparos, histórico e importador | Só pelo Caddy, com Basic Auth. Também em `127.0.0.1:3020` na VM, para testes com `curl` |

### Estrutura

```
server_baileys_pro.mjs   backend Node (Baileys): sessões, envio, alertas, API interna
Dockerfile.baileys       imagem do backend
painel/
  app/core.py            banco, agendador, busca de URL → texto, envio, histórico
  app/main.py            rotas do painel (login, contas, agendar, agendamentos)
  app/importar.py        importa agendamentos de um relatório .md
  app/templates/         páginas HTML (Jinja2)
  app/static/style.css
  Dockerfile
docker-compose.yml
.env.example
data/                    (criada na VM, fora do git) dados persistentes
```

---

## Funcionalidades

**Contas** (`/`)
- Estado de cada conta, conexão por QR Code (gerado no próprio servidor) e botão para limpar a conexão.
- Log ao vivo do agendador.

**Agendar** (`/agendar`)
- **Uma vez:** data e hora.
- **Recorrente:** lista de horários para segunda a sexta e para sábado e domingo (`08:00, 12:30, 18:00`). Recorrentes exigem uma URL de conteúdo.
- O botão "Buscar conteúdo" mostra a prévia da mensagem gerada pela URL.

**Agendamentos** (`/agendamentos`)
- Resumo do dia: enviados, sem notícias, falhas e quantos disparam na próxima hora.
- Filtros por conta, status e nome do destino.
- Para cada agendamento: último disparo, contagem de hoje e próximo envio.
- Ao clicar na linha: histórico de 48 h, horários completos, URL e última mensagem.
- **Enviar agora:** dispara o agendamento na hora, pelo mesmo fluxo do horário automático. Num
  recorrente, busca as notícias desde o último envio. Num único, cancela o horário agendado.
  O resultado aparece no histórico marcado como *manual*.

**Alertas** (enviados pela conta `WhatsAdmin` para o número do administrador)
- 🚨 Conta pareada fora do ar há 30 min (repete a cada 6 h enquanto continuar fora).
- 🚨 3 erros 405 seguidos (WhatsApp recusando a versão do cliente).
- 🚨 Conta deslogada (401) ou bloqueada (403).
- ✅ Conta reconectou, com o tempo que ficou fora.
- Se a própria `WhatsAdmin` estiver fora, os alertas ficam pendentes e são enviados quando ela voltar.

### Como funciona um disparo recorrente

1. No horário, o painel confere se a conta está conectada. Se não estiver, registra **Conta desconectada** e pula.
2. Busca a URL com o parâmetro `preview=<último envio + 1 min> | <agora>`. O sistema de origem devolve só as notícias desse intervalo.
3. Converte o HTML em texto do WhatsApp (negrito, itálico, links, listas).
4. Envia e espera a confirmação. Mensagens com "sem notícias até o momento" não são enviadas e ficam registradas como **Sem notícias**.
5. O "último envio" só avança se o envio der certo. Se falhar, o próximo horário cobre também o intervalo perdido.

Cada resultado fica em `send_runs`: enviado, sem notícias, conta desconectada, falha na URL ou erro no envio. Esses registros são apagados após 30 dias.

Os horários disparam **exatamente** como cadastrados. O app antigo combinava horas × minutos: `07:00, 14:20` disparava também 07:20 e 14:00. Isso foi corrigido na migração.

---

## Instalação (VM)

Pré-requisitos: Docker com Compose e o Caddy (`lupa-caddy`) rodando na rede Docker `web`.

```bash
git clone git@github.com:vhmedeiros/DisparadorWhatsapp1.0.git ~/disparador
cd ~/disparador
mkdir -p data/baileys data/painel
sudo chown -R 1000:1000 data          # os containers rodam com uid 1000

cp .env.example .env && nano .env     # PAINEL_PASSWORD e CADDY_NETWORK=web
docker compose up -d --build
docker compose ps                     # os dois devem ficar "healthy" em ~1 min
```

No Caddyfile (`~/dashboard-lupa/Caddyfile`):

```caddyfile
streamlit.vhmedeiros.dev.br {
    reverse_proxy disparador-painel:8000
}
```

```bash
docker exec lupa-caddy caddy reload --config /etc/caddy/Caddyfile
```

Depois, no painel → **Contas**, adicione cada conta com o mesmo nome usado nos agendamentos
(`WhatsAdmin`, `WhatsClipper`, `WhatsLook`, `WhatsMK`) e escaneie o QR em
*WhatsApp → Aparelhos conectados*.

### Variáveis (`.env`)

| Variável | Obrigatória | Descrição |
|---|---|---|
| `PAINEL_PASSWORD` | sim | Senha do painel |
| `PAINEL_USER` | não | Usuário do painel (padrão `admin`) |
| `CADDY_NETWORK` | sim | Rede Docker do Caddy (`web`) |
| `PAINEL_PORT` | não | Porta local na VM, só em `127.0.0.1` (padrão `3020`) |
| `ADMIN_SESSION_ID` | não | Conta que envia os alertas (padrão `WhatsAdmin`) |
| `ALERT_TARGET_JID` | não | Quem recebe os alertas, no formato `55DDDNUMERO@s.whatsapp.net` |

---

## Operação

```bash
cd ~/disparador
docker compose ps                              # estado dos containers
docker compose logs -f --tail=100 baileys      # conexões do WhatsApp
docker compose logs -f --tail=100 painel       # disparos do agendador
git pull && docker compose up -d --build       # atualizar
docker compose restart painel                  # reiniciar o painel (as contas continuam conectadas)
```

Reiniciar ou atualizar **não exige QR**: as credenciais ficam em `data/baileys/auth_info_<conta>/`.

### Backup

Tudo que importa está em `data/`: credenciais, agendamentos e histórico.

```bash
tar czf ~/backup-disparador-$(date +%F).tgz -C ~/disparador data
```

### Importar agendamentos de um relatório `.md`

Lê o `scheduled_messages_report.md` e procura cada grupo **pelo nome, dentro da conta do agendamento**.
Pode rodar quantas vezes quiser: o que já existe é pulado.

```bash
scp scheduled_messages_report.md ubuntu@IP_DA_VM:~/disparador/data/painel/
docker compose exec painel python -m app.importar /data/scheduled_messages_report.md            # simulação
docker compose exec painel python -m app.importar /data/scheduled_messages_report.md --aplicar  # grava
docker compose restart painel                                                                   # carrega os novos
```

O relatório final mostra contas não conectadas, grupos não encontrados (o número não participa do
grupo, ou o grupo tem outro nome) e grupos com nome repetido na conta. Esses últimos não são importados.

---

## Solução de problemas

| Sintoma | Causa e o que fazer |
|---|---|
| Erro **405** "Connection Failure" em todas as contas | O WhatsApp recusou a versão do cliente. A versão é buscada em `web.whatsapp.com` e o servidor tenta de novo sozinho. Se persistir, pode ser preciso atualizar o pacote `@whiskeysockets/baileys`. |
| **515** logo depois de escanear o QR | Normal: o WhatsApp pede um reinício e o servidor reconecta sozinho. |
| **408** | Tempo esgotado (QR expirou, rede). Reconecta sozinho com espera crescente, até 5 min. |
| **401** (deslogada) | A conta foi desconectada pelo celular. As credenciais vão para `data/baileys/backup_auth_info_*`. Conecte de novo pelo painel (novo QR). |
| **403** | Conta bloqueada pelo WhatsApp. O servidor para de tentar. |
| **440** | A mesma conta está conectada em outro servidor ao mesmo tempo. Desligue a outra instância. |
| Container reiniciando com "sem permissão de escrita em /data" | `sudo chown -R 1000:1000 data` e `docker compose up -d`. |
| Agendamento não aparece no agendador depois de criado por linha de comando | `docker compose restart painel`. Pelo painel web é imediato. |

### API interna do backend

Só acessível pela rede interna do Docker (o painel usa):

| Método | Rota | Uso |
|---|---|---|
| `GET` | `/sessions` | Estado de todas as contas |
| `POST` | `/session/start` | Inicia/consulta uma conta (estado + QR) |
| `POST` | `/session/state` | Estado de uma conta |
| `POST` | `/session/reset` | Limpa a conexão (força QR novo) |
| `GET` | `/groups?sessionId=` | Grupos (nome e JID) de uma conta |
| `GET` | `/group_jids` | Cache de grupos (nome → JID) |
| `POST` | `/send_message` | Envia (`wait: true` espera a confirmação) |

---

## Desenvolvimento local

```bash
cp .env.example .env    # PAINEL_PASSWORD=qualquer, CADDY_NETWORK=caddy_teste
docker network create caddy_teste
mkdir -p data/baileys data/painel
docker compose up -d --build
# painel em http://127.0.0.1:3020
```

Não conecte localmente uma conta que está ativa na VM: as duas conexões derrubam uma à outra (erro 440).
