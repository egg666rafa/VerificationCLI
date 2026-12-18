"""Flaskr regression candidate. Run with Node's playwright and a local Chromium."""
import json
import subprocess
import threading

from flaskr import create_app
from flaskr.db import init_db
from werkzeug.serving import make_server

BROWSER = r"""
const { chromium } = require('playwright');
const origin = process.argv[1];

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined
  });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(5000);
    await page.goto(origin + '/auth/register');
    for (const step of ['Register', 'Log In']) {
      await page.getByLabel('Username').fill('writer');
      await page.getByLabel('Password').fill('local-example');
      await page.getByRole('button', { name: step }).click();
    }
    await page.getByRole('link', { name: 'New' }).click();
    await page.getByLabel('Title').fill('Sunday notes');
    await page.getByLabel('Body').fill('The first apple was green.');
    const [post] = await Promise.all([
      page.waitForResponse(r => r.request().method() === 'POST'),
      page.getByRole('button', { name: 'Save' }).click()
    ]);
    const submitted = { status: post.status(), path: new URL(post.url()).pathname };
    await page.goto(origin + '/');
    await page.reload();
    const entries = await page.getByRole('article').evaluateAll(nodes => nodes.map(n => ({
      title: n.querySelector('h1')?.textContent, body: n.querySelector('p')?.textContent
    })));
    console.log(JSON.stringify({submitted, entries, browser: browser.version()}));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def test_publish_and_reload(tmp_path):
    app = create_app({'DATABASE': str(tmp_path / 'blog.sqlite')})
    with app.app_context():
        init_db()
    with make_server('127.0.0.1', 0, app, threaded=True) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = 'http://127.0.0.1:' + str(server.server_port)
            output = subprocess.check_output(['node', '-e', BROWSER, origin], timeout=40)
        finally:
            server.shutdown()
            thread.join()
    result = json.loads(output)
    assert result['entries'] == [{'title': 'Sunday notes', 'body': 'The first apple was green.'}], result
