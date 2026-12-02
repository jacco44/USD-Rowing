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
const GROUP_NAME = process.env.WA_GROUP_NAME || 'Workouts';
const INITIAL_LIMIT = parseInt(process.env.INITIAL_SCRAPE_LIMIT || '100', 10);
const AUTO_OCR = process.env.AUTO_OCR !== '0';
const PROJECT_ROOT = path.resolve(__dirname, '..');
const PYTHON_BIN = process.env.PYTHON_PATH || (process.platform === 'win32' ? 'python' : 'python3');
const RUN_OCR_SCRIPT = path.join(PROJECT_ROOT, 'run_ocr.py');
const LOG_FILE = path.join(__dirname, 'scraper.log');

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
  log('INFO', 'Scan this QR code with your WhatsApp phone:');
  qrcode.generate(qr, { small: true });
});

client.on('authenticated', () => log('INFO', 'Session authenticated'));

client.on('auth_failure', (msg) => log('ERROR', 'Auth failure:', msg));

client.on('disconnected', (reason) => {
  log('WARN', 'Client disconnected:', reason);
});

let _readyTimer = null;

client.on('ready', async () => {
  if (_readyTimer) clearTimeout(_readyTimer);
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

// ── Core save logic ─────────────────────────────────────────────────────────
async function saveMedia(msg) {
  // Sender: in a group, msg.author is the individual member JID.
  // msg.from is the group JID itself.
  const senderJid = msg.author || msg.from;
  const senderPhone = senderJid.replace(/@c\.us$/, '').replace(/@g\.us$/, '');

  // Stable per-message filename using the serialised message id
  const msgId = msg.id._serialized;
  const safeId = msgId.replace(/[^a-zA-Z0-9_-]/g, '_');

  // Deduplicate: skip if we already stored this message id
  const db = getPool();
  const [existing] = await db.execute(
    'SELECT id FROM pending_whatsapp_scans WHERE wa_message_id = ?',
    [msgId]
  );
  if (existing.length > 0) return; // already stored

  const media = await msg.downloadMedia();
  if (!media) return;

  const mimeType = media.mimetype || '';
  if (!mimeType.startsWith('image/')) return; // only images

  const ext = mimeType.split('/')[1].split(';')[0] || 'jpg';
  const filename = `${safeId}.${ext}`;
  const filepath = path.join(MEDIA_DIR, filename);

  fs.writeFileSync(filepath, Buffer.from(media.data, 'base64'));

  // WhatsApp timestamp is Unix seconds
  const receivedAt = new Date(msg.timestamp * 1000)
    .toISOString()
    .slice(0, 19)
    .replace('T', ' ');

  const [result] = await db.execute(
    `INSERT INTO pending_whatsapp_scans
       (image_path, sender_phone, received_at, wa_message_id)
     VALUES (?, ?, ?, ?)`,
    [filepath, senderPhone, receivedAt, msgId]
  );

  const scanId = result.insertId;
  log('INFO', `Saved image from ${senderPhone} → ${filename} (scan #${scanId})`);
  if (scanId) {
    triggerOcr(scanId);
  }
}

// ── Initial backfill ────────────────────────────────────────────────────────
async function listWorkoutImages() {
  return client.pupPage.evaluate(async (groupName, limit) => {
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
    let msgs = chat.msgs ? chat.msgs.getModelsArray().filter(keep) : [];
    if (limit > 0) {
      let stalls = 0;
      while (msgs.length < limit && stalls < 3) {
        const before = msgs.length;
        const loaded = await window
          .require('WAWebChatLoadMessages')
          .loadEarlierMsgs({ chat });
        if (loaded && loaded.length) {
          msgs = [...loaded.filter(keep), ...msgs];
        }
        msgs = chat.msgs ? chat.msgs.getModelsArray().filter(keep) : msgs;
        if (msgs.length === before) stalls += 1;
        else stalls = 0;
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
    const counts = {};
    for (const m of msgs) counts[m.type || 'unknown'] = (counts[m.type || 'unknown'] || 0) + 1;
    const images = msgs
      .filter((m) => {
        const type = m.type || '';
        const mime = m.mimetype || '';
        return type === 'image' || type === 'sticker' || mime.startsWith('image/') || !!m.isMedia;
      })
      .map((m) => ({
        id: wid(m.id),
        t: m.t || 0,
        author: wid(m.author) || wid(m.from),
        mimetype: m.mimetype || 'image/jpeg',
      }))
      .filter((m) => m.id);

    const sample = msgs.find((m) => m.type === 'image');
    let sampleId = null;
    if (sample) {
      sampleId = {
        resolved: wid(sample.id),
        idType: typeof sample.id,
        keys: sample.id && typeof sample.id === 'object' ? Object.keys(sample.id).slice(0, 12) : [],
      };
    }
    return { found: true, messageCount: msgs.length, types: counts, images, sampleId };
  }, GROUP_NAME, INITIAL_LIMIT);
}

async function downloadImage(msgId) {
  return client.pupPage.evaluate(async (id) => {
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
  }, msgId);
}

async function saveDownloadedImage(image, media) {
  const senderPhone = String(image.author || '')
    .replace(/@c\.us$/, '')
    .replace(/@g\.us$/, '')
    .replace(/@lid$/, '');
  const msgId = image.id;
  const safeId = msgId.replace(/[^a-zA-Z0-9_-]/g, '_');
  const db = getPool();
  const [existing] = await db.execute(
    'SELECT id FROM pending_whatsapp_scans WHERE wa_message_id = ?',
    [msgId]
  );
  if (existing.length > 0) return existing[0].id;

  const ext = (media.mimetype || 'image/jpeg').split('/')[1].split(';')[0] || 'jpg';
  const filename = `${safeId}.${ext}`;
  const filepath = path.join(MEDIA_DIR, filename);
  fs.writeFileSync(filepath, Buffer.from(media.data, 'base64'));

  const receivedAt = new Date((image.t || 0) * 1000)
    .toISOString()
    .slice(0, 19)
    .replace('T', ' ');
  const [result] = await db.execute(
    `INSERT INTO pending_whatsapp_scans
       (image_path, sender_phone, received_at, wa_message_id)
     VALUES (?, ?, ?, ?)`,
    [filepath, senderPhone, receivedAt, msgId]
  );
  const scanId = result.insertId;
  log('INFO', `Saved image from ${senderPhone} → ${filename} (scan #${scanId})`);
  if (scanId) triggerOcr(scanId);
  return scanId;
}

async function scrapeRecent() {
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
  let skipped = 0;
  for (const image of summary.images) {
    try {
      const media = await downloadImage(image.id);
      if (!media || !media.data) {
        log('WARN', `No media for ${image.id}:`, JSON.stringify(media));
        skipped++;
        continue;
      }
      await saveDownloadedImage(image, media);
      saved++;
    } catch (err) {
      log('WARN', `Could not save message ${image.id}:`, err && err.stack ? err.stack : String(err));
      skipped++;
    }
  }
  log('INFO', `Back-fill complete — ${saved} saved, ${skipped} skipped`);
}

// ── Start ───────────────────────────────────────────────────────────────────
log('INFO', `Starting WhatsApp scraper for group "${GROUP_NAME}"`);
log('INFO', `Media directory: ${MEDIA_DIR}`);
log('INFO', `Automatic OCR: ${AUTO_OCR ? 'on' : 'off'} (${PYTHON_BIN} ${RUN_OCR_SCRIPT})`);
if (process.env.SCAN_ONCE === '1') {
  _readyTimer = setTimeout(() => {
    log('ERROR', 'One-shot scan timed out before the WhatsApp client was ready. If a QR code was printed, scan it with the phone linked to this account and run the scan again.');
    process.exit(2);
  }, 300000);
}
client.initialize();
