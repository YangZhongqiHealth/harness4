"""Repository-scoped GitHub App installation auth; never persist installation tokens."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import time

from pydantic import Field

from .contracts import Record, digest
from .github import GitHub, GitHubFailure, segment
from .model_contracts import strict_object


class AppConfig(Record):
    issuer: str = Field(min_length=1, max_length=100, pattern=r'^[A-Za-z0-9_.-]+$')
    private_key_file: str = Field(min_length=1, max_length=4096)


def load_app_config(path):
    path = Path(path).absolute()
    with path.open('rb') as stream:
        raw = stream.read(16_001)
    if len(raw) > 16_000:
        raise ValueError('App configuration exceeds limit.')
    config = AppConfig.model_validate_json(json.dumps(strict_object(raw.decode())))
    key = Path(config.private_key_file)
    if not key.is_absolute():
        key = path.parent / key
    return config.model_copy(update={'private_key_file': str(key.absolute())})


def app_binding(path):
    return digest(load_app_config(path)) if path else None


def load_signing_key(config):
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
        from cryptography.exceptions import UnsupportedAlgorithm
    except ImportError:
        raise GitHubFailure('Install the github-app extra to use GitHub App authentication.') from None
    path = Path(config.private_key_file)
    if path.is_symlink():
        raise GitHubFailure('App private key must be a private regular file, not a symlink.')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 64_000 or
                (os.name == 'posix' and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
            raise GitHubFailure('App key must be owned by this user, private (0600 on POSIX), and bounded.')
        raw = stream.read(64_001)
    try:
        key = serialization.load_pem_private_key(raw, password=None)
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise ValueError('Invalid signing key.')
        return key
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise GitHubFailure('Expected an unencrypted RSA private key of at least 2048 bits.') from None


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b'=')


class GitHubApp(GitHub):
    def __init__(self, repo, config: AppConfig, *, write=False, approval=False, protection=False, repair=None, transport=None):
        super().__init__(repo, transport=transport)
        self.config = config
        self._key = load_signing_key(config)
        self.permissions = {'contents': 'write' if write and not approval and repair is not False else 'read',
                            'pull_requests': 'write' if write or approval else 'read', 'checks': 'read'}
        if approval or protection:
            self.permissions['administration'] = 'read'
        self._access_token, self._expires, self._app = None, 0, None
        self._refresh_lock = asyncio.Lock()

    def jwt(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        now = int(time.time())
        header = b64(b'{"alg":"RS256","typ":"JWT"}')
        payload = b64(json.dumps({'iss': self.config.issuer, 'iat': now - 60, 'exp': now + 540},
                                 separators=(',', ':')).encode())
        signing_input = header + b'.' + payload
        return (signing_input + b'.' + b64(self._key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256()))).decode()

    async def app_request(self, method, path, body=None):
        return await self._request(method, path, body, token=self.jwt())

    async def token(self):
        if self._access_token is not None and time.time() < self._expires - 60:
            return self._access_token
        async with self._refresh_lock:
            if self._access_token is not None and time.time() < self._expires - 60:
                return self._access_token
            try:
                app = await self.app_request('GET', '/app')
                if (type(app['id']) is not int or app['id'] < 1 or
                        not isinstance(app['slug'], str) or not re.fullmatch(r'[A-Za-z0-9-]+', app['slug'])):
                    raise ValueError('Invalid App evidence.')
                if self._app and (app['id'], app['slug']) != (self._app['id'], self._app['slug']):
                    raise ValueError('App identity changed.')
                installation = await self.app_request('GET', f'/repos/{self.repo}/installation')
                if (type(installation['id']) is not int or installation['id'] < 1 or
                        installation['app_id'] != app['id'] or installation.get('suspended_at')):
                    raise ValueError('Invalid installation evidence.')
                result = await self.app_request('POST', f'/app/installations/{installation["id"]}/access_tokens',
                    {'repositories': [self.repo.split('/')[1]], 'permissions': self.permissions})
                repos = result['repositories']
                if len(repos) != 1 or repos[0]['full_name'].lower() != self.repo.lower():
                    raise ValueError('Token repository scope mismatch.')
                granted = result['permissions']
                if (any(granted.get(k) != v for k, v in self.permissions.items()) or
                        set(granted) - set(self.permissions) - {'metadata'} or
                        granted.get('metadata', 'read') != 'read'):
                    raise ValueError('Token permission scope mismatch.')
                token = result['token']
                expires = datetime.fromisoformat(result['expires_at'].replace('Z', '+00:00'))
                if expires.tzinfo is None:
                    raise ValueError('Missing token timezone.')
                expiry = expires.astimezone(timezone.utc).timestamp()
                if not isinstance(token, str) or not 1 <= len(token) <= 16_000 or not time.time() + 60 < expiry <= time.time() + 3900:
                    raise ValueError('Invalid token or expiry.')
                self._access_token, self._expires, self._app = token, expiry, {'id': app['id'], 'slug': app['slug']}
            except (ValueError, KeyError, TypeError, IndexError, AttributeError):
                # Tokens, JWTs, keys and server response bodies never enter errors.
                raise GitHubFailure('GitHub App authentication or scoped installation evidence failed; check installation, key and granted permissions.') from None
            return self._access_token

    async def actor(self):
        await self.token()
        login = self._app['slug'] + '[bot]'
        result = await self.request('GET', '/users/' + segment(login))
        if (type(result.get('id')) is not int or result['id'] < 1 or
                result.get('login') != login or result.get('type') != 'Bot'):
            raise GitHubFailure('GitHub App bot identity could not be verified.')
        return result
