import makeWASocket, { 
    useMultiFileAuthState, 
    DisconnectReason,
    fetchLatestBaileysVersion,
    fetchLatestWaWebVersion,
} from '@whiskeysockets/baileys'; 
import express from 'express';
import bodyParser from 'body-parser';
import async from 'async'; 
import path from 'path';
import fs from 'fs';
import util from 'util';
import dns from 'dns';
import net from 'net';
import pino from 'pino';

// --- Ajuste de rede (servidor sem rota IPv6 + path MTU reduzida) ---
// O "Happy Eyeballs" (autoSelectFamily) do Node tenta IPv6, não há rota (ENETUNREACH),
// e o handshake TLS do WebSocket do WhatsApp trava -> erro 408. Forçamos IPv4 primeiro
// e desligamos o autoSelectFamily. Se algum dia houver IPv6 funcional, é só remover isto.
dns.setDefaultResultOrder('ipv4first');
if (typeof net.setDefaultAutoSelectFamily === 'function') {
    net.setDefaultAutoSelectFamily(false);
}

// --- Variáveis de Caminho para Módulos ES (.mjs) ---
import { fileURLToPath } from 'url';
const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
// Pasta onde ficam credenciais (auth_info_*), logs e wa_version.json.
// No Windows continua sendo a pasta do projeto; no Docker é um volume (DATA_DIR=/data).
const DATA_DIR = process.env.DATA_DIR || __dirname;
fs.mkdirSync(DATA_DIR, { recursive: true });
// --------------------------------------------------------

// --- Configurações de Alerta ---
// Configuráveis pelo .env (ADMIN_SESSION_ID / ALERT_TARGET_JID); vazio = valores abaixo.
const ADMIN_SESSION_ID = process.env.ADMIN_SESSION_ID || 'WhatsAdmin';
const ALERT_TARGET_JID = process.env.ALERT_TARGET_JID || '5561998883036@s.whatsapp.net';

// --- Rotação de Logs (pino-roll: rotação diária, mantendo os últimos 7 arquivos) ---
// Sem permissão de escrita na pasta de dados, nada funciona (credenciais, logs). Avisa claro e sai.
try {
    fs.accessSync(DATA_DIR, fs.constants.W_OK);
} catch (e) {
    console.error(`[BOOT] ERRO: sem permissão de escrita em ${DATA_DIR} (usuário uid ${process.getuid?.()}).`);
    console.error('[BOOT] Na VM, rode na pasta do projeto: sudo chown -R 1000:1000 data   e depois: docker compose up -d');
    process.exit(1);
}

// Se o arquivo de log falhar, o servidor continua (só com o console).
let fileLogEnabled = true;
const logStream = pino.transport({
    target: 'pino-roll',
    options: {
        file: path.join(DATA_DIR, 'logs', 'app'),
        frequency: 'daily',
        mkdir: true,
        limit: { count: 7 },
        extension: '.log',
    },
});

// Espelha tudo que seria impresso no console para o arquivo de log rotacionado.
const originalLog = console.log.bind(console);
const originalInfo = console.info.bind(console);
const originalWarn = console.warn.bind(console);
const originalError = console.error.bind(console);

function formatLogArgs(args) {
    return args
        .map((a) => (typeof a === 'string' ? a : util.inspect(a, { depth: 4, breakLength: Infinity })))
        .join(' ');
}

// --- Filtro de ruído do libsignal ("Bad MAC") ---
// Essas mensagens vêm direto do console.error do libsignal (recebimento de mensagens
// que não puderam ser decriptadas). Não afetam o ENVIO, mas inundam o log.
// Estratégia: registra a 1ª ocorrência e, depois, no máximo 1 resumo por minuto.
const badMacState = { lastLog: 0, suppressed: 0 };

function classifyBadMac(text) {
    if (text.includes('Failed to decrypt message with any known session')) return 'start';
    if (text.includes('Bad MAC')) return 'cont';
    return null;
}

function writeLogLine(level, text, args, original) {
    const line = `[${new Date().toISOString()}] [${level}] ${text}`;
    if (original) original(...args);
    if (!fileLogEnabled) return;
    try {
        logStream.write(line + '\n');
    } catch (e) {
        disableFileLog(e);
    }
}

// Antes, uma falha no log gerava erro -> o handler de erro tentava logar -> novo erro (loop infinito).
function disableFileLog(err) {
    if (!fileLogEnabled) return;
    fileLogEnabled = false;
    originalError(`[LOGGER] Log em arquivo DESATIVADO (${err?.message || err}). Seguindo só com o console (docker logs).`);
}
logStream.on('error', disableFileLog);

function teeToLogFile(level, original, args) {
    const text = formatLogArgs(args);
    const kind = classifyBadMac(text);

    if (kind) {
        if (kind === 'cont') return; // continuação (stack) do Bad MAC: sempre ignorada
        const now = Date.now();
        if (now - badMacState.lastLog >= 60000) {
            const suffix = badMacState.suppressed > 0
                ? ` [${badMacState.suppressed} ocorrências de "Bad MAC" suprimidas no último minuto]`
                : '';
            badMacState.lastLog = now;
            badMacState.suppressed = 0;
            writeLogLine(level, text + suffix, args, original);
        } else {
            badMacState.suppressed++;
        }
        return;
    }

    writeLogLine(level, text, args, original);
}

console.log = (...args) => teeToLogFile('LOG', originalLog, args);
console.info = (...args) => teeToLogFile('INFO', originalInfo, args);
console.warn = (...args) => teeToLogFile('WARN', originalWarn, args);
console.error = (...args) => teeToLogFile('ERROR', originalError, args);

// Logger interno do Baileys (silencioso para não poluir o log da aplicação).
const logger = pino({ level: 'silent' });
const app = express();
const port = Number(process.env.PORT) || 3000;

app.use(bodyParser.json());

// -----------------------------

const sessions = {};
const groupJidsCache = {}; 

// --- Backoff Exponencial com Jitter (evita "reconnect storm") ---
function getReconnectDelay(attempt) {
    // 5s → 10s → 20s → 40s → ... até o teto de 5 minutos
    const base = Math.min(5000 * Math.pow(2, attempt - 1), 300000);
    // Jitter de ±20% para que as sessões não reconectem todas no mesmo instante
    const jitter = base * 0.2 * (Math.random() * 2 - 1);
    return Math.round(base + jitter);
}

// --- Resolução da versão do WhatsApp Web ---
// CAUSA do erro 405 "Connection Failure": o WhatsApp rejeita no handshake clientes com versão
// antiga. O fetchLatestBaileysVersion() lê um JSON do repositório do Baileys no GitHub, que
// fica DESATUALIZADO (ex.: 2.3000.1043857760 enquanto o WA Web já estava em 2.3000.1056665813).
// Solução: buscar a versão direto do web.whatsapp.com (fetchLatestWaWebVersion), com
// fallback para a última versão que conectou (salva em disco) e só então o GitHub.
const WA_VERSION_FILE = path.join(DATA_DIR, 'wa_version.json');
const WA_VERSION_TTL_MS = 60 * 60 * 1000; // revalida a cada 1h
let waVersionCache = null; // { version, source, fetchedAt }
let waVersionPending = null;

function readSavedWaVersion() {
    try {
        const data = JSON.parse(fs.readFileSync(WA_VERSION_FILE, 'utf8'));
        if (Array.isArray(data.version) && data.version.length === 3) return data.version;
    } catch (e) { /* sem arquivo ainda */ }
    return null;
}

function saveWorkingWaVersion(version) {
    try {
        const saved = readSavedWaVersion();
        if (saved && saved.join('.') === version.join('.')) return;
        fs.writeFileSync(WA_VERSION_FILE, JSON.stringify({ version, savedAt: new Date().toISOString() }, null, 2));
    } catch (e) {
        console.error(`[WA-VERSION] Falha ao salvar versão: ${e.message}`);
    }
}

function compareVersions(a, b) {
    for (let i = 0; i < 3; i++) if (a[i] !== b[i]) return a[i] - b[i];
    return 0;
}

async function fetchWaVersionFresh() {
    const live = await fetchLatestWaWebVersion({ timeout: 10000 });
    if (live.isLatest) return { version: live.version, source: 'web.whatsapp.com' };
    console.log(`[WA-VERSION] Falha ao buscar no web.whatsapp.com: ${live.error?.message || live.error}`);

    // Fallback: a maior entre a última que conectou e a do GitHub
    const candidates = [];
    const saved = readSavedWaVersion();
    if (saved) candidates.push({ version: saved, source: 'última que conectou (wa_version.json)' });
    const gh = await fetchLatestBaileysVersion({ timeout: 10000 });
    candidates.push({ version: gh.version, source: gh.isLatest ? 'GitHub do Baileys' : 'embutida no pacote' });
    candidates.sort((x, y) => compareVersions(y.version, x.version));
    return candidates[0];
}

async function getWaVersion({ forceRefresh = false } = {}) {
    const fresh = waVersionCache && (Date.now() - waVersionCache.fetchedAt) < WA_VERSION_TTL_MS;
    if (!forceRefresh && fresh) return waVersionCache;
    if (!waVersionPending) {
        waVersionPending = fetchWaVersionFresh()
            .then((r) => {
                waVersionCache = { ...r, fetchedAt: r.source === 'web.whatsapp.com' ? Date.now() : 0 };
                console.log(`[WA-VERSION] Usando ${r.version.join('.')} (fonte: ${r.source})`);
                return waVersionCache;
            })
            .finally(() => { waVersionPending = null; });
    }
    return waVersionPending;
}

// --- Fila de mensagens (inalterado) ---
const sendQueue = async.queue(async (task) => {
    const { sessionId, jid, message } = task;
    const session = sessions[sessionId];

    if (!session || session.state !== 'open') {
        console.error(`[${sessionId}] Tentativa de envio falhou: Sessão não está aberta.`);
        throw new Error(`Sessão ${sessionId} não está aberta.`); 
    }

    try {
        console.log(`[${sessionId}] Enviando para ${jid}...`);
        const sendResult = await session.conn.sendMessage(jid, { text: message }); 
        console.log(`[${sessionId}] Sucesso no envio para ${jid}.`);
        return sendResult; 
    } catch (e) {
        console.error(`[${sessionId}] Erro no envio para ${jid}:`, e);
        throw e; 
    }
}, 1);

// --- Monitor de saúde das sessões + alertas ---
// Avisa no WhatsApp (via sessão admin) quando uma conta pareada fica fora do ar por muito
// tempo ou recebe 405 seguidos (versão rejeitada), e avisa de novo quando ela volta.
// Se a própria sessão admin estiver fora, os alertas ficam pendentes e são enviados
// assim que ela reconectar.
const ALERT_DOWN_AFTER_MS = 30 * 60 * 1000;   // fora do ar há 30 min -> alerta
const ALERT_REPEAT_MS = 6 * 60 * 60 * 1000;   // repete o alerta a cada 6h se continuar fora
const ALERT_CONSECUTIVE_405 = 3;              // 3 erros 405 seguidos -> alerta imediato
const health = {};          // sessionId -> { downSince, consecutive405, lastAlertAt, lastStatusCode }
const pendingAlerts = [];   // alertas que não puderam ser enviados (admin fora do ar)

function getHealth(sessionId) {
    if (!health[sessionId]) health[sessionId] = { downSince: null, consecutive405: 0, lastAlertAt: 0, lastStatusCode: null };
    return health[sessionId];
}

function formatDuration(ms) {
    const min = Math.round(ms / 60000);
    if (min < 60) return `${min} min`;
    return `${Math.floor(min / 60)}h${String(min % 60).padStart(2, '0')}`;
}

async function sendAdminMessage(text) {
    const adminSession = sessions[ADMIN_SESSION_ID];
    if (!adminSession || adminSession.state !== 'open') {
        pendingAlerts.push({ text, createdAt: Date.now() });
        if (pendingAlerts.length > 20) pendingAlerts.shift();
        console.error(`[ALERTA] Sessão admin "${ADMIN_SESSION_ID}" fora do ar. Alerta guardado para envio posterior: ${text.split('\n')[0]}`);
        return false;
    }
    try {
        await adminSession.conn.sendMessage(ALERT_TARGET_JID, { text });
        console.log(`[ALERTA] Enviado para ${ALERT_TARGET_JID}: ${text.split('\n')[0]}`);
        return true;
    } catch (e) {
        pendingAlerts.push({ text, createdAt: Date.now() });
        console.error(`[ALERTA] Erro ao enviar alerta: ${e.message}`);
        return false;
    }
}

async function flushPendingAlerts() {
    if (!pendingAlerts.length) return;
    const items = pendingAlerts.splice(0, pendingAlerts.length);
    const body = items
        .map((a) => `• (${new Date(a.createdAt).toLocaleString('pt-BR')}) ${a.text}`)
        .join('\n\n');
    await sendAdminMessage(`📬 Alertas pendentes (gerados enquanto a sessão admin estava fora do ar):\n\n${body}`);
}

function sessionDownAlert(sessionId, h, reason) {
    const sinceTxt = h.downSince ? ` há ${formatDuration(Date.now() - h.downSince)}` : '';
    return `🚨 ALERTA: a sessão *${sessionId}* está sem conexão${sinceTxt}.
Motivo: ${reason}
Último código de erro: ${h.lastStatusCode ?? 'desconhecido'}
O servidor continua tentando reconectar sozinho. Mensagens agendadas para esta sessão NÃO estão sendo enviadas.`;
}

function maybeAlertDown(sessionId, reason) {
    const h = getHealth(sessionId);
    const now = Date.now();
    if (h.lastAlertAt && now - h.lastAlertAt < ALERT_REPEAT_MS) return;
    h.lastAlertAt = now;
    sendAdminMessage(sessionDownAlert(sessionId, h, reason));
}

// Chamado em toda queda de conexão de uma sessão já pareada.
function onSessionDown(sessionId, statusCode) {
    const h = getHealth(sessionId);
    if (!h.downSince) h.downSince = Date.now();
    h.lastStatusCode = statusCode;
    h.consecutive405 = statusCode === 405 ? h.consecutive405 + 1 : 0;
    if (h.consecutive405 === ALERT_CONSECUTIVE_405) {
        maybeAlertDown(sessionId, `${ALERT_CONSECUTIVE_405} erros 405 seguidos (WhatsApp recusando a versão do cliente). Pode ser preciso atualizar o Baileys.`);
    }
}

// Chamado quando a sessão conecta.
function onSessionUp(sessionId) {
    const h = getHealth(sessionId);
    const wasAlerted = h.lastAlertAt > 0;
    const downFor = h.downSince ? Date.now() - h.downSince : 0;
    h.downSince = null;
    h.consecutive405 = 0;
    h.lastAlertAt = 0;
    if (sessionId === ADMIN_SESSION_ID) flushPendingAlerts();
    if (wasAlerted) sendAdminMessage(`✅ A sessão *${sessionId}* reconectou após ${formatDuration(downFor)} fora do ar.`);
}

// Verificação periódica: alerta sessões fora do ar há mais de ALERT_DOWN_AFTER_MS.
setInterval(() => {
    const now = Date.now();
    for (const [sessionId, h] of Object.entries(health)) {
        const s = sessions[sessionId];
        if (!h.downSince || (s && s.state === 'open')) continue;
        if (s && (s.state === 'loggedOut' || s.state === 'forbidden')) continue; // já alertado na desconexão permanente
        if (now - h.downSince >= ALERT_DOWN_AFTER_MS) {
            maybeAlertDown(sessionId, `fora do ar há mais de ${formatDuration(ALERT_DOWN_AFTER_MS)}.`);
        }
    }
}, 60 * 1000).unref();

// --- Alerta de desconexão permanente (logout / banimento) ---
async function sendConnectionAlert(disconnectedSessionId, reason = 'Logged Out') {
    console.log(`[ALERTA] Tentando enviar aviso sobre a desconexão de: ${disconnectedSessionId}`);
    
    if (!ADMIN_SESSION_ID || !ALERT_TARGET_JID) {
        console.warn('[ALERTA] ADMIN_SESSION_ID ou ALERT_TARGET_JID não configurados. Alerta não enviado.');
        return;
    }

    if (disconnectedSessionId === ADMIN_SESSION_ID) {
        console.error(`[ALERTA] A sessão admin ("${ADMIN_SESSION_ID}") foi a que se desconectou; o alerta será enviado quando ela for pareada de novo.`);
    }

    const alertMessage = `🚨 ALERTA DE DESCONEXÃO 🚨

A sessão do WhatsApp com ID: *${disconnectedSessionId}*
foi desconectada permanentemente (Status: ${reason}).

É necessário escanear um novo QR Code para esta sessão através do app Python.`;

    await sendAdminMessage(alertMessage);
}

// Ao deslogar, as credenciais antigas ficam inválidas: se continuarem na pasta, toda nova
// tentativa cai com 401 na hora e o QR Code nunca aparece. Movemos a pasta para um backup
// (o prefixo "backup_" impede que o auto-start do boot a reconheça como sessão).
function archiveAuthDir(sessionId) {
    const authDir = path.join(DATA_DIR, `auth_info_${sessionId}`);
    if (!fs.existsSync(authDir)) return;
    const stamp = new Date().toISOString().replace(/[:.]/g, '-');
    const backupDir = path.join(DATA_DIR, `backup_auth_info_${sessionId}_${stamp}`);
    try {
        fs.renameSync(authDir, backupDir);
        console.log(`[${sessionId}] Credenciais inválidas movidas para ${path.basename(backupDir)}. O próximo início vai gerar um QR Code novo.`);
    } catch (e) {
        console.error(`[${sessionId}] Falha ao mover credenciais inválidas: ${e.message}`);
    }
}

// --- Função Sincronizar Grupos ---
// Normaliza o nome do grupo (remove espaços nas pontas) para o cache ficar consistente.
function normalizeGroupName(name) {
    return String(name || '').trim().toLowerCase();
}

async function syncGroups(sessionId, conn, attempt = 1) {
    // Se a conexão que pediu a sincronização já caiu/foi substituída, para aqui
    // (antes isso virava um loop eterno a cada 5s, um por reconexão).
    const current = sessions[sessionId];
    if (!current || current.conn !== conn || current.state !== 'open') return;
    console.log(`[${sessionId}] Iniciando sincronização de grupos...`);
    try {
        const groups = await conn.groupFetchAllParticipating();
        let count = 0;
        for (const [jid, metadata] of Object.entries(groups)) {
            const groupName = metadata.subject;
            if (groupName) {
                const key = normalizeGroupName(groupName);
                if (key) {
                    groupJidsCache[key] = jid;
                    count++;
                }
            }
        }
        console.log(`[${sessionId}] Sincronização de grupos concluída: ${count} grupos encontrados e em cache.`);
    } catch (e) {
        // Backoff: 5s, 10s, 20s... até 5 min, e só enquanto esta conexão estiver aberta.
        const delay = Math.min(5000 * Math.pow(2, attempt - 1), 300000);
        console.error(`[${sessionId}] Erro ao sincronizar grupos (tentativa ${attempt}): ${e.message}. Nova tentativa em ${delay / 1000}s.`);
        setTimeout(() => syncGroups(sessionId, conn, attempt + 1), delay);
    }
}

// O sessionId vira nome de pasta (auth_info_<id>): só aceitamos caracteres seguros.
function isValidSessionId(id) {
    return typeof id === 'string' && /^[A-Za-z0-9_-]{1,40}$/.test(id);
}

// --- Reconexão agendada ---
// Se startSession falhar (ex.: erro ao ler a pasta de credenciais), antes a Promise rejeitada
// não era tratada: a sessão parava de tentar para sempre (ou derrubava o processo).
const reconnectTimers = {};
function scheduleReconnect(sessionId, delay) {
    if (reconnectTimers[sessionId]) clearTimeout(reconnectTimers[sessionId]);
    reconnectTimers[sessionId] = setTimeout(() => {
        delete reconnectTimers[sessionId];
        startSession(sessionId).catch((e) => {
            const s = sessions[sessionId];
            const attempts = (s?.reconnectAttempts || 0) + 1;
            if (s) s.reconnectAttempts = attempts;
            const next = getReconnectDelay(attempts);
            console.error(`[${sessionId}] Falha ao reiniciar sessão: ${e.message}. Nova tentativa em ${(next / 1000).toFixed(1)}s...`);
            scheduleReconnect(sessionId, next);
        });
    }, delay);
}

// --- FUNÇÃO PARA INICIAR UMA SESSÃO ---
async function startSession(sessionId) {
    const authDir = path.join(DATA_DIR, `auth_info_${sessionId}`);

    // --- Limpa a conexão anterior (evita vazamento de listeners ao reconectar) ---
    const existingSession = sessions[sessionId];
    const previousAttempts = existingSession?.reconnectAttempts || 0;
    // Cancela uma reconexão agendada (ex.: o app Python pediu /session/start antes do timer),
    // senão teríamos duas conexões simultâneas para a mesma conta.
    if (reconnectTimers[sessionId]) {
        clearTimeout(reconnectTimers[sessionId]);
        delete reconnectTimers[sessionId];
    }
    if (existingSession?.conn?.ev) {
        try {
            existingSession.conn.ev.removeAllListeners();
        } catch (e) { /* ignora */ }
    }

    const { state, saveCreds } = await useMultiFileAuthState(authDir);

    // --- Versão do WhatsApp Web (direto do web.whatsapp.com; ver getWaVersion) ---
    // Se a última queda foi 405 (versão rejeitada), força buscar de novo em vez de usar o cache.
    const forceRefresh = existingSession?.lastStatusCode === 405;
    const { version, source } = await getWaVersion({ forceRefresh });
    console.log(`[${sessionId}] Versão WA: ${version.join('.')} (fonte: ${source})`);

    const conn = makeWASocket({
        version,
        auth: state,
        printQRInTerminal: false,
        logger: logger,
        getMessage: async () => ({}), 
        shouldIgnoreJid: (jid) => false, 
    });

    sessions[sessionId] = { 
        conn, 
        state: 'connecting', 
        qrCode: null,
        reconnectAttempts: previousAttempts,
    };
    
    // 4. Lógica de eventos
    conn.ev.on('connection.update', (update) => {
        const { connection, lastDisconnect, qr } = update;

        if (qr) {
            sessions[sessionId].qrCode = qr;
            sessions[sessionId].state = 'qr_required';
            console.log(`[${sessionId}] QR Code necessário.`);
        }
        
        if (connection === 'close') {
            const statusCode = lastDisconnect?.error?.output?.statusCode;
            // 401 = deslogado no celular; 403 = conta bloqueada/banida. Nos dois casos,
            // tentar reconectar com as mesmas credenciais não adianta.
            const isLoggedOut = statusCode === DisconnectReason.loggedOut;
            const isForbidden = statusCode === DisconnectReason.forbidden;
            const shouldReconnect = !isLoggedOut && !isForbidden;

            sessions[sessionId].state = isLoggedOut ? 'loggedOut' : (isForbidden ? 'forbidden' : 'closed');
            sessions[sessionId].lastStatusCode = statusCode;
            if (state.creds?.registered) onSessionDown(sessionId, statusCode);
            const detalhe = lastDisconnect?.error?.message || 'sem mensagem';
            console.log(`[${sessionId}] Conexão fechada. Motivo: ${statusCode}. Reconectar? ${shouldReconnect}. Detalhe: ${detalhe}`);
            if (lastDisconnect?.error) {
                const errOut = lastDisconnect.error.output;
                if (errOut) console.log(`[${sessionId}] Disconnect output: ${JSON.stringify(errOut).slice(0, 500)}`);
                if (lastDisconnect.error.stack) console.log(`[${sessionId}] Disconnect stack: ${String(lastDisconnect.error.stack).split('\n').slice(0, 6).join(' | ')}`);
            }
            
            if (shouldReconnect) {
                const attempts = (sessions[sessionId].reconnectAttempts || 0) + 1;
                sessions[sessionId].reconnectAttempts = attempts;
                const delay = getReconnectDelay(attempts);
                console.log(`[${sessionId}] Reconexão tentativa #${attempts} em ${(delay / 1000).toFixed(1)}s...`);
                scheduleReconnect(sessionId, delay);
            } else {
                console.log(`[${sessionId}] Desconexão permanente detectada (${statusCode}). Disparando alerta...`);
                if (isLoggedOut) archiveAuthDir(sessionId);
                sendConnectionAlert(sessionId, isLoggedOut ? 'Logged Out' : 'Conta bloqueada pelo WhatsApp (403)');
            }
            
        } else if (connection === 'open') {
            sessions[sessionId].state = 'open';
            sessions[sessionId].reconnectAttempts = 0;
            sessions[sessionId].lastStatusCode = null;
            saveWorkingWaVersion(version);
            sessions[sessionId].qrCode = null;
            console.log(`[${sessionId}] Conectado com sucesso! (versão WA ${version.join('.')})`);
            onSessionUp(sessionId);
            syncGroups(sessionId, conn);
        }
    });

    // LISTENER DE JID
    conn.ev.on('messages.upsert', async ({ messages }) => {
        if (!messages.length) return;
        const message = messages[0];
        const jid = message.key.remoteJid;
        if (message.key.fromMe || !jid.endsWith('@g.us')) return;

        try {
            const metadata = await conn.groupMetadata(jid);
            const groupName = metadata.subject;
            const key = normalizeGroupName(groupName);
            if (key && !groupJidsCache[key]) {
                groupJidsCache[key] = jid;
                console.log(`[${sessionId}] JID de grupo capturado (Mensagem): "${groupName}" -> ${jid}`);
            }
        } catch (e) {
            console.error(`[${sessionId}] FALHA ao obter metadados do grupo ${jid}: ${e.message}`);
        }
    });

    // 5. Salva credenciais (inalterado)
    conn.ev.on('creds.update', saveCreds);

    sessions[sessionId].conn = conn;
    return sessions[sessionId];
}

// --- ENDPOINTS (Todos inalterados) ---

// --- ENDPOINT 1: INICIAR NOVA SESSÃO / VERIFICAR STATUS ---
app.post('/session/start', async (req, res) => {
    const { sessionId } = req.body;

    if (!isValidSessionId(sessionId)) {
        return res.status(400).json({ status: 'error', message: 'sessionId inválido (use letras, números, _ ou -, até 40 caracteres).' });
    }

    let session = sessions[sessionId];

    if (!session || session.state === 'loggedOut' || session.state === 'forbidden' || session.state === 'failed_auth') {
        try {
            session = await startSession(sessionId);
        } catch (e) {
            console.error(`Erro fatal ao iniciar sessão ${sessionId}:`, e);
            return res.status(500).json({ status: 'error', message: 'Erro interno ao iniciar sessão.' });
        }
    }
    
    res.json({
        sessionId: sessionId,
        state: session.state,
        qrCode: session.qrCode
    });
});

// --- ENDPOINT 2: ENVIAR MENSAGEM VIA FILA ---
app.post('/send_message', async (req, res) => {
    const { sessionId, jid: rawJid, message } = req.body;

    if (!sessionId || !rawJid || !message) {
        return res.status(400).json({ status: 'error', message: 'sessionId, JID e mensagem são obrigatórios.' });
    }

    const ignoredPhrase = "sem notícias até o momento";
    
    if (message.toLowerCase().includes(ignoredPhrase.toLowerCase())) {
        console.log(`[${sessionId}] ENVIO IGNORADO: Mensagem contém a frase de bloqueio: "${ignoredPhrase}".`);
        return res.status(200).json({ 
            status: 'ignored', 
            message: 'Envio ignorado: Conteúdo sem notícias no momento.' 
        });
    }

    const session = sessions[sessionId];
    if (!session || session.state !== 'open') {
        return res.status(503).json({ 
            status: 'error', 
            message: `Sessão ${sessionId} não está aberta. Status: ${session ? session.state : 'UNKNOWN'}` 
        });
    }

    let jidToSend = rawJid;
    const isJidFormat = rawJid.includes('@');

    if (!isJidFormat) {
        const cachedJid = groupJidsCache[normalizeGroupName(rawJid)];
        if (cachedJid) {
            jidToSend = cachedJid;
            console.log(`[${sessionId}] Usando JID numérico em cache: ${jidToSend}`);
        } else {
            jidToSend = `${normalizeGroupName(rawJid).replace(/ /g, '_')}@g.us`;
            console.warn(`[${sessionId}] JID "${rawJid}" não encontrado no cache. Tentando JID formatado: ${jidToSend}`);
        }
    }

    // wait=true: espera o envio terminar e devolve sucesso/erro de verdade
    // (sem isso, uma falha depois de entrar na fila nunca chegava a quem pediu o envio).
    if (req.body.wait) {
        try {
            await withTimeout(sendQueue.pushAsync({ sessionId, jid: jidToSend, message }), 90000);
            return res.json({ status: 'sent', message: 'Mensagem enviada.', jid: jidToSend });
        } catch (e) {
            return res.status(502).json({ status: 'error', message: `Falha no envio: ${e.message}`, jid: jidToSend });
        }
    }

    sendQueue.push({ sessionId, jid: jidToSend, message });
    
    res.json({ status: 'queued', message: 'Mensagem adicionada à fila de envio.' });
});

function withTimeout(promise, ms) {
    return Promise.race([
        promise,
        new Promise((_, reject) => setTimeout(() => reject(new Error(`tempo esgotado (${ms / 1000}s)`)), ms)),
    ]);
}

// --- ENDPOINT: LISTAR TODAS AS SESSÕES (usado pelo painel web) ---
app.get('/sessions', (req, res) => {
    const list = Object.entries(sessions).map(([sessionId, s]) => {
        const h = health[sessionId];
        return {
            sessionId,
            state: s.state,
            hasQr: Boolean(s.qrCode),
            lastStatusCode: s.lastStatusCode ?? null,
            downSince: h?.downSince ? new Date(h.downSince).toISOString() : null,
        };
    });
    res.json(list);
});

// --- ENDPOINT: GRUPOS DE UMA SESSÃO (nome e JID; usado pelo importador do painel) ---
app.get('/groups', async (req, res) => {
    const { sessionId } = req.query;
    if (!isValidSessionId(sessionId)) {
        return res.status(400).json({ status: 'error', message: 'sessionId inválido.' });
    }
    const s = sessions[sessionId];
    if (!s || s.state !== 'open') {
        return res.status(409).json({ status: 'error', message: `Sessão ${sessionId} não está conectada (estado: ${s?.state || 'NOT_INIT'}).` });
    }
    try {
        const groups = await withTimeout(s.conn.groupFetchAllParticipating(), 60000);
        res.json(Object.entries(groups).map(([jid, m]) => ({ jid, subject: m.subject || '' })));
    } catch (e) {
        res.status(502).json({ status: 'error', message: `Falha ao listar grupos: ${e.message}` });
    }
});

// --- ENDPOINT: LIMPAR CONEXÃO (força QR novo; agendamentos não são afetados) ---
app.post('/session/reset', async (req, res) => {
    const { sessionId } = req.body;
    if (!isValidSessionId(sessionId)) {
        return res.status(400).json({ status: 'error', message: 'sessionId inválido.' });
    }
    if (reconnectTimers[sessionId]) {
        clearTimeout(reconnectTimers[sessionId]);
        delete reconnectTimers[sessionId];
    }
    const s = sessions[sessionId];
    if (s?.conn) {
        try { s.conn.ev.removeAllListeners(); } catch (e) { /* ignora */ }
        try { s.conn.end(undefined); } catch (e) { /* ignora */ }
    }
    delete sessions[sessionId];
    delete health[sessionId];
    archiveAuthDir(sessionId);
    console.log(`[${sessionId}] Conexão limpa pelo painel. Próximo início vai gerar QR novo.`);
    res.json({ status: 'ok', message: `Conexão de ${sessionId} limpa.` });
});

// --- ENDPOINT 3: BUSCAR CACHE DE JIDS DE GRUPO ---
app.get('/group_jids', (req, res) => {
    res.json(groupJidsCache);
});

// --- ENDPOINT 4: VERIFICAR STATUS DA SESSÃO ---
app.get('/session/state', (req, res) => {
    const { sessionId } = req.query; 
    
    if (!sessionId) {
        return res.status(400).json({ status: 'error', message: 'sessionId é obrigatório na query.' });
    }

    const session = sessions[sessionId];

    if (!session) {
        return res.status(200).json({ sessionId, state: 'NOT_INIT', message: 'Sessão nunca foi inicializada neste servidor.' });
    }
    
    res.json({ sessionId, state: session.state, qrCode: session.qrCode, message: 'Status atual da sessão.' });
});

app.post('/session/state', (req, res) => {
    const { sessionId } = req.body; 

    if (!sessionId) {
        return res.status(400).json({ status: 'error', message: 'sessionId é obrigatório no corpo (body) da requisição POST.' });
    }

    const session = sessions[sessionId];

    if (!session) {
        return res.status(200).json({ sessionId, state: 'NOT_INIT', message: 'Sessão nunca foi inicializada neste servidor.' });
    }
    
    res.json({ sessionId, state: session.state, qrCode: session.qrCode, message: 'Status atual da sessão.' });
});


// --- AUTO-START NO BOOT ---
// Ao iniciar o backend, procura por sessões já pareadas (pastas auth_info_* com creds.json)
// e reconecta cada uma automaticamente, sem precisar de QR nem de ação manual.
// Isso torna o reinício do PC/serviço transparente para o agendador.
function discoverSavedSessions() {
    try {
        const dirs = fs
            .readdirSync(DATA_DIR, { withFileTypes: true })
            .filter((entry) => entry.isDirectory())
            .map((entry) => entry.name);
        const candidates = dirs.filter((name) => name.startsWith('auth_info_'));
        console.log(`[BOOT] Diretório de dados: ${DATA_DIR}`);
        console.log(`[BOOT] Pastas auth_info_* encontradas: ${candidates.join(', ') || 'nenhuma'}`);
        return candidates
            .map((name) => name.slice('auth_info_'.length))
            .filter((sessionId) => sessionId && fs.existsSync(path.join(DATA_DIR, `auth_info_${sessionId}`, 'creds.json')));
    } catch (e) {
        console.error(`[BOOT] Falha ao procurar sessões salvas: ${e.message}`);
        return [];
    }
}

function autoStartSavedSessions() {
    const sessionIds = discoverSavedSessions();
    if (!sessionIds.length) {
        console.log('[BOOT] Nenhuma sessão salva (auth_info_* com creds.json) encontrada.');
        return;
    }
    console.log(`[BOOT] Sessões salvas encontradas: ${sessionIds.join(', ')}. Iniciando reconexão automática...`);
    sessionIds.forEach((sessionId, index) => {
        if (sessions[sessionId]) return;
        // Escalona as conexões (3s entre cada) para não disparar todos os handshakes ao mesmo tempo.
        setTimeout(() => {
            console.log(`[BOOT] Iniciando sessão salva "${sessionId}"...`);
            startSession(sessionId).catch((e) => {
                console.error(`[${sessionId}] Falha ao iniciar sessão no boot: ${e.message}`);
            });
        }, index * 3000);
    });
}

// --- Rede de segurança: um erro não tratado não pode derrubar o servidor inteiro
// (isso desconectaria TODAS as contas de uma vez). Registra no log e segue rodando.
// Usam o console original: se o erro vier do próprio log, logar por ele geraria um loop.
process.on('unhandledRejection', (reason) => {
    originalError('[PROCESSO] Promise rejeitada sem tratamento:', reason);
});
process.on('uncaughtException', (err) => {
    originalError('[PROCESSO] Exceção não tratada:', err);
});

app.listen(port, () => {
    console.log(`Servidor Node.js PRO (Baileys) rodando em http://localhost:${port}`);
    autoStartSavedSessions();
});