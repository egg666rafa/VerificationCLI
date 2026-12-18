"""Save a title-only edit in Chromium and verify both the reloaded post and SQLite."""
import json
import subprocess
import threading

import pytest
from flaskr import create_app
from flaskr.db import get_db, init_db
from werkzeug.serving import make_server

BROWSER = r"""
const { chromium } = require('playwright');
const [origin, body] = process.argv.slice(1);
(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH || undefined
  });
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(6000);
    await page.goto(origin + '/auth/register');
    for (const step of ['Register', 'Log In']) {
      await page.getByLabel('Username').fill('editor');
      await page.getByLabel('Password').fill('local-fixture');
      await page.getByRole('button', {name: step}).click();
    }
    await page.getByRole('link', {name: 'New'}).click();
    await page.getByLabel('Title').fill('First draft');
    await page.getByLabel('Body').fill(body);
    const save = page.getByRole('button', {name: 'Save'});
    await save.click();
    const article = page.getByRole('article');
    const before = await article.innerText();
    await article.getByRole('link', {name: /Edit/i}).click();
    const prefill = await page.getByLabel('Body').inputValue();
    await page.getByLabel('Title').fill('Second draft');
    await save.click();
    await page.waitForURL(origin + '/');
    await page.reload();
    const after = await article.innerText();
    const titleVisible = await article.getByRole('heading', {name: 'Second draft'}).isVisible();
    const bodyVisible = await article.getByText(body, {exact: true}).isVisible();
    console.log(JSON.stringify({before, prefill, after, titleVisible, bodyVisible}));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


def visit(tmp_path, body):
    app = create_app({'DATABASE': str(tmp_path / 'edit.sqlite')})
    with app.app_context():
        init_db()
    with make_server('127.0.0.1', 0, app, threaded=True) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            origin = 'http://127.0.0.1:' + str(server.server_port)
            output = subprocess.check_output(['node', '-e', BROWSER, origin, body], timeout=45)
        finally:
            server.shutdown()
            thread.join()
    result = json.loads(output)
    with app.app_context():
        row = get_db().execute('SELECT title, body FROM post WHERE id = 1').fetchone()
        result['persisted'] = dict(row) if row else None
    return result


@pytest.mark.parametrize('body', ['Keep these notes.', 'First line\nAnother line'], ids=['single', 'multi'])
def test_edit(tmp_path, body):
    result = visit(tmp_path, body)
    assert body in result['before'], result
    assert result['prefill'] == body, result
    assert result['titleVisible'] and result['bodyVisible'] and body in result['after'], result
    # Browser form submission uses CRLF even when the textarea value uses LF.
    assert result['persisted'] == {'title': 'Second draft', 'body': body.replace('\n', '\r\n')}, result
