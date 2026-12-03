#!/usr/bin/env python3
"""
Security Manager for HUMANEX BOT v5.0.

Provides device/user-bound encryption for the bot's stored data (the
cookie cache, config files, and the non-Windows license fallback),
plus rate limiting and a startup integrity check of the security
directory's key files. It does NOT make the installed app undecryptable
or tamper-proof: the shipped bundle is readable Python bytecode, and a
process running as the same Windows user can call DPAPI just like the
app can. See the Round 26 security audit for the honest ceiling.
"""

import ctypes
import os
import sys
import json
import hashlib
import base64
import time
import uuid
import platform
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List
import hmac
import secrets

try:
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    CRYPTO_AVAILABLE = True
except ImportError:
    CRYPTO_AVAILABLE = False


# Encrypted-blob format (encrypt_bytes / decrypt_bytes, and the cookie
# cache in humanexbot_v5.py):
#   bytes 0..3  magic b'HXB1' ("Humanex Bot" envelope)
#   byte  4     format version (2 = current, 1 = legacy)
#   bytes 5..   Fernet token (AES-128-CBC + HMAC-SHA256, as produced by
#               cryptography.fernet)
# The magic + version let callers tell an encrypted blob apart from a
# legacy plaintext file without trying to decrypt it, and let
# decrypt_bytes() pick the right key derivation for the blob's version.
#
# Version 2 (current, Round 26): the Fernet key is derived from a
# random 32-byte master key with PBKDF2 (per-purpose - see
# _derive_purpose_key - plus the per-install salt in pbkdf2.salt).
# The master key itself is stored DPAPI-protected in security/master.key
# (envelope b'HXMK1' + the DPAPI blob), so it cannot leave the Windows
# user + machine that created it. A copied app-data folder is useless
# on another machine/user: DPAPI cannot unprotect the master key there,
# so v2 blobs do not decrypt. (A process running as the SAME user can
# still call DPAPI - that is inherent to DPAPI user scope, not a flaw
# in this scheme; see the Round 26 audit.)
#
# Version 1 (legacy): the key is derived from the HWID (or a
# caller-supplied password) plus the per-install salt. The HWID and the
# salt are both plaintext files in the same directory tree, so a v1
# blob decrypts anywhere the folder is copied to. v1 blobs are still
# readable (migration path: decrypt with the legacy derivation, then
# re-encrypt as v2 - see migrate_blob()), and new blobs are v1 only
# when no master key exists: on non-Windows (no DPAPI) or when a caller
# supplies a password (portable by design). On Windows, encryption with
# no master key fails closed instead of silently writing a v1 blob.
#
# The per-install salt (pbkdf2.salt) is NOT stored in the blob; it is
# persisted in the security dir. If the salt file is lost or
# regenerated, old blobs are undecryptable and callers must treat them
# as corrupt.
ENCRYPTED_MAGIC = b'HXB1'
ENCRYPTED_FORMAT_VERSION = 2
ENCRYPTED_FORMAT_VERSION_LEGACY = 1
MASTER_KEY_MAGIC = b'HXMK1'
_ENCRYPTED_HEADER_LEN = len(ENCRYPTED_MAGIC) + 1


def is_encrypted_blob(data) -> bool:
    """True if *data* starts with the encrypted-blob magic header.

    A blob with a newer, unknown version byte still counts as encrypted
    (it is detectable as such, just not decryptable by this version);
    decrypt_bytes() rejects the version explicitly.
    """
    return (
        isinstance(data, (bytes, bytearray))
        and len(data) > _ENCRYPTED_HEADER_LEN
        and bytes(data[:len(ENCRYPTED_MAGIC)]) == ENCRYPTED_MAGIC
    )



if os.name == "nt":
    class _DpapiBlob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32),
                    ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    def _dpapi_protect(payload: bytes) -> bytes:
        """Protect *payload* with Windows DPAPI (current user + machine).

        Same pattern as license_client.py's _dpapi_protect (duplicated
        here because license_client imports this module for the LOCAL2
        license envelope - importing it back would be a cycle). Raises
        OSError if DPAPI fails.
        """
        crypt = ctypes.windll.crypt32.CryptProtectData
        local_free = ctypes.windll.kernel32.LocalFree
        source = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
        blob_in = _DpapiBlob(len(payload), source)
        blob_out = _DpapiBlob()
        if not crypt(ctypes.byref(blob_in), None, None, None, None, 0,
                     ctypes.byref(blob_out)):
            raise OSError("Windows data protection failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            local_free(blob_out.pbData)

    def _dpapi_unprotect(payload: bytes) -> bytes:
        """Reverse _dpapi_protect. Raises OSError if DPAPI fails (e.g. the
        blob was protected by a different user or machine)."""
        crypt = ctypes.windll.crypt32.CryptUnprotectData
        local_free = ctypes.windll.kernel32.LocalFree
        source = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
        blob_in = _DpapiBlob(len(payload), source)
        blob_out = _DpapiBlob()
        if not crypt(ctypes.byref(blob_in), None, None, None, None, 0,
                     ctypes.byref(blob_out)):
            raise OSError("Windows data protection failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            local_free(blob_out.pbData)
else:
    def _dpapi_protect(payload: bytes) -> bytes:
        raise OSError("Windows data protection is not available on this platform")

    def _dpapi_unprotect(payload: bytes) -> bytes:
        raise OSError("Windows data protection is not available on this platform")


class SecurityManager:
    """
    Device/user-bound encryption for the bot's stored data, plus rate
    limiting and a startup integrity check.

    What it actually provides:
    - Cookie/config/file encryption (Fernet) keyed by a DPAPI-bound
      master key on Windows (v2 blobs) or the HWID + per-install salt
      elsewhere (v1 blobs, legacy).
    - A checksum baseline over the security directory's key files
      (verify_integrity) - catches accidental corruption, not a
      determined attacker (the baseline is unsigned plaintext).
    - Rate limiting and (log-only) environment notes.

    What it does NOT provide: tamper-proofing, or any protection
    against a process running as the same user (DPAPI user scope is
    decryptable by any same-user process) or against someone
    inspecting the installed app. See the Round 26 security audit.
    """
    
    def __init__(self, app_name: str = "HUMANEX BOT v5.0", data_dir: Optional[Path] = None):
        self.app_name = app_name
        self.security_dir = data_dir or (
            Path(os.environ.get("APPDATA", Path.home())) / "HumanexBot" / "security"
        )
        self.security_dir.mkdir(exist_ok=True, parents=True)
        
        self.hwid_file = self.security_dir / "hwid.dat"
        self.config_file = self.security_dir / "config.enc"
        self.integrity_file = self.security_dir / "integrity.json"
        self.salt_file = self.security_dir / "pbkdf2.salt"
        # Round 26 (G1): the DPAPI-protected master key (b'HXMK1' +
        # DPAPI blob). Created lazily by _get_or_create_master_key()
        # on first encryption, or eagerly at startup by
        # ensure_key_material().
        self.master_key_file = self.security_dir / "master.key"
        
        self._master_key = None
        self._session_token = None
        self._init_session()
        
    def _init_session(self):
        """Initialize security session."""
        self._session_token = secrets.token_hex(32)
        self._check_environment()
        
    def _check_environment(self):
        """Check if running in a safe environment (not VM, debugger, etc.)."""
        checks = []
        
        # Check for common VM/sandbox indicators
        vm_indicators = [
            'vmware', 'virtualbox', 'qemu', 'xen', 'parallels',
            'virtual', 'sandbox', 'wine'
        ]
        
        system_info = platform.platform().lower()
        for indicator in vm_indicators:
            if indicator in system_info:
                checks.append(f"VM indicator detected: {indicator}")
        
        # Check for debugger (basic check)
        if hasattr(sys, 'gettrace') and sys.gettrace() is not None:
            checks.append("Debugger detected")
        
        # Log checks (but don't block - some users may run in VMs legitimately)
        if checks:
            self._log_security_event("environment_check", {
                "warnings": checks,
                "timestamp": datetime.now().isoformat()
            })
    
    def _log_security_event(self, event_type: str, data: Dict[str, Any]):
        """Log security events securely."""
        log_file = self.security_dir / "security.log"
        event = {
            "type": event_type,
            "timestamp": datetime.now().isoformat(),
            "session": self._session_token[:8],  # Only log partial token
            "data": data
        }
        
        try:
            with open(log_file, 'a') as f:
                f.write(json.dumps(event) + "\n")
        except Exception:
            pass  # Silent fail for logging
    
    def generate_hardware_id(self) -> str:
        """
        Generate unique hardware ID for this machine.
        Uses multiple system identifiers for uniqueness.
        """
        identifiers = []
        
        # System UUID (best identifier on most systems)
        try:
            if platform.system() == "Windows":
                import subprocess
                # Round 23: wmic was removed from Windows (deprecated
                # in Win 11 24H2+), so this printed "'wmic' is not
                # recognized" on every fresh hardware-ID lookup.
                # Get-CimInstance reads the same
                # Win32_ComputerSystemProduct source, so the UUID value
                # is identical.
                result = subprocess.check_output(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                     "(Get-CimInstance Win32_ComputerSystemProduct).UUID"],
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                )
                text = result.decode(errors="ignore").strip()
                uuid_line = text.splitlines()[0].strip() if text else ""
                if uuid_line and uuid_line != "FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF":
                    identifiers.append(uuid_line)
            elif platform.system() == "Linux":
                machine_id_files = ['/etc/machine-id', '/var/lib/dbus/machine-id']
                for file_path in machine_id_files:
                    if os.path.exists(file_path):
                        with open(file_path, 'r') as f:
                            identifiers.append(f.read().strip())
                        break
            elif platform.system() == "Darwin":  # macOS
                import subprocess
                result = subprocess.check_output(
                    ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                    stderr=subprocess.DEVNULL
                )
                for line in result.decode().split('\n'):
                    if 'IOPlatformUUID' in line:
                        uuid_val = line.split('"')[3]
                        identifiers.append(uuid_val)
                        break
        except Exception:
            pass
        
        # Fallback: Use platform info
        if not identifiers:
            identifiers.extend([
                platform.node(),
                platform.machine(),
                platform.processor()
            ])
        
        # Create hash from all identifiers
        combined = "|".join(str(i) for i in identifiers if i)
        hwid = hashlib.sha256(combined.encode()).hexdigest()
        
        # Save HWID
        try:
            with open(self.hwid_file, 'w') as f:
                f.write(hwid)
        except Exception:
            pass
        
        return hwid
    
    def get_hardware_id(self) -> str:
        """Get cached or generate new hardware ID."""
        if self.hwid_file.exists():
            try:
                with open(self.hwid_file, 'r') as f:
                    return f.read().strip()
            except Exception:
                pass
        
        return self.generate_hardware_id()
    
    def _get_or_create_salt(self) -> bytes:
        """Return the per-install PBKDF2 salt, generating it once.

        The salt is random per install and persisted in the security dir.
        It is NOT derived from the app name, so two installs derive
        different keys from the same hardware ID / password.
        """
        try:
            if self.salt_file.exists():
                salt = base64.b64decode(self.salt_file.read_bytes())
                if len(salt) >= 16:
                    return salt
        except Exception:
            pass
        salt = secrets.token_bytes(32)
        try:
            self.salt_file.write_bytes(base64.b64encode(salt))
        except Exception:
            pass
        return salt

    def _stored_salt(self) -> Optional[bytes]:
        """Return the persisted per-install salt, or None if never created."""
        try:
            if self.salt_file.exists():
                salt = base64.b64decode(self.salt_file.read_bytes())
                if len(salt) >= 16:
                    return salt
        except Exception:
            pass
        return None

    @staticmethod
    def _legacy_salt(app_name: str) -> bytes:
        """Salt used by configs encrypted before per-install salts existed."""
        return app_name.encode()

    def _derive_key(self, key_source: str, salt: bytes) -> bytes:
        """Derive a Fernet key from key material and a salt (PBKDF2)."""
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=100000,
        )
        return base64.urlsafe_b64encode(kdf.derive(key_source.encode()))

    def _get_or_create_master_key(self) -> Optional[bytes]:
        """Return the 32-byte DPAPI-bound master key, creating it once.

        Windows only. The key is random per install and stored
        DPAPI-protected in security/master.key, so it cannot leave the
        Windows user + machine that created it. Returns None on
        non-Windows, or if DPAPI fails (fail closed - the caller must
        not silently fall back to the portable v1 derivation on
        Windows). A stored key that cannot be unprotected (corrupt
        file, or a folder copied from another machine/user) is replaced
        with a fresh key: the old v2 blobs are unrecoverable either way,
        and regenerating lets the app keep working.
        """
        if self._master_key is not None:
            return self._master_key
        if os.name != "nt":
            return None
        stored = None
        try:
            if self.master_key_file.exists():
                envelope = self.master_key_file.read_bytes()
                if envelope.startswith(MASTER_KEY_MAGIC):
                    stored = _dpapi_unprotect(envelope[len(MASTER_KEY_MAGIC):])
        except Exception:
            stored = None
        if stored is not None and len(stored) == 32:
            self._master_key = stored
            return self._master_key
        if self.master_key_file.exists():
            # Present but unusable (bad magic, corrupt blob, wrong
            # length, or a folder copied from another machine/user):
            # replace it. The old v2 blobs are unrecoverable either way.
            self._log_security_event("master_key_regenerated", {})
        try:
            master = secrets.token_bytes(32)
            self.master_key_file.write_bytes(
                MASTER_KEY_MAGIC + _dpapi_protect(master)
            )
            self._master_key = master
            return self._master_key
        except Exception:
            return None

    def _derive_purpose_key(self, purpose: str) -> Optional[bytes]:
        """Derive a Fernet key for *purpose* from the DPAPI master key.

        PBKDF2-HMAC-SHA256 (100 000 iterations) over the master key plus
        the purpose label, salted with the per-install salt. The purpose
        label domain-separates keys so a blob for one purpose (e.g. the
        cookie cache, "bytes") cannot be decrypted as another (e.g. a
        config blob, "config"). Returns None when no master key is
        available (non-Windows, or DPAPI failure).
        """
        master = self._get_or_create_master_key()
        if master is None:
            return None
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=self._get_or_create_salt(),
            iterations=100000,
        )
        return base64.urlsafe_b64encode(
            kdf.derive(master + b"|" + purpose.encode("utf-8"))
        )

    def ensure_key_material(self) -> None:
        """Create the per-install key files if they do not exist yet.

        Called at startup (before verify_integrity) so the integrity
        baseline - written on first run - covers them; they are created
        lazily on first encryption otherwise, so this only moves the
        creation earlier. Never raises.
        """
        try:
            self.get_hardware_id()
        except Exception:
            pass
        try:
            self._get_or_create_salt()
        except Exception:
            pass
        try:
            self._get_or_create_master_key()
        except Exception:
            pass

    def encrypt_config(self, config_data: Dict[str, Any],
                      password: Optional[str] = None) -> bool:
        """
        Encrypt configuration data.
        
        Args:
            config_data: Configuration dictionary to encrypt
            password: Optional password (uses hardware ID if not provided)
            
        Returns:
            True if successful
        """
        if not CRYPTO_AVAILABLE:
            self._log_security_event(
                "encryption_error",
                {"error": "cryptography package is unavailable"},
            )
            return False
        
        try:
            # Round 26 (G1): no password -> the DPAPI-bound master key
            # (purpose "config"). On Windows without a master key, fail
            # closed instead of silently writing a portable v1 blob;
            # on non-Windows there is no DPAPI, so the HWID +
            # per-install salt derivation is the best available. A
            # caller password is portable by design, so it keeps the
            # legacy derivation.
            key = None
            if password is None:
                key = self._derive_purpose_key("config")
                if key is None and os.name == "nt":
                    self._log_security_event(
                        "encryption_error",
                        {"error": "DPAPI master key unavailable; refusing to encrypt config"},
                    )
                    return False
            if key is None:
                # Caller password, or no master key (non-Windows):
                # legacy HWID/password + per-install salt derivation.
                key_source = password or self.get_hardware_id()

                # Per-install random salt (generated once, persisted in the
                # security dir); never the static app name.
                key = self._derive_key(key_source, self._get_or_create_salt())

            # Encrypt data
            fernet = Fernet(key)
            json_data = json.dumps(config_data)
            encrypted = fernet.encrypt(json_data.encode())
            
            # Save encrypted config
            with open(self.config_file, 'wb') as f:
                f.write(encrypted)
            
            return True
            
        except Exception as e:
            self._log_security_event("encryption_error", {"error": str(e)})
            return False
    
    def decrypt_config(self, password: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Decrypt configuration data.
        
        Args:
            password: Optional password (uses hardware ID if not provided)
            
        Returns:
            Decrypted configuration dict or None
        """
        if not self.config_file.exists():
            return None
        
        if not CRYPTO_AVAILABLE:
            self._log_security_event(
                "decryption_error",
                {"error": "cryptography package is unavailable"},
            )
            return None
        
        try:
            with open(self.config_file, 'rb') as f:
                encrypted = f.read()

            # Round 26 (G1): try the DPAPI master key (purpose "config")
            # first - that is what new blobs use. Then the legacy
            # derivations (per-install salt, then the old static
            # app-name salt) so configs encrypted before this release
            # still decrypt. A wrong key just fails the Fernet
            # authentication and we move on to the next candidate.
            candidate_keys = []
            if password is None:
                purpose_key = self._derive_purpose_key("config")
                if purpose_key is not None:
                    candidate_keys.append(purpose_key)
            key_source = password or self.get_hardware_id()
            salts = [self._stored_salt(), self._legacy_salt(self.app_name)]
            salts = [s for s in salts if s is not None]
            # Deduplicate while preserving order.
            seen = set()
            salts = [s for s in salts if not (s in seen or seen.add(s))]
            for salt in salts:
                candidate_keys.append(self._derive_key(key_source, salt))

            last_error = None
            for key in candidate_keys:
                try:
                    fernet = Fernet(key)
                    decrypted = fernet.decrypt(encrypted)
                    return json.loads(decrypted.decode())
                except Exception as e:  # InvalidToken or bad payload; try next key
                    last_error = e
                    continue

            raise last_error if last_error is not None else ValueError(
                "decryption failed with all known keys"
            )

        except Exception as e:
            self._log_security_event("decryption_error", {"error": str(e)})
            return None

    def _try_decrypt_token(self, token: bytes, key_source: str) -> Optional[bytes]:
        """Decrypt a raw Fernet token, trying each known salt in turn.

        Returns the plaintext bytes, or None if no salt decrypts it.
        (The per-install salt first; the legacy static app-name salt
        second, for data encrypted before per-install salts existed.)
        """
        salts = [self._stored_salt(), self._legacy_salt(self.app_name)]
        salts = [s for s in salts if s is not None]
        # Deduplicate while preserving order.
        seen = set()
        salts = [s for s in salts if not (s in seen or seen.add(s))]

        last_error = None
        for salt in salts:
            try:
                key = self._derive_key(key_source, salt)
                return Fernet(key).decrypt(token)
            except Exception as e:  # InvalidToken or bad payload; try next salt
                last_error = e
                continue

        if last_error is not None:
            self._log_security_event("decryption_error", {"error": str(last_error)})
        return None

    def encrypt_bytes(self, plaintext: bytes,
                      password: Optional[str] = None,
                      purpose: str = "bytes") -> Optional[bytes]:
        """
        Encrypt arbitrary bytes to an encrypted blob.

        General-purpose counterpart to encrypt_config(), which only
        writes to this manager's own fixed config file: the caller
        decides where the returned blob is stored (e.g. the cookie
        cache). Format is ENCRYPTED_MAGIC + version byte + Fernet
        token; see the module constants above.

        Key (Round 26, G1): with no *password*, the key is derived
        from the DPAPI-bound master key for *purpose* (v2 blob) - so
        the blob decrypts only on the Windows user + machine that
        created it. On Windows, if no master key is available, this
        fails closed (returns None) instead of silently writing a
        portable v1 blob. On non-Windows (no DPAPI) and when a caller
        *password* is given (portable by design), the legacy HWID /
        password + per-install salt derivation is used (v1 blob).

        Returns the encrypted blob, or None if the cryptography
        package is unavailable or encryption fails.
        """
        if not CRYPTO_AVAILABLE:
            self._log_security_event(
                "encryption_error",
                {"error": "cryptography package is unavailable"},
            )
            return None

        try:
            version = ENCRYPTED_FORMAT_VERSION
            key = None
            if password is None:
                key = self._derive_purpose_key(purpose)
                if key is None and os.name == "nt":
                    # No DPAPI master key on Windows: fail closed.
                    self._log_security_event(
                        "encryption_error",
                        {"error": "DPAPI master key unavailable; refusing to encrypt"},
                    )
                    return None
            if key is None:
                # Caller password, or non-Windows (no DPAPI): legacy
                # HWID/password + per-install salt derivation (v1).
                version = ENCRYPTED_FORMAT_VERSION_LEGACY
                key_source = password or self.get_hardware_id()
                key = self._derive_key(key_source, self._get_or_create_salt())
            token = Fernet(key).encrypt(bytes(plaintext))
            return ENCRYPTED_MAGIC + bytes([version]) + token
        except Exception as e:
            self._log_security_event("encryption_error", {"error": str(e)})
            return None

    def decrypt_bytes(self, blob: bytes,
                      password: Optional[str] = None,
                      purpose: str = "bytes") -> Optional[bytes]:
        """
        Decrypt a blob produced by encrypt_bytes().

        The version byte picks the key derivation: v2 blobs use the
        DPAPI-bound master key for *purpose*; v1 blobs (legacy) use
        the HWID / password + per-install salt derivation, so blobs
        written before Round 26 still decrypt (and callers should
        re-encrypt them via migrate_blob()). A v2 blob whose master
        key is unavailable (another machine/user, DPAPI failure) does
        NOT fall back to the legacy derivation - that would defeat
        the point of the DPAPI binding.

        Returns the plaintext bytes, or None when the blob is not in
        the encrypted format (check is_encrypted_blob() first to tell
        that case apart), its version is unsupported, the cryptography
        package is unavailable, or no known key decrypts it
        (corrupt/truncated blob, or a blob from another install).
        """
        if not is_encrypted_blob(blob):
            return None

        version = blob[len(ENCRYPTED_MAGIC)]
        if version not in (ENCRYPTED_FORMAT_VERSION,
                           ENCRYPTED_FORMAT_VERSION_LEGACY):
            self._log_security_event("decryption_error", {
                "error": f"unsupported encrypted-blob version {version}",
            })
            return None

        if not CRYPTO_AVAILABLE:
            self._log_security_event(
                "decryption_error",
                {"error": "cryptography package is unavailable"},
            )
            return None

        try:
            token = bytes(blob[_ENCRYPTED_HEADER_LEN:])
            if version == ENCRYPTED_FORMAT_VERSION:
                key = self._derive_purpose_key(purpose)
                if key is None:
                    return None
                try:
                    return Fernet(key).decrypt(token)
                except Exception:
                    return None
            # Legacy v1 blob: HWID/password + salt derivation.
            key_source = password or self.get_hardware_id()
            return self._try_decrypt_token(token, key_source)
        except Exception as e:
            self._log_security_event("decryption_error", {"error": str(e)})
            return None

    def migrate_blob(self, blob: bytes,
                     password: Optional[str] = None,
                     purpose: str = "bytes") -> Optional[bytes]:
        """Re-encrypt a legacy (v1) blob under the current (v2) scheme.

        Returns the new blob; the input unchanged if it is already v2,
        if it cannot be upgraded (no master key: non-Windows, or DPAPI
        failure on Windows - the blob stays v1), or if it was encrypted
        with a caller *password* (password blobs stay v1 by design, as
        passwords are portable); or None if the blob cannot be
        decrypted (corrupt, or from another install) or cannot be
        re-encrypted (e.g. DPAPI unavailable on Windows - fail closed).
        Callers should keep the original blob when this returns None,
        so no data is lost.
        """
        if not is_encrypted_blob(blob):
            return None
        if blob[len(ENCRYPTED_MAGIC)] == ENCRYPTED_FORMAT_VERSION:
            return blob
        if password is not None:
            return blob
        if self._get_or_create_master_key() is None:
            return blob
        plaintext = self.decrypt_bytes(blob, password=password, purpose=purpose)
        if plaintext is None:
            return None
        return self.encrypt_bytes(plaintext, password=password, purpose=purpose)

    def encrypt_file(self, source_path, destination_path,
                     password: Optional[str] = None) -> bool:
        """
        Encrypt a file's bytes to an explicit destination path.

        Thin wrapper over encrypt_bytes(): reads *source_path*,
        encrypts it, and writes the blob to *destination_path*.
        The destination is only written after encryption succeeds,
        so a failure never leaves plaintext (or a partial blob) at
        the destination. Returns True on success, False on any
        failure. File permissions on the destination are the caller's
        job (e.g. 0o600 for session data).
        """
        try:
            plaintext = Path(source_path).read_bytes()
        except Exception as e:
            self._log_security_event("encryption_error", {"error": str(e)})
            return False

        encrypted = self.encrypt_bytes(plaintext, password=password)
        if encrypted is None:
            return False

        try:
            Path(destination_path).write_bytes(encrypted)
            return True
        except Exception as e:
            self._log_security_event("encryption_error", {"error": str(e)})
            return False

    def decrypt_file(self, source_path,
                     password: Optional[str] = None) -> Optional[bytes]:
        """
        Decrypt a file written by encrypt_file() / encrypt_bytes().

        Returns the plaintext bytes, or None if the file cannot be
        read or decrypt_bytes() fails (see its docstring).
        """
        try:
            blob = Path(source_path).read_bytes()
        except Exception as e:
            self._log_security_event("decryption_error", {"error": str(e)})
            return None
        return self.decrypt_bytes(blob, password=password)

    def calculate_file_checksum(self, file_path: str) -> str:
        """Calculate SHA-256 checksum of a file."""
        sha256 = hashlib.sha256()
        try:
            with open(file_path, 'rb') as f:
                for chunk in iter(lambda: f.read(4096), b''):
                    sha256.update(chunk)
            return sha256.hexdigest()
        except Exception:
            return ""
    
    def verify_integrity(self, files_to_check: List[str]) -> Dict[str, Any]:
        """
        Verify integrity of critical files.
        
        Args:
            files_to_check: List of file paths to verify
            
        Returns:
            Dict with verification results
        """
        current_checksums = {}
        modified_files = []
        
        # Calculate current checksums
        for file_path in files_to_check:
            if os.path.exists(file_path):
                current_checksums[file_path] = self.calculate_file_checksum(file_path)
        
        # Load stored checksums (the baseline). The baseline is written
        # ONLY on first run (when no integrity file exists yet). A stored
        # baseline is never overwritten: if a file's checksum differs from
        # the baseline it is reported as tampering, not silently adopted
        # as the new baseline.
        stored_checksums = {}
        baseline_exists = self.integrity_file.exists()
        baseline_unreadable = False
        if baseline_exists:
            try:
                with open(self.integrity_file, 'r') as f:
                    stored_checksums = json.load(f)
                if not isinstance(stored_checksums, dict):
                    raise ValueError("integrity baseline is not a JSON object")
            except Exception:
                baseline_unreadable = True
                stored_checksums = {}

        # Compare checksums
        for file_path, checksum in current_checksums.items():
            if file_path in stored_checksums:
                if stored_checksums[file_path] != checksum:
                    modified_files.append(file_path)

        if baseline_unreadable:
            # A baseline exists but cannot be trusted; do NOT rewrite it
            # (that would adopt whatever is on disk as the new baseline).
            self._log_security_event("integrity_baseline_unreadable", {})
            return {
                "verified": False,
                "modified_files": modified_files,
                "checked_files": len(current_checksums),
                "error": "stored integrity baseline is unreadable",
            }

        if not baseline_exists:
            # First run: establish the baseline.
            try:
                with open(self.integrity_file, 'w') as f:
                    json.dump(current_checksums, f, indent=2)
            except Exception:
                pass
        
        if modified_files:
            self._log_security_event("integrity_check_failed", {
                "modified_files": modified_files
            })
        
        return {
            "verified": len(modified_files) == 0,
            "modified_files": modified_files,
            "checked_files": len(current_checksums)
        }


class RateLimiter:
    """
    Rate limiter to prevent abuse.
    """
    
    def __init__(self, max_requests: int, time_window: int = 60):
        """
        Initialize rate limiter.
        
        Args:
            max_requests: Maximum requests allowed in time window
            time_window: Time window in seconds (default: 60)
        """
        self.max_requests = max_requests
        self.time_window = time_window
        self.requests = []
    
    def is_allowed(self) -> bool:
        """Check if request is allowed."""
        now = time.time()
        
        # Remove old requests outside time window
        self.requests = [req_time for req_time in self.requests 
                        if now - req_time < self.time_window]
        
        # Check if under limit
        if len(self.requests) < self.max_requests:
            self.requests.append(now)
            return True
        
        return False
    
    def get_wait_time(self) -> float:
        """Get time to wait before next request is allowed."""
        if not self.requests:
            return 0.0
        
        oldest_request = min(self.requests)
        elapsed = time.time() - oldest_request
        
        if elapsed >= self.time_window:
            return 0.0
        
        return self.time_window - elapsed


# Shared accessor for code that needs the Fernet scheme without owning
# a SecurityManager (e.g. license_client.py's LOCAL2 envelope).
_default_manager: Optional[SecurityManager] = None


def get_default_security_manager() -> Optional[SecurityManager]:
    """Return a shared default SecurityManager, creating it on first use.

    Returns None if the manager cannot be created (e.g. the security
    directory is unwritable). Callers must fail closed when this
    returns None - never fall back to storing a secret in plaintext.
    """
    global _default_manager
    if _default_manager is None:
        try:
            _default_manager = SecurityManager()
        except Exception:
            return None
    return _default_manager
