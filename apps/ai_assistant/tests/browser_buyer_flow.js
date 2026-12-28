// Run by the opt-in Django browser test against a disposable live server.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { readFile, mkdtemp, rm } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const path = require('node:path');

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
async function until(check, timeout = 15000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const value = await check();
    if (value) return value;
    await sleep(50);
  }
  throw new Error('Browser verification timed out.');
}

async function run() {
  const fixture = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
  const directory = await mkdtemp(path.join(tmpdir(), 'vendora-browser-'));
  const browser = spawn(process.env.VENDORA_TEST_BROWSER, [
    '--headless', '--disable-gpu', '--disable-background-networking', '--no-first-run',
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost',
    '--remote-debugging-port=0', `--user-data-dir=${directory}`, 'about:blank',
  ], { windowsHide: true, stdio: ['ignore', 'ignore', 'pipe'] });
  let browserErrors = '';
  browser.stderr.on('data', data => { browserErrors = (browserErrors + data).slice(-2500); });
  browser.on('error', error => { browserErrors = String(error); });
  let websocket;
  try {
    const port = await until(async () => {
      const content = await readFile(path.join(directory, 'DevToolsActivePort'), 'utf8').catch(() => '');
      return Number(content.split('\n')[0]);
    });
    const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    websocket = new WebSocket(pages.find(target => target.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
      websocket.addEventListener('open', resolve, { once: true });
      websocket.addEventListener('error', reject, { once: true });
    });
    const waiting = new Map();
    let serial = 0;
    websocket.addEventListener('message', ({data}) => {
      const message = JSON.parse(data);
      const pending = waiting.get(message.id);
      if (pending) {
        waiting.delete(message.id);
        if (message.error) pending.reject(new Error(message.error.message));
        else pending.resolve(message.result);
      }
    });
    function call(method, params = {}) {
      return new Promise((resolve, reject) => {
        const id = ++serial;
        waiting.set(id, {resolve, reject});
        websocket.send(JSON.stringify({id, method, params}));
      });
    }
    async function js(expression) {
      const result = await call('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true});
      if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description);
      return result.result.value;
    }
    await call('Network.enable');
    for (const [name, value] of Object.entries(fixture.cookies)) {
      await call('Network.setCookie', {name, value, url: fixture.base});
    }
    await call('Page.navigate', {url: fixture.base + '/products/'});
    await until(() => js("document.readyState === 'complete' && !!document.getElementById('vendoraChatInput')"));
    await js("document.getElementById('vendoraChatToggle').click()");
    const elapsed = [];
    for (const [index, turn] of fixture.turns.entries()) {
      const ready = await js("document.getElementById('vendoraChatSend').disabled === false");
      assert.equal(ready, true);
      const started = performance.now();
      if (turn.quickReply) {
        assert.equal(await js(`(() => {
          const choices = [...document.querySelectorAll('.vendora-chat-quick-replies button')];
          const choice = choices.find(button => button.textContent === ${JSON.stringify(turn.quickReply)});
          if (!choice) return false;
          choice.click();
          return true;
        })()`), true);
      } else {
        await js(`(() => {
          document.getElementById('vendoraChatInput').value = ${JSON.stringify(turn.message)};
          document.getElementById('vendoraChatSend').click();
        })()`);
      }
      const answer = await until(() => js(`(() => {
        const messages = document.querySelectorAll('.vendora-chat-bubble.bot');
        if (messages.length < ${index + 2} || document.getElementById('vendoraChatSend').disabled) return null;
        const last = messages[messages.length - 1];
        const cards = last.nextElementSibling?.classList.contains('vendora-chat-links')
          ? [...last.nextElementSibling.querySelectorAll('.vendora-chat-product')] : [];
        return {text: last.innerText, cards: cards.map(card => ({
          name: card.querySelector('strong').textContent,
          price: card.querySelector('.price').textContent,
          href: card.querySelector('a').getAttribute('href'),
          facts: [...card.children].map(node => node.textContent)
        }))};
      })()`));
      elapsed.push(Math.round(performance.now() - started));
      assert.ok(answer.text.includes(turn.expected), answer.text);
      assert.deepEqual(answer.cards.map(card => card.href), turn.urls);
      for (const card of answer.cards) {
        const expected = fixture.products[card.href];
        assert.equal(card.name, expected.name);
        assert.equal(card.price, expected.price);
        assert.ok(card.facts.includes(expected.rating));
        assert.ok(card.facts.includes(expected.availability));
      }
    }
    process.stdout.write(JSON.stringify({turns: elapsed.length, ui_ready_ms: elapsed}));
  } catch (error) {
    throw new Error(browserErrors ? error.message + '\n' + browserErrors : error.message, {cause: error});
  } finally {
    websocket?.close();
    browser.kill();
    await sleep(250);
    await rm(directory, {recursive: true, force: true, maxRetries: 4, retryDelay: 200}).catch(() => {});
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
