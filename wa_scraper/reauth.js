'use strict';

const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

const dir = __dirname;
const requestPath = path.join(dir, 'reauth.request');
const statusPath = path.join(dir, 'wa_login.json');

function scraperIsRunning() {
  try {
    const status = JSON.parse(fs.readFileSync(statusPath, 'utf8'));
    const stamp = new Date(status.updated).getTime();
    return Number.isFinite(stamp) && Date.now() - stamp < 150000;
  } catch (err) {
    return false;
  }
}

fs.writeFileSync(requestPath, new Date().toISOString());

if (scraperIsRunning()) {
  console.log('Asked the running scraper to drop its saved WhatsApp login.');
  console.log('A new QR code is written to wa_scraper/scraper.log and shown on WA Login.');
  console.log('That login is kept for later scraper starts until WhatsApp rejects it.');
  setTimeout(() => {
    let status = {};
    try { status = JSON.parse(fs.readFileSync(statusPath, 'utf8')); } catch (err) { status = {}; }
    const message = String(status.message || '');
    if (status.status === 'qr' || status.status === 'starting' || message.includes('Clearing the saved')) {
      console.log('The scraper accepted the request.');
      process.exit(0);
    }
    console.log('The running scraper did not accept the request. Stop it, then run npm run reauth again.');
    process.exit(1);
  }, 5000);
} else {
  console.log('No scraper is running. Starting one without the saved login.');
  console.log('Scan the QR code printed here. It is also saved for the WA Login page.');
  const child = spawn(process.execPath, [path.join(dir, 'index.js')], {
    cwd: dir,
    stdio: 'inherit',
  });
  child.on('exit', (code) => process.exit(code == null ? 1 : code));
}
