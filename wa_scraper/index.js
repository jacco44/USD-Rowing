'use strict';

const { Client, LocalAuth } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');
const mysql = require('mysql2/promise');
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');
require('dotenv').config();

// ── Config ─────────────────────────────────────────────────────────────────
const MEDIA_DIR = path.resolve(
  process.env.WA_MEDIA_DIR || path.join(__dirname, 'media')
);
const GROUP_NAME = process.env.WA_GROUP_NAME || 'Workouts 26-27';
const INITIAL_LIMIT = parseInt(process.env.INITIAL_SCRAPE_LIMIT || '100', 10);
const AUTO_OCR = process.env.AUTO_OCR !== '0';
const PROJECT_ROOT = path.resolve(__dirname, '..');
const PYTHON_BIN = process.env.PYTHON_PATH || (process.platform === 'win32' ? 'python' : 'python3');
const RUN_OCR_SCRIPT = path.join(PROJECT_ROOT, 'run_ocr.py');
const LOG_FILE = path.join(__dirname, 'scraper.log');
const LOGIN_STATUS_PATH = path.join(__dirname, 'wa_login.json');
const LOGIN_QR_PATH = path.join(__dirname, 'wa_login.png');
const REAUTH_REQUEST = path.join(__dirname, 'reauth.request');
const GROUP_SCRAPE_REQUEST = path.join(__dirname, 'group_scrape.request');
const RESTART_STAMP = path.join(__dirname, '.restart_stamp');
const SESSION_DIR = path.join(__dirname, '.wwebjs_auth', 'session-usdrowing-wa-scraper');
const AUTH_LOGIN_MESSAGE = 'WhatsApp rejected the saved login. Sign in again from WA Login, or run npm run reauth inside wa_scraper. A new login is kept until WhatsApp rejects it.';
let _loginState = 'starting';
let _loginMessage = 'Scraper is starting. The login code appears on the WA Login page when WhatsApp asks for one.';

function writeLoginStatus(status, message) {
  _loginState = status;
  if (message) _loginMessage = message;
  let pageOpen = false;
  try {
    pageOpen = pageUsable(client.pupPage);
  } catch (err) {
    pageOpen = false;
  }
  try {
    fs.writeFileSync(LOGIN_STATUS_PATH, JSON.stringify({
      status: _loginState,
      message: _loginMessage,
      updated: new Date().toISOString(),
      pid: process.pid,
      page_open: pageOpen,
    }));
  } catch (err) {
    log('ERROR', 'Could not write WhatsApp login status:', err.message);
  }
}

function reportHeartbeat() {
  if (_replacing) return;
  let pageOpen = false;
  try {
    pageOpen = pageUsable(client.pupPage);
  } catch (err) {
    pageOpen = false;
  }
  if (_loginState === 'ready' && !pageOpen) {
    writeLoginStatus(
      'page_closed',
      'The scraper process is running, but the WhatsApp tab has closed. Restart it from WA Login.'
    );
    return;
  }
  writeLoginStatus(_loginState);
}

function clearLoginQr() {
  if (!fs.existsSync(LOGIN_QR_PATH)) return;
  try {
    fs.unlinkSync(LOGIN_QR_PATH);
  } catch (err) {
    log('WARN', 'Could not remove old QR image:', err.message);
  }
}

if (!fs.existsSync(MEDIA_DIR)) {
  fs.mkdirSync(MEDIA_DIR, { recursive: true });
}

// ── Logger ──────────────────────────────────────────────────────────────────
function log(level, ...args) {
  const ts = new Date().toISOString();
  const line = `[${ts}] [${level}] ${args.join(' ')}`;
  console.log(line);
  try {
    fs.appendFileSync(LOG_FILE, line + '\n');
  } catch (_) {}
}

// ── DB pool (lazy) ──────────────────────────────────────────────────────────
let _pool;
function getPool() {
  if (!_pool) {
    _pool = mysql.createPool({
      host: process.env.DB_HOST || 'localhost',
      user: process.env.DB_USER || 'root',
      password: process.env.DB_PASSWORD || '',
      database: process.env.DB_NAME || 'credentialing',
      port: parseInt(process.env.DB_PORT || '3306', 10),
      ssl: process.env.DB_SSL === 'true' ? { rejectUnauthorized: false } : undefined,
      waitForConnections: true,
      connectionLimit: 5,
      queueLimit: 0,
    });
  }
  return _pool;
}

// ── Automatic OCR (AWS Textract via run_ocr.py) ─────────────────────────────
const _ocrJobs = [];

function triggerOcr(scanId) {
  if (!AUTO_OCR) return Promise.resolve();
  if (!fs.existsSync(RUN_OCR_SCRIPT)) {
    log('WARN', `AUTO_OCR enabled but ${RUN_OCR_SCRIPT} not found`);
    return Promise.resolve();
  }

  const job = new Promise((resolve) => {
    const child = spawn(PYTHON_BIN, [RUN_OCR_SCRIPT, String(scanId)], {
      cwd: PROJECT_ROOT,
      env: process.env,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    });

    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.stderr.on('data', (chunk) => { stderr += chunk; });

    child.on('close', (code) => {
      const detail = (stdout || stderr).trim();
      if (code === 0) {
        log('INFO', `OCR complete for scan #${scanId}${detail ? `: ${detail}` : ''}`);
      } else {
        log('WARN', `OCR failed for scan #${scanId} (exit ${code})${detail ? `: ${detail}` : ''}`);
      }
      resolve();
    });

    child.on('error', (err) => {
      log('ERROR', `Could not start OCR for scan #${scanId}:`, err.message);
      resolve();
    });
  });
  _ocrJobs.push(job);
  return job;
}

// ── WhatsApp client ─────────────────────────────────────────────────────────
const client = new Client({
  authStrategy: new LocalAuth({
    clientId: 'usdrowing-wa-scraper',
    dataPath: path.join(__dirname, '.wwebjs_auth'),
  }),
  puppeteer: {
    executablePath: process.env.CHROMIUM_PATH || '/usr/bin/chromium-browser',
    args: [
      '--no-sandbox',
      '--disable-setuid-sandbox',
      '--disable-dev-shm-usage',
      '--disable-accelerated-2d-canvas',
      '--no-first-run',
      '--no-zygote',
      '--disable-gpu',
    ],
    headless: process.env.WA_HEADLESS === '0' ? false : true,
  },
});

// ── Event handlers ──────────────────────────────────────────────────────────
client.on('qr', (qr) => {
  log('ERROR', 'WhatsApp needs a new login. The QR code is in the log below and on the WA Login page.');
  try {
    const QRCode = require('qrcode');
    QRCode.toString(qr, { type: 'terminal' })
      .then((text) => log('ERROR', '\n' + text))
      .catch((err) => log('ERROR', 'Could not write the QR code to the log:', err.message));
    QRCode.toFile(LOGIN_QR_PATH, qr, { width: 360, margin: 1 })
      .then(() => {
        writeLoginStatus('qr', 'WhatsApp needs a new login. On the phone, open WhatsApp, then Linked devices, then Link a device, and scan the code on the WA Login page.');
      })
      .catch((err) => {
        log('ERROR', 'WhatsApp authentication failed: could not write the QR image:', err.message);
        writeLoginStatus('qr_error', 'WhatsApp asked for a login, but the QR image could not be written. The code is in the log above.');
      });
  } catch (err) {
    log('ERROR', 'WhatsApp authentication failed: QR image module missing:', err.message);
    qrcode.generate(qr, { small: true });
    writeLoginStatus('qr_error', 'WhatsApp asked for a login. On the server, run npm install inside wa_scraper, then restart the scraper.');
  }
});

client.on('authenticated', () => {
  log('INFO', 'Saved WhatsApp login accepted. It will be reused until WhatsApp rejects it.');
  clearLoginQr();
  writeLoginStatus('authenticated', 'Phone confirmed. Waiting for the scraper to finish connecting.');
});

client.on('auth_failure', (msg) => {
  const detail = msg ? String(msg) : 'session rejected';
  log('ERROR', 'WhatsApp authentication failed:', detail);
  log('ERROR', AUTH_LOGIN_MESSAGE);
  clearLoginQr();
  if (_replacing) return;
  writeLoginStatus('auth_failure', AUTH_LOGIN_MESSAGE);
});

client.on('disconnected', (reason) => {
  const detail = reason ? String(reason) : 'disconnected';
  log('ERROR', 'WhatsApp session ended:', detail);
  clearLoginQr();
  if (_replacing) return;
  writeLoginStatus('disconnected', AUTH_LOGIN_MESSAGE);
  replaceScraperProcess(`WhatsApp session ended (${detail})`).catch((err) => {
    log('ERROR', 'Could not start a new scraper process:', err && err.message ? err.message : String(err));
  });
});

let _readyTimer = null;
let _replacing = false;
let _restartNotBefore = 0;

client.on('ready', async () => {
  if (_readyTimer) clearTimeout(_readyTimer);
  clearLoginQr();
  writeLoginStatus('ready', 'WhatsApp is connected. The scraper is watching the workouts group.');
  log('INFO', `Client ready — watching group "${GROUP_NAME}"`);
  if (INITIAL_LIMIT > 0) {
    await scrapeRecent().catch((e) => log('ERROR', 'Initial scrape failed:', e && e.stack ? e.stack : String(e)));
  }
  if (process.env.SCAN_ONCE === '1') {
    if (_ocrJobs.length) {
      log('INFO', `Waiting for ${_ocrJobs.length} OCR job(s)`);
      await Promise.all(_ocrJobs);
    }
    log('INFO', 'One-shot scan complete, closing');
    await Promise.race([
      client.destroy(),
      new Promise((resolve) => setTimeout(resolve, 5000)),
    ]);
    process.exit(0);
  }
  armPrivateScanWatcher();
});

// Fires for every new message received by this account.
// In a group, this includes all members' messages.
client.on('message', async (msg) => {
  if (!msg.hasMedia) return;
  try {
    const chat = await msg.getChat();
    if (!chat.isGroup || chat.name !== GROUP_NAME) return;
    await saveMedia(msg);
  } catch (err) {
    log('ERROR', 'message handler error:', err.message);
  }
});

function phoneDigits(value) {
  return String(value || '').replace(/\D/g, '');
}

function samePhone(left, right) {
  const a = phoneDigits(left);
  const b = phoneDigits(right);
  if (a.length < 10 || b.length < 10) return false;
  return a.slice(-10) === b.slice(-10);
}

// WhatsApp now hands group authors out as opaque @lid ids. The real number
// lives behind WAWebLidMigrationUtils.toPn inside the logged-in page.
async function resolvePhoneFromJid(jid) {
  if (!jid) return '';
  try {
    return await withWhatsAppPage((page) => page.evaluate((raw) => {
      const digits = (value) => String(value || '').replace(/\D/g, '');
      const textOf = (value) => {
        if (!value) return '';
        if (typeof value === 'string') return value;
        if (value._serialized) return String(value._serialized);
        if (value.user) return String(value.user);
        try {
          const text = typeof value.toString === 'function' ? value.toString() : '';
          if (text && text !== '[object Object]') return text;
        } catch (err) { /* ignore */ }
        return '';
      };
      const asPhone = (value, lidDigits) => {
        const phone = digits(textOf(value));
        if (phone.length < 10 || phone.length > 15) return '';
        if (lidDigits && phone === lidDigits) return '';
        return phone;
      };
      const lidDigits = digits(String(raw).split('@')[0]);
      try {
        const factory = window.require('WAWebWidFactory');
        const jidText = String(raw).includes('@') ? String(raw) : `${raw}@lid`;
        const wid = factory.createWid(jidText);
        const isLid = typeof wid.isLid === 'function' ? wid.isLid() : jidText.endsWith('@lid');
        if (!isLid) {
          const phone = asPhone(wid.user || raw, '');
          if (phone) return phone;
        } else {
          const { toPn } = window.require('WAWebLidMigrationUtils');
          const phone = asPhone(toPn(wid), lidDigits);
          if (phone) return phone;
        }
      } catch (err) { /* try the contact record */ }
      try {
        const store = window.require('WAWebCollections').Contact;
        const contact = store.get(raw) || store.get(String(raw).includes('@') ? raw : `${raw}@lid`);
        const phone = asPhone(contact && contact.phoneNumber, lidDigits);
        if (phone) return phone;
      } catch (err) { /* unresolved */ }
      return '';
    }, jid));
  } catch (err) {
    log('WARN', 'Phone resolve failed:', err.message);
    return '';
  }
}

// ── Core save logic ─────────────────────────────────────────────────────────
async function saveMedia(msg) {
  const msgId = msg.id && msg.id._serialized;
  if (!msgId) return;
  const author = msg.author || msg.from || '';
  const phone = await resolvePhoneFromJid(author);
  const image = { id: msgId, t: msg.timestamp || 0, author, phone };
  const media = await downloadImage(msgId);
  if (media && media.data) {
    await saveDownloadedImage(image, media);
    return;
  }
  const libraryMedia = await msg.downloadMedia();
  if (!libraryMedia || !(libraryMedia.mimetype || '').startsWith('image/')) {
    log('WARN', `No image for ${msgId}`);
    return;
  }
  await saveDownloadedImage(image, libraryMedia);
}

// ── Process replacement ─────────────────────────────────────────────────────
// A detached Puppeteer frame stays on client.pupPage for the life of this
// process. Reusing it throws the same frame id forever, so a dead tab starts
// a new Node process instead of calling into that frame again.
function pageUsable(page) {
  if (!page) return false;
  try {
    if (typeof page.isClosed === 'function' && page.isClosed()) return false;
    const frame = page.mainFrame();
    return !!(frame && !frame.detached);
  } catch (err) {
    return false;
  }
}

function isDetachedFrameError(err) {
  const message = String((err && err.message) || err);
  return /detached Frame|Execution context was destroyed|Target closed|Session closed/i.test(message);
}

function spawnReplacement() {
  const child = spawn(process.execPath, [path.join(__dirname, 'index.js')], {
    cwd: __dirname,
    detached: true,
    stdio: 'ignore',
    env: process.env,
    windowsHide: true,
  });
  child.unref();
  log('INFO', `New scraper process started (pid ${child.pid})`);
}

async function stopBrowser() {
  const browser = client.pupBrowser;
  const proc = browser && typeof browser.process === 'function' ? browser.process() : null;
  const pid = proc && proc.pid;
  try {
    if (browser && browser.connected) {
      await Promise.race([
        browser.close(),
        new Promise((resolve) => setTimeout(resolve, 4000)),
      ]);
    }
  } catch (err) {
    log('WARN', 'Could not close the WhatsApp browser:', err && err.message ? err.message : String(err));
  }
  if (!pid) return;
  try {
    if (process.platform === 'win32') {
      spawn('taskkill', ['/PID', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
    } else {
      process.kill(pid, 'SIGKILL');
    }
  } catch (err) { /* the browser was already gone */ }
  await new Promise((resolve) => setTimeout(resolve, 500));
}

async function requeueRunningScans() {
  try {
    await ensurePrivateScanTable();
    const db = getPool();
    const [result] = await db.execute(
      `UPDATE private_scan_requests
       SET status = 'queued', note = NULL, finished_at = NULL
       WHERE status = 'running'`
    );
    if (result.affectedRows) {
      log('INFO', `Put ${result.affectedRows} scan(s) back in the queue for the new process`);
    }
  } catch (err) {
    log('WARN', 'Could not requeue the scan:', err && err.message ? err.message : String(err));
  }
}

async function removeSessionDir() {
  await fs.promises.rm(SESSION_DIR, { recursive: true, force: true, maxRetries: 3 });
  log('INFO', 'Removed the saved WhatsApp session. The next login is kept until WhatsApp rejects it.');
}

async function replaceScraperProcess(reason, options = {}) {
  if (_replacing) return new Promise(() => {});
  const now = Date.now();
  let last = 0;
  try { last = Number(fs.readFileSync(RESTART_STAMP, 'utf8')) || 0; } catch (err) { last = 0; }
  if (!options.force && now - last < 45000) {
    const wait = Math.ceil((45000 - (now - last)) / 1000);
    const message = `The WhatsApp tab is closed. Another automatic restart is paused for ${wait}s. Use Restart on WA Login if it stays closed.`;
    log('ERROR', message);
    writeLoginStatus('page_closed', message);
    return false;
  }
  _replacing = true;
  log('ERROR', `Starting a new scraper process because ${reason}`);
  writeLoginStatus(
    'starting',
    options.dropSession
      ? 'Clearing the saved WhatsApp login. A new code will show on WA Login.'
      : 'The scraper is starting a new process. A saved login is reused until WhatsApp rejects it.'
  );
  try { fs.writeFileSync(RESTART_STAMP, String(now)); } catch (err) { /* the next start can still proceed */ }
  await requeueRunningScans();
  await stopBrowser();
  if (options.dropSession) {
    try {
      await removeSessionDir();
    } catch (err) {
      log('ERROR', 'Could not remove the saved WhatsApp session:', err && err.message ? err.message : String(err));
      writeLoginStatus('auth_failure', 'Could not remove the saved WhatsApp session. Stop the scraper and run npm run reauth inside wa_scraper.');
      _replacing = false;
      return false;
    }
  }
  spawnReplacement();
  process.exit(0);
}

function beginReauth() {
  try { fs.unlinkSync(REAUTH_REQUEST); } catch (err) { /* already taken */ }
  log('ERROR', 'Re-authentication requested. The saved WhatsApp login will be removed and a new code will show on WA Login.');
  return replaceScraperProcess('a new WhatsApp login was requested', { force: true, dropSession: true });
}

async function withWhatsAppPage(run) {
  if (_replacing) return new Promise(() => {});
  if (!pageUsable(client.pupPage)) {
    const replaced = await replaceScraperProcess('the WhatsApp tab frame is detached');
    if (!replaced) throw new Error(AUTH_LOGIN_MESSAGE);
    return new Promise(() => {});
  }
  try {
    return await run(client.pupPage);
  } catch (err) {
    if (!isDetachedFrameError(err)) throw err;
    log('ERROR', `Refusing detached WhatsApp frame. ${err.message}`);
    const replaced = await replaceScraperProcess(err.message);
    if (!replaced) throw new Error(AUTH_LOGIN_MESSAGE);
    return new Promise(() => {});
  }
}

// ── Initial backfill ────────────────────────────────────────────────────────
async function listWorkoutImages(options = {}) {
  const limit = options.limit == null ? INITIAL_LIMIT : options.limit;
  const sinceUnix = options.sinceUnix || 0;
  const phoneFilter = options.phone || '';
  return withWhatsAppPage((page) => page.evaluate(async (groupName, limit, sinceUnix, phoneFilter) => {
    const models = window.require('WAWebCollections').Chat.getModelsArray();
    const names = models
      .map((c) => c.name || c.formattedTitle || '')
      .filter(Boolean);
    const chat = models.find((c) => (c.name || c.formattedTitle) === groupName);
    if (!chat) return { found: false, names: names.slice(0, 40) };

    try {
      await window.require('WAWebCmd').Cmd.openChatBottom({ chat });
    } catch (err) {
      /* opening the chat is only needed to pull older history */
    }
    await new Promise((resolve) => setTimeout(resolve, 2500));

    const keep = (m) => m && !m.isNotification;
    const refresh = () => (chat.msgs ? chat.msgs.getModelsArray().filter(keep) : []);
    let msgs = refresh();
    const oldestOf = (list) => list.reduce((min, m) => {
      const t = m.t || 0;
      if (!t) return min;
      return !min || t < min ? t : min;
    }, 0);
    const pullEarlier = async () => {
      const before = msgs.length;
      const loaded = await window.require('WAWebChatLoadMessages').loadEarlierMsgs({ chat });
      if (loaded && loaded.length) msgs = [...loaded.filter(keep), ...msgs];
      msgs = refresh();
      return msgs.length === before;
    };
    let historyOldest = 0;
    let reachedHistory = !sinceUnix;
    if (sinceUnix > 0) {
      let stalls = 0;
      let loads = 0;
      while (stalls < 4 && loads < 40) {
        historyOldest = oldestOf(msgs);
        if (historyOldest && historyOldest <= sinceUnix) break;
        loads += 1;
        const stalled = await pullEarlier();
        stalls = stalled ? stalls + 1 : 0;
      }
      historyOldest = oldestOf(msgs);
      reachedHistory = !!(historyOldest && historyOldest <= sinceUnix);
      msgs = msgs.filter((m) => (m.t || 0) >= sinceUnix);
    } else if (limit > 0) {
      let stalls = 0;
      while (msgs.length < limit && stalls < 3) {
        const stalled = await pullEarlier();
        stalls = stalled ? stalls + 1 : 0;
      }
      if (msgs.length > limit) {
        msgs.sort((a, b) => ((a.t || 0) > (b.t || 0) ? 1 : -1));
        msgs = msgs.slice(msgs.length - limit);
      }
    }

    const wid = (value) => {
      if (!value) return '';
      if (typeof value === 'string') return value;
      if (value._serialized) return String(value._serialized);
      try {
        const text = typeof value.toString === 'function' ? value.toString() : '';
        if (text && text !== '[object Object]') return text;
      } catch (err) {
        /* fall through to the parts below */
      }
      if (value.remote && value.id) {
        const remote = value.remote._serialized || value.remote.user || String(value.remote);
        const participant = value.participant
          ? (value.participant._serialized || value.participant.user || '')
          : '';
        return `${value.fromMe ? 'true' : 'false'}_${remote}_${value.id}${participant ? '_' + participant : ''}`;
      }
      return value.user ? String(value.user) : '';
    };
    const digits = (value) => String(value || '').replace(/\D/g, '');
    const textOf = (value) => {
      if (!value) return '';
      if (typeof value === 'string') return value;
      if (value._serialized) return String(value._serialized);
      if (value.user) return String(value.user);
      try {
        const text = typeof value.toString === 'function' ? value.toString() : '';
        if (text && text !== '[object Object]') return text;
      } catch (err) { /* ignore */ }
      return '';
    };
    const resolvePhone = (raw) => {
      if (!raw) return '';
      const lidDigits = digits(String(raw).split('@')[0]);
      const asPhone = (value, rejectLid) => {
        const phone = digits(textOf(value));
        if (phone.length < 10 || phone.length > 15) return '';
        if (rejectLid && phone === lidDigits) return '';
        return phone;
      };
      try {
        const factory = window.require('WAWebWidFactory');
        const jidText = String(raw).includes('@') ? String(raw) : `${raw}@lid`;
        const id = factory.createWid(jidText);
        const isLid = typeof id.isLid === 'function' ? id.isLid() : jidText.endsWith('@lid');
        if (!isLid) {
          const phone = asPhone(id.user || raw, false);
          if (phone) return phone;
        } else {
          const { toPn } = window.require('WAWebLidMigrationUtils');
          const phone = asPhone(toPn(id), true);
          if (phone) return phone;
        }
      } catch (err) { /* try the contact record */ }
      try {
        const store = window.require('WAWebCollections').Contact;
        const contact = store.get(raw) || store.get(String(raw).includes('@') ? raw : `${raw}@lid`);
        const phone = asPhone(contact && contact.phoneNumber, true);
        if (phone) return phone;
      } catch (err) { /* unresolved */ }
      return '';
    };
    const sameNumber = (a, b) => {
      const left = digits(a);
      const right = digits(b);
      return left.length >= 10 && right.length >= 10 && left.slice(-10) === right.slice(-10);
    };

    const counts = {};
    for (const m of msgs) counts[m.type || 'unknown'] = (counts[m.type || 'unknown'] || 0) + 1;
    let images = msgs
      .filter((m) => {
        const type = m.type || '';
        const mime = m.mimetype || '';
        return type === 'image' || type === 'sticker' || mime.startsWith('image/') || !!m.isMedia;
      })
      .map((m) => {
        const author = wid(m.author) || wid(m.from);
        return {
          id: wid(m.id),
          t: m.t || 0,
          author,
          phone: resolvePhone(author),
          mimetype: m.mimetype || 'image/jpeg',
        };
      })
      .filter((m) => m.id);
    if (phoneFilter) images = images.filter((m) => sameNumber(m.phone, phoneFilter));

    const sample = msgs.find((m) => m.type === 'image');
    let sampleId = null;
    if (sample) {
      sampleId = {
        resolved: wid(sample.id),
        idType: typeof sample.id,
        keys: sample.id && typeof sample.id === 'object' ? Object.keys(sample.id).slice(0, 12) : [],
      };
    }
    return {
      found: true,
      messageCount: msgs.length,
      types: counts,
      images,
      sampleId,
      oldest: historyOldest || oldestOf(msgs),
      reached: reachedHistory,
    };
  }, GROUP_NAME, limit, sinceUnix, phoneFilter));
}

async function downloadImage(msgId) {
  return withWhatsAppPage((page) => page.evaluate(async (id) => {
    const detail = (err) => String(err && (err.stack || err.message || err));
    let msg;
    try {
      msg = window.require('WAWebCollections').Msg.get(id);
      if (!msg) {
        const looked = await window.require('WAWebCollections').Msg.getMessagesById([id]);
        msg = looked && looked.messages && looked.messages[0];
      }
    } catch (err) {
      return { error: detail(err), step: 'get' };
    }
    if (!msg) return { error: 'message not in store', step: 'get' };
    const stage = msg.mediaData && msg.mediaData.mediaStage;
    if (!msg.mediaData) return { error: 'no mediaData', step: 'media', type: msg.type };
    if (stage === 'REUPLOADING') return { error: 'media expired', step: 'stage', stage };

    if (stage !== 'RESOLVED') {
      try {
        await msg.downloadMedia({ downloadEvenIfExpensive: true, rmrReason: 1 });
      } catch (err) {
        return {
          error: detail(err),
          step: 'downloadMedia',
          stage,
          keys: Object.keys(msg.mediaData).slice(0, 20),
        };
      }
    }
    const nextStage = msg.mediaData.mediaStage;
    if (String(nextStage).includes('ERROR') || nextStage === 'FETCHING') {
      return { error: 'media not ready', step: 'stage', stage: nextStage };
    }

    const toBase64 = async (bytes) => window.WWebJS.arrayBufferToBase64Async(bytes);
    const blobSource = msg.mediaData.mediaBlob || msg.mediaObject;
    if (blobSource && typeof blobSource.arrayBuffer === 'function') {
      try {
        const data = await toBase64(await blobSource.arrayBuffer());
        if (data) return { data, mimetype: 'image/jpeg' };
      } catch (err) {
        /* try the download manager next */
      }
    }

    const mockQpl = { addAnnotations() { return this; }, addPoint() { return this; } };
    const attempts = [msg.type, 'document', 'image'];
    let lastError = 'download failed';
    for (const type of attempts) {
      try {
        const decrypted = await window.require('WAWebDownloadManager').downloadManager.downloadAndMaybeDecrypt({
          directPath: msg.directPath,
          encFilehash: msg.encFilehash,
          filehash: msg.filehash,
          mediaKey: msg.mediaKey,
          mediaKeyTimestamp: msg.mediaKeyTimestamp,
          type,
          signal: new AbortController().signal,
          downloadQpl: mockQpl,
        });
        const data = await toBase64(decrypted);
        return { data, mimetype: (msg.mimetype && msg.mimetype.startsWith('image/')) ? msg.mimetype : 'image/jpeg' };
      } catch (err) {
        lastError = detail(err);
      }
    }
    return {
      error: lastError,
      step: 'decrypt',
      stage: msg.mediaData.mediaStage,
      hasDirectPath: !!msg.directPath,
      hasKey: !!msg.mediaKey,
      mediaKeys: Object.keys(msg.mediaData).slice(0, 25),
    };
  }, msgId));
}

async function usernameForPhone(phone) {
  const db = getPool();
  const [rows] = await db.execute(
    `SELECT username FROM rowing_users
     WHERE CHAR_LENGTH(REGEXP_REPLACE(whatsapp_phone, '[^0-9]', '')) >= 10
       AND RIGHT(REGEXP_REPLACE(whatsapp_phone, '[^0-9]', ''), 10) = RIGHT(?, 10)
     LIMIT 1`,
    [phoneDigits(phone)]
  );
  return rows.length ? rows[0].username : null;
}

async function saveDownloadedImage(image, media) {
  const senderPhone = phoneDigits(image.phone);
  const msgId = image.id;
  const db = getPool();
  const [existing] = await db.execute(
    `SELECT id, sender_phone, status, detected_split_seconds, matched_username
     FROM pending_whatsapp_scans WHERE wa_message_id = ?`,
    [msgId]
  );
  if (existing.length > 0) {
    const row = existing[0];
    const phoneChanged = senderPhone && !samePhone(row.sender_phone, senderPhone);
    const needsLink = senderPhone && !row.matched_username;
    if (phoneChanged || needsLink) {
      const username = await usernameForPhone(senderPhone);
      let status = row.status;
      const matched = row.matched_username || username;
      if (username && row.detected_split_seconds && (status === 'no_user' || status === 'pending')) {
        status = 'matched';
      }
      await db.execute(
        `UPDATE pending_whatsapp_scans
         SET sender_phone = ?, matched_username = ?, status = ?
         WHERE id = ?`,
        [senderPhone, matched, status, row.id]
      );
      log('INFO', `Updated scan #${row.id} sender to ${senderPhone}`);
      return { action: 'updated', id: row.id };
    }
    return { action: 'exists', id: row.id };
  }

  if (!media || !media.data) return { action: 'skipped' };
  if (!senderPhone) {
    log('WARN', `No phone number for ${msgId}; image kept without a matchable sender`);
  }
  const safeId = msgId.replace(/[^a-zA-Z0-9_-]/g, '_');
  const ext = (media.mimetype || 'image/jpeg').split('/')[1].split(';')[0] || 'jpg';
  const filename = `${safeId}.${ext}`;
  const filepath = path.join(MEDIA_DIR, filename);
  fs.writeFileSync(filepath, Buffer.from(media.data, 'base64'));

  const receivedAt = new Date((image.t || 0) * 1000)
    .toISOString()
    .slice(0, 19)
    .replace('T', ' ');
  const matched = senderPhone ? await usernameForPhone(senderPhone) : null;
  const [result] = await db.execute(
    `INSERT INTO pending_whatsapp_scans
       (image_path, sender_phone, received_at, wa_message_id, matched_username)
     VALUES (?, ?, ?, ?, ?)`,
    [filepath, senderPhone || '', receivedAt, msgId, matched]
  );
  const scanId = result.insertId;
  log('INFO', `Saved image from ${senderPhone || 'unknown'} → ${filename} (scan #${scanId})`);
  if (scanId) triggerOcr(scanId);
  return { action: 'saved', id: scanId };
}

async function saveOneImage(image) {
  const db = getPool();
  const [existing] = await db.execute(
    'SELECT id FROM pending_whatsapp_scans WHERE wa_message_id = ?',
    [image.id]
  );
  if (existing.length) return saveDownloadedImage(image, null);
  const media = await downloadImage(image.id);
  if (!media || !media.data) {
    log('WARN', `No media for ${image.id}:`, JSON.stringify(media));
    return { action: 'skipped' };
  }
  return saveDownloadedImage(image, media);
}

async function scrapeRecent() {
  if (_scrapeBusy) {
    log('INFO', 'A workouts-group scrape is already running.');
    return;
  }
  _scrapeBusy = true;
  try {
    await scrapeRecentNow();
  } finally {
    _scrapeBusy = false;
  }
}

async function scrapeRecentNow() {
  log('INFO', `Back-filling up to ${INITIAL_LIMIT} messages from "${GROUP_NAME}"...`);
  const summary = await listWorkoutImages();
  if (!summary.found) {
    log('WARN', `Group "${GROUP_NAME}" not found. Visible chats: ${(summary.names || []).join(', ') || '(none)'}`);
    return;
  }

  log(
    'INFO',
    `Found ${summary.messageCount} messages, ${summary.images.length} images, types ${JSON.stringify(summary.types || {})}, sample ${JSON.stringify(summary.sampleId || null)}`
  );
  let saved = 0;
  let updated = 0;
  let skipped = 0;
  for (const image of summary.images) {
    try {
      const result = await saveOneImage(image);
      if (result.action === 'saved') saved++;
      else if (result.action === 'updated') updated++;
      else if (result.action === 'skipped') skipped++;
    } catch (err) {
      log('WARN', `Could not save message ${image.id}:`, err && err.stack ? err.stack : String(err));
      skipped++;
    }
  }
  log('INFO', `Back-fill complete — ${saved} saved, ${updated} phone numbers corrected, ${skipped} skipped`);
}

async function ensurePrivateScanTable() {
  const db = getPool();
  await db.execute(
    `CREATE TABLE IF NOT EXISTS private_scan_requests (
       id INT AUTO_INCREMENT PRIMARY KEY,
       username VARCHAR(255) NOT NULL,
       phone VARCHAR(30) NOT NULL,
       weeks INT NOT NULL,
       status VARCHAR(20) NOT NULL DEFAULT 'queued',
       saved_count INT NOT NULL DEFAULT 0,
       note VARCHAR(500) NULL,
       created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
       started_at DATETIME NULL,
       finished_at DATETIME NULL
     )`
  );
  try {
    await db.execute(
      'ALTER TABLE private_scan_requests ADD COLUMN started_at DATETIME NULL'
    );
  } catch (err) {
    if (!err || (err.errno !== 1060 && err.code !== 'ER_DUP_FIELDNAME')) throw err;
  }
}

async function finishPrivateScan(id, status, saved, note) {
  const db = getPool();
  await db.execute(
    `UPDATE private_scan_requests
     SET status = ?, saved_count = ?, note = ?, finished_at = NOW()
     WHERE id = ?`,
    [status, saved, String(note || '').slice(0, 500), id]
  );
}

async function runPrivateScan(job) {
  const weeks = Math.max(1, Math.min(12, Number(job.weeks) || 1));
  const sinceUnix = Math.floor(Date.now() / 1000) - weeks * 7 * 24 * 60 * 60;
  log('INFO', `Private scan #${job.id} for ${job.phone}, last ${weeks} week(s)`);
  try {
    const summary = await listWorkoutImages({ limit: 0, sinceUnix, phone: job.phone });
    if (!summary.found) {
      await finishPrivateScan(job.id, 'error', 0, `Group "${GROUP_NAME}" was not found`);
      return;
    }
    let saved = 0;
    let linked = 0;
    for (const image of summary.images) {
      const result = await saveOneImage(image);
      if (result.action === 'saved') saved++;
      else if (result.action === 'updated' || result.action === 'exists') linked++;
    }
    const oldest = summary.oldest
      ? new Date(summary.oldest * 1000).toISOString().slice(0, 10)
      : '';
    const reach = summary.reached
      ? ''
      : ` History on the linked phone only went back to ${oldest || 'an unknown date'}.`;
    const note = `Saved ${saved} new image(s) and linked ${linked} already stored.${reach}`;
    await finishPrivateScan(job.id, 'done', saved, note);
    log('INFO', `Private scan #${job.id} done: ${note}`);
  } catch (err) {
    if (_replacing) return;
    const message = String((err && err.message) || err).slice(0, 500);
    if (isDetachedFrameError(err)) {
      log('ERROR', `Private scan #${job.id} hit a detached WhatsApp frame. Starting a new process instead of reusing it.`);
      const replaced = await replaceScraperProcess(message);
      if (replaced) return;
    }
    await finishPrivateScan(
      job.id,
      'error',
      0,
      isDetachedFrameError(err)
        ? 'detached Frame: the WhatsApp tab had already closed before this scan could read the chat'
        : message
    );
    log('ERROR', `Private scan #${job.id} failed:`, isDetachedFrameError(err) ? AUTH_LOGIN_MESSAGE : message);
  }
}

let _privateBusy = false;
let _privateWatchArmed = false;
let _privateWatcher = null;
let _scrapeBusy = false;
const PRIVATE_SCAN_WAKE = path.join(__dirname, 'private_scan.wake');

function armPrivateScanWatcher() {
  if (_privateWatchArmed) return;
  _privateWatchArmed = true;
  const kick = () => {
    pollPrivateScans().catch((e) => log('ERROR', 'Private scan poll failed:', e.message));
  };
  try {
    _privateWatcher = fs.watch(__dirname, { persistent: true }, (_event, filename) => {
      if (filename === path.basename(PRIVATE_SCAN_WAKE)) kick();
    });
  } catch (err) {
    log('WARN', 'Could not watch for private scan requests:', err.message);
  }
  kick();
  setInterval(kick, 3000);
}

async function pollPrivateScans() {
  if (_privateBusy || _replacing || _scrapeBusy || !client.pupBrowser) return;
  if (!pageUsable(client.pupPage)) {
    if (Date.now() < _restartNotBefore) return;
    const replaced = await replaceScraperProcess('the WhatsApp tab frame is detached');
    if (!replaced) _restartNotBefore = Date.now() + 20000;
    return;
  }
  _privateBusy = true;
  try {
    await ensurePrivateScanTable();
    const db = getPool();
    const [rows] = await db.execute(
      `SELECT id, username, phone, weeks
       FROM private_scan_requests
       WHERE status = 'queued'
       ORDER BY id
       LIMIT 1`
    );
    if (!rows.length) return;
    const job = rows[0];
    const [claim] = await db.execute(
      `UPDATE private_scan_requests
       SET status = 'running', started_at = COALESCE(started_at, NOW())
       WHERE id = ? AND status = 'queued'`,
      [job.id]
    );
    if (!claim.affectedRows) return;
    await runPrivateScan(job);
  } finally {
    _privateBusy = false;
  }
}

// ── Start ───────────────────────────────────────────────────────────────────
writeLoginStatus('starting', 'Scraper is starting. If WhatsApp needs a login, the code will show on the WA Login page.');
setInterval(reportHeartbeat, 15000);
log('INFO', `Starting WhatsApp scraper for group "${GROUP_NAME}" (pid ${process.pid})`);
log('INFO', `Media directory: ${MEDIA_DIR}`);
log('INFO', `Automatic OCR: ${AUTO_OCR ? 'on' : 'off'} (${PYTHON_BIN} ${RUN_OCR_SCRIPT})`);
if (process.env.SCAN_ONCE === '1') {
  _readyTimer = setTimeout(() => {
    log('ERROR', 'One-shot scan timed out before the WhatsApp client was ready. If a QR code was printed, scan it with the phone linked to this account and run the scan again.');
    process.exit(2);
  }, 300000);
}
if (fs.existsSync(REAUTH_REQUEST)) {
  try { fs.unlinkSync(REAUTH_REQUEST); } catch (err) { /* already taken */ }
  log('ERROR', 'Re-authentication requested. Removing the saved WhatsApp session before startup.');
  try {
    fs.rmSync(SESSION_DIR, { recursive: true, force: true });
    log('INFO', 'Removed the saved WhatsApp session. The next login is kept until WhatsApp rejects it.');
    writeLoginStatus('starting', 'Clearing the saved WhatsApp login. A new code will show on WA Login.');
  } catch (err) {
    log('ERROR', 'Could not remove the saved WhatsApp session:', err.message);
    writeLoginStatus('auth_failure', 'Could not remove the saved WhatsApp session. Stop the scraper and run npm run reauth inside wa_scraper.');
  }
}
setInterval(() => {
  if (_replacing || !fs.existsSync(REAUTH_REQUEST)) return;
  beginReauth().catch((err) => {
    log('ERROR', 'Re-authentication failed:', err && err.message ? err.message : String(err));
  });
}, 2000);
setInterval(() => {
  if (_replacing || _privateBusy || _scrapeBusy || _loginState !== 'ready') return;
  if (!pageUsable(client.pupPage) || !fs.existsSync(GROUP_SCRAPE_REQUEST)) return;
  try { fs.unlinkSync(GROUP_SCRAPE_REQUEST); } catch (err) { return; }
  log('INFO', 'Admin requested a workouts-group scrape.');
  scrapeRecent().catch((err) => {
    log('ERROR', 'Group scrape failed:', err && err.message ? err.message : String(err));
  });
}, 3000);
client.initialize().catch((err) => {
  const message = err && err.message ? err.message : String(err);
  log('ERROR', 'WhatsApp browser failed to start:', message);
  log('ERROR', AUTH_LOGIN_MESSAGE);
  writeLoginStatus('auth_failure', AUTH_LOGIN_MESSAGE);
});
