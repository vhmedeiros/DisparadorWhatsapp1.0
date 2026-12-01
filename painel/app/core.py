"""Núcleo do disparador: banco SQLite, agendador e integração com o backend Baileys.

Lógica herdada do antigo app desktop (Tkinter), sem nenhuma dependência de tela.
O esquema do banco é o MESMO, então o scheduler_db.sqlite do Windows pode ser copiado direto.
"""

import collections
import datetime
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from urllib.parse import parse_qs, quote, quote_plus, urlparse, urlunparse
from zoneinfo import ZoneInfo

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from bs4 import BeautifulSoup, NavigableString

# --- Configurações ---
BAILEYS_API_URL = os.environ.get('BAILEYS_API_URL', 'http://127.0.0.1:3000').rstrip('/')
DATA_DIR = os.environ.get('DATA_DIR', '.')
DB_NAME = os.path.join(DATA_DIR, 'scheduler_db.sqlite')
TZ = ZoneInfo(os.environ.get('TZ', 'America/Sao_Paulo'))
TIME_FORMAT = '%Y-%m-%d %H:%M:%S'         # formato do scheduled_time no banco (agendamento único)
OUTPUT_TIME_FORMAT = '%d/%m/%Y %H:%M'     # formato do last_sent_time e do parâmetro preview da URL
TIME_RE = re.compile(r'^(?:[01]\d|2[0-3]):[0-5]\d$')
UNIQUE_MISFIRE_GRACE = 30 * 60            # agendamento único atrasado até 30 min ainda é enviado

os.makedirs(DATA_DIR, exist_ok=True)
if not os.access(DATA_DIR, os.W_OK):
    raise SystemExit(
        f'[BOOT] ERRO: sem permissão de escrita em {DATA_DIR} (uid {os.getuid()}). '
        'Na VM, rode na pasta do projeto: sudo chown -R 1000:1000 data   e depois: docker compose up -d')

# --- Log: arquivo + memória (o painel mostra as últimas linhas) ---
log_buffer = collections.deque(maxlen=500)


class _BufferHandler(logging.Handler):
    def emit(self, record):
        log_buffer.append({
            'time': datetime.datetime.fromtimestamp(record.created, TZ).strftime('%d/%m %H:%M:%S'),
            'level': record.levelname,
            'msg': record.getMessage(),
        })


log = logging.getLogger('disparador')
log.setLevel(logging.INFO)
_fmt = logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s')
for _h in (logging.StreamHandler(), _BufferHandler()):
    _h.setFormatter(_fmt)
    log.addHandler(_h)
try:
    from logging.handlers import TimedRotatingFileHandler
    _fh = TimedRotatingFileHandler(os.path.join(DATA_DIR, 'painel.log'), when='midnight', backupCount=14, encoding='utf-8')
    _fh.setFormatter(_fmt)
    log.addHandler(_fh)
except OSError as e:  # sem permissão de escrita: segue só com stdout
    log.warning(f'Não foi possível criar o arquivo de log: {e}')

scheduler = BackgroundScheduler(timezone=TZ)
_db_lock = threading.Lock()


def now():
    """Hora local (America/Sao_Paulo), sem fuso, igual ao que o app antigo gravava no banco."""
    return datetime.datetime.now(TZ).replace(tzinfo=None)


# --- 1. Banco de dados ---

@contextmanager
def db():
    with _db_lock:
        conn = sqlite3.connect(DB_NAME, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def init_db():
    with db() as c:
        c.execute('''
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                status TEXT
            )
        ''')
        c.execute('''
            CREATE TABLE IF NOT EXISTS scheduled_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                group_name TEXT,
                jid TEXT,
                message TEXT,
                scheduled_time TEXT,
                sent_status TEXT DEFAULT 'PENDING',
                is_recurring INTEGER DEFAULT 0,
                url_source TEXT,
                last_sent_time TEXT DEFAULT 'N/A',
                weekday_times TEXT,
                weekend_times TEXT,
                FOREIGN KEY (session_id) REFERENCES sessions(id)
            )
        ''')
        # Histórico: uma linha por execução de agendamento (enviado, falhou, pulado...)
        c.execute('''
            CREATE TABLE IF NOT EXISTS send_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                run_at TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT
            )
        ''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_send_runs_msg ON send_runs (message_id, run_at)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_send_runs_at ON send_runs (run_at)')


def list_db_sessions():
    with db() as c:
        return [dict(r) for r in c.execute('SELECT id, status FROM sessions ORDER BY id')]


def upsert_session(session_id, status):
    with db() as c:
        c.execute('INSERT OR REPLACE INTO sessions (id, status) VALUES (?, ?)', (session_id, status))


def delete_db_session(session_id):
    with db() as c:
        c.execute('DELETE FROM sessions WHERE id = ?', (session_id,))


def list_scheduled():
    with db() as c:
        return [dict(r) for r in c.execute(
            'SELECT id, session_id, group_name, jid, message, scheduled_time, sent_status, is_recurring, '
            'url_source, last_sent_time, weekday_times, weekend_times FROM scheduled_messages ORDER BY id DESC')]


def get_scheduled(message_id):
    with db() as c:
        r = c.execute('SELECT * FROM scheduled_messages WHERE id = ?', (message_id,)).fetchone()
        return dict(r) if r else None


# Resultados possíveis de uma execução (send_runs.status)
RUN_SENT = 'SENT'                 # mensagem entregue ao WhatsApp
RUN_NO_NEWS = 'NO_NEWS'           # conteúdo sem notícias: envio pulado de propósito
RUN_SESSION_DOWN = 'SESSION_DOWN' # conta desconectada no horário
RUN_FETCH_FAILED = 'FETCH_FAILED' # não conseguiu buscar a URL
RUN_ERROR = 'ERROR'               # erro no envio


_run_ctx = threading.local()   # marca execuções disparadas pelo botão "Enviar agora"


def record_run(message_id, status, detail=''):
    if getattr(_run_ctx, 'manual', False):
        detail = f'manual · {detail}' if detail else 'manual'
    with db() as c:
        c.execute('INSERT INTO send_runs (message_id, run_at, status, detail) VALUES (?, ?, ?, ?)',
                  (message_id, now().strftime(TIME_FORMAT), status, (detail or '')[:300]))


def cleanup_runs(days=30):
    limit = (now() - datetime.timedelta(days=days)).strftime(TIME_FORMAT)
    with db() as c:
        c.execute('DELETE FROM send_runs WHERE run_at < ?', (limit,))


def set_status(message_id, status):
    with db() as c:
        c.execute('UPDATE scheduled_messages SET sent_status = ? WHERE id = ?', (status, message_id))


# --- 2. Backend Baileys ---

class BackendError(Exception):
    pass


def backend(method, path, **kwargs):
    kwargs.setdefault('timeout', 15)
    try:
        r = requests.request(method, f'{BAILEYS_API_URL}{path}', **kwargs)
    except requests.RequestException as e:
        raise BackendError(f'Backend Baileys inacessível: {e}') from e
    try:
        data = r.json()
    except ValueError:
        data = {'message': r.text[:200]}
    if r.status_code >= 400:
        raise BackendError(data.get('message') or f'HTTP {r.status_code}')
    return data


def backend_sessions():
    """Estado ao vivo de todas as sessões carregadas no backend: {id: {...}}."""
    return {s['sessionId']: s for s in backend('GET', '/sessions')}


def session_state(session_id):
    return backend('POST', '/session/state', json={'sessionId': session_id}).get('state', 'UNKNOWN')


def start_session(session_id):
    return backend('POST', '/session/start', json={'sessionId': session_id})


def reset_session(session_id):
    backend('POST', '/session/reset', json={'sessionId': session_id})
    delete_db_session(session_id)
    log.info(f'Conexão da sessão {session_id} limpa. Agendamentos mantidos. Conecte de novo para gerar o QR.')


def group_jids():
    return backend('GET', '/group_jids')


def check_all_sessions_status():
    """Sincroniza a tabela sessions com o estado real no backend (roda a cada 5 min)."""
    try:
        live = backend_sessions()
    except BackendError as e:
        log.error(f'[VERIFICADOR] {e}')
        return
    for s in list_db_sessions():
        state = live.get(s['id'], {}).get('state', 'NOT_INIT')
        if state != s['status']:
            upsert_session(s['id'], state)
            log.info(f"[VERIFICADOR] Sessão {s['id']}: {s['status']} -> {state}")
    for sid, info in live.items():
        if sid not in {s['id'] for s in list_db_sessions()} and info['state'] == 'open':
            upsert_session(sid, 'open')


# --- 3. Conversão HTML -> texto do WhatsApp (idêntica ao app antigo) ---

def html_to_whatsapp_markdown(html_content):
    soup = BeautifulSoup(html_content, 'html.parser')
    target = soup.find('body') or soup
    markdown_text = []

    for element in target.descendants:
        if isinstance(element, NavigableString):
            text = str(element).strip()
            if not text:
                continue
            parent_name = element.parent.name.lower()
            if parent_name in ['b', 'strong']:
                text = f'*{text}*'
            elif parent_name in ['i', 'em']:
                text = f'_{text}_'
            elif parent_name == 'a':
                href = element.parent.get('href', '#')
                text = f'{text} ({href})'
            elif parent_name == 'h1':
                text = f'*{text.upper()}*' + '\n'
            elif parent_name == 'li':
                text = f' • {text}'
            markdown_text.append(text)
        elif element.name in ['br', 'p', 'h1', 'h2', 'li']:
            if markdown_text and markdown_text[-1] != '\n':
                markdown_text.append('\n')
            if element.name in ['p', 'h1', 'h2']:
                markdown_text.append('\n')

    final_text = ''.join(markdown_text).strip()
    final_text = '\n'.join([line.strip() for line in final_text.splitlines()
                            if line.strip() or line.strip() == '•' or line.strip() == ''])
    return final_text


def fetch_url_as_message(url):
    response = requests.get(url, timeout=15)
    response.raise_for_status()
    return html_to_whatsapp_markdown(response.text)


# --- 4. Horários ---

def parse_times(times_str):
    """'08:00, 14:30' -> ['08:00', '14:30']. Levanta ValueError se algum for inválido."""
    times = [t.strip() for t in (times_str or '').split(',') if t.strip()]
    for t in times:
        if not TIME_RE.match(t):
            raise ValueError(f"O horário '{t}' é inválido. Use HH:MM.")
    return times


def recurring_trigger(times, day_of_week):
    """Um gatilho por horário exato.

    O app antigo juntava horas e minutos num único cron (ex.: 08:30 e 14:00 viravam
    hour=8,14 minute=0,30) e disparava também às 08:00 e 14:30. Aqui cada horário é exato.
    """
    triggers = [CronTrigger(day_of_week=day_of_week, hour=int(t[:2]), minute=int(t[3:]), timezone=TZ) for t in times]
    return triggers[0] if len(triggers) == 1 else OrTrigger(triggers)


def get_last_expected_run_time(weekday_times_str, weekend_times_str, current_dt):
    """Último horário recorrente de hoje que já passou (usado no primeiro envio)."""
    is_weekday = current_dt.weekday() < 5
    times_str = weekday_times_str if is_weekday else weekend_times_str
    if not times_str:
        return None
    try:
        times = parse_times(times_str)
    except ValueError:
        return None
    candidates = sorted((current_dt.replace(hour=int(t[:2]), minute=int(t[3:]), second=0, microsecond=0) for t in times), reverse=True)
    limit = current_dt - datetime.timedelta(seconds=5)
    return next((dt for dt in candidates if dt < limit), None)


# --- 5. Jobs ---

def send_scheduled_job(message_id):
    """Envia o conteúdo atual do agendamento. Retorna True se o WhatsApp aceitou o envio."""
    data = get_scheduled(message_id)
    if not data:
        return False
    is_recurring = bool(data['is_recurring'])
    payload = {'sessionId': data['session_id'], 'jid': data['jid'], 'message': data['message'], 'wait': True}
    try:
        result = backend('POST', '/send_message', json=payload, timeout=120)
    except BackendError as e:
        log.error(f'[JOB {message_id}] FALHA no envio pela sessão {data["session_id"]}: {e}')
        record_run(message_id, RUN_ERROR, str(e))
        if not is_recurring:
            set_status(message_id, 'FAILED_API')
        return False

    status = result.get('status')
    if status == 'ignored':
        log.info(f'[JOB {message_id}] Envio ignorado pelo backend: {result.get("message")}')
        record_run(message_id, RUN_NO_NEWS, result.get('message'))
        if not is_recurring:
            set_status(message_id, 'SENT')
        return True
    log.info(f'[JOB {message_id}] Mensagem ENVIADA pela sessão {data["session_id"]} para {data["group_name"]}.')
    record_run(message_id, RUN_SENT)
    if not is_recurring:
        set_status(message_id, 'SENT')
    return True


def daily_refresh_and_send(message_id):
    """Job recorrente: recarrega o conteúdo da URL (com o intervalo no parâmetro preview) e envia."""
    data = get_scheduled(message_id)
    if not data:
        log.error(f'[CRON JOB {message_id}] Agendamento não encontrado no banco.')
        return
    session_id, url_base = data['session_id'], data['url_source']

    try:
        state = session_state(session_id)
    except BackendError as e:
        log.error(f'[CRON JOB {message_id}] ENVIO IGNORADO: {e}')
        record_run(message_id, RUN_ERROR, str(e))
        return
    if state != 'open':
        log.warning(f'[CRON JOB {message_id}] ENVIO IGNORADO: sessão {session_id} não está conectada (estado: {state}).')
        record_run(message_id, RUN_SESSION_DOWN, f'conta {session_id}: {state}')
        return

    if not url_base:
        log.error(f'[CRON JOB {message_id}] URL não configurada para agendamento recorrente.')
        set_status(message_id, 'FAILED_NO_URL')
        record_run(message_id, RUN_ERROR, 'sem URL')
        return

    current_run_dt = now()
    current_run_time_str = current_run_dt.strftime(OUTPUT_TIME_FORMAT)
    last_sent = data['last_sent_time']

    if not last_sent or last_sent == 'N/A':
        last_expected_dt = get_last_expected_run_time(data['weekday_times'], data['weekend_times'], current_run_dt)
        if last_expected_dt:
            prev_time = (last_expected_dt + datetime.timedelta(minutes=1)).strftime(OUTPUT_TIME_FORMAT)
            log.info(f'[CRON JOB {message_id}] Primeiro envio (recuperação): usando {prev_time} como início.')
        else:
            prev_time = current_run_time_str
            log.info(f'[CRON JOB {message_id}] Primeiro envio: usando {prev_time} como início.')
    else:
        try:
            last_sent_dt = datetime.datetime.strptime(last_sent, OUTPUT_TIME_FORMAT)
            prev_time = (last_sent_dt + datetime.timedelta(minutes=1)).strftime(OUTPUT_TIME_FORMAT)
        except ValueError:
            log.warning(f'[CRON JOB {message_id}] last_sent_time em formato inválido ({last_sent}). Usando a hora atual.')
            prev_time = current_run_time_str

    preview_param_raw = f'{prev_time} | {current_run_time_str}'
    parsed_url = urlparse(url_base)
    query_parts = [f'{k}={quote_plus(v)}'
                   for k, values in parse_qs(parsed_url.query).items() if k.lower() != 'preview'
                   for v in values]
    query_parts.append(f'preview={quote(preview_param_raw)}')
    modified_url = urlunparse(parsed_url._replace(query='&'.join(query_parts)))

    log.info(f'[CRON JOB {message_id}] Recarregando conteúdo da URL (preview: {preview_param_raw})')
    try:
        message = fetch_url_as_message(modified_url)
    except requests.RequestException as e:
        log.error(f'[CRON JOB {message_id}] ENVIO IGNORADO: falha ao buscar a URL: {e}')
        record_run(message_id, RUN_FETCH_FAILED, str(e))
        return
    if not message.strip():
        message = f"(AVISO: Conteúdo URL não pôde ser extraído em {current_run_dt.strftime('%H:%M:%S')})"

    with db() as c:
        c.execute('UPDATE scheduled_messages SET message = ? WHERE id = ?', (message, message_id))

    # Só marca o horário como enviado se o envio der certo. Assim, se falhar, o próximo
    # horário inclui o conteúdo deste intervalo e nada se perde.
    if send_scheduled_job(message_id):
        with db() as c:
            c.execute('UPDATE scheduled_messages SET last_sent_time = ? WHERE id = ?', (current_run_time_str, message_id))


_manual_in_flight = set()
_manual_lock = threading.Lock()


def _manual_send(message_id):
    _run_ctx.manual = True
    try:
        row = get_scheduled(message_id)
        if not row:
            return
        log.info(f'[MANUAL] Envio imediato do agendamento {message_id} ({row["group_name"]}) solicitado pelo painel.')
        if row['is_recurring']:
            daily_refresh_and_send(message_id)
        else:
            send_scheduled_job(message_id)
    finally:
        _run_ctx.manual = False
        with _manual_lock:
            _manual_in_flight.discard(message_id)


def send_now(message_id):
    """Dispara um agendamento agora, em segundo plano. Retorna False se já houver um envio manual em andamento.

    Recorrente: mesmo fluxo do horário agendado (busca a URL com o intervalo desde o último envio).
    Único: envia e cancela o horário agendado, para não enviar duas vezes.
    """
    row = get_scheduled(message_id)
    if not row:
        raise ValueError(f'Agendamento {message_id} não encontrado.')
    with _manual_lock:
        if message_id in _manual_in_flight:
            return False
        _manual_in_flight.add(message_id)
    job_id = f'manual_{message_id}'
    if not row['is_recurring'] and scheduler.get_job(f'job_{message_id}'):
        scheduler.remove_job(f'job_{message_id}')
    scheduler.add_job(_manual_send, 'date', run_date=datetime.datetime.now(TZ), args=[message_id], id=job_id,
                      misfire_grace_time=60, replace_existing=True)
    return True


def _job_ids(message_id):
    return [f'job_{message_id}', f'job_{message_id}_wk', f'job_{message_id}_we']


def register_job(row):
    """Coloca um agendamento (linha do banco) no APScheduler."""
    mid = row['id']
    if row['is_recurring']:
        wk = parse_times(row['weekday_times'])
        we = parse_times(row['weekend_times'])
        if wk:
            scheduler.add_job(daily_refresh_and_send, recurring_trigger(wk, 'mon-fri'), args=[mid],
                              id=f'job_{mid}_wk', replace_existing=True, misfire_grace_time=300, coalesce=True)
        if we:
            scheduler.add_job(daily_refresh_and_send, recurring_trigger(we, 'sat-sun'), args=[mid],
                              id=f'job_{mid}_we', replace_existing=True, misfire_grace_time=300, coalesce=True)
    else:
        run_date = datetime.datetime.strptime(row['scheduled_time'], TIME_FORMAT)
        if (now() - run_date).total_seconds() > UNIQUE_MISFIRE_GRACE:
            # Antes ficava "AGENDADA" para sempre sem nunca ser enviada.
            set_status(mid, 'EXPIRED')
            log.warning(f'[SCHEDULER] Agendamento único {mid} ({row["scheduled_time"]}) já passou do horário e não foi enviado. Marcado como EXPIRADO.')
            return
        scheduler.add_job(send_scheduled_job, 'date', run_date=run_date.replace(tzinfo=TZ), args=[mid],
                          id=f'job_{mid}', replace_existing=True, misfire_grace_time=UNIQUE_MISFIRE_GRACE)


def unregister_job(message_id):
    for job_id in _job_ids(message_id):
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)


def load_scheduled_messages():
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM scheduled_messages WHERE sent_status = 'PENDING'")]
    for row in rows:
        try:
            register_job(row)
        except Exception as e:
            log.error(f'[SCHEDULER] Erro ao carregar agendamento {row["id"]}: {e}')
    log.info(f'[SCHEDULER] {len(rows)} agendamento(s) pendente(s) carregado(s).')


def create_scheduled(session_id, group_input, message, url_source, scheduled_time=None,
                     weekday_times='', weekend_times='', groups=None):
    """Valida e grava um agendamento. Levanta ValueError com a mensagem para o usuário."""
    if not session_id:
        raise ValueError('Selecione a conta de envio.')
    group_input = (group_input or '').strip()
    if not group_input:
        raise ValueError('O destino é obrigatório.')
    message = (message or '').strip()
    url_source = (url_source or '').strip()
    is_recurring = scheduled_time is None

    if is_recurring:
        wk = parse_times(weekday_times)
        we = parse_times(weekend_times)
        if not wk and not we:
            raise ValueError('Preencha pelo menos um horário (Seg-Sex ou Sáb-Dom).')
        if not url_source:
            raise ValueError('Agendamentos recorrentes precisam de uma URL de conteúdo.')
        weekday_times, weekend_times = ','.join(wk), ','.join(we)
        scheduled_time = now().strftime('%Y-%m-%d') + f' {(wk or we)[0]}:00'  # só referência, como no app antigo
    else:
        if not message and not url_source:
            raise ValueError('Preencha a mensagem ou a URL.')
        if not message:
            message = fetch_url_as_message(url_source)
        if datetime.datetime.strptime(scheduled_time, TIME_FORMAT) <= now():
            raise ValueError('A data/hora deve ser no futuro.')
        weekday_times = weekend_times = ''

    groups = groups or {}
    jid, group_name = group_input, group_input
    key = group_input.strip().lower()
    if key in groups:
        jid, group_name = groups[key], key
    elif group_input.isdigit() and len(group_input) >= 11:
        jid = f'{group_input}@s.whatsapp.net'

    with db() as c:
        cur = c.execute(
            'INSERT INTO scheduled_messages (session_id, group_name, jid, message, scheduled_time, is_recurring, '
            'url_source, weekday_times, weekend_times, last_sent_time) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (session_id, group_name, jid, message, scheduled_time, int(is_recurring), url_source,
             weekday_times, weekend_times, 'N/A'))
        mid = cur.lastrowid
    register_job(get_scheduled(mid))
    if is_recurring:
        log.info(f'AGENDAMENTO RECORRENTE criado: ID {mid}. Seg-Sex: {weekday_times or "-"} | Sáb-Dom: {weekend_times or "-"}.')
    else:
        log.info(f'AGENDAMENTO ÚNICO criado: ID {mid} para {scheduled_time}.')
    return mid


def delete_scheduled(message_id):
    unregister_job(message_id)
    with db() as c:
        c.execute('DELETE FROM scheduled_messages WHERE id = ?', (message_id,))
        c.execute('DELETE FROM send_runs WHERE message_id = ?', (message_id,))
    log.info(f'Agendamento ID {message_id} excluído.')


def next_run(message_id):
    times = [j.next_run_time for j in (scheduler.get_job(i) for i in _job_ids(message_id)) if j and j.next_run_time]
    return min(times).replace(tzinfo=None) if times else None


def start():
    init_db()
    scheduler.start()
    load_scheduled_messages()
    scheduler.add_job(check_all_sessions_status, 'interval', minutes=5, id='session_health_check',
                      replace_existing=True, next_run_time=datetime.datetime.now(TZ) + datetime.timedelta(seconds=20))
    scheduler.add_job(cleanup_runs, 'cron', hour=3, minute=17, id='cleanup_runs', replace_existing=True)
    log.info('Agendador iniciado.')


def stop():
    scheduler.shutdown(wait=False)
