"""Credential storage: the system keyring when there is one, an
encrypted file when there is not, and an honest refusal when
neither can actually protect the secret.

Backend order:

1. The `keyring` package, when installed. On Ubuntu that talks to
   GNOME Keyring through the Secret Service.
2. `secretstorage`, when installed, directly over D-Bus.
3. An encrypted file in the data directory. DeskDora ships no
   crypto library, so this uses only hashlib and hmac from the
   standard library: a key stretched from a passphrase with
   PBKDF2-HMAC-SHA256, an HMAC keystream, and encrypt-then-MAC so
   tampering and a wrong passphrase are detected, not silently
   decrypted into garbage. The passphrase comes from the caller or
   the DESKDORA_CREDENTIAL_PASSPHRASE environment variable.

   The honest limit: with no passphrase there is nothing to encrypt
   with that a person reading the file could not also derive, so
   the fallback refuses to store rather than pretend. A weak
   passphrase is weak protection; the system keyring is the right
   home for these secrets and the doctor command says which
   backend is in use.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import logging

log = logging.getLogger(__name__)

SERVICE = "deskdora"
_PBKDF2_ITERATIONS = 600000
_MIN_ITERATIONS = 100000
_MAX_ITERATIONS = 2000000


class CredentialError(Exception):
    pass


def _default_path():
    data_dir = os.environ.get("DESKDORA_DATA_DIR", os.path.expanduser("~/.local/share/deskdora"))
    return os.path.join(data_dir, "credentials.enc.json")


class _KeyringBackend:
    name = "system keyring (keyring package)"

    def __init__(self, module):
        self._kr = module

    def get(self, name):
        return self._kr.get_password(SERVICE, name)

    def set(self, name, value):
        self._kr.set_password(SERVICE, name, value)

    def delete(self, name):
        try:
            self._kr.delete_password(SERVICE, name)
        except Exception as _exc:
            log.warning("suppressed error in credentials: %s", _exc)

    def names(self):
        return None  # the keyring API cannot list; callers track names


class _SecretStorageBackend:
    name = "system keyring (Secret Service)"

    def __init__(self, module):
        self._ss = module
        self._bus = module.dbus_init()
        self._collection = module.get_default_collection(self._bus)
        if self._collection.is_locked():
            self._collection.unlock()

    def _items(self):
        return [
            item
            for item in self._collection.get_all_items()
            if item.get_attributes().get("service") == SERVICE
        ]

    def get(self, name):
        for item in self._items():
            if item.get_attributes().get("name") == name:
                return item.get_secret().decode("utf-8")
        return None

    def set(self, name, value):
        self.delete(name)
        self._collection.create_item(
            f"DeskDora: {name}", {"service": SERVICE, "name": name}, value.encode("utf-8")
        )

    def delete(self, name):
        for item in self._items():
            if item.get_attributes().get("name") == name:
                item.delete()

    def names(self):
        return sorted(item.get_attributes().get("name", "") for item in self._items())


def _derive(passphrase, salt, iterations):
    master = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, iterations, dklen=32)
    enc_key = hmac.new(master, b"deskdora-enc", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"deskdora-mac", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key, nonce, length):
    out, counter = b"", 0
    while len(out) < length:
        out += hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        counter += 1
    return out[:length]


class _EncryptedFileBackend:
    name = "encrypted file (passphrase)"

    def __init__(self, path, passphrase, iterations=_PBKDF2_ITERATIONS):
        if not passphrase:
            raise CredentialError(
                "no system keyring is available and no passphrase "
                "was given (set DESKDORA_CREDENTIAL_PASSPHRASE), so "
                "there is no honest way to store this secret; "
                "refusing to write it in plain text"
            )
        self.path = path
        self._passphrase = passphrase
        self._iterations = iterations

    def _read_all(self):
        try:
            with open(self.path) as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise CredentialError(f"cannot read credential file: {exc}")
        if not isinstance(data, dict):
            raise CredentialError("credential file is damaged: not an object")
        return data

    def _write_all(self, data):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".credentials-", suffix=".tmp")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            try:
                dfd = os.open(directory, os.O_RDONLY)
                os.fsync(dfd)
                os.close(dfd)
            except OSError as exc:
                log.warning("credential dir fsync failed: %s", exc)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self, name):
        record = self._read_all().get(name)
        if not record:
            return None
        if not isinstance(record, dict):
            raise CredentialError(f"credential {name!r} is damaged")
        try:
            if record.get("v", 1) != 1:
                raise ValueError("version")
            salt = base64.b64decode(record["salt"], validate=True)
            nonce = base64.b64decode(record["nonce"], validate=True)
            cipher = base64.b64decode(record["ciphertext"], validate=True)
            mac = record["mac"]
            iterations = record.get("iterations") or self._iterations
            if not isinstance(mac, str) or len(mac) != 64:
                raise ValueError("mac")
            if (
                not isinstance(iterations, int)
                or isinstance(iterations, bool)
                or not _MIN_ITERATIONS <= iterations <= _MAX_ITERATIONS
            ):
                raise ValueError("iterations")
            if len(salt) != 16 or len(nonce) != 16 or len(cipher) > 1048576:
                raise ValueError("lengths")
        except Exception:
            raise CredentialError(f"credential {name!r} is damaged")
        enc_key, mac_key = _derive(self._passphrase, salt, iterations)
        expected = hmac.new(
            mac_key, name.encode() + salt + nonce + cipher, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, mac):
            raise CredentialError(
                f"credential {name!r} failed its integrity check: "
                "wrong passphrase or a tampered file"
            )
        stream = _keystream(enc_key, nonce, len(cipher))
        plain = bytes(a ^ b for a, b in zip(cipher, stream))
        return plain.decode("utf-8")

    def set(self, name, value):
        data = self._read_all()
        salt, nonce = secrets.token_bytes(16), secrets.token_bytes(16)
        enc_key, mac_key = _derive(self._passphrase, salt, self._iterations)
        plain = value.encode("utf-8")
        stream = _keystream(enc_key, nonce, len(plain))
        cipher = bytes(a ^ b for a, b in zip(plain, stream))
        data[name] = {
            "v": 1,
            "salt": base64.b64encode(salt).decode(),
            "nonce": base64.b64encode(nonce).decode(),
            "ciphertext": base64.b64encode(cipher).decode(),
            "mac": hmac.new(
                mac_key, name.encode() + salt + nonce + cipher, hashlib.sha256
            ).hexdigest(),
            "iterations": self._iterations,
        }
        self._write_all(data)

    def delete(self, name):
        data = self._read_all()
        if name in data:
            del data[name]
            self._write_all(data)

    def names(self):
        return sorted(self._read_all())


def _machine_passphrase(path):
    """Fallback key in a separate 0600 file. Protects against a
    config-only leak, not against reading the whole data directory.
    The system keyring is preferred and probed first."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    key_path = os.path.join(directory, ".credentials-machine-key")
    try:
        with open(key_path) as fh:
            value = fh.read().strip()
        if len(value) >= 32:
            return value
    except FileNotFoundError:
        pass
    value = secrets.token_urlsafe(48)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".cred-key-", suffix=".tmp")
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(value)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, key_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return value


def _pick_backend(path, passphrase, iterations, allow_machine_key=False):
    try:
        import keyring

        backend = _KeyringBackend(keyring)
        backend.get("__deskdora_probe__")
        return backend
    except Exception as exc:
        log.warning("keyring backend unavailable: %s", exc)
    try:
        import secretstorage

        return _SecretStorageBackend(secretstorage)
    except Exception as exc:
        log.warning("secretstorage backend unavailable: %s", exc)
    if not passphrase and allow_machine_key:
        backend = _EncryptedFileBackend(path, _machine_passphrase(path), iterations)
        backend.name = "encrypted file (machine key)"
        return backend
    return _EncryptedFileBackend(path, passphrase, iterations)


class CredentialStore:
    """get/set/delete named secrets on the best available backend."""

    def __init__(
        self,
        path=None,
        passphrase=None,
        iterations=_PBKDF2_ITERATIONS,
        backend=None,
        allow_machine_key=False,
    ):
        if not _MIN_ITERATIONS <= int(iterations) <= _MAX_ITERATIONS:
            raise CredentialError("credential iterations out of range")
        self._backend = (
            backend
            if backend is not None
            else _pick_backend(
                path or _default_path(),
                passphrase or os.environ.get("DESKDORA_CREDENTIAL_PASSPHRASE", ""),
                iterations,
                allow_machine_key=allow_machine_key,
            )
        )

    @property
    def backend_name(self):
        return self._backend.name

    def get(self, name):
        return self._backend.get(str(name))

    def set(self, name, value):
        if not str(name).strip():
            raise CredentialError("credential name is required")
        self._backend.set(str(name), str(value))

    def delete(self, name):
        self._backend.delete(str(name))

    def names(self):
        return self._backend.names()


def backend_report(path=None, allow_machine_key=False):
    """Probe the same backend selection storage would use."""
    try:
        backend = _pick_backend(
            path or _default_path(),
            os.environ.get("DESKDORA_CREDENTIAL_PASSPHRASE", ""),
            _PBKDF2_ITERATIONS,
            allow_machine_key=allow_machine_key,
        )
        return {"backend": backend.name, "ok": True, "detail": "backend probe succeeded"}
    except Exception as exc:
        return {"backend": "none", "ok": False, "detail": str(exc)}
