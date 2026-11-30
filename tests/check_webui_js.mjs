import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..');

const files = [
  'extensions/webui/get_tool_message_handler/vibe-trading-backtest-card.js',
  'extensions/webui/chat-input-bottom-actions-end/vibe-trading-btn.html',
  'webui/dashboard.js',
  'webui/shared.js',
];

let bad = 0;
for (const rel of files) {
  let src = fs.readFileSync(path.join(root, rel), 'utf8');
  if (rel.endsWith('.html')) {
    const blocks = [...src.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
    try {
      // eslint-disable-next-line no-new-func
      new Function(blocks.join('\n'));
      console.log('OK   ' + rel + ' (' + blocks.length + ' inline scripts)');
    } catch (e) {
      bad++;
      console.log('FAIL ' + rel + ': ' + e.message);
    }
    continue;
  }
  // Strip the ESM import/export so a plain Function body can parse it; the
  // module syntax itself is validated by the browser, not by this check.
  src = src.replace(/^\s*import\s[\s\S]*?from\s*["'][^"']+["'];?\s*$/gm, '')
    .replace(/^\s*export\s+default\s+/gm, 'const __default = ');
  try {
    // eslint-disable-next-line no-new-func
    new Function(src);
    console.log('OK   ' + rel);
  } catch (e) {
    bad++;
    console.log('FAIL ' + rel + ': ' + e.message);
  }
}

// Every page's inline scripts must parse too.
for (const name of fs.readdirSync(path.join(root, 'webui'))) {
  if (!name.endsWith('.html')) continue;
  const src = fs.readFileSync(path.join(root, 'webui', name), 'utf8');
  const blocks = [...src.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)].map((m) => m[1]);
  const stripped = blocks
    .map((b) => b.replace(/^\s*import\s[\s\S]*?from\s*["'][^"']+["'];?\s*$/gm, '')
      .replace(/^\s*export\s+default\s+/gm, 'const __default = '))
    .join('\n');
  try {
    // eslint-disable-next-line no-new-func
    new Function(stripped);
    console.log('OK   webui/' + name);
  } catch (e) {
    bad++;
    console.log('FAIL webui/' + name + ': ' + e.message);
  }
}

process.exit(bad ? 1 : 0);
