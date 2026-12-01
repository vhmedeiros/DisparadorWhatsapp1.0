"""Importa agendamentos recorrentes de um relatório .md (scheduled_messages_report.md).

Uso (na VM):
    docker compose exec painel python -m app.importar /data/scheduled_messages_report.md            # simulação
    docker compose exec painel python -m app.importar /data/scheduled_messages_report.md --aplicar  # grava
    docker compose restart painel                                                                   # carrega os novos

- Cada grupo é procurado pelo NOME dentro da própria conta (sessão) do agendamento.
- Pode rodar quantas vezes quiser: o que já existe (mesma conta, grupo, URL e horários) é pulado.
  Assim, quando outra conta for conectada, basta rodar de novo.
- Contas não conectadas e grupos não encontrados aparecem no relatório final.
"""

import argparse
import re
import sys
import unicodedata

from . import core

ENTRY_RE = re.compile(r'^### \d+\.\s*(?P<titulo>.*)$')
FIELD_RE = re.compile(r'^- \*\*(?P<campo>[a-z_]+):\*\*\s*(?P<valor>.*)$')


def normalize(name):
    """Compara nomes de grupo ignorando maiúsculas, acentos combinados e espaços repetidos."""
    name = unicodedata.normalize('NFC', name or '').strip().lower()
    return re.sub(r'\s+', ' ', name)


def parse_report(path):
    """Lê o .md. Valores entre crases podem ocupar várias linhas (listas de horários longas)."""
    entries, cur = [], None
    pending_field, pending = None, []   # valor entre crases ainda aberto

    def store(field, value):
        value = value.strip()
        if len(value) >= 2 and value.startswith('`') and value.endswith('`'):
            value = value[1:-1]
        cur[field] = value.strip()

    with open(path, encoding='utf-8') as fh:
        for raw in fh:
            line = raw.rstrip('\n')
            if pending_field:
                pending.append(line.strip())
                if line.rstrip().endswith('`'):
                    store(pending_field, ' '.join(pending))
                    pending_field, pending = None, []
                continue
            m = ENTRY_RE.match(line)
            if m:
                cur = {'titulo': m.group('titulo').strip()}
                entries.append(cur)
                continue
            m = FIELD_RE.match(line)
            if m and cur is not None:
                field, value = m.group('campo'), m.group('valor').strip()
                if value.startswith('`') and not (len(value) >= 2 and value.endswith('`')):
                    pending_field, pending = field, [value]
                else:
                    store(field, value)
    return entries


def clean_times(value):
    if not value or value.strip() in ('-', 'N/A'):
        return ''
    return ','.join(core.parse_times(value.replace('\n', ' ')))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('arquivo', help='caminho do scheduled_messages_report.md')
    ap.add_argument('--aplicar', action='store_true', help='grava no banco (sem isso, só simula)')
    args = ap.parse_args()

    core.init_db()
    entries = parse_report(args.arquivo)
    print(f'{len(entries)} agendamento(s) no arquivo.\n')

    try:
        live = core.backend_sessions()
    except core.BackendError as e:
        sys.exit(f'ERRO: {e}')

    groups_by_session = {}
    def groups_for(session_id):
        if session_id not in groups_by_session:
            if live.get(session_id, {}).get('state') != 'open':
                groups_by_session[session_id] = None
            else:
                data = core.backend('GET', f'/groups?sessionId={session_id}', timeout=90)
                index = {}
                for g in data:
                    index.setdefault(normalize(g['subject']), []).append(g['jid'])
                groups_by_session[session_id] = index
        return groups_by_session[session_id]

    with core.db() as c:
        rows = list(c.execute("SELECT * FROM scheduled_messages WHERE is_recurring = 1 AND sent_status = 'PENDING'"))
    # Normaliza os horários do banco: os vindos do Windows têm espaços e quebras de linha.
    existing = set()
    for r in rows:
        try:
            existing.add((r['session_id'], r['jid'], (r['url_source'] or '').strip(),
                          clean_times(r['weekday_times']), clean_times(r['weekend_times'])))
        except ValueError:
            pass

    created, skipped, sem_sessao, sem_grupo, invalidos, ambiguos = [], [], [], [], [], []
    for n, e in enumerate(entries, 1):
        session_id = e.get('session_id', '').strip()
        group_name = e.get('group_name') or e.get('titulo', '')
        url = (e.get('url_source') or '').strip()
        label = f'[{session_id}] {group_name}'
        try:
            wk, we = clean_times(e.get('weekday_times')), clean_times(e.get('weekend_times'))
        except ValueError as err:
            invalidos.append(f'{label}: {err}')
            continue
        if not url or not (wk or we):
            invalidos.append(f'{label}: sem URL ou sem horários')
            continue

        index = groups_for(session_id)
        if index is None:
            sem_sessao.append(label)
            continue
        jids = index.get(normalize(group_name))
        if not jids:
            sem_grupo.append(label)
            continue
        if len(jids) > 1:
            ambiguos.append(f'{label}: {len(jids)} grupos com esse nome na conta ({", ".join(jids)})')
            continue
        jid = jids[0]

        key = (session_id, jid, url, wk, we)
        if key in existing:
            skipped.append(label)
            continue
        existing.add(key)
        if args.aplicar:
            with core.db() as c:
                c.execute(
                    'INSERT INTO scheduled_messages (session_id, group_name, jid, message, scheduled_time, is_recurring, '
                    'url_source, weekday_times, weekend_times, last_sent_time) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)',
                    (session_id, normalize(group_name), jid, '', core.now().strftime('%Y-%m-%d') + f' {(wk or we)[:5]}:00',
                     url, wk, we, 'N/A'))
        created.append(f'{label}  Seg-Sex: {wk or "-"} | Sáb-Dom: {we or "-"}')

    verbo = 'CRIADOS' if args.aplicar else 'SERIAM CRIADOS (simulação)'
    print(f'== {verbo}: {len(created)}')
    for x in created:
        print('  +', x)
    print(f'\n== Já existiam (pulados): {len(skipped)}')
    for title, items in (('Conta NÃO conectada (rode de novo depois de conectar)', sem_sessao),
                         ('Grupo NÃO encontrado na conta', sem_grupo),
                         ('Grupo com nome repetido na conta (não importado)', ambiguos),
                         ('Inválidos', invalidos)):
        if items:
            print(f'\n== {title}: {len(items)}')
            for x in items:
                print('  -', x)
    if args.aplicar and created:
        print('\nAgora rode:  docker compose restart painel   (para o agendador carregar os novos)')
    elif not args.aplicar:
        print('\nNada foi gravado. Para gravar, rode de novo com --aplicar')


if __name__ == '__main__':
    main()
