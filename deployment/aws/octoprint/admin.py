"""Password and session storage for the loopback-only EC2 analyst dashboard."""
from contextlib import contextmanager
import getpass
import hashlib
import re
import secrets
import sqlite3
import time

import bcrypt

from deployment.aws.octoprint.common import ROOT

DB = ROOT / 'admin' / 'access.sqlite3'
SESSION_SECONDS = 8 * 3600
LOGIN_WINDOW = 300
USERNAME = re.compile(r'[A-Za-z0-9_.-]{1,32}')


def password_bytes(password, *, new=False):
    raw = password.encode('utf-8')
    if not (12 if new else 1) <= len(raw) <= 72 or '\0' in password:
        raise ValueError('Choose a password from 12 to 72 UTF-8 bytes')
    return raw


def valid_password(password, digest):
    try:
        return bcrypt.checkpw(password_bytes(password), digest)
    except ValueError:
        return False


def account_values(username, password):
    if not USERNAME.fullmatch(username):
        raise ValueError('Use 1 to 32 letters, numbers, periods, hyphens, or underscores in the username')
    return username, bcrypt.hashpw(password_bytes(password, new=True), bcrypt.gensalt(12))


def token_hash(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


class Store:
    def __init__(self, path=DB):
        self.path = path

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        with self.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS account (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1), username TEXT NOT NULL,
                    digest BLOB NOT NULL, must_change INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY, csrf TEXT NOT NULL, expires INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts (source TEXT NOT NULL, at INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS attempts_time on attempts(at);
            """)
            if not connection.execute('SELECT 1 FROM account').fetchone():
                digest = bcrypt.hashpw(b'admin', bcrypt.gensalt(12))
                connection.execute('INSERT OR IGNORE INTO account VALUES (1, ?, ?, 1)', ('admin', digest))

    def authenticate(self, source, username, password):
        now = int(time.time())
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('DELETE FROM attempts WHERE at <= ?', (now - LOGIN_WINDOW,))
            total, peer = connection.execute(
                'SELECT count(*), count(CASE WHEN source=? THEN 1 END) FROM attempts WHERE at > ?',
                (source, now - LOGIN_WINDOW)).fetchone()
            if peer >= 8 or total >= 30:
                raise PermissionError('Too many login attempts. Wait five minutes and try again.')
            connection.execute('INSERT INTO attempts VALUES (?, ?)', (source, now))
            account = connection.execute('SELECT * FROM account').fetchone()
        # BCrypt work is deliberately outside the write transaction. Recheck
        # the digest when issuing the session to handle concurrent resets.
        valid = valid_password(password, account['digest'])
        if not (valid and secrets.compare_digest(username.encode(), account['username'].encode())):
            return None
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            if connection.execute('SELECT digest FROM account').fetchone()[0] != account['digest']:
                return None
            connection.execute('DELETE FROM attempts WHERE source=?', (source,))
            connection.execute('DELETE FROM sessions WHERE expires <= ?', (now,))
            return self.new_session(connection)

    @staticmethod
    def new_session(connection):
        token = secrets.token_urlsafe(32)
        connection.execute('INSERT INTO sessions VALUES (?, ?, ?)',
                           (token_hash(token), secrets.token_urlsafe(32), int(time.time()) + SESSION_SECONDS))
        return token

    def session(self, token):
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
            return None
        with self.connect() as connection:
            return connection.execute('SELECT sessions.*, account.username, account.must_change '
                                      'FROM sessions CROSS JOIN account WHERE token=? AND expires>?',
                                      (token_hash(token), int(time.time()))).fetchone()

    def logout(self, session):
        with self.connect() as connection:
            connection.execute('DELETE FROM sessions WHERE token=?', (session['token'],))

    def change(self, session, current_password, username, new_password):
        with self.connect() as connection:
            account = connection.execute('SELECT * FROM account').fetchone()
        if not valid_password(current_password, account['digest']):
            raise ValueError('Current password is incorrect')
        if not USERNAME.fullmatch(username):
            raise ValueError('Use 1 to 32 letters, numbers, periods, hyphens, or underscores in the username')
        if account['must_change'] and not new_password:
            raise ValueError('A new password is required')
        if new_password:
            if new_password == 'admin' or valid_password(new_password, account['digest']):
                raise ValueError('Choose a different password')
            _, digest = account_values(username, new_password)
        else:
            digest = account['digest']
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            valid = connection.execute('SELECT 1 FROM sessions WHERE token=? AND expires>?',
                                       (session['token'], int(time.time()))).fetchone()
            changed = connection.execute('SELECT digest FROM account').fetchone()[0] != account['digest']
            if not valid or changed:
                raise ValueError('Your session changed. Sign in again.')
            connection.execute('UPDATE account SET username=?, digest=?, must_change=0', (username, digest))
            connection.execute('DELETE FROM sessions')
            return self.new_session(connection)

    def recover(self, username, password):
        username, digest = account_values(username, password)
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('UPDATE account SET username=?, digest=?, must_change=0', (username, digest))
            connection.execute('DELETE FROM sessions')
            connection.execute('DELETE FROM attempts')


def main():
    import argparse
    import os
    import sys
    from deployment.aws.octoprint.common import require_mount
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('initialize', 'recover'))
    args = parser.parse_args()
    require_mount()
    os.umask(0o077)
    store = Store()
    store.initialize()
    if args.action == 'recover':
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            parser.error('Run password recovery interactively from a terminal')
        username = input('New administrator username [admin]: ').strip() or 'admin'
        password = getpass.getpass('New password: ')
        if password != getpass.getpass('Confirm new password: '):
            parser.error('Passwords do not match')
        store.recover(username, password)
        print('Administrator credentials updated. Active sessions were revoked.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
