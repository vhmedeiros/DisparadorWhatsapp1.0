# Deploy na VM A1 (Oracle, ARM64)

Dois containers:

| Container | O que faz | Exposto? |
|---|---|---|
| `disparador-baileys` | Backend Node/Baileys: conexões do WhatsApp, fila de envio, alertas | Não. Só na rede interna do Docker |
| `disparador-painel` | Painel web (FastAPI) + agendador (APScheduler) | Só pelo Caddy, com usuário e senha |

Dados persistentes (fazer backup desta pasta):
- `data/baileys/`: credenciais (`auth_info_*`), logs e `wa_version.json`
- `data/painel/`: `scheduler_db.sqlite` (agendamentos) e `painel.log`

> ⚠️ **Nunca rode a mesma conta no Windows e na nuvem ao mesmo tempo.** O WhatsApp derruba
> uma das conexões (erro 440) e as duas ficam brigando.

---

## 1. Código na VM

```bash
cd ~
git clone git@github.com:vhmedeiros/DisparadorWhatsapp1.0.git disparador
cd disparador
mkdir -p data/baileys data/painel
sudo chown -R 1000:1000 data          # os containers rodam com uid 1000
```

## 2. Descobrir a rede e o Caddyfile do lupa-caddy

```bash
# Rede(s) Docker do Caddy (use uma delas no CADDY_NETWORK):
docker inspect lupa-caddy -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}'

# Onde está o Caddyfile no host:
docker inspect lupa-caddy -f '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{"\n"}}{{end}}'

# Bloco atual do lupa-streamlit (domínio que vamos reaproveitar):
grep -n -B3 -A6 'streamlit' /CAMINHO/DO/Caddyfile
```

## 3. Configurar o `.env`

```bash
cp .env.example .env
nano .env
```

- `PAINEL_PASSWORD`: senha forte (o painel envia mensagens pelas suas contas)
- `CADDY_NETWORK`: a rede encontrada no passo 2

## 4. Parar o Windows

No Windows Server, **antes** de subir na nuvem:
1. Parar o serviço do Node (NSSM): `nssm stop <nome-do-serviço>` e depois `nssm set <nome-do-serviço> Start SERVICE_DISABLED`
2. Fechar o `start_gui_loop.bat` e a janela do app Python, e tirar o `.bat` da inicialização.

## 5. Levar os dados (opcional, mas recomendado)

Do Windows para a VM (PowerShell, com o OpenSSH do Windows):

```powershell
cd C:\Users\Administrador\Documents\DisparadorWhatsapp
scp scheduler_db.sqlite ubuntu@IP_DA_VM:~/disparador/data/painel/
scp -r auth_info_WhatsAdmin ubuntu@IP_DA_VM:~/disparador/data/baileys/
```

- `scheduler_db.sqlite` leva todos os agendamentos.
- Só vale copiar `auth_info_*` de contas que **ainda estão logadas** (com `creds.json`). As outras
  é mais simples conectar pelo QR no painel (passo 8).

## 6. Subir

> Copiou arquivos para `data/` (passo 5)? Rode de novo `sudo chown -R 1000:1000 data` antes de subir.


```bash
docker compose up -d --build
docker compose ps                          # os dois devem ficar "healthy" em ~1 min
docker compose logs -f --tail=50           # Ctrl+C para sair
curl -s -o /dev/null -w '%{http_code}\n' -u admin:SUA_SENHA http://127.0.0.1:3020/   # esperado: 200
```

## 7. Apontar o domínio do lupa-streamlit para o painel

No Caddyfile, troque o destino do bloco do domínio do streamlit:

```caddyfile
seu-dominio-do-streamlit.com.br {
    reverse_proxy disparador-painel:8000
}
```

(mantendo o domínio que já estava lá). Depois:

```bash
docker exec lupa-caddy caddy validate --config /etc/caddy/Caddyfile
docker exec lupa-caddy caddy reload --config /etc/caddy/Caddyfile
```

Abra `https://seu-dominio…`. O navegador vai pedir usuário e senha (os do `.env`).

## 8. Conectar as contas

No painel → **Contas** → "Nova conta (ID)" com o **mesmo nome** usado nos agendamentos
(ex.: `WhatsMK`, `WhatsClipper`, `WhatsLook`). O QR aparece na própria página: escaneie pelo
celular em *WhatsApp → Aparelhos conectados*.

## 9. Desativar o lupa-streamlit

```bash
# Descobrir de qual docker-compose ele faz parte:
docker inspect lupa-streamlit -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}'
docker stop lupa-streamlit && docker rm lupa-streamlit
```

**Importante:** remova (ou comente) o serviço do streamlit no `docker-compose.yml` daquela pasta.
Senão ele volta no próximo `docker compose up` do projeto lupa.

---

## Dia a dia

```bash
cd ~/disparador
docker compose logs -f baileys        # conexões do WhatsApp
docker compose logs -f painel         # agendador
git pull && docker compose up -d --build   # atualizar
docker compose restart painel         # reiniciar só o painel (as contas continuam conectadas)
```

Backup simples (agende no `crontab -e` se quiser):

```bash
tar czf ~/backup-disparador-$(date +%F).tgz -C ~/disparador data
```

---

## Importar agendamentos de um relatório `.md`

Importa os recorrentes do `scheduled_messages_report.md`, procurando cada grupo **pelo nome dentro da
conta do agendamento**. Pode rodar quantas vezes quiser: o que já existe é pulado. Ou seja, depois de
conectar outra conta, basta rodar de novo.

```bash
# do PC para a VM:
scp ~/projetos/automacao_wpp/scheduled_messages_report.md ubuntu@IP_DA_VM:~/disparador/data/painel/

# na VM:
cd ~/disparador
docker compose exec painel python -m app.importar /data/scheduled_messages_report.md            # simulação (não grava)
docker compose exec painel python -m app.importar /data/scheduled_messages_report.md --aplicar  # grava
docker compose restart painel                                                                   # carrega os novos
```

O relatório final lista as contas não conectadas e os grupos não encontrados.
