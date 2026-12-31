"""
iLink protocol client for WeChat ClawBot.
Handles QR code login, long polling message receiving, and message sending.
Picture download and AES-128-ECB decryption for iLink CDN images.
"""

import asyncio
import base64
import enum
import json
import logging
import hashlib
import mimetypes
import os
import random
import secrets
import stat
import time
import uuid
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import httpx

from .config import config
from .formatting import split_message_chunks
from .ref_index import record_ref_message
from .security import _redact_live_key

logger = logging.getLogger("ilink")

ILINK_BASE = config.ilink_base_url.rstrip("/")


def _normalize_ilink_baseurl(baseurl) -> str:
    """Normalize and enforce https:// for an iLink API baseurl.

    Empty/None falls back to ``ILINK_BASE``; trailing slashes are stripped.
    Non-HTTPS schemes, missing hostnames, or embedded userinfo are rejected
    with ``ValueError`` so Bearer ``bot_token`` is never sent in cleartext.
    """
    raw = baseurl.strip() if isinstance(baseurl, str) else ""
    if not raw:
        raw = (ILINK_BASE or "").strip()
    norm = raw.rstrip("/")
    parsed = urlparse(norm)
    if (
        (parsed.scheme or "").lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError(f"非法的 iLink baseurl（仅允许 https://）: {norm[:120]}")
    return norm

# WeChat image_item handles these well; other image/* (svg/heic/…) go as FILE.
_DISPLAYABLE_IMAGE_MIMES = frozenset({
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/bmp",
})

MEDIA_IMAGE = 1
MEDIA_FILE = 3

# iLink business error code meaning the context_token can no longer be used to
# address the conversation (observed in production as ``{'ret': -2, 'errmsg':
# 'prepare failed'}`` once the token behind an inbound message expires). The
# same body is a permanent rejection: retrying it with the same token cannot
# ever succeed, so the caller must refresh the token or queue the reply.
ILINK_RET_CONTEXT_TOKEN_INVALID = -2

# sendmessage gets its own, much shorter read timeout than the client default:
# a long-poll client (read=120s) would otherwise let one wedged reply hold the
# whole serial message pipeline for two minutes.
SENDMESSAGE_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0)


class SendResult(enum.Enum):
    """Outcome of one iLink send attempt chain.

    ``TOKEN_INVALID`` is distinct from ``FAILED`` on purpose: the former means
    "retrying with THIS context_token is pointless, try a newer one" and drives
    the reply helper's token-refresh re-send + persistent outbox; the latter is
    a transient/unknown failure that was already retried in place.
    """

    OK = "ok"
    TOKEN_INVALID = "token_invalid"
    FAILED = "failed"


def send_succeeded(result) -> bool:
    """True when *result* means the message was accepted by iLink.

    Enum members are truthy as plain Python objects, so callers must never use
    ``if result:`` — this helper is the single decision point. A bare ``bool``
    is accepted so test doubles / non-iLink senders keep working.
    """
    if isinstance(result, SendResult):
        return result is SendResult.OK
    return bool(result)


def media_type_for_path(path: str) -> int:
    """Return MEDIA_IMAGE or MEDIA_FILE for a local path based on guessed MIME.

    Only common displayable raster images use IMAGE; everything else
    (pdf/doc/xlsx/txt/zip, svg/heic, unknown) uses FILE so file_name is kept.
    """
    mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if mime in _DISPLAYABLE_IMAGE_MIMES:
        return MEDIA_IMAGE
    return MEDIA_FILE


def ilink_delivery_accepted(ret, message_id) -> bool:
    """Whether an iLink sendmessage JSON body means the message was accepted.

    The server often returns ``ret != 0`` (commonly ``-1``) **together with** a
    non-empty ``message_id`` when delivery succeeded. Treat as failure only when
    there is no message id to prove acceptance. ``ret == 0`` always accepts.
    """
    if ret == 0:
        return True
    if message_id is None:
        return False
    if isinstance(message_id, str):
        return bool(message_id.strip())
    return bool(message_id)


def _media_log_host(url: str) -> str:
    """Host-only, log-safe rendering of a media URL (no query / userinfo)."""
    try:
        return (urlparse(url).hostname or "?").lower()
    except Exception:
        return "?"


def _safe_log_url(url: str) -> str:
    """Return scheme://host[:port]/path with query, fragment, and userinfo stripped."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "?"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        scheme = parsed.scheme or "https"
        return f"{scheme}://{host}{port}{parsed.path or ''}"
    except Exception:
        return "https://invalid/"


def _sanitize_httpx_http_error(err: httpx.HTTPStatusError, fallback_url: str) -> httpx.HTTPStatusError:
    """Build a same-type HTTPStatusError without query/userinfo on request or response."""
    orig_req = err.request
    method = orig_req.method if orig_req is not None else "POST"
    raw_url = str(orig_req.url) if orig_req is not None else fallback_url
    safe_url = _safe_log_url(raw_url)
    safe_req = httpx.Request(method, safe_url)
    status_code = err.response.status_code if err.response is not None else 500
    safe_resp = httpx.Response(status_code, request=safe_req)
    return httpx.HTTPStatusError(
        f"HTTP {status_code} for {safe_url}",
        request=safe_req,
        response=safe_resp,
    )


def _sanitize_httpx_request_error(err: httpx.RequestError, fallback_url: str) -> httpx.RequestError:
    """Build a same-type RequestError without query/userinfo on the request."""
    orig_req = getattr(err, "_request", None)
    method = orig_req.method if orig_req is not None else "POST"
    raw_url = str(orig_req.url) if orig_req is not None else fallback_url
    safe_url = _safe_log_url(raw_url)
    safe_req = httpx.Request(method, safe_url)
    msg = f"{type(err).__name__} for {safe_url}"
    try:
        return type(err)(msg, request=safe_req)
    except TypeError:
        return httpx.RequestError(msg, request=safe_req)


def _is_allowed_media_url(url: str) -> bool:
    """Only allow downloads from WeChat CDN hosts or the configured CDN base host."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if host == "weixin.qq.com" or host.endswith(".weixin.qq.com"):
        return True
    if host == "wechat.com" or host.endswith(".wechat.com"):
        return True
    if host == "qq.com" or host.endswith(".qq.com"):
        # WeChat CDN commonly uses *.cdn.weixin.qq.com / *.qq.com
        if "weixin" in host or "cdn" in host or "novac" in host:
            return True
    try:
        base_host = (urlparse(config.cdn_base_url).hostname or "").lower()
    except Exception:
        base_host = ""
    if base_host and host == base_host:
        return True
    return False

# iLink app identity (mirrors official @tencent-weixin/openclaw-weixin package.json)
ILINK_APP_ID = "bot"
# ClientVersion encoding: (major<<16)|(minor<<8)|patch; "2.4.6" -> 132102
ILINK_APP_CLIENT_VERSION = "132102"
CHANNEL_VERSION = "2.4.6"
BOT_AGENT = "OpenClaw"


def _build_base_info() -> Dict[str, str]:
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def _make_wechat_uin_header() -> str:
    """Generate X-WECHAT-UIN header: base64(str(random_uint32))."""
    uin = random.randint(0, 0xFFFFFFFF)
    uin_str = str(uin)
    return base64.b64encode(uin_str.encode()).decode()


def _common_headers(has_auth: bool = False, bot_token: str = "") -> Dict[str, str]:
    """Build common request headers per iLink spec."""
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": _make_wechat_uin_header(),
        "iLink-App-Id": ILINK_APP_ID,
        "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
    }
    if has_auth and bot_token:
        headers["Authorization"] = f"Bearer {bot_token}"
    return headers


# ---------------------------------------------------------------------------
# Image decryption helpers
# ---------------------------------------------------------------------------


def _write_chunk(path: str, data: bytes) -> None:
    """Worker-thread helper: append one decrypted chunk to the temp file.

    Kept for backward compatibility; the streaming decryptor now holds one
    exclusive-open temp file object for the whole stream (no per-chunk reopen).
    """
    with open(path, "ab") as f:
        f.write(data)
        f.flush()


def _open_exclusive_0600(path: str):
    """Open *path* for append with exclusive create and mode 0600.

    ``O_CREAT | O_EXCL | O_WRONLY`` plus ``O_NOFOLLOW`` where the platform
    defines it: the temp file is created (never truncating a pre-existing
    symlink target) and lands 0600 regardless of the process umask.

    A pre-existing entry at *path* is NEVER overwritten or followed: when it
    is a symlink (raced-in or stale) the link itself is unlinked (one目录项，
    never the target) and the exclusive create is retried exactly once.  Any
    other pre-existing entry (real file) is a hard error — the temp name must
    be unique.
    """
    try:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        if not os.path.islink(path):
            raise
        os.unlink(path)  # drop the link itself, never touch its target
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
    return os.fdopen(fd, "ab")


def _parse_aes_key(aes_key_b64: str) -> bytes:
    """Parse base64-encoded AES key from iLink CDN media.

    Supports two formats:
      - 16 raw bytes → direct AES-128 key
      - 32 ASCII hex chars → hex-decode into 16 bytes
    """
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        try:
            s = decoded.decode("ascii")
            if all(c in "0123456789abcdefABCDEF" for c in s):
                return bytes.fromhex(s)
        except Exception:
            pass
    raise ValueError(
        f"aes_key 解码后 {len(decoded)} 字节，既非 16 字节原始 key 也非 32 字节 hex 串"
    )


# 256 KiB = 16-byte aligned; decrypt/encrypt chunks feed Cipher.update directly.
_AES_STREAM_CHUNK = 256 * 1024


def _decrypt_aes_ecb_stream(ciphertext, key: bytes, *, clear_source: bool = False) -> bytes:
    """Streaming AES-128-ECB decrypt with PKCS7 unpad, bounded peak memory.

    Only the final 16-byte ciphertext block needs to pass through the
    unpadder (PKCS7 padding lives entirely in that block), so a 20 MiB image
    never allocates a second full-size ``padded`` copy.

    ``clear_source=True`` (only valid for a mutable ``bytearray`` source) zeroes
    the ciphertext buffer *after* releasing the memoryview and *before* joining
    plaintext, cutting peak memory from 4x to 2x. The caller must have finished
    all reads of the source before requesting this.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    n = len(ciphertext)
    if n == 0 or n % 16 != 0:
        raise ValueError("ciphertext length must be a non-zero multiple of 16")
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    decryptor = cipher.decryptor()
    mv = memoryview(ciphertext)
    pt_chunks: list = []
    try:
        # Keep the last 16 bytes of ciphertext for the unpadder path.
        tail_start = n - 16
        pos = 0
        while pos < tail_start:
            end = min(pos + _AES_STREAM_CHUNK, tail_start)
            # align to 16 (tail_start is already 16-aligned, chunk is 16-aligned)
            pt_chunks.append(decryptor.update(mv[pos:end]))
            pos = end
        last_block = decryptor.update(mv[tail_start:n]) + decryptor.finalize()
    finally:
        mv.release()
    if clear_source and isinstance(ciphertext, bytearray):
        ciphertext.clear()
    unpadder = PKCS7(128).unpadder()
    plaintext = unpadder.update(last_block) + unpadder.finalize()
    pt_chunks.append(plaintext)
    return b"".join(pt_chunks)


def _decrypt_aes_ecb(ciphertext: bytes, key: bytes) -> bytes:
    """Decrypt AES-128-ECB ciphertext and remove PKCS7 padding."""
    return _decrypt_aes_ecb_stream(ciphertext, key, clear_source=False)


# ---------------------------------------------------------------------------
# AES encryption helpers (symmetric to _decrypt_aes_ecb above)
# ---------------------------------------------------------------------------


def _pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    """PKCS7 pad input data to a multiple of block_size."""
    pad_len = block_size - (len(data) % block_size)
    return data + bytes([pad_len] * pad_len)


def _encrypt_aes_ecb(plaintext: bytes, key: bytes) -> bytes:
    """Encrypt plaintext with AES-128-ECB (PKCS7 padded) without duplicating full buffer."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key), modes.ECB())
    encryptor = cipher.encryptor()
    n = len(plaintext)
    tail_offset = (n // 16) * 16
    pad_len = 16 - (n - tail_offset)
    tail_padded = plaintext[tail_offset:] + bytes([pad_len] * pad_len)
    ct_chunks: list = []
    mv = memoryview(plaintext)
    try:
        pos = 0
        while pos < tail_offset:
            end = min(pos + _AES_STREAM_CHUNK, tail_offset)
            ct_chunks.append(encryptor.update(mv[pos:end]))
            pos = end
        ct_chunks.append(encryptor.update(tail_padded))
        ct_chunks.append(encryptor.finalize())
    finally:
        mv.release()
    return b"".join(ct_chunks)


def _read_hash_and_encrypt_media(path: str, max_out: int, aes_key: bytes):
    """Read a media file once, computing MD5 and AES-128-ECB ciphertext in a
    single streaming pass; no full plaintext buffer ever resides in memory.

    Returns ``(rawsize, rawfilemd5_hex, ciphertext_bytes)`` or ``None`` when a
    safety check rejects the file (caller returns SendResult.FAILED). All
    original checks (O_NOFOLLOW, S_ISREG, nlink==1, size caps incl. grow-during-
    read) and log messages are preserved verbatim.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        fd = os.open(path, open_flags)
    except OSError as e:
        logger.error("Cannot read file %s: %s", _redact_live_key(path), _redact_live_key(str(e)))
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            safe_path = _redact_live_key(path)
            logger.warning("Refusing non-regular file in send_media: %s", safe_path)
            os.close(fd)
            fd = -1
            raise ValueError(f"Refusing non-regular file in send_media: {safe_path}")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            if st.st_nlink > 1:
                logger.warning(
                    "Refusing hard-linked file in send_media (nlink=%d): %s",
                    st.st_nlink, _redact_live_key(path),
                )
                return None
            if st.st_size > max_out:
                logger.warning(
                    "Refusing oversized file in send_media (%d > %d): %s",
                    st.st_size, max_out, _redact_live_key(path),
                )
                return None
            md5 = hashlib.md5()
            cipher = Cipher(algorithms.AES(aes_key), modes.ECB())
            encryptor = cipher.encryptor()
            read_buf = bytearray(_AES_STREAM_CHUNK)
            mv = memoryview(read_buf)
            ct_chunks: list = []
            rem = b""
            total = 0
            try:
                while True:
                    n = f.readinto(mv)
                    if not n:
                        break
                    total += n
                    if total > max_out:
                        logger.warning(
                            "File grew beyond max_outbound_file_bytes during read: %s",
                            _redact_live_key(path),
                        )
                        return None
                    block = rem + read_buf[:n]
                    aligned = (len(block) // 16) * 16
                    md5.update(read_buf[:n])
                    if aligned:
                        ct_chunks.append(encryptor.update(block[:aligned]))
                    rem = block[aligned:]
            finally:
                mv.release()
            pad_len = 16 - len(rem)
            tail_padded = rem + bytes([pad_len] * pad_len)
            ct_chunks.append(encryptor.update(tail_padded))
            ct_chunks.append(encryptor.finalize())
            return total, md5.hexdigest(), b"".join(ct_chunks)
    except OSError as e:
        logger.error("Cannot read file %s: %s", _redact_live_key(path), _redact_live_key(str(e)))
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _aes_padded_size(rawsize: int) -> int:
    """Compute the AES-ECB padded ciphertext size for a given raw size."""
    return ((rawsize + 1 + 15) // 16) * 16


# ---------------------------------------------------------------------------
# iLink state persistence
# ---------------------------------------------------------------------------


class ILinkState:
    """Persistent state for bot login (bot_token + baseurl + get_updates_buf)."""

    def __init__(self, path: str = config.state_file_path):
        self.path = path
        self.bot_token: str = ""
        self.baseurl: str = ""
        self.bound_at: int = 0
        self.get_updates_buf: str = ""

    def load(self) -> bool:
        """Load state from file. Returns True if valid state loaded."""
        logger.debug("Loading iLink state from %s", self.path)
        if not os.path.exists(self.path):
            logger.info("No iLink state file found, need to login")
            return False
        try:
            with open(self.path, "r") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                logger.warning("Invalid iLink state format, need to re-login")
                return False
            raw_token = data.get("bot_token", "")
            self.bot_token = raw_token.strip() if isinstance(raw_token, str) else ""
            raw_baseurl = data.get("baseurl", "")
            self.bound_at = data.get("bound_at", 0)
            raw_buf = data.get("get_updates_buf", "")
            self.get_updates_buf = raw_buf if isinstance(raw_buf, str) else ""
            if not self.bot_token:
                logger.warning("Incomplete iLink state file (missing bot_token), need to re-login")
                return False
            try:
                self.baseurl = _normalize_ilink_baseurl(raw_baseurl)
            except ValueError as e:
                logger.warning("Invalid baseurl in iLink state (%s), need to re-login", e)
                self.bot_token = ""
                self.baseurl = ""
                self.get_updates_buf = ""
                return False
            logger.info(
                "Loaded iLink state (bot_token=%s..., baseurl=%s)",
                self.bot_token[:8] if len(self.bot_token) > 8 else "?",
                self.baseurl,
            )
            return True
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load iLink state: %s", e)
            return False

    def save(self) -> None:
        """Persist state to file with restricted permissions."""
        norm_baseurl = self.baseurl.strip().rstrip("/") if isinstance(self.baseurl, str) else ""
        data = {
            "bot_token": self.bot_token,
            "baseurl": norm_baseurl,
            "bound_at": self.bound_at or int(time.time()),
            "get_updates_buf": self.get_updates_buf if isinstance(self.get_updates_buf, str) else "",
        }
        logger.info(
            "Saving iLink state (bot_token=%s..., baseurl=%s)",
            self.bot_token[:8] if len(self.bot_token) > 8 else "?",
            norm_baseurl,
        )
        try:
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass
            # tmp + os.replace 原子写，随机后缀 + O_CREAT|O_EXCL|O_NOFOLLOW + 0600，避免默认 umask 窗口和失败残留
            tmp_path = f"{self.path}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
            open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            tmp_created = False
            try:
                fd = os.open(tmp_path, open_flags, 0o600)
                tmp_created = True
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self.path)
                tmp_created = False
            finally:
                if tmp_created:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
        except OSError as e:
            logger.error("Failed to save iLink state: %s", e)

    def clear(self) -> None:
        """Remove state file (used on token expiration)."""
        self.bot_token = ""
        self.baseurl = ""
        self.bound_at = 0
        self.get_updates_buf = ""
        if os.path.exists(self.path):
            os.remove(self.path)
            logger.info("Cleared iLink state file")


# ---------------------------------------------------------------------------
# iLink API client
# ---------------------------------------------------------------------------


class ILinkClient:
    """iLink API client for WeChat ClawBot."""

    def __init__(self):
        httpx_logger = logging.getLogger("httpx")
        if httpx_logger.level == logging.NOTSET or httpx_logger.level < logging.WARNING:
            httpx_logger.setLevel(logging.WARNING)
        self.http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0),
            follow_redirects=False,
        )
        self.state = ILinkState()
        self._last_media_caption_sent: bool = False

    async def close(self):
        await self.http_client.aclose()

    # ---- QR Code Login (no Authorization required) ----

    async def get_qrcode(self) -> Tuple[str, str]:
        """
        Request a QR code for WeChat binding.
        Returns: (qrcode_str, qrcode_url)
        """
        logger.info("Requesting QR code from iLink...")
        headers = _common_headers(has_auth=False)
        url = f"{ILINK_BASE}/ilink/bot/get_bot_qrcode?bot_type=3"

        response = await self.http_client.get(url, headers=headers)
        response.raise_for_status()
        data = response.json()

        qrcode_str = data.get("qrcode", "")
        qrcode_img_content = data.get("qrcode_img_content", "")

        if not qrcode_str:
            keys = sorted(data.keys()) if isinstance(data, dict) else type(data).__name__
            raise RuntimeError(
                f"get_bot_qrcode response missing 'qrcode' (keys={keys})"
            )

        logger.info("QR code received successfully")
        return qrcode_str, qrcode_img_content

    async def poll_qrcode_status(
        self, qrcode_str: str, timeout: int = 180
    ) -> Tuple[str, str]:
        """
        Poll QR code status until confirmed or timeout.
        Returns: (bot_token, baseurl)
        Raises TimeoutError on timeout.
        """
        logger.info("Polling QR code status with backoff...")
        url = f"{ILINK_BASE}/ilink/bot/get_qrcode_status"
        headers = _common_headers(has_auth=False)

        backoff = config.qrcode_poll_interval
        start_time = time.monotonic()
        while (time.monotonic() - start_time) < timeout:
            params = {"qrcode": qrcode_str}
            try:
                response = await self.http_client.get(
                    url, headers=headers, params=params
                )
                response.raise_for_status()
                data = response.json()

                status = data.get("status", "waiting")
                logger.info("QR code status: %s", status)

                if status == "confirmed":
                    bot_token = data.get("bot_token", "")
                    raw_baseurl = data.get("baseurl", "")
                    if not bot_token:
                        logger.warning(
                            "Status confirmed but no bot_token in response"
                        )
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2 * random.uniform(0.5, 1.5), 30.0)
                        continue
                    baseurl = _normalize_ilink_baseurl(raw_baseurl)
                    logger.info("QR code confirmed! Bot token received.")
                    return bot_token, baseurl

                await asyncio.sleep(backoff)
                backoff = min(backoff * 2 * random.uniform(0.5, 1.5), 30.0)

            except httpx.HTTPStatusError as e:
                logger.warning(
                    "HTTP error polling QR code status: status=%s url=%s",
                    e.response.status_code if e.response is not None else "?",
                    _safe_log_url(url),
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2 * random.uniform(0.5, 1.5), 30.0)
            except httpx.RequestError as e:
                logger.warning(
                    "Request error polling QR code status: type=%s url=%s",
                    type(e).__name__,
                    _safe_log_url(url),
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2 * random.uniform(0.5, 1.5), 30.0)

        raise TimeoutError(
            f"QR code polling timed out after {timeout}s"
        )

    # ---- Message Operations (Authorization required) ----

    async def get_updates(
        self, buf: str, baseurl: str, bot_token: str
    ) -> Tuple[List[Dict], str]:
        """
        Long polling get updates from iLink.
        Returns: (list_of_messages, new_buf)
        Retains old buf on error.
        """
        url = f"{baseurl}/ilink/bot/getupdates"
        headers = _common_headers(has_auth=True, bot_token=bot_token)
        body = {
            "get_updates_buf": buf,
            "base_info": _build_base_info(),
        }

        try:
            response = await self.http_client.post(
                url, headers=headers, json=body
            )
            response.raise_for_status()
            data = response.json()

            ret = data.get("ret", -1)
            msgs = data.get("msgs", [])
            new_buf = data.get("get_updates_buf", buf)
            if not isinstance(new_buf, str) or not new_buf:
                # A null / empty cursor from the server must never wipe the
                # cursor we already advanced to (would replay every message).
                new_buf = buf
            if ret != 0 and not msgs:
                if ret == -1:
                    logger.debug("getupdates empty poll (ret=-1, no msgs)")
                else:
                    logger.warning("getupdates returned ret=%s, keys=%s", ret, list(data.keys()))
                return [], buf
            if ret != 0:
                logger.info("getupdates ret=%s but has %d msgs, processing", ret, len(msgs))
            return msgs, new_buf

        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                logger.warning("Bot token rejected (401/403), clearing state")
                self.state.clear()
                raise  # Let caller re-login
            # 5xx / 429 等 HTTP 状态错误同样上抛，由主循环统一做指数退避（避免原地满速重试）
            logger.warning("HTTP error in get_updates: status=%s", e.response.status_code)
            raise
        except httpx.RequestError as e:
            # 网络层错误上抛，由主循环做指数退避（避免原地满速重试+日志洪泛）
            logger.warning("Network error in get_updates: %s", e)
            raise
        except Exception as e:
            logger.exception("Unexpected error in get_updates: %s", e)
            raise

    # ---- Media upload and sending ----

    async def get_upload_url(
        self,
        to_user_id: str,
        baseurl: str,
        bot_token: str,
        media_type: int,
        filekey: str,
        rawsize: int,
        rawfilemd5: str,
        filesize: int,
        aeskey_hex: str,
    ) -> Tuple[str, str]:
        """Obtain a CDN upload URL for encrypted media.

        POSTs to {baseurl}/ilink/bot/getuploadurl with media metadata.
        Returns (upload_param, upload_full_url).

        Reference: hermes weixin.py _get_upload_url ~L518-548
        """
        url = f"{baseurl}/ilink/bot/getuploadurl"
        headers = _common_headers(has_auth=True, bot_token=bot_token)
        body = {
            "filekey": filekey,
            "media_type": media_type,
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "no_need_thumb": True,
            "aeskey": aeskey_hex,
        }

        try:
            response = await self.http_client.post(url, headers=headers, json=body)
            response.raise_for_status()
            data = response.json()
            upload_param = str(data.get("upload_param", "") or "")
            upload_full_url = str(data.get("upload_full_url", "") or "")
            if not upload_param and not upload_full_url:
                logger.warning(
                    "getUploadUrl returned neither upload_param nor upload_full_url (keys=%s)",
                    sorted(data.keys()) if isinstance(data, dict) else type(data).__name__,
                )
            logger.debug(
                "getUploadUrl success: has_upload_param=%s upload_full_url_host=%s",
                bool(upload_param),
                _media_log_host(upload_full_url) if upload_full_url else "",
            )
            return upload_param, upload_full_url
        except httpx.HTTPStatusError as e:
            logger.error(
                "HTTP error in get_upload_url: status=%s host=%s",
                e.response.status_code,
                _media_log_host(url),
            )
            raise _sanitize_httpx_http_error(e, url) from None
        except httpx.RequestError as e:
            logger.error(
                "Network error in get_upload_url: type=%s host=%s",
                type(e).__name__,
                _media_log_host(url),
            )
            raise _sanitize_httpx_request_error(e, url) from None

    async def upload_ciphertext(self, upload_url: str, ciphertext: bytes) -> str:
        """Upload encrypted media bytes to the CDN via POST.

        The CDN expects POST with Content-Type application/octet-stream.
        Returns the x-encrypted-param header value for use in sendmessage.

        Reference: hermes weixin.py _upload_ciphertext ~L550-574
        """
        headers = {"Content-Type": "application/octet-stream"}
        try:
            t0 = time.time()
            response = await self.http_client.post(
                upload_url,
                content=ciphertext,
                headers=headers,
                timeout=config.cdn_upload_timeout,
                follow_redirects=False,
            )
            if getattr(response, "is_redirect", False) or 300 <= getattr(response, "status_code", 200) < 400:
                status = getattr(response, "status_code", "3xx")
                raise RuntimeError(f"CDN 上传失败（HTTP {status} 重定向拒绝）") from None
            response.raise_for_status()
            encrypted_param = response.headers.get("x-encrypted-param")
            if not encrypted_param:
                raise RuntimeError(
                    f"CDN upload missing x-encrypted-param header: {response.text[:200]}"
                )
            elapsed = time.time() - t0
            logger.info(
                "CDN upload done: %d bytes in %.3fs x-encrypted-param(len=%d)",
                len(ciphertext), elapsed, len(encrypted_param),
            )
            return encrypted_param
        except httpx.TimeoutException as e:
            logger.error("CDN upload timed out after %ss", config.cdn_upload_timeout)
            raise _sanitize_httpx_request_error(e, upload_url) from None
        except httpx.HTTPStatusError as e:
            logger.error(
                "CDN upload HTTP %s: host=%s",
                e.response.status_code,
                _media_log_host(upload_url),
            )
            raise _sanitize_httpx_http_error(e, upload_url) from None
        except httpx.RequestError as e:
            logger.error(
                "CDN upload network error: type=%s host=%s",
                type(e).__name__,
                _media_log_host(upload_url),
            )
            raise _sanitize_httpx_request_error(e, upload_url) from None

    async def send_media(
        self,
        to_user_id: str,
        baseurl: str,
        bot_token: str,
        context_token: str,
        path: str,
        caption: str = "",
    ) -> SendResult:
        """Encrypt and send a media file (image or file) via WeChat iLink.

        1. Reads the file, computes rawsize/rawfilemd5/filekey/aes_key.
        2. Encrypts plaintext with AES-128-ECB.
        3. Gets CDN upload URL via get_upload_url.
        4. Uploads ciphertext via upload_ciphertext.
        5. Builds media item (image_item or file_item depending on mime type).
        6. If caption provided, sends text message first.
        7. Sends media message.

        Returns the media-message SendResult (see :class:`SendResult`), so the
        caller can distinguish an expired context_token from a transient failure
        or from a locally rejected file (FAILED).

        Reference: hermes weixin.py _send_media ~L2110-2170
        """
        self._last_media_caption_sent = False
        logger.info("send_media: %s for user %s", _redact_live_key(path), to_user_id)
        max_out = max(int(config.max_outbound_file_bytes), 1)
        aes_key = os.urandom(16)
        # Streaming read + MD5 + AES run in a worker thread so disk I/O and
        # hashing never block the event loop. Returns an immutable ``bytes``
        # ciphertext (never bytearray) for httpx's fixed Content-Length path.
        try:
            prepared = await asyncio.to_thread(
                _read_hash_and_encrypt_media, path, max_out, aes_key
            )
        except ValueError:
            return SendResult.FAILED
        if prepared is None:
            return SendResult.FAILED
        rawsize, rawfilemd5, ciphertext = prepared
        filekey = os.urandom(16).hex()
        logger.debug(
            "send_media: rawsize=%d rawfilemd5=%s filekey=%s aes_key=%.8s...",
            rawsize, rawfilemd5, filekey, aes_key.hex(),
        )
        filesize = len(ciphertext)

        # Determine media_type from mime (only common rasters → IMAGE)
        media_type = media_type_for_path(path)

        # Get CDN upload URL
        upload_param, upload_full_url = await self.get_upload_url(
            to_user_id=to_user_id,
            baseurl=baseurl,
            bot_token=bot_token,
            media_type=media_type,
            filekey=filekey,
            rawsize=rawsize,
            rawfilemd5=rawfilemd5,
            filesize=filesize,
            aeskey_hex=aes_key.hex(),
        )

        # Prefer upload_full_url (direct CDN), fall back to constructed CDN URL
        # from upload_param (reference: weixin.py _cdn_upload_url).
        if upload_full_url and _is_allowed_media_url(upload_full_url):
            upload_url = upload_full_url
        elif upload_param:
            upload_url = (
                f"{config.cdn_base_url}/upload"
                f"?encrypted_query_param={quote(upload_param, safe='')}"
                f"&filekey={quote(filekey, safe='')}"
            )
        elif upload_full_url:
            raise ValueError("拒绝非微信 CDN 上传地址")
        else:
            raise RuntimeError(
                "getUploadUrl returned neither upload_param nor upload_full_url"
            )

        if not _is_allowed_media_url(upload_url):
            raise ValueError("拒绝非微信 CDN 上传地址")

        # Upload ciphertext
        encrypt_query_param = await self.upload_ciphertext(
            upload_url=upload_url, ciphertext=ciphertext
        )

        # Build media item
        # Key encoding: base64(aes_key.hex()) — NOT base64(raw_bytes).
        # Sending base64(raw_bytes) causes grey-box images on receiver side.
        aes_key_for_api = base64.b64encode(aes_key.hex().encode("ascii")).decode()

        filename = os.path.basename(path)
        if media_type == 1:  # image
            item = {
                "type": 2,  # ITEM_IMAGE
                "image_item": {
                    "media": {
                        "encrypt_query_param": encrypt_query_param,
                        "aes_key": aes_key_for_api,
                        "encrypt_type": 1,
                    },
                    "mid_size": filesize,
                },
            }
        else:  # file
            item = {
                "type": 4,  # ITEM_FILE
                "file_item": {
                    "media": {
                        "encrypt_query_param": encrypt_query_param,
                        "aes_key": aes_key_for_api,
                        "encrypt_type": 1,
                    },
                    "file_name": filename,
                    "len": str(rawsize),
                },
            }

        if caption:
            caption_result = await self.send_message(
                to_user_id=to_user_id,
                text=caption,
                context_token=context_token,
                baseurl=baseurl,
                bot_token=bot_token,
            )
            if caption_result is SendResult.TOKEN_INVALID:
                logger.warning(
                    "send_media: caption rejected (TOKEN_INVALID), short-circuiting media send"
                )
                return SendResult.TOKEN_INVALID
            if send_succeeded(caption_result):
                self._last_media_caption_sent = True
            else:
                logger.warning("send_media: caption send failed, continuing with media")

        media_ref_summary = "[图片]" if media_type == 1 else f"[文件] {filename}"
        return await self.send_media_message(
            to_user_id=to_user_id,
            baseurl=baseurl,
            bot_token=bot_token,
            context_token=context_token,
            item=item,
            ref_summary=media_ref_summary,
        )

    async def _post_sendmessage_with_retry(
        self,
        url: str,
        headers: dict,
        body: dict,
        to_user_id: str,
        log_label: str = "sendmessage",
        max_attempts: int = 5,
        ref_summary: str = "",
    ) -> SendResult:
        """Helper to POST to /sendmessage with exponential backoff + jitter retry strategy.

        - Retries on network errors (httpx.RequestError) and 5xx HTTP status errors.
        - Fails fast on 401/403 (clears auth state) and 4xx status errors.
        - Fails fast on ``ret == -2`` (expired/invalid context_token) returning
          ``SendResult.TOKEN_INVALID`` — no backoff, no repeat attempts, because
          replaying the same body can never be accepted.
        - Retries up to max_attempts with exponential backoff + random jitter.
        """
        attempt = 0
        base_delay = 1.0
        while attempt < max_attempts:
            attempt += 1
            try:
                response = await self.http_client.post(
                    url, headers=headers, json=body, timeout=SENDMESSAGE_TIMEOUT
                )
                response.raise_for_status()
                data = response.json()

                ret = data.get("ret", -1)
                message_id = data.get("message_id", "")
                if not ilink_delivery_accepted(ret, message_id):
                    if ret == ILINK_RET_CONTEXT_TOKEN_INVALID:
                        logger.warning(
                            "%s rejected: context_token invalid (ret=%s errmsg=%s) "
                            "for %s — not retrying with the same token",
                            log_label, ret, data.get("errmsg", ""), to_user_id,
                        )
                        return SendResult.TOKEN_INVALID
                    logger.warning(
                        "%s failed ret=%s for %s (attempt %d/%d): %s",
                        log_label, ret, to_user_id, attempt, max_attempts, data,
                    )
                    if attempt < max_attempts:
                        delay = min(base_delay * (2 ** (attempt - 1)) * random.uniform(0.7, 1.3), 30.0)
                        await asyncio.sleep(delay)
                        continue
                    return SendResult.FAILED

                if ret != 0:
                    # Documented API quirk — delivered despite non-zero ret
                    logger.debug(
                        "%s ret=%s with message_id=%s (iLink quirk, delivered)",
                        log_label, ret, message_id,
                    )
                logger.info(
                    "%s sent to %s (attempt %d/%d): msg_id=%s ret=%s",
                    log_label, to_user_id, attempt, max_attempts,
                    message_id, ret,
                )
                mid = "" if message_id is None else str(message_id).strip()
                if mid and ref_summary:
                    try:
                        record_ref_message(mid, ref_summary)
                    except Exception:
                        logger.debug("record_ref_message failed on outbound", exc_info=True)
                return SendResult.OK

            except httpx.HTTPStatusError as e:
                if e.response.status_code in (401, 403):
                    logger.warning(
                        "Bot token rejected during %s (401/403), clearing state", log_label
                    )
                    self.state.clear()
                    return SendResult.FAILED
                elif e.response.status_code >= 500:
                    logger.warning(
                        "HTTP 5xx server error during %s (attempt %d/%d): %s",
                        log_label, attempt, max_attempts, e,
                    )
                else:
                    logger.warning(
                        "HTTP client error %s during %s: %s",
                        e.response.status_code, log_label, e,
                    )
                    return SendResult.FAILED

            except httpx.RequestError as e:
                logger.warning(
                    "Network error during %s (attempt %d/%d): %s",
                    log_label, attempt, max_attempts, e,
                )

            except Exception as e:
                logger.exception(
                    "Unexpected error during %s (attempt %d/%d): %s",
                    log_label, attempt, max_attempts, e,
                )

            if attempt < max_attempts:
                delay = min(base_delay * (2 ** (attempt - 1)) * random.uniform(0.7, 1.3), 30.0)
                logger.info("Retrying %s in %.2fs...", log_label, delay)
                await asyncio.sleep(delay)

        logger.error(
            "Failed to send %s to %s after %d attempts",
            log_label, to_user_id, max_attempts,
        )
        return SendResult.FAILED

    async def send_media_message(
        self,
        to_user_id: str,
        baseurl: str,
        bot_token: str,
        context_token: str,
        item: dict,
        ref_summary: str = "",
    ) -> SendResult:
        """Send a media message (image/file/voice/video) via iLink sendmessage."""
        url = f"{baseurl}/ilink/bot/sendmessage"
        headers = _common_headers(has_auth=True, bot_token=bot_token)
        client_id = f"wechatbridge-{uuid.uuid4().hex[:16]}"
        body = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": client_id,
                "message_type": 2,
                "message_state": 2,
                "context_token": context_token,
                "item_list": [item],
            },
            "base_info": _build_base_info(),
        }
        summary = ref_summary.strip() if isinstance(ref_summary, str) else ""
        if not summary and isinstance(item, dict):
            itype = item.get("type")
            if itype == 2 or isinstance(item.get("image_item"), dict):
                summary = "[图片]"
            elif itype == 4 or isinstance(item.get("file_item"), dict):
                fi = item.get("file_item")
                fname = fi.get("file_name", "") if isinstance(fi, dict) else ""
                fname = fname.strip() if isinstance(fname, str) else ""
                summary = f"[文件] {fname}" if fname else "[文件]"
        return await self._post_sendmessage_with_retry(
            url=url,
            headers=headers,
            body=body,
            to_user_id=to_user_id,
            log_label="send_media_message",
            ref_summary=summary,
        )

    async def send_message(
        self,
        to_user_id: str,
        text: str,
        context_token: str,
        baseurl: str,
        bot_token: str,
    ) -> SendResult:
        """Send a text message reply via iLink with automatic retries.

        Long texts are split into chunks (config.message_chunk_chars) so WeChat
        length limits do not silently drop the whole reply. Returns the worst
        per-chunk outcome (TOKEN_INVALID wins over FAILED) so callers can tell an
        expired context_token apart from a transient failure.
        """
        # Fast path: send_to_user already split the reply; do not re-split each
        # chunk. Signature of client.send_message is unchanged.
        limit = config.message_chunk_chars
        if (
            isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
            and len(text or "") <= limit
        ):
            chunks = [text or ""]
        else:
            chunks = split_message_chunks(text, limit)
        url = f"{baseurl}/ilink/bot/sendmessage"
        headers = _common_headers(has_auth=True, bot_token=bot_token)
        result = SendResult.OK
        for idx, chunk in enumerate(chunks):
            client_id = f"wechatbridge-{uuid.uuid4().hex[:16]}"
            body = {
                "msg": {
                    "from_user_id": "",
                    "to_user_id": to_user_id,
                    "client_id": client_id,
                    "message_type": 2,
                    "message_state": 2,
                    "context_token": context_token,
                    "item_list": [
                        {"type": 1, "text_item": {"text": chunk}}
                    ],
                },
                "base_info": _build_base_info(),
            }
            label = "send_message" if len(chunks) == 1 else f"send_message[{idx + 1}/{len(chunks)}]"
            chunk_result = await self._post_sendmessage_with_retry(
                url=url,
                headers=headers,
                body=body,
                to_user_id=to_user_id,
                log_label=label,
                ref_summary=chunk,
            )
            if chunk_result is not SendResult.OK:
                result = chunk_result
                # Stop early on any failed chunk so remaining chunks stay in order.
                break
        return result


    # ---- Image download and decryption ----

    async def download_and_decrypt_media(
        self, media: dict, *, timeout: float = 30.0
    ) -> bytes:
        """Download a CDN-encrypted media file (image or file), AES-128-ECB decrypt it,
        and return plaintext bytes.

        This method handles both image_item.media (type=2) and file_item.media
        (type=4) — the media dict structure is identical for all encrypted media
        types in iLink.

        Args:
            media: Media dict from iLink message item_list[].image_item.media
                   or file_item.media. Expected keys: encrypt_query_param,
                   aes_key, full_url (optional).

        Returns:
            Decrypted plaintext bytes (image or file content).

        Raises:
            ValueError: Missing required fields or invalid AES key.
            httpx.HTTPError: Download failure.
        """
        encrypt_query_param = media.get("encrypt_query_param", "")
        aes_key_b64 = media.get("aes_key", "")
        full_url = media.get("full_url", "")

        if not aes_key_b64 or (not encrypt_query_param and not full_url):
            raise ValueError(
                "media 缺少 aes_key 或 encrypt_query_param/full_url"
            )

        # Parse AES key
        key = _parse_aes_key(aes_key_b64)

        # Build download URL
        if full_url:
            if _is_allowed_media_url(full_url):
                url = full_url
            elif encrypt_query_param:
                logger.warning(
                    "CDN full_url host=%s 不在白名单内，回退到构造URL", _media_log_host(full_url)
                )
                url = f"{config.cdn_base_url}/download?encrypted_query_param={quote(encrypt_query_param)}"
            else:
                raise ValueError(f"拒绝非微信 CDN 下载地址: {_media_log_host(full_url)}")
        else:
            url = f"{config.cdn_base_url}/download?encrypted_query_param={quote(encrypt_query_param)}"

        if not _is_allowed_media_url(url):
            raise ValueError(f"拒绝非微信 CDN 下载地址: {_media_log_host(url)}")

        # Stream download with Accept-Encoding: identity, compression rejection,
        # and ONE monotonic total deadline across headers + every chunk.
        max_in = max(int(config.max_inbound_file_bytes), 1)
        logger.info("Downloading encrypted media from CDN host=%s", _media_log_host(url))
        t0 = time.time()
        deadline = time.monotonic() + float(timeout)

        def _remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise asyncio.TimeoutError()
            return left

        async def _download_bounded() -> bytearray:
            local_buf = bytearray()
            async with self.http_client.stream(
                "GET",
                url,
                timeout=timeout,
                follow_redirects=False,
                headers={"Accept-Encoding": "identity"},
            ) as resp:
                if getattr(resp, "is_redirect", False) or 300 <= getattr(resp, "status_code", 200) < 400:
                    status = getattr(resp, "status_code", "3xx")
                    raise RuntimeError(f"媒体下载失败（HTTP {status} 重定向拒绝）") from None
                resp.raise_for_status()
                try:
                    _hdrs = resp.headers
                except Exception:
                    _hdrs = {}
                encoding = ((_hdrs.get("content-encoding") or "").strip().lower()) if hasattr(_hdrs, "get") else ""
                if encoding and encoding != "identity":
                    logger.error("媒体下载 Content-Encoding %s 拒绝", encoding)
                    raise RuntimeError(
                        f"媒体下载失败（Content-Encoding {encoding}）"
                    ) from None
                cl = _hdrs.get("content-length") if hasattr(_hdrs, "get") else None
                if cl is not None:
                    try:
                        declared = int(cl)
                    except ValueError:
                        declared = None  # 非法 Content-Length 头忽略，由流式上限兜底
                    if declared is not None and declared > max_in:
                        raise ValueError(
                            f"入站文件过大（Content-Length {cl} > {max_in} 字节）"
                        )
                aiter_ = resp.aiter_bytes()
                while True:
                    try:
                        piece = await asyncio.wait_for(
                            anext(aiter_), timeout=_remaining()
                        )
                    except StopAsyncIteration:
                        break
                    if not piece:
                        continue
                    if len(local_buf) + len(piece) > max_in:
                        raise ValueError(
                            f"入站文件过大（>{max_in} 字节，已中止下载）"
                        )
                    local_buf.extend(piece)
            return local_buf

        try:
            buf = await asyncio.wait_for(_download_bounded(), timeout=_remaining())
        except asyncio.TimeoutError:
            logger.error("媒体下载超时（%.0fs）", timeout)
            raise RuntimeError(f"媒体下载超时（{timeout:.0f}s）") from None
        except httpx.HTTPStatusError as e:
            logger.error(
                "媒体下载 HTTP %s: host=%s",
                e.response.status_code,
                _media_log_host(url),
            )
            raise _sanitize_httpx_http_error(e, url) from None
        except httpx.RequestError as e:
            logger.error(
                "媒体下载网络错误: type=%s host=%s",
                type(e).__name__,
                _media_log_host(url),
            )
            raise _sanitize_httpx_request_error(e, url) from None
        enc_len = len(buf)
        if enc_len > max_in:
            raise ValueError(
                f"入站文件过大（{enc_len} > {max_in} 字节）"
            )
        elapsed = time.time() - t0
        logger.debug("CDN download: %d bytes in %.3fs", enc_len, elapsed)

        # AES-128-ECB decrypt. No ``bytes(buf)`` copy: the bytearray is passed
        # directly into the streaming decryptor, which zeroes it (after
        # releasing its memoryview, before joining plaintext) for a 2x peak.
        # Large payloads are decrypted off-loop to keep long-poll responsive.
        if enc_len > 65536:
            plaintext = await asyncio.to_thread(
                _decrypt_aes_ecb_stream, buf, key, clear_source=True
            )
        else:
            plaintext = _decrypt_aes_ecb_stream(buf, key, clear_source=True)
        if len(plaintext) > max_in:
            raise ValueError(
                f"入站解密后文件过大（{len(plaintext)} > {max_in} 字节）"
            )
        logger.info("Media decrypted: %d bytes -> %d bytes", enc_len, len(plaintext))
        return plaintext

    async def download_and_decrypt_media_to_path(
        self,
        media: dict,
        dest,
        *,
        max_bytes: int,
        timeout: float,
    ) -> tuple[str, int]:
        """Stream-download CDN ciphertext, AES-128-ECB decrypt and write to *dest*.

        Same URL allowlist / size-cap / failure semantics as
        :meth:`download_and_decrypt_media`, but memory is O(1) regardless of
        file size: ciphertext chunks are decrypted incrementally and flushed
        to the target while a single SHA-256 is updated in the same pass.
        *dest* may be a filesystem path (str) OR an already-open file object
        (the caller's exclusive temp fd): with a path the decryptor creates
        the temp file (``dest`` + ``.part``) ONCE with
        ``O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`` mode 0600 (never a plain
        truncating open — a raced-in symlink at the temp name can never be
        followed or truncated), keeps it open for the whole stream and
        atomically replaces *dest* only on success; with a file object the
        plaintext is written into that object directly and it is never closed
        here.  The whole stream runs under ONE monotonic deadline: response
        headers, every chunk read, the final EOF wait, every background disk
        write AND the final flush/close are each bounded by ``asyncio.wait_for
        (..., timeout=到期即抛)``.  Each write is a shielded ``to_thread`` task;
        on ANY exit path (normal / timeout / cancel) the reader task and the
        in-flight write worker are joined UNTIL THEY TRULY RETURN before the
        temp file is closed/removed, so no late write overlaps close/unlink or
        recreates the temp after cleanup.
        On ANY failure (URL, size cap, network, decrypt) the temp file is
        removed (path mode only) and a clear exception is raised: ``ValueError``
        for over-size / bad input, ``RuntimeError`` for download/decrypt
        failure. Success returns ``(sha256_hex, nbytes)``.

        Args:
            media: iLink media dict (``aes_key`` required, plus
                ``encrypt_query_param`` or ``full_url``).
            dest: final plaintext destination path, or an open file object.
            max_bytes: hard cap for BOTH ciphertext and plaintext bytes.
            timeout: httpx timeout (seconds) for the whole stream.
        """
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.padding import PKCS7

        encrypt_query_param = media.get("encrypt_query_param", "")
        aes_key_b64 = media.get("aes_key", "")
        full_url = media.get("full_url", "")

        if not aes_key_b64 or (not encrypt_query_param and not full_url):
            raise ValueError("media 缺少 aes_key 或 encrypt_query_param/full_url")

        try:
            key = _parse_aes_key(aes_key_b64)
        except Exception:
            raise ValueError("aes_key 解析失败") from None

        if full_url:
            if _is_allowed_media_url(full_url):
                url = full_url
            elif encrypt_query_param:
                logger.warning(
                    "CDN full_url host=%s 不在白名单内，回退到构造URL",
                    _media_log_host(full_url),
                )
                url = f"{config.cdn_base_url}/download?encrypted_query_param={quote(encrypt_query_param)}"
            else:
                raise ValueError("拒绝非微信 CDN 下载地址") from None
        else:
            url = f"{config.cdn_base_url}/download?encrypted_query_param={quote(encrypt_query_param)}"

        if not _is_allowed_media_url(url):
            raise ValueError("拒绝非微信 CDN 下载地址") from None

        # Plain/cipher caps: ciphertext is PKCS#7 padded, so a *valid* payload
        # of plain_limit bytes can occupy up to 16*(plain//16 + 1) cipher
        # bytes — exactly one cipher slack block above the plaintext cap
        # (shared口径 with inbound_media._check_video_declared_size).
        plain_limit = max(int(max_bytes), 1)
        cipher_limit = 16 * (plain_limit // 16 + 1)
        url_host = _media_log_host(url)
        logger.info("Streaming media download: host=%s", url_host)
        t0 = time.time()
        deadline = time.monotonic() + float(timeout)
        # fd-aware write target: caller-supplied open object (never closed,
        # no temp, no rename) or an exclusive-create 0600 temp beside dest_path
        # that is atomically renamed onto dest only on success.
        is_file_obj = not isinstance(dest, str)
        dest_path = dest if is_file_obj else str(dest)
        tmp_path = "" if is_file_obj else dest_path + ".part"
        if not is_file_obj:
            parent = os.path.dirname(os.path.abspath(dest_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            # Exclusive 0600 temp file (O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW):
            # a raced-in symlink at dest_path + ".part" can never be followed
            # or truncated by the write, and the temp lands 0600 regardless of
            # the process umask.  The file object is kept OPEN for the whole
            # stream (append-only) so the final os.replace never races a late
            # writer reopening the path.
            tmp_fo = _open_exclusive_0600(tmp_path)
        else:
            tmp_fo = None
        sha = hashlib.sha256()
        cipher = Cipher(algorithms.AES(key), modes.ECB())
        decryptor = cipher.decryptor()
        unpadder = PKCS7(128).unpadder()

        # ---- Whole-stream deadline (Python 3.10-compatible asyncio.wait_for) ----
        # Every awaitable point of the stream lifetime — response headers,
        # each chunk read, the FINAL EOF wait, and every background disk write
        # — is wrapped so a late/slow response or a late EOF can never hold
        # the pipeline past `timeout`.
        def _remaining() -> float:
            # Already-expired budget raises immediately — never a max(0.01, ...)
            # floor that would keep the stream alive indefinitely.
            left = deadline - time.monotonic()
            if left <= 0:
                raise asyncio.TimeoutError()
            return left

        async def _join_task(task):
            """Join a to_thread worker UNTIL it truly returns.

            ``wait_for``/``shield`` timeouts and outer cancellation detach the
            awaiting coroutine but NOT the running thread.  Loop until the
            worker's Task is done, swallow its own exception, and report (via
            the return value) whether a cancellation was absorbed so the
            caller can re-raise it AFTER fd close / .part unlink.  No close or
            unlink may overlap an in-flight write.
            """
            if task is None:
                return False
            absorbed = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    absorbed = True
                except BaseException:
                    break
            try:
                task.result()  # consume (ignore) the worker's own exception
            except BaseException:
                pass
            return absorbed

        async def _read_stream(stream_cm, write_task_holder) -> None:
            """Reader: open the stream, validate headers, decrypt and hand each
            chunk to the writer task; EOF/异常可靠送达消费者（无队列哨兵）。

            Runs as its own task inside the SAME ``async with stream(...)``
            context, so the context exit (stream close) happens before the
            writer task is awaited in the caller's ``finally``.
            """
            async with stream_cm as resp:
                # 3xx redirects could jump off the CDN allowlist —
                # follow_redirects=False means we see them raw; reject.
                if getattr(resp, "is_redirect", False) or 300 <= getattr(resp, "status_code", 200) < 400:
                    _st = getattr(resp, "status_code", "3xx")
                    logger.error("流式媒体下载 HTTP %s（重定向拒绝）", _st)
                    raise RuntimeError(f"视频下载失败（HTTP {_st} 重定向拒绝）") from None
                resp.raise_for_status()
                try:
                    _hdrs = resp.headers
                except Exception:
                    _hdrs = {}
                encoding = ((_hdrs.get("content-encoding") or "").strip().lower())
                if encoding and encoding != "identity":
                    logger.error("流式媒体下载 Content-Encoding %s 拒绝", encoding)
                    raise RuntimeError(
                        f"视频下载失败（Content-Encoding {encoding}）"
                    ) from None
                try:
                    cl = resp.headers.get("content-length")
                except Exception:
                    cl = None  # 无 header 访问能力的测试替身：由流式上限兜底
                if cl is not None:
                    try:
                        declared = int(cl)
                    except ValueError:
                        declared = None  # 非法 Content-Length 头忽略，由流式上限兜底
                    if declared is not None and declared > cipher_limit:
                        raise ValueError(
                            f"入站文件过大（Content-Length {cl} > {cipher_limit} 字节）"
                        ) from None
                aiter_ = resp.aiter_bytes()
                while True:
                    try:
                        piece = await asyncio.wait_for(
                            anext(aiter_), timeout=_remaining()
                        )
                    except StopAsyncIteration:
                        break  # stream EOF reached within budget
                    except asyncio.TimeoutError:
                        logger.error("流式媒体下载超期（%.0fs，等块/EOF）", timeout)
                        raise RuntimeError(f"下载超时（{timeout:.0f}s）") from None
                    if not piece:
                        continue
                    enc_total_holder[0] += len(piece)
                    if enc_total_holder[0] > cipher_limit:
                        raise ValueError(
                            f"入站文件过大（>{cipher_limit} 字节，已中止下载）"
                        ) from None
                    block = rem[0] + piece
                    aligned = (len(block) // 16) * 16
                    rem[0] = block[aligned:]  # carry the unaligned tail forward
                    if not aligned:
                        continue
                    pt = decryptor.update(block[:aligned])
                    chunk = last_block[0] + pt
                    last_block[0] = b""
                    if len(chunk) >= 16:
                        # Hold back the final 16 bytes so the PKCS#7 pad can be
                        # stripped before the pad bytes are ever hashed/written.
                        emit = chunk[:-16]
                        last_block[0] = chunk[-16:]
                    else:
                        emit = chunk
                    if not emit:
                        continue
                    unp = unpadder.update(emit)
                    plain_total_holder[0] += len(unp)
                    if plain_total_holder[0] > plain_limit:
                        raise ValueError(
                            f"入站解密后文件过大（>{plain_limit} 字节，已中止下载）"
                        ) from None
                    sha.update(unp)
                    # Explicit, awaitable background write task under the same
                    # deadline.  shield() keeps the to_thread worker alive if
                    # wait_for times out; the caller's finally then joins it
                    # unconditionally, so no close/unlink overlaps a write.
                    write_fut = asyncio.ensure_future(
                        asyncio.to_thread(
                            dest.write if is_file_obj else tmp_fo.write, unp
                        )
                    )
                    write_task_holder[0] = write_fut
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(write_fut), timeout=_remaining()
                        )
                    except asyncio.TimeoutError:
                        logger.error("流式媒体下载超期（%.0fs，等写盘）", timeout)
                        raise RuntimeError(f"下载超时（{timeout:.0f}s）") from None

        # Non-local counters shared between reader/writer coroutines (single
        # event loop, no threads touch these — plain closures are safe).
        # The last aligned plaintext block is held back (never hashed nor
        # written) so the PKCS#7 pad can be stripped before hashing/writing —
        # same O(1)-memory trick as _decrypt_aes_ecb_stream.
        enc_total_holder = [0]
        plain_total_holder = [0]
        rem = [b""]
        last_block = [b""]
        write_task_holder: list = [None]
        finalized = False
        ok = False
        # Set to True ONLY after tmp_fo.close() has actually returned (inside
        # the success-path flush/close worker or the finally close task).  A
        # flush() that raises must leave this False so the finally still owns
        # the close — never gate close on a flag flipped BEFORE flush succeeds.
        tmp_fo_closed = [False]
        reader_task: asyncio.Task | None = None
        try:
            # Constructing the stream context can itself raise (e.g. a
            # ConnectError from the transport) BEFORE the reader task exists.
            # It is raised INSIDE the main try/finally so the finally block
            # still runs: ok stays False, any .part left behind by an earlier
            # attempt is removed, and httpx.RequestError maps to the same clear
            # RuntimeError as an in-stream network failure.
            stream_cm = self.http_client.stream(
                "GET", url, timeout=timeout,
                follow_redirects=False,
                headers={"Accept-Encoding": "identity"},
            )
            reader_task = asyncio.create_task(_read_stream(stream_cm, write_task_holder))
            try:
                await asyncio.wait_for(reader_task, timeout=_remaining())
            except asyncio.TimeoutError:
                logger.error("流式媒体下载超期（%.0fs，总时限）", timeout)
                raise RuntimeError(f"下载超时（{timeout:.0f}s）") from None
            # Reader finished within budget: its exceptions (header validation,
            # size caps, chunk timeouts) already propagated through the task.
            if enc_total_holder[0] == 0:
                raise ValueError("视频内容为空（密文 0 字节）") from None
            if rem[0]:
                raise ValueError("密文长度不是 16 的倍数，解密失败") from None
            # finalize() merges the last cipher block; the unpadder strips
            # PKCS#7 padding with FULL validation (every pad byte checked,
            # not just the last one) — malformed padding raises ValueError.
            final_pt = decryptor.finalize()
            finalized = True
            try:
                tail = unpadder.update(last_block[0] + final_pt) + unpadder.finalize()
            except ValueError:
                # cryptography's unpadder rejects malformed PKCS#7.
                raise ValueError("PKCS#7 填充无效，解密失败") from None
            plain_total_holder[0] += len(tail)
            if plain_total_holder[0] > plain_limit:
                raise ValueError(
                    f"入站解密后文件过大（{plain_total_holder[0]} > {plain_limit} 字节）"
                ) from None
            if tail:
                sha.update(tail)
                write_fut = asyncio.ensure_future(
                    asyncio.to_thread(
                        dest.write if is_file_obj else tmp_fo.write, tail
                    )
                )
                write_task_holder[0] = write_fut
                try:
                    await asyncio.wait_for(
                        asyncio.shield(write_fut), timeout=_remaining()
                    )
                except asyncio.TimeoutError:
                    logger.error("流式媒体下载超期（%.0fs，等尾块写盘）", timeout)
                    raise RuntimeError(f"下载超时（{timeout:.0f}s）") from None
            if not is_file_obj:
                # Final flush + close are part of the SAME bounded write
                # pipeline: one to_thread worker under the same deadline, so a
                # slow fsync can never block the event loop or outlive the
                # budget.  The caller's finally joins this worker too.
                def _flush_then_close():
                    tmp_fo.flush()
                    tmp_fo.close()
                    # close() returned — hand ownership to nobody else.
                    tmp_fo_closed[0] = True

                fc_fut = asyncio.ensure_future(asyncio.to_thread(_flush_then_close))
                write_task_holder[0] = fc_fut
                try:
                    await asyncio.wait_for(
                        asyncio.shield(fc_fut), timeout=_remaining()
                    )
                except asyncio.TimeoutError:
                    logger.error("流式媒体下载超期（%.0fs，刷盘）", timeout)
                    raise RuntimeError(f"下载超时（{timeout:.0f}s）") from None
                os.replace(tmp_path, dest_path)
            else:
                # Caller-supplied file object (the video path): flush the
                # buffered writes inside the SAME bounded write pipeline so a
                # slow flush cannot block the event loop or outlive the
                # deadline.  The caller's finally joins this worker before it
                # closes the fd / unlinks the .part.  The caller still owns
                # the object — never close it here.
                flush_fut = asyncio.ensure_future(asyncio.to_thread(dest.flush))
                write_task_holder[0] = flush_fut
                try:
                    await asyncio.wait_for(
                        asyncio.shield(flush_fut), timeout=_remaining()
                    )
                except asyncio.TimeoutError:
                    logger.error("流式媒体下载超期（%.0fs，刷盘）", timeout)
                    raise RuntimeError(f"下载超时（{timeout:.0f}s）") from None
            ok = True
        except httpx.HTTPStatusError as e:
            logger.error("流式媒体下载 HTTP %s", e.response.status_code)
            raise RuntimeError(f"视频下载失败（HTTP {e.response.status_code}）") from None
        except httpx.TimeoutException:
            logger.error("流式媒体下载超时（%.1fs）", timeout)
            raise RuntimeError(f"视频下载超时（{timeout:.0f}s）") from None
        except httpx.RequestError as e:
            logger.error("流式媒体下载网络错误: %s", type(e).__name__)
            raise RuntimeError("视频下载失败（网络错误）") from None
        except asyncio.TimeoutError:
            logger.error("流式媒体下载超时（%.0fs）", timeout)
            raise RuntimeError(f"视频下载超时（{timeout:.0f}s）") from None
        except (ValueError, RuntimeError):
            raise
        except Exception as e:
            logger.error("流式媒体下载/解密异常: %s: %s", type(e).__name__, e)
            raise RuntimeError("视频解密失败") from None
        finally:
            # Drain order on EVERY exit path (normal / error / cancel):
            # 1) stop the reader (its async with stream context exits) and join;
            # 2) UNCONDITIONALLY join the in-flight to_thread worker until it
            #    truly returns — shield/timeout/cancel never detach the thread;
            # 3) only THEN close a still-open temp fd and unlink the .part.
            # A late write can never recreate .part after cleanup, and no
            # close/unlink ever overlaps a live write.
            absorbed_cancel = False
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
            if await _join_task(reader_task):
                absorbed_cancel = True
            if await _join_task(write_task_holder[0]):
                absorbed_cancel = True
            # The finally is the SOLE owner of any close that has not yet
            # genuinely completed (flush raised, an earlier failure, or a
            # cancelled/timed-out flush worker whose close never ran).  Wrap
            # close() in its OWN to_thread task and join it through the same
            # shield loop as the write workers — a bare `await
            # asyncio.to_thread(tmp_fo.close)` would detach the thread on
            # cancellation and let os.remove overlap the still-open fd.
            if tmp_fo is not None and not tmp_fo_closed[0]:
                close_task = asyncio.ensure_future(asyncio.to_thread(tmp_fo.close))
                if await _join_task(close_task):
                    absorbed_cancel = True
                tmp_fo_closed[0] = True
            tmp_fo = None
            # Only AFTER the close thread has fully returned do we unlink the
            # temp path — otherwise a slow close could still be flushing to
            # the just-removed directory entry (and Windows would refuse the
            # unlink of an open fd entirely).
            if not ok and not is_file_obj:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if not finalized:
                logger.debug("流式媒体下载中断，解密器已废弃")
            # Re-raise AFTER close/unlink so a cancelled /stop never gets
            # replaced by a decryption error and the caller sees cancellation.
            if absorbed_cancel:
                raise asyncio.CancelledError()

        elapsed = time.time() - t0
        logger.info(
            "Streaming media saved: ciphertext=%d plaintext=%d in %.3fs",
            enc_total_holder[0], plain_total_holder[0], elapsed,
        )
        return sha.hexdigest(), plain_total_holder[0]
