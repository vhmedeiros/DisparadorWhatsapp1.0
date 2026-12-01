"""Painel web do disparador (substitui o antigo app desktop em Tkinter)."""

import datetime
import io
import os
import re
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import qrcode
import qrcode.image.svg
import requests
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from . import core
from .core import BackendError, log

BASE = os.path.dirname(__file__)
PAINEL_USER = os.environ.get('PAINEL_USER', 'admin')
PAINEL_PASSWORD = os.environ.get('PAINEL_PASSWORD', '')
SESSION_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,40}$')

STATUS_MAP = {
    'PENDING': ('Agendada', 'blue'),
    'SENT': ('Enviada', 'green'),
    'FAILED_NETWORK': ('Erro: backend fora do ar', 'red'),
    'FAILED_API': ('Erro no envio', 'red'),
    'FAILED_FETCH': ('Erro ao buscar URL', 'red'),
    'FAILED_NO_URL': ('Erro: sem URL', 'red'),
    'EXPIRED': ('Expirada (não enviada)', 'gray'),
}
STATE_LABEL = {
    'open': ('Conectada', 'green'),
    'connecting': ('Conectando…', 'blue'),
    'qr_required': ('Aguardando QR', 'blue'),
    'closed': ('Reconectando…', 'orange'),
    'loggedOut': ('Deslogada (precisa de QR)', 'red'),
    'forbidden': ('Bloqueada pelo WhatsApp', 'red'),
    'NOT_INIT': ('Não iniciada', 'gray'),
}


@asynccontextmanager
async def lifespan(app):
    if not PAINEL_PASSWORD:
        raise RuntimeError('Defina PAINEL_PASSWORD (arquivo .env).')
    core.start()
    yield
    core.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount('/static', StaticFiles(directory=os.path.join(BASE, 'static')), name='static')
templates = Jinja2Templates(directory=os.path.join(BASE, 'templates'))
templates.env.globals['state_label'] = lambda s: STATE_LABEL.get(s, (s or '?', 'gray'))
security = HTTPBasic(realm='Disparador WhatsApp')


def auth(credentials: HTTPBasicCredentials = Depends(security)):
    ok_user = secrets.compare_digest(credentials.username.encode(), PAINEL_USER.encode())
    ok_pass = secrets.compare_digest(credentials.password.encode(), PAINEL_PASSWORD.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail='Usuário ou senha inválidos',
                            headers={'WWW-Authenticate': 'Basic realm="Disparador WhatsApp"'})


@app.middleware('http')
async def same_origin_posts(request: Request, call_next):
    # Com login por Basic Auth o navegador reenvia a senha sozinho, então um site de
    # terceiros poderia disparar um POST aqui (CSRF). Só aceitamos POST vindo do próprio painel.
    if request.method == 'POST':
        origin = request.headers.get('origin') or request.headers.get('referer')
        host = request.headers.get('x-forwarded-host') or request.headers.get('host')
        if not origin or urlparse(origin).netloc != host:
            return Response('Requisição de outra origem bloqueada.', status_code=403)
    return await call_next(request)


def check_session_id(session_id):
    if not SESSION_ID_RE.match(session_id or ''):
        raise HTTPException(400, 'ID de sessão inválido: use letras, números, _ ou - (até 40 caracteres).')
    return session_id


def flash_redirect(url, msg=None, kind='ok'):
    from urllib.parse import quote
    if msg:
        url += ('&' if '?' in url else '?') + f'msg={quote(msg)}&kind={kind}'
    return RedirectResponse(url, status_code=303)


def all_sessions():
    """Junta as sessões do banco com o estado ao vivo do backend."""
    try:
        live = core.backend_sessions()
        backend_ok = True
    except BackendError:
        live, backend_ok = {}, False
    ids = sorted({s['id'] for s in core.list_db_sessions()} | set(live))
    rows = []
    for sid in ids:
        info = live.get(sid, {})
        state = info.get('state', 'NOT_INIT') if backend_ok else 'desconhecido'
        down = info.get('downSince')
        rows.append({'id': sid, 'state': state, 'last_code': info.get('lastStatusCode'),
                     'down_since': datetime.datetime.fromisoformat(down.replace('Z', '+00:00')).astimezone(core.TZ).strftime('%d/%m %H:%M') if down else None})
    return rows, backend_ok


# --- Páginas ---

@app.get('/favicon.ico', include_in_schema=False)
def favicon():
    # Navegadores pedem /favicon.ico sozinhos; sem esta rota a resposta seria 401 (pede senha).
    return RedirectResponse('/static/favicon.svg', status_code=301)


@app.get('/healthz', include_in_schema=False)
def healthz():
    return {'ok': True}


@app.get('/', response_class=HTMLResponse, dependencies=[Depends(auth)])
def index(request: Request):
    sessions, backend_ok = all_sessions()
    return templates.TemplateResponse(request, 'index.html', {
        'sessions': sessions, 'backend_ok': backend_ok, 'logs': list(core.log_buffer)[-80:][::-1],
    })


@app.post('/sessoes/nova', dependencies=[Depends(auth)])
def new_session(session_id: str = Form(...)):
    session_id = check_session_id(session_id.strip())
    return RedirectResponse(f'/sessoes/{session_id}/conectar', status_code=303)


@app.get('/sessoes/{session_id}/conectar', response_class=HTMLResponse, dependencies=[Depends(auth)])
def connect_page(request: Request, session_id: str):
    check_session_id(session_id)
    return templates.TemplateResponse(request, 'conectar.html', {'session_id': session_id})


@app.get('/api/sessoes/{session_id}/estado', dependencies=[Depends(auth)])
def session_poll(session_id: str):
    """Inicia (se preciso) e devolve o estado da sessão + QR em SVG gerado aqui mesmo."""
    check_session_id(session_id)
    try:
        r = core.start_session(session_id)
    except BackendError as e:
        return JSONResponse({'state': 'erro', 'error': str(e)})
    state, qr = r.get('state'), r.get('qrCode')
    if state == 'open':
        core.upsert_session(session_id, 'open')
    qr_svg = None
    if qr and state == 'qr_required':
        img = qrcode.make(qr, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
        buf = io.BytesIO()
        img.save(buf)
        qr_svg = buf.getvalue().decode()
    label, color = STATE_LABEL.get(state, (state, 'gray'))
    return {'state': state, 'label': label, 'color': color, 'qr_svg': qr_svg}


@app.post('/sessoes/{session_id}/limpar', dependencies=[Depends(auth)])
def reset_session(session_id: str):
    check_session_id(session_id)
    try:
        core.reset_session(session_id)
    except BackendError as e:
        return flash_redirect('/', f'Erro ao limpar conexão: {e}', 'erro')
    return flash_redirect('/', f'Conexão de {session_id} limpa. Clique em "Conectar" para gerar um QR novo. Agendamentos mantidos.')


@app.post('/sessoes/verificar', dependencies=[Depends(auth)])
def check_now():
    core.check_all_sessions_status()
    return flash_redirect('/', 'Status das sessões verificado.')


@app.get('/agendar', response_class=HTMLResponse, dependencies=[Depends(auth)])
def schedule_page(request: Request):
    sessions, backend_ok = all_sessions()
    try:
        groups = sorted(core.group_jids())
    except BackendError:
        groups = []
    return templates.TemplateResponse(request, 'agendar.html', {
        'open_sessions': [s['id'] for s in sessions if s['state'] == 'open'],
        'groups': groups, 'backend_ok': backend_ok,
        'default_date': core.now().strftime('%Y-%m-%dT%H:%M'),
        'form': {},
    })


@app.post('/agendar', response_class=HTMLResponse, dependencies=[Depends(auth)])
def schedule_submit(request: Request,
                    session_id: str = Form(''), destino: str = Form(''), url: str = Form(''),
                    mensagem: str = Form(''), modo: str = Form('unico'), data_hora: str = Form(''),
                    horarios_semana: str = Form(''), horarios_fds: str = Form('')):
    try:
        groups = core.group_jids()
    except BackendError:
        groups = {}
    try:
        if modo == 'unico':
            try:
                dt = datetime.datetime.strptime(data_hora, '%Y-%m-%dT%H:%M')
            except ValueError:
                raise ValueError('Informe a data e a hora do envio.')
            mid = core.create_scheduled(session_id, destino, mensagem, url, dt.strftime(core.TIME_FORMAT), groups=groups)
        else:
            mid = core.create_scheduled(session_id, destino, mensagem, url, None, horarios_semana, horarios_fds, groups=groups)
    except (ValueError, requests.RequestException) as e:
        sessions, backend_ok = all_sessions()
        return templates.TemplateResponse(request, 'agendar.html', {
            'open_sessions': [s['id'] for s in sessions if s['state'] == 'open'],
            'groups': sorted(groups), 'backend_ok': backend_ok,
            'default_date': data_hora or core.now().strftime('%Y-%m-%dT%H:%M'),
            'error': str(e),
            'form': {'session_id': session_id, 'destino': destino, 'url': url, 'mensagem': mensagem,
                     'modo': modo, 'horarios_semana': horarios_semana, 'horarios_fds': horarios_fds},
        }, status_code=400)
    return flash_redirect('/agendamentos', f'Agendamento {mid} criado.')


@app.get('/api/preview', dependencies=[Depends(auth)])
async def preview(url: str):
    if not url.startswith(('http://', 'https://')):
        return JSONResponse({'error': 'A URL deve começar com http:// ou https://'}, status_code=400)
    try:
        text = await run_in_threadpool(core.fetch_url_as_message, url)
    except requests.RequestException as e:
        return JSONResponse({'error': f'Erro ao buscar a URL: {e}'}, status_code=400)
    return {'message': text or '(Nenhum conteúdo encontrado no HTML)'}


RUN_INFO = {
    core.RUN_SENT: ('Enviado', 'green', '✓'),
    core.RUN_NO_NEWS: ('Sem notícias', 'gray', '–'),
    core.RUN_SESSION_DOWN: ('Conta desconectada', 'orange', '!'),
    core.RUN_FETCH_FAILED: ('Falha ao buscar URL', 'red', '✗'),
    core.RUN_ERROR: ('Erro no envio', 'red', '✗'),
}
RUN_PROBLEMS = (core.RUN_SESSION_DOWN, core.RUN_FETCH_FAILED, core.RUN_ERROR)


def summarize_times(times_str):
    """Resumo legível de uma lista de horários: intervalos regulares viram 'início → fim · a cada N min'."""
    try:
        times = sorted(core.parse_times(times_str))
    except ValueError:
        return {'short': times_str, 'all': times_str, 'count': 0}
    if not times:
        return None
    mins = [int(t[:2]) * 60 + int(t[3:]) for t in times]
    steps = {b - a for a, b in zip(mins, mins[1:])}
    full = ', '.join(times)
    if len(times) >= 4 and len(steps) == 1:
        step = steps.pop()
        every = f'{step // 60} h' if step % 60 == 0 else f'{step} min'
        short = f'{times[0]} → {times[-1]} · a cada {every}'
    elif len(times) <= 6:
        short = full
    else:
        short = ', '.join(times[:5]) + f' … +{len(times) - 5}'
    return {'short': short, 'all': full, 'count': len(times)}


def fmt_dt(value, today):
    if not value:
        return None
    dt = value if isinstance(value, datetime.datetime) else datetime.datetime.strptime(value, core.TIME_FORMAT)
    if dt.date() == today:
        return dt.strftime('%H:%M')
    if dt.date() == today + datetime.timedelta(days=1):
        return 'amanhã ' + dt.strftime('%H:%M')
    return dt.strftime('%d/%m %H:%M')


def run_view(run, today):
    label, color, icon = RUN_INFO.get(run['status'], (run['status'], 'gray', '?'))
    return {'label': label, 'color': color, 'icon': icon, 'when': fmt_dt(run['run_at'], today), 'detail': run['detail'] or ''}


@app.get('/agendamentos', response_class=HTMLResponse, dependencies=[Depends(auth)])
def list_page(request: Request):
    now = core.now()
    today = now.date()
    today_str = today.strftime('%Y-%m-%d')

    with core.db() as c:
        last_runs = {r['message_id']: dict(r) for r in c.execute(
            'SELECT r.* FROM send_runs r JOIN (SELECT message_id, MAX(id) AS mid FROM send_runs GROUP BY message_id) m '
            'ON r.id = m.mid')}
        today_counts = {}
        for r in c.execute('SELECT message_id, status, COUNT(*) AS n FROM send_runs WHERE run_at >= ? '
                           'GROUP BY message_id, status', (today_str,)):
            today_counts.setdefault(r['message_id'], {})[r['status']] = r['n']
        history = {}
        for r in c.execute('SELECT * FROM send_runs WHERE run_at >= ? ORDER BY id DESC',
                           ((now - datetime.timedelta(days=2)).strftime(core.TIME_FORMAT),)):
            lst = history.setdefault(r['message_id'], [])
            if len(lst) < 15:
                lst.append(run_view(r, today))

    try:
        live = core.backend_sessions()
    except BackendError:
        live = {}

    rows = []
    totals = {'active': 0, 'sent': 0, 'no_news': 0, 'problems': 0, 'next_hour': 0}
    for r in core.list_scheduled():
        mid = r['id']
        counts = today_counts.get(mid, {})
        sent, no_news = counts.get(core.RUN_SENT, 0), counts.get(core.RUN_NO_NEWS, 0)
        problems = sum(counts.get(s, 0) for s in RUN_PROBLEMS)
        nxt = core.next_run(mid)
        active = r['sent_status'] == 'PENDING'
        totals['active'] += active
        totals['sent'] += sent
        totals['no_news'] += no_news
        totals['problems'] += problems
        if nxt and nxt - now <= datetime.timedelta(hours=1):
            totals['next_hour'] += 1

        if r['is_recurring']:
            wk, we = summarize_times(r['weekday_times']), summarize_times(r['weekend_times'])
            if wk and we and wk['all'] == we['all']:
                schedule = [('Todo dia', wk)]
            else:
                schedule = [(lbl, x) for lbl, x in (('Seg–Sex', wk), ('Sáb–Dom', we)) if x]
        else:
            schedule = [('Uma vez', {'short': fmt_dt(r['scheduled_time'], today), 'all': r['scheduled_time'], 'count': 1})]

        last = run_view(last_runs[mid], today) if mid in last_runs else None
        if not active:
            label, color = STATUS_MAP.get(r['sent_status'], (r['sent_status'], 'gray'))
            health = {'key': 'inactive', 'label': label, 'color': color}
        elif last and last_runs[mid]['status'] in RUN_PROBLEMS:
            health = {'key': 'problem', 'label': 'Com problema', 'color': 'red'}
        elif live.get(r['session_id'], {}).get('state') not in (None, 'open'):
            health = {'key': 'problem', 'label': 'Conta desconectada', 'color': 'orange'}
        elif last:
            health = {'key': 'ok', 'label': 'OK', 'color': 'green'}
        else:
            health = {'key': 'waiting', 'label': 'Aguardando 1º envio', 'color': 'blue'}

        rows.append({
            **r, 'schedule': schedule, 'last': last, 'health': health,
            'sent_today': sent, 'no_news_today': no_news, 'problems_today': problems,
            'next': fmt_dt(nxt, today), 'next_sort': nxt.isoformat() if nxt else '9999',
            'history': history.get(mid, []),
        })

    order = {'problem': 0, 'waiting': 1, 'ok': 2, 'inactive': 3}
    rows.sort(key=lambda x: (order[x['health']['key']], x['next_sort'], x['group_name']))
    accounts = sorted({r['session_id'] for r in rows})
    return templates.TemplateResponse(request, 'agendamentos.html', {
        'rows': rows, 'totals': totals, 'accounts': accounts, 'now': now.strftime('%H:%M'),
    })


@app.post('/agendamentos/{message_id}/enviar', dependencies=[Depends(auth)])
def send_now(message_id: int):
    try:
        started = core.send_now(message_id)
    except ValueError as e:
        return flash_redirect('/agendamentos', str(e), 'erro')
    if not started:
        return flash_redirect('/agendamentos', f'O agendamento #{message_id} já está sendo enviado.', 'erro')
    return flash_redirect('/agendamentos', f'Envio do agendamento #{message_id} iniciado. O resultado aparece no histórico dele em alguns segundos.')


@app.post('/agendamentos/{message_id}/excluir', dependencies=[Depends(auth)])
def delete_job(message_id: int):
    core.delete_scheduled(message_id)
    return flash_redirect('/agendamentos', f'Agendamento {message_id} excluído.')


@app.get('/api/logs', dependencies=[Depends(auth)])
def logs():
    return list(core.log_buffer)[-200:][::-1]
