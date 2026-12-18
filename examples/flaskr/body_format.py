"""Copy into Flaskr's tests/ as test_body_format.py to use its existing fixtures."""
from flaskr.db import get_db


def test_title_edit_preserves_body_format(app, client, auth):
    auth.login()
    body = '  Header\n  indented text  \n'
    with app.app_context():
        db = get_db()
        db.execute('UPDATE post SET body = ? WHERE id = 1', (body,))
        db.commit()
    reply = client.post('/1/update', data={'title': 'Second draft', 'body': body})
    assert reply.status_code == 302
    with app.app_context():
        row = get_db().execute('SELECT title, body FROM post WHERE id = 1').fetchone()
        assert dict(row) == {'title': 'Second draft', 'body': body}
