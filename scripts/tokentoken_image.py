#!/usr/bin/env python3
"""Generate and edit images with the synchronous TokenToken Images API."""

from __future__ import annotations

import argparse
import base64
import binascii
import errno
import getpass
import http.client
import json
import math
import mimetypes
import os
import re
import ssl
import sys
import tempfile
import time
import uuid
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.error import HTTPError
from urllib.parse import unquote_to_bytes, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener, getproxies, proxy_bypass, urlopen


SKILL_NAME = "tokentoken-image-generate"
KEY_GUIDE_URL = "https://doc.1token-store.com/guide/token-token"
SETUP_TERMINAL = "PowerShell" if os.name == "nt" else "终端"
KEY_SETUP_HELP = (
    f"请按 TokenToken 使用文档 {KEY_GUIDE_URL} 中的「创建密钥」步骤申请 API Key。"
    "复制完整密钥，直接粘贴到当前对话框发送，Agent 会帮你配置。"
    f"如果你想自己输入，也可以请 Agent 给你{SETUP_TERMINAL}配置命令。"
)
RECOMMENDED_MODELS = (
    "gpt-image-2.6",
    "gpt-image-2.6-flare",
    "gpt-image-2.6-sunburst",
    "gpt-image-2.5",
    "gpt-image-2.5-flare",
    "gpt-image-2.5-sunburst",
    "gpt-image-2",
)
DEFAULT_MODEL = RECOMMENDED_MODELS[0]
DEFAULT_CONFIG: Dict[str, Any] = {
    "base_url": "https://edge.1token-store.com",
    "model": DEFAULT_MODEL,
    "sync_timeout_seconds": 600.0,
    "output_format": "png",
    "max_download_bytes": 100 * 1024 * 1024,
    "download_network": "auto",
    "download_timeout_seconds": 30.0,
    "download_budget_seconds": 120.0,
    "download_max_attempts": 3,
}
RETRYABLE_HTTP_STATUSES = {408, 429}
MAX_API_RESPONSE_BYTES = 160 * 1024 * 1024
MAX_INPUT_BYTES = 512 * 1024 * 1024
MAX_MASK_BYTES = 50 * 1024 * 1024
USER_AGENT = "TokenToken-Images/3"


class SkillError(Exception):
    """Expected user-facing error."""

    exit_code = 1


class ConfigurationError(SkillError):
    exit_code = 2


class ProtocolError(SkillError):
    exit_code = 3


class RequestFailure(SkillError):
    exit_code = 6

    def __init__(self, message: str, status: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class DownloadRequestFailure(RequestFailure):
    def __init__(self, message: str, *, status: Optional[int] = None,
                 retryable: bool = False, transport: bool = False, retry_after: float = 0):
        super().__init__(message, status, retryable)
        self.transport = transport
        self.retry_after = retry_after


def _safe_error(message: str, secret: str = "") -> str:
    # Signed result URLs and proxy credentials do not belong in diagnostics.
    message = _redact_secret(message, secret)
    def hostname(match: Any) -> str:
        try:
            return urlsplit(match.group()).hostname or "[URL]"
        except ValueError:
            return "[URL]"
    return re.sub(r"https?://[^\s\"'<>]+", hostname, message)


def atomic_write_json(path: Path, value: Mapping[str, Any], private: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if private:
            try:
                os.chmod(temporary_path, 0o600)
            except OSError:
                pass
        os.replace(temporary_path, path)
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass


def _prepare_data_root(path: Path) -> Path:
    # Check every destination before a paid submission, including existing folders.
    path = path.resolve()
    try:
        directory = path / "outputs"
        if path not in directory.resolve().parents:
            raise ConfigurationError(f"图片目录不能通过链接指向产物目录外：{directory}")
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".write-test-", dir=str(directory)):
            pass
    except OSError as exc:
        raise ConfigurationError(f"运行目录不可写：{directory}（{exc}）。请使用当前会话内可写的目录。") from exc
    return path.resolve()


def resolve_config_root(explicit: Optional[Path] = None, *, home: Optional[Path] = None) -> Path:
    """Resolve configuration without creating or testing any Home directory."""
    environment_value = (
        os.environ.get("TOKENTOKEN_IMAGE_CONFIG_DIR", "").strip()
        or os.environ.get("TOKENTOKEN_IMAGE_HOME", "").strip()
    )
    selected_home = home if home is not None else Path.home()
    selected = explicit if explicit is not None else (
        Path(environment_value) if environment_value else selected_home / SKILL_NAME
    )
    return selected.expanduser().resolve()


def resolve_data_root(
    explicit: Optional[Path] = None,
    *,
    cwd: Optional[Path] = None,
    config_root: Optional[Path] = None,
) -> Path:
    """Resolve session storage; filesystem preparation is a separate operation."""
    environment_value = os.environ.get("TOKENTOKEN_IMAGE_DATA_DIR", "").strip()
    selected_cwd = (cwd if cwd is not None else Path.cwd()).expanduser().resolve()
    selected = explicit if explicit is not None else (
        Path(environment_value) if environment_value else selected_cwd / SKILL_NAME
    )
    selected = selected.expanduser()
    if not selected.is_absolute():
        selected = selected_cwd / selected
    selected = selected.resolve()
    config_root = (config_root or resolve_config_root()).resolve()
    if selected == config_root or config_root in selected.parents:
        raise ConfigurationError(
            f"运行目录不能位于配置目录 {config_root} 内。请用 --data-dir 指定当前会话目录下的 {SKILL_NAME}/。"
        )
    skill_root = Path(__file__).resolve().parent.parent
    if selected == skill_root or skill_root in selected.parents or (selected / "SKILL.md").is_file():
        raise ConfigurationError("运行目录不能位于技能代码目录内。请用 --data-dir 指定当前会话的产物目录。")
    return selected


def normalize_api_base_url(value: str) -> str:
    raw = value.strip()
    if not raw:
        raise ConfigurationError("Base URL 不能为空。")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ConfigurationError(f"无效的 Base URL：{value}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigurationError("Base URL 不应包含账号、密码、查询参数或片段。")
    netloc = parsed.netloc
    path = parsed.path.rstrip("/")
    if not path.endswith("/v1"):
        path = f"{path}/v1" if path else "/v1"
    return urlunsplit((parsed.scheme, netloc, path, "", ""))


def endpoint(base_url: str, path: str) -> str:
    return f"{normalize_api_base_url(base_url).rstrip('/')}/{path.lstrip('/')}"


def validate_config(config: Mapping[str, Any], require_key: bool = True) -> Dict[str, Any]:
    merged: Dict[str, Any] = dict(DEFAULT_CONFIG)
    merged.update(config)
    merged["base_url"] = str(merged.get("base_url", "")).strip()
    normalize_api_base_url(merged["base_url"])
    merged["model"] = str(merged.get("model", "")).strip()
    if not merged["model"]:
        raise ConfigurationError("模型名称不能为空。")
    for field, minimum, maximum in (
        ("sync_timeout_seconds", 1.0, 86400.0),
        ("download_timeout_seconds", 0.1, 600.0),
        ("download_budget_seconds", 0.1, 3600.0),
    ):
        try:
            merged[field] = float(merged[field])
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"配置字段 {field} 必须是数字。") from exc
        if not minimum <= merged[field] <= maximum:
            raise ConfigurationError(f"配置字段 {field} 必须在 {minimum} 到 {maximum} 之间。")
    try:
        merged["max_download_bytes"] = int(merged["max_download_bytes"])
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("配置字段 max_download_bytes 必须是整数。") from exc
    if not 1024 <= merged["max_download_bytes"] <= 1024 * 1024 * 1024:
        raise ConfigurationError("max_download_bytes 必须在 1 KiB 到 1 GiB 之间。")
    if merged.get("output_format") not in {"png", "jpeg", "webp"}:
        raise ConfigurationError("output_format 只能是 png、jpeg 或 webp。")
    if merged.get("download_network") not in {"auto", "system", "direct"}:
        raise ConfigurationError("download_network 只能是 auto、system 或 direct。")
    if (isinstance(merged["download_max_attempts"], bool)
            or not isinstance(merged["download_max_attempts"], int)
            or not 1 <= merged["download_max_attempts"] <= 3):
        raise ConfigurationError("download_max_attempts 必须是 1 到 3 的整数。")

    environment_key = os.environ.get("TOKENTOKEN_IMAGE_API_KEY", "").strip()
    api_key = environment_key or str(merged.get("api_key", "")).strip()
    if require_key and not api_key:
        raise ConfigurationError(
            f"尚未配置 API Key。{KEY_SETUP_HELP}"
            "如有待处理的生图或改图请求，请等待配置完成，运行 doctor 检查通过后用 TokenToken 继续原请求。"
        )
    merged["api_key"] = api_key
    return merged


def read_config_file(config_root: Path) -> Dict[str, Any]:
    config_path = config_root / "config.json"
    if not config_path.exists():
        return {}
    try:
        value = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"无法读取配置文件 {config_path}：{exc}") from exc
    if not isinstance(value, dict):
        raise ConfigurationError("config.json 顶层必须是 JSON 对象。")
    return value


def load_config(config_root: Path, require_key: bool = True) -> Dict[str, Any]:
    return validate_config(read_config_file(config_root), require_key=require_key)


def configure(config_root: Path, args: argparse.Namespace) -> Dict[str, Any]:
    config_path = config_root / "config.json"
    existing = read_config_file(config_root)
    base_url = args.base_url or str(existing.get("base_url") or DEFAULT_CONFIG["base_url"])
    # Missing model follows the built-in default; an existing model remains pinned.
    pinned_model = None if args.use_default_model else (
        args.model if args.model is not None else existing.get("model")
    )

    if args.from_stdin:
        api_key = sys.stdin.readline().strip()
        if not api_key:
            raise ConfigurationError("没有从标准输入收到 API Key。")
    elif args.from_env:
        api_key = os.environ.get("TOKENTOKEN_IMAGE_API_KEY", "").strip()
        if not api_key:
            raise ConfigurationError("--from-env 需要先设置 TOKENTOKEN_IMAGE_API_KEY。")
    elif args.keep_key:
        api_key = str(existing.get("api_key", "")).strip()
        if not api_key:
            raise ConfigurationError("现有配置没有已保存的密钥，不能使用 --keep-key。请通过标准输入配置密钥。")
    else:
        if not sys.stdin.isatty():
            raise ConfigurationError(
                "交互式配置需要本机终端。请在终端中运行 configure，或设置 "
                "TOKENTOKEN_IMAGE_API_KEY 后运行 configure --from-env。不要把密钥放在命令行参数中。"
            )
        current_key = str(existing.get("api_key", "")).strip()
        prompt = "API Key（输入隐藏"
        if current_key:
            prompt += "，直接回车保留现有密钥"
        api_key = getpass.getpass(prompt + "）：").strip() or current_key
        if not api_key:
            raise ConfigurationError("API Key 不能为空。")
        entered_base_url = input(f"Base URL [{base_url}]：").strip()
        base_url = entered_base_url or base_url
        if args.model is None and not args.use_default_model:
            model_label = str(pinned_model) if pinned_model is not None else f"跟随默认 {DEFAULT_MODEL}"
            entered_model = input(f"模型 [{model_label}]（输入 default 跟随默认）：").strip()
            if entered_model:
                pinned_model = None if entered_model == "default" else entered_model

    value = dict(DEFAULT_CONFIG)
    value.update(existing)
    value.update({"base_url": base_url, "api_key": api_key})
    if args.download_network is not None:
        value["download_network"] = args.download_network
    if pinned_model is None:
        value.pop("model", None)
    else:
        value["model"] = pinned_model
    validated = validate_config(value)
    persisted = dict(validated)
    # Validation can read an environment key, but configuration persists only its chosen input.
    persisted["api_key"] = api_key
    if pinned_model is None:
        persisted.pop("model", None)
    atomic_write_json(config_path, persisted, private=True)
    return {
        "ok": True,
        "configured": True,
        "config_path": str(config_path.resolve()),
        "config_dir": str(config_root),
        "base_url": normalize_api_base_url(validated["base_url"]),
        "model": validated["model"],
        "model_source": "config" if pinned_model is not None else "default",
        "download_network": validated["download_network"],
    }


def _read_limited(response: Any, maximum: int, *, deadline: Optional[float] = None) -> bytes:
    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            if int(content_length) > maximum:
                raise ProtocolError(f"响应过大，超过 {maximum} 字节限制。")
        except ValueError:
            pass
    chunks: List[bytes] = []
    total = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("读取超过本次时间预算")
        # read1 avoids waiting for an entire MiB on slow/chunked responses.
        reader = getattr(response, "read1", response.read)
        chunk = reader(min(1024 * 1024, maximum - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > maximum:
            raise ProtocolError(f"响应过大，超过 {maximum} 字节限制。")
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_error_message(raw: bytes, status: Optional[int] = None) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        payload = None
    candidates: List[Any] = []
    if isinstance(payload, dict):
        error_value = payload.get("error")
        if isinstance(error_value, dict):
            candidates.append(error_value.get("message"))
        else:
            candidates.append(error_value)
        candidates.extend((payload.get("message"), payload.get("detail")))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    if text:
        return text[:1000]
    return f"HTTP {status}" if status is not None else "网络请求失败"


def _redact_secret(message: str, secret: str) -> str:
    return message.replace(secret, "[REDACTED]") if secret else message


def request_json(
    url: str,
    api_key: str,
    *,
    json_body: Optional[Mapping[str, Any]] = None,
    raw_body: Optional[bytes] = None,
    content_type: Optional[str] = None,
    timeout: float,
) -> Dict[str, Any]:
    if json_body is not None and raw_body is not None:
        raise ValueError("json_body and raw_body are mutually exclusive")
    body = raw_body
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if json_body is not None:
        body = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif content_type:
        headers["Content-Type"] = content_type
    request = Request(url, data=body, headers=headers, method="POST")
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    deadline = time.monotonic() + timeout
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = _read_limited(response, MAX_API_RESPONSE_BYTES, deadline=deadline)
    except HTTPError as exc:
        try:
            raw = _read_limited(exc, 1024 * 1024)
        except Exception:
            raw = b""
        retryable = exc.code in RETRYABLE_HTTP_STATUSES or exc.code >= 500
        message = _safe_error(_extract_error_message(raw, exc.code), api_key)
        raise RequestFailure(
            f"API 请求失败（HTTP {exc.code}）：{message}",
            status=exc.code,
            retryable=retryable,
        ) from exc
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise RequestFailure(f"网络请求失败：{_safe_error(str(reason), api_key)}", retryable=True) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError("API 返回的不是有效 JSON。") from exc
    if not isinstance(payload, dict):
        raise ProtocolError("API JSON 顶层必须是对象。")
    if payload.get("error"):
        raise RequestFailure(_safe_error(_extract_error_message(raw), api_key))
    return payload


def _string_fields(values: Mapping[str, Any]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for key, value in values.items():
        if value is None:
            continue
        if isinstance(value, bool):
            result[key] = "true" if value else "false"
        else:
            result[key] = str(value)
    return result


def build_multipart(fields: Mapping[str, Any], files: Sequence[Tuple[str, Path]]) -> Tuple[bytes, str]:
    total_size = 0
    for field_name, path in files:
        if not path.is_file():
            raise ConfigurationError(f"找不到输入图片：{path}")
        size = path.stat().st_size
        if field_name == "mask" and size > MAX_MASK_BYTES:
            raise ConfigurationError("遮罩文件超过 50 MiB。")
        total_size += size
    if total_size > MAX_INPUT_BYTES:
        raise ConfigurationError("输入图片总大小超过 512 MiB。")

    boundary = "----gpt-image-" + uuid.uuid4().hex
    chunks: List[bytes] = []
    for name, value in _string_fields(fields).items():
        chunks.extend(
            (
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"),
                value.encode("utf-8"),
                b"\r\n",
            )
        )
    for index, (field_name, path) in enumerate(files, start=1):
        extension = path.suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]+", extension):
            extension = ".bin"
        filename = ("mask" if field_name == "mask" else f"input-{index}") + extension
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        chunks.extend(
            (
                f"--{boundary}\r\n".encode("ascii"),
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("ascii"),
                f"Content-Type: {mime}\r\n\r\n".encode("ascii"),
                path.read_bytes(),
                b"\r\n",
            )
        )
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _request_parameters(args: argparse.Namespace, config: Mapping[str, Any]) -> Dict[str, Any]:
    output_format = args.output_format or config["output_format"]
    if args.output_compression is not None and not 0 <= args.output_compression <= 100:
        raise ConfigurationError("output-compression 必须在 0 到 100 之间。")
    if not 1 <= args.n <= 10:
        raise ConfigurationError("n 必须在 1 到 10 之间。")
    result: Dict[str, Any] = {
        "model": args.model or config["model"],
        "prompt": args.prompt,
        "size": args.size,
        "quality": args.quality,
        "output_format": output_format,
        "moderation": args.moderation,
        "response_format": "b64_json",
    }
    if args.n > 1:
        result["n"] = args.n
    if output_format != "png" and args.output_compression is not None:
        result["output_compression"] = args.output_compression
    if args.transparent:
        result["background"] = "transparent"
    return result


def request_images(args: argparse.Namespace, config: Mapping[str, Any], parameters: Mapping[str, Any]) -> Dict[str, Any]:
    timeout = float(config["sync_timeout_seconds"])
    if args.command == "edit":
        files = [("image[]", path.expanduser()) for path in args.image]
        if args.mask:
            files.append(("mask", args.mask.expanduser()))
        body, content_type = build_multipart(parameters, files)
        return request_json(
            endpoint(config["base_url"], "images/edits"), config["api_key"],
            raw_body=body, content_type=content_type, timeout=timeout,
        )
    return request_json(
        endpoint(config["base_url"], "images/generations"), config["api_key"],
        json_body=parameters, timeout=timeout,
    )


def _extension_for_mime(mime: str, fallback: str) -> str:
    normalized = mime.split(";", 1)[0].strip().lower()
    return {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
    }.get(normalized, "jpg" if fallback == "jpeg" else fallback)


def _write_image_bytes(
    output_dir: Path,
    batch_id: str,
    index: int,
    data: bytes,
    mime: str,
    fallback_format: str,
) -> Path:
    extension = _extension_for_mime(mime, fallback_format)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    final_path = output_dir / f"{timestamp}_{batch_id}_{index:02d}.{extension}"
    descriptor, temporary_name = tempfile.mkstemp(prefix=".image-", dir=str(output_dir))
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, final_path)
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
    return final_path.resolve()


def _decode_data_url(value: str) -> Tuple[bytes, str]:
    header, separator, encoded = value.partition(",")
    if not separator or not header.lower().startswith("data:"):
        raise ProtocolError("无效的 data URL。")
    metadata = header[5:]
    parts = metadata.split(";")
    mime = parts[0] or "application/octet-stream"
    try:
        if any(part.lower() == "base64" for part in parts[1:]):
            return base64.b64decode(encoded, validate=True), mime
        return unquote_to_bytes(encoded), mime
    except (binascii.Error, ValueError) as exc:
        raise ProtocolError("data URL 图片编码无效。") from exc


def _download_http_image(url: str, maximum: int, timeout: float, *, network: str = "system",
                         deadline: Optional[float] = None) -> Tuple[bytes, str]:
    try:
        parsed = urlsplit(url)
        valid_url = parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password
    except ValueError:
        valid_url = False
    if not valid_url:
        raise ProtocolError("结果中包含不支持的图片 URL。")
    request = Request(url, headers={"Accept": "image/*", "User-Agent": USER_AGENT})
    opener = build_opener(ProxyHandler({}) if network == "direct" else ProxyHandler())
    try:
        with opener.open(request, timeout=timeout) as response:
            mime = response.headers.get("Content-Type", "application/octet-stream")
            data = _read_limited(response, maximum, deadline=deadline)
    except HTTPError as exc:
        headers = exc.headers or {}
        try:
            retry_after = max(0.0, float(headers.get("Retry-After", "0")))
        except (TypeError, ValueError):
            try:
                retry_after = max(0.0, parsedate_to_datetime(headers.get("Retry-After", "")).timestamp() - time.time())
            except (AttributeError, TypeError, ValueError, OverflowError):
                retry_after = 0.0
        if not math.isfinite(retry_after):
            retry_after = 0.0
        raise DownloadRequestFailure(
            f"图片下载失败（HTTP {exc.code}）。", status=exc.code,
            retryable=exc.code in RETRYABLE_HTTP_STATUSES or exc.code >= 500,
            retry_after=retry_after,
        ) from exc
    except ValueError as exc:
        raise ProtocolError("无效的图片下载 URL。") from exc
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        certificate = isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason)
        denied = isinstance(reason, PermissionError) or getattr(reason, "errno", None) in {errno.EACCES, errno.EPERM}
        retryable = not certificate and not denied
        raise DownloadRequestFailure(
            f"图片下载失败：{_safe_error(str(reason))}", retryable=retryable, transport=retryable,
        ) from exc
    return data, mime


def _uses_proxy(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(getproxies().get(parsed.scheme)) and not proxy_bypass(parsed.hostname or "")


def download_image(url: str, config: Mapping[str, Any], deadline: float) -> Tuple[bytes, str]:
    policy = config["download_network"]
    route = "direct" if policy == "direct" else "system"
    route_attempts = 0
    for attempt in range(config["download_max_attempts"]):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        timeout = min(config["download_timeout_seconds"], remaining)
        route_attempts += 1
        try:
            return _download_http_image(url, config["max_download_bytes"], timeout,
                                        network=route, deadline=time.monotonic() + timeout)
        except DownloadRequestFailure as exc:
            if not exc.retryable or attempt + 1 == config["download_max_attempts"]:
                raise
            if policy == "auto" and route == "system" and exc.transport and _uses_proxy(url):
                route, route_attempts = "direct", 0
            if route_attempts >= 2:
                raise
            delay = max(exc.retry_after, 2 ** attempt)
            if time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
    raise DownloadRequestFailure("图片下载超时。")


def image_bytes(item: Any, config: Mapping[str, Any], deadline: float) -> Tuple[bytes, str]:
    if not isinstance(item, dict):
        raise ProtocolError("data 数组中的图片必须是对象。")
    encoded = item.get("b64_json")
    url = item.get("url")
    if isinstance(encoded, str) and encoded:
        if encoded.startswith("data:"):
            return _decode_data_url(encoded)
        try:
            return base64.b64decode(encoded, validate=True), ""
        except (binascii.Error, ValueError) as exc:
            raise ProtocolError("b64_json 图片编码无效。") from exc
    if isinstance(url, str) and url:
        if url.startswith("data:"):
            return _decode_data_url(url)
        return download_image(url, config, deadline)
    raise ProtocolError("图片结果缺少 b64_json 或 url。")


def _emit(value: Mapping[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return
    for key, item in value.items():
        if item is None or item == []:
            continue
        label = key.replace("_", " ")
        if isinstance(item, list):
            print(f"{label}:")
            for entry in item:
                print(f"  - {entry}")
        else:
            print(f"{label}: {item}")


def _model_failure_guidance(current_model: str) -> Dict[str, Any]:
    model = current_model.strip()
    suggested_model = "gpt-image-2" if model != "gpt-image-2" else None
    hint = "可指定其他模型重新运行。"
    if suggested_model:
        hint += f"建议降级使用 {suggested_model}。"
    return {
        "model": model,
        "recommended_models": list(RECOMMENDED_MODELS),
        "suggested_model": suggested_model,
        "hint": hint,
    }


def add_runtime_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-dir", type=Path, help="图片保存目录，默认当前会话工作目录下的 tokentoken-image-generate")
    parser.add_argument("--config-dir", type=Path, help="独立配置目录，默认 ~/tokentoken-image-generate")
    parser.add_argument(
        "--allow-project-fallback",
        action="store_true",
        help="已弃用：兼容接受但不改变路径；运行文件默认已位于当前会话目录",
    )
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--download-network", choices=("auto", "system", "direct"),
                        help="仅控制图片下载；system 固定遵守宿主代理，auto 可对连接错误尝试直连")
    parser.add_argument("--quiet-progress", action="store_true", help="不向 stderr 输出阶段进度")


def add_image_parameters(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prompt", required=True, help="完整图片提示词")
    parser.add_argument("--model", help="覆盖配置中的模型")
    parser.add_argument("--size", default="auto")
    parser.add_argument("--quality", choices=("auto", "low", "medium", "high", "xhigh", "max"), default="auto")
    parser.add_argument("--output-format", choices=("png", "jpeg", "webp"))
    parser.add_argument("--output-compression", type=int)
    parser.add_argument("--moderation", choices=("auto", "low"), default="auto")
    parser.add_argument("-n", type=int, default=1, help="生成图片数量，1-10")
    parser.add_argument("--transparent", action="store_true", help="请求透明背景")
    add_runtime_args(parser)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tokentoken_image.py",
        description="TokenToken 同步 GPT 图片生成和编辑工具",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor_parser = subparsers.add_parser("doctor", help="检查运行环境和配置")
    doctor_parser.add_argument("--mainland-help", action="store_true", help="显示中国大陆安装和镜像提示")
    add_runtime_args(doctor_parser)

    configure_parser = subparsers.add_parser("configure", help="安全配置 API Key")
    configure_parser.add_argument("--base-url", help="覆盖默认 Base URL")
    model_source = configure_parser.add_mutually_exclusive_group()
    model_source.add_argument("--model", help="固定使用此模型")
    model_source.add_argument("--use-default-model", action="store_true", help="移除固定模型，跟随内置默认模型")
    key_source = configure_parser.add_mutually_exclusive_group()
    key_source.add_argument("--from-env", action="store_true", help="从 TOKENTOKEN_IMAGE_API_KEY 读取密钥")
    key_source.add_argument(
        "--from-stdin",
        action="store_true",
        help="从标准输入读取一行密钥，供 Agent 自动配置使用",
    )
    key_source.add_argument("--keep-key", action="store_true", help="保留已保存的密钥，只更新其他配置")
    add_runtime_args(configure_parser)

    generate_parser = subparsers.add_parser("generate", help="同步文本生图")
    add_image_parameters(generate_parser)

    edit_parser = subparsers.add_parser("edit", help="同步图片编辑")
    edit_parser.add_argument("--image", type=Path, action="append", required=True, help="参考图片，可重复")
    edit_parser.add_argument("--mask", type=Path, help="可选遮罩图片")
    add_image_parameters(edit_parser)

    return parser


def doctor(config_root: Path, data_root: Path, show_mainland_help: bool) -> Dict[str, Any]:
    """Local read-only check: no mkdir, write probe, configuration update, or HTTP."""
    config_path = config_root / "config.json"
    configured = False
    config_error: Optional[str] = None
    base_url = normalize_api_base_url(DEFAULT_CONFIG["base_url"])
    model = DEFAULT_CONFIG["model"]
    model_source = "default"
    download_network = DEFAULT_CONFIG["download_network"]
    try:
        raw_config = read_config_file(config_root)
        config = validate_config(raw_config, require_key=True)
        configured = True
        base_url = normalize_api_base_url(str(config["base_url"]))
        model = str(config["model"])
        model_source = "config" if "model" in raw_config else "default"
        download_network = config["download_network"]
    except ConfigurationError as exc:
        config_error = str(exc)
    result: Dict[str, Any] = {
        "ok": configured and sys.version_info >= (3, 9),
        "python": sys.version.split()[0],
        "python_supported": sys.version_info >= (3, 9),
        "configured": configured,
        "config_path": str(config_path.resolve()),
        "data_dir": str(data_root),
        "config_dir": str(config_root),
        "data_dir_write_checked": False,
        "base_url": base_url,
        "model": model,
        "model_source": model_source,
        "download_network": download_network,
        "default_model": DEFAULT_MODEL,
        "recommended_models": list(RECOMMENDED_MODELS),
        "model_note": (
            f"现有配置固定为 {model}。如需跟随默认 {DEFAULT_MODEL}，运行 configure --keep-key --use-default-model。"
            if model_source == "config" and model != DEFAULT_MODEL else None
        ),
        "config_error": config_error,
        "key_help": KEY_SETUP_HELP if not configured else None,
    }
    if show_mainland_help:
        result["mainland_china_help"] = [
            "本技能仅使用 Python 标准库，不需要 pip 安装依赖。",
            "优先使用宿主提供的 Python，或系统已有的 Python 3.9+。",
            "Windows/macOS 确实缺少解释器时，可使用 https://www.python.org/downloads/。",
            "Linux 可通过系统软件源安装 Python 3；不要执行来源不明的一键脚本。",
            "运行时与各宿主安装方式见技能 README.md。",
        ]
    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    failure_model: Optional[str] = None
    data_root: Optional[Path] = None
    config_root: Optional[Path] = None
    config: Dict[str, Any] = {}
    outputs: List[str] = []
    stage = "configuration"
    warnings: List[str] = []
    if args.allow_project_fallback:
        warnings.append("--allow-project-fallback 已弃用且不再改变路径；运行文件默认保存在当前会话目录。")
    if os.environ.get("TOKENTOKEN_IMAGE_HOME", "").strip() and not (
        args.config_dir is not None or os.environ.get("TOKENTOKEN_IMAGE_CONFIG_DIR", "").strip()
    ):
        warnings.append("TOKENTOKEN_IMAGE_HOME 仅作为配置目录的兼容别名；运行目录请用 --data-dir 或 TOKENTOKEN_IMAGE_DATA_DIR。")

    def emit(result: Dict[str, Any]) -> None:
        if warnings:
            result["warnings"] = warnings
        _emit(result, as_json)

    try:
        config_root = resolve_config_root(args.config_dir)
        if args.command == "configure":
            if args.data_dir is not None:
                raise ConfigurationError("configure 不再用 --data-dir 选择配置位置，请改用 --config-dir。")
            emit(configure(config_root, args))
            return 0

        data_root = resolve_data_root(args.data_dir, config_root=config_root)
        if args.command == "doctor":
            result = doctor(config_root, data_root, args.mainland_help)
            if args.download_network is not None:
                result["download_network"] = args.download_network
            emit(result)
            return 0 if result["ok"] else 2

        config = load_config(config_root, require_key=True)
        if args.download_network is not None:
            config["download_network"] = args.download_network
        parameters = _request_parameters(args, config)
        failure_model = str(parameters["model"])
        _prepare_data_root(data_root)
        stage = "request"
        if not args.quiet_progress:
            print("正在等待同步生图结果…", file=sys.stderr, flush=True)
        payload = request_images(args, config, parameters)
        stage = "result"
        items = payload.get("data")
        if not isinstance(items, list) or not items:
            raise ProtocolError("同步接口未返回非空的 data 图片数组。")
        batch_id = uuid.uuid4().hex
        deadline = time.monotonic() + config["download_budget_seconds"]
        if not args.quiet_progress:
            print("已收到生图结果，正在保存图片…", file=sys.stderr, flush=True)
        first_error: Optional[SkillError] = None
        for index, item in enumerate(items, start=1):
            try:
                data, mime = image_bytes(item, config, deadline)
                if not data:
                    raise ProtocolError("图片数据为空。")
                if len(data) > config["max_download_bytes"]:
                    raise ProtocolError("图片超过配置的大小限制。")
            except (ProtocolError, DownloadRequestFailure) as exc:
                if first_error is None:
                    first_error = exc
                continue
            stage = "storage"
            path = _write_image_bytes(data_root / "outputs", batch_id, index, data, mime, parameters["output_format"])
            outputs.append(str(path))
            stage = "result"
        if first_error is not None:
            raise first_error
        if len(outputs) < args.n:
            raise ProtocolError(f"请求 {args.n} 张图片，服务商返回 {len(outputs)} 张。")
        emit({"ok": True, "completed": True, "model": failure_model, "outputs": outputs,
              "data_dir": str(data_root), "config_path": str(config_root / "config.json")})
        return 0
    except (SkillError, OSError) as exc:
        message = _redact_secret(str(exc), str(config.get("api_key", "")))
        error_result: Dict[str, Any] = {"ok": False, "error": message, "error_stage": stage,
                                       "error_type": type(exc).__name__, "outputs": outputs}
        if config_root is not None:
            error_result["config_path"] = str(config_root / "config.json")
        if data_root is not None:
            error_result["data_dir"] = str(data_root)
        if failure_model:
            error_result["model"] = failure_model
        if isinstance(exc, DownloadRequestFailure):
            error_result["error_stage"] = "download"
        elif isinstance(exc, RequestFailure):
            if exc.retryable:
                error_result["hint"] = "请求结果未确认，请先核对服务商使用记录，避免重复扣费。"
            elif failure_model and exc.status in (400, 404, 422):
                error_result.update(_model_failure_guidance(failure_model))
        emit(error_result)
        return exc.exit_code if isinstance(exc, SkillError) else 7


if __name__ == "__main__":
    raise SystemExit(main())
