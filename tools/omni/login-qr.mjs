import { writeFileSync } from 'node:fs';
import QRCode from 'qrcode';
import { createProgram } from './node_modules/weread-omni/dist/cli.js';
import { AccountManager } from './node_modules/weread-omni/dist/accounts.js';

const root = '/home/user/Doubao/chats/38459371246525442';
const program = createProgram({
  accountManager: new AccountManager(),
  renderQr: async (url) => {
    writeFileSync(`${root}/weread-cloud-qr-url.txt`, url, { mode: 0o600 });
    await QRCode.toFile(`${root}/weread-cloud-login-qr.png`, url, { width: 512, margin: 2 });
    return '';
  },
});

try {
  await program.parseAsync(process.argv);
  writeFileSync(`${root}/weread-cloud-login-result.json`, JSON.stringify({ ok: true }), { mode: 0o600 });
} catch (error) {
  writeFileSync(`${root}/weread-cloud-login-result.json`, JSON.stringify({ ok: false, error: String(error) }), { mode: 0o600 });
  process.exitCode = 1;
}
