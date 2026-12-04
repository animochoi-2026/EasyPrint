// Operator tool: prepare three single-file uploads inside an operator-owned Google Drive folder.
// Run with the account's existing @google/clasp login; nothing from that login goes in the ticket.
import { execSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { writeFile } from 'node:fs/promises';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

const [folder, output] = process.argv.slice(2);
if (!folder || !output?.endsWith('.epdiag')) throw new Error('Usage: node create_diagnostic_ticket.mjs <Drive folder ID> <output.epdiag>');
const npmRoot = execSync('npm root -g', {encoding: 'utf8'}).trim();
const { initAuth } = await import(pathToFileURL(path.join(npmRoot, '@google/clasp/build/src/auth/auth.js')));
const { credentials } = await initAuth({});
const tag = new Date().toISOString().slice(0, 10) + '-' + randomUUID().slice(0, 8);
const ticket = {format: 'easyprint-drive-v1', expires_at: new Date(Date.now() + 6 * 86400_000).toISOString()};
try {
  for (const stage of ['initial', 'warning', 'final']) {
    const response = await credentials.request({
      url: 'https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id,name',
      method: 'POST',
      headers: {'X-Upload-Content-Type': 'application/x-ndjson'},
      data: {name: 'EasyPrint-' + tag + '-' + stage + '.jsonl', parents: [folder]},
    });
    ticket[stage] = response.headers.get?.('location') || response.headers.location;
    if (!ticket[stage]) throw new Error('upload session unavailable');
  }
  await writeFile(output, JSON.stringify(ticket), {flag: 'wx', mode: 0o600});
  console.log('Prepared case', tag, 'valid until', ticket.expires_at);
} catch (error) {
  console.error('Could not prepare ticket.', error.response?.status || error.code || '');
  process.exitCode = 1;
}
