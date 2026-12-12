"""Cấu hình từ biến môi trường (.env do docker compose / systemd nạp)."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo


class ConfigError(ValueError):
    pass


def env(name: str, default: str = "") -> str:
    """Biến để trống (`VAR=`) cũng coi như chưa đặt → dùng mặc định."""
    return os.environ.get(name, "").strip() or default


def env_int(name: str, default: int) -> int:
    raw = env(name)
    return int(raw) if raw else default


def env_float(name: str, default: float) -> float:
    raw = env(name)
    return float(raw) if raw else default


def env_bool(name: str, default: bool = False) -> bool:
    raw = env(name).lower()
    return default if not raw else raw in {"1", "true", "yes", "on"}


def env_list(name: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in env(name).split(",") if x.strip())


_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


_SERVICE_NAME = re.compile(r"^[a-z][a-z0-9-]*$")


def _ip_is_private(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or (isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_NET)


def is_private_endpoint(url: str) -> bool:
    """LLM chỉ được ở máy này / mạng LAN / Tailscale — không bao giờ lên cloud (quyết định của chủ dự án)."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    try:
        return _ip_is_private(ipaddress.ip_address(host))
    except ValueError:
        pass
    if host in {"localhost", "host.docker.internal"} or host.endswith(".ts.net") or host.endswith(".local"):
        return True
    # tên dịch vụ docker compose (vd "ollama"): một nhãn DNS bắt đầu bằng chữ — loại IP viết dạng số nguyên/hex
    return bool(_SERVICE_NAME.match(host))


@dataclass(frozen=True)
class Settings:
    # lưu trữ
    db_path: Path
    db_key: str
    config_file: Path
    # bảo mật / mạng
    internal_token: str          # connector -> core
    mcp_read_token: str          # central-brain -> /mcp (chỉ tool đọc)
    names_token: str             # alias-guard -> /internal/alias-names (NG-xxxxx → tên, chỉ để hiện cho chủ); trống = tắt
    aliases_read_token: str      # ví, health -> GET /internal/aliases (CHỈ đọc bảng bí danh chung); trống = tắt
    phone_mail_token: str        # Phím tắt iPhone -> /internal/phone-mail (chỉ gửi thư lên); trống = tắt
    web_user: str
    web_password: str
    web_session_days: int        # cookie đăng nhập web/PWA sống bao nhiêu ngày (gia hạn trượt mỗi lần dùng)
    http_host: str
    http_port: int
    allowed_hosts: tuple[str, ...]
    tz: ZoneInfo
    # pipeline
    default_debounce_s: int
    urgent_quiet_s: int
    max_batch: int
    email_batch: int             # email độc lập, dài: gọi LLM ít thư một lần để model cục bộ không đọc sót
    email_context: int
    max_wait_s: int
    context_messages: int
    sweep_interval_s: float
    min_confidence: float
    raw_ttl_days: int
    prompt_open_tasks: int
    open_task_window_days: int
    max_attempts: int
    max_per_minute: int
    dedup_threshold: float
    email_dedup_threshold: float  # email cùng người gửi: tiêu đề LLM đặt mỗi lần một kiểu → ngưỡng thấp hơn
    email_repeat_days: int        # mail nhắc lại việc đã xong/bỏ trong ngần này ngày → không tạo việc mới
    shadow_mode: bool
    ignore_chat_ids: tuple[str, ...]
    # ẩn danh trước khi ra MCP (pseudonym.py)
    alias_key: str               # HMAC cho bí danh tự sinh (NG-xxxxx) — giữ cố định, đổi là đổi hết bí danh
    aliases_file: Path           # bảng bí danh cũ (YAML): chỉ đọc MỘT lần để chép vào bảng chung trong DB
    pii_prefetch_days: int       # dò trước tin của N ngày gần nhất để MCP ít gặp "chưa ẩn danh xong"
    # LLM (chỉ máy riêng)
    llm_base_url: str
    llm_model: str
    llm_api: str                 # "ollama" | "openai" (llama.cpp server, vLLM, LM Studio…)
    llm_api_key: str
    llm_timeout_s: float
    llm_num_ctx: int
    # Radar Bot
    bot_token: str
    bot_owner_id: str
    quiet_hours: tuple[int, int] | None
    heartbeat_stale_s: int
    # Nhận việc → lời nhắc iPhone qua dịch vụ phone của central-brain (cùng máy). Trống = tắt.
    iphone_remind_url: str = ""
    iphone_remind_token: str = ""
    # Chế độ duyệt việc mới (approval.py) — chỉ là MẶC ĐỊNH: lưu ở trang web /settings/approval thì trang web thắng.
    approval_mode: str = "ask"           # ask | auto_high | auto
    approval_min_confidence: float = 0.85
    approval_handoff: bool = True        # việc tự nhận → giao central-brain chuẩn bị (nháp, ghi chú, nhắc)
    handoff_token: str = ""              # central-brain -> POST /internal/handoff/{id} (báo tiến độ); trống = tắt
    prompt_tune_token: str = ""          # central-brain đọc gói lỗi ẩn danh / gửi prompt đề xuất (prompt_tune.py); trống = tắt
    # Dữ liệu cần lưu (store_data.py): MẶC ĐỊNH tắt; bật / tắt ở trang /store thì trang web thắng.
    store_data_enabled: bool = False
    store_token: str = ""                # central-brain gửi danh mục luồng ghi + báo trạng thái mục; trống = tắt
    # Bộ phân loại chạy thử song song (classifier.py): tên model GLiClass hoặc thư mục model. Trống = tắt.
    classifier_model: str = ""
    classifier_device: str = "cpu"

    @classmethod
    def from_env(cls) -> Settings:
        quiet = env("QUIET_HOURS", "22-7")
        quiet_hours: tuple[int, int] | None = None
        if quiet.lower() != "off":
            match = re.fullmatch(r"(\d{1,2})-(\d{1,2})", quiet)
            if not match or not all(0 <= int(x) <= 23 for x in match.groups()):
                raise ConfigError("QUIET_HOURS phải dạng 'giờ_bắt_đầu-giờ_kết_thúc' (0-23), vd 22-7, hoặc 'off'")
            quiet_hours = (int(match[1]), int(match[2]))
        settings = cls(
            db_path=Path(env("DB_PATH", "data/comm_radar.db")),
            db_key=env("DB_KEY"),
            config_file=Path(env("RADAR_CONFIG", "config/radar.yaml")),
            internal_token=env("INTERNAL_TOKEN"),
            mcp_read_token=env("MCP_READ_TOKEN"),
            names_token=env("NAMES_TOKEN"),
            aliases_read_token=env("ALIASES_READ_TOKEN"),
            phone_mail_token=env("PHONE_MAIL_TOKEN"),
            web_user=env("WEB_USER", "admin"),
            web_password=env("WEB_PASSWORD"),
            web_session_days=env_int("WEB_SESSION_DAYS", 30),
            http_host=env("HTTP_HOST", "127.0.0.1"),
            http_port=env_int("HTTP_PORT", 8710),
            allowed_hosts=env_list("ALLOWED_HOSTS") or ("127.0.0.1:*", "localhost:*"),
            tz=ZoneInfo(env("TZ_NAME", "Asia/Ho_Chi_Minh")),
            default_debounce_s=env_int("DEBOUNCE_SECONDS", 120),
            urgent_quiet_s=env_int("URGENT_QUIET_SECONDS", 10),
            max_batch=env_int("MAX_BATCH_MESSAGES", 15),
            email_batch=max(1, env_int("EMAIL_BATCH_MESSAGES", 2)),
            email_context=max(0, env_int("EMAIL_CONTEXT_MESSAGES", 0)),
            max_wait_s=env_int("MAX_WAIT_SECONDS", 300),
            context_messages=env_int("CONTEXT_MESSAGES", 8),
            sweep_interval_s=env_float("SWEEP_INTERVAL_SECONDS", 15),
            min_confidence=env_float("MIN_CONFIDENCE", 0.4),
            raw_ttl_days=env_int("RAW_TTL_DAYS", 45),
            prompt_open_tasks=env_int("PROMPT_OPEN_TASKS", 10),
            open_task_window_days=env_int("OPEN_TASK_WINDOW_DAYS", 14),
            max_attempts=env_int("MAX_ATTEMPTS", 3),
            max_per_minute=env_int("MAX_PER_MINUTE", 30),
            dedup_threshold=env_float("DEDUP_THRESHOLD", 0.6),
            email_dedup_threshold=env_float("EMAIL_DEDUP_THRESHOLD", 0.45),
            email_repeat_days=max(0, env_int("EMAIL_REPEAT_DAYS", 7)),
            shadow_mode=env_bool("SHADOW_MODE"),
            ignore_chat_ids=env_list("IGNORE_CHAT_IDS"),
            alias_key=env("ALIAS_KEY"),
            aliases_file=Path(env("ALIASES_FILE", "config/aliases.yaml")),
            pii_prefetch_days=env_int("PII_PREFETCH_DAYS", 3),
            llm_base_url=env("LLM_BASE_URL", "http://127.0.0.1:11434").rstrip("/"),
            llm_model=env("LLM_MODEL", "qwen3:14b"),
            llm_api=env("LLM_API", "ollama").lower(),
            llm_api_key=env("LLM_API_KEY"),
            llm_timeout_s=env_float("LLM_TIMEOUT_SECONDS", 180),
            llm_num_ctx=env_int("LLM_NUM_CTX", 8192),
            bot_token=env("RADAR_BOT_TOKEN"),
            bot_owner_id=env("RADAR_BOT_OWNER_ID"),
            quiet_hours=quiet_hours,
            heartbeat_stale_s=env_int("HEARTBEAT_STALE_SECONDS", 180),
            iphone_remind_url=env("IPHONE_REMIND_URL"),
            iphone_remind_token=env("IPHONE_REMIND_TOKEN"),
            approval_mode=env("APPROVAL_MODE", "ask").lower(),
            approval_min_confidence=env_float("AUTO_ACCEPT_MIN_CONFIDENCE", 0.85),
            approval_handoff=env_bool("AUTO_HANDOFF", True),
            handoff_token=env("HANDOFF_TOKEN"),
            prompt_tune_token=env("PROMPT_TUNE_TOKEN"),
            store_data_enabled=env_bool("STORE_DATA_ENABLED", False),
            store_token=env("STORE_TOKEN"),
            classifier_model=env("CLASSIFIER_MODEL"),
            classifier_device=env("CLASSIFIER_DEVICE", "cpu"),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.llm_api not in {"ollama", "openai"}:
            raise ConfigError("LLM_API phải là 'ollama' hoặc 'openai'")
        if not is_private_endpoint(self.llm_base_url):
            raise ConfigError(
                f"LLM_BASE_URL={self.llm_base_url} không phải máy riêng/LAN/Tailscale — comm-radar không gửi tin nhắn lên cloud."
            )
        if self.iphone_remind_url:
            parsed = urlparse(self.iphone_remind_url)
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
                raise ConfigError("IPHONE_REMIND_URL chỉ được là http://127.0.0.1:… (dịch vụ phone central-brain cùng máy)")
            if len(self.iphone_remind_token) < 32:
                raise ConfigError("Có IPHONE_REMIND_URL thì IPHONE_REMIND_TOKEN phải ≥ 32 ký tự "
                                  "(= COMM_RADAR_REMIND_TOKEN của central-brain)")
        if self.approval_mode not in {"ask", "auto_high", "auto"}:
            raise ConfigError("APPROVAL_MODE phải là ask (luôn hỏi), auto_high (tự nhận khi độ tin cậy cao) hoặc auto")
        if not 0 <= self.approval_min_confidence <= 1:
            raise ConfigError("AUTO_ACCEPT_MIN_CONFIDENCE phải trong khoảng 0–1")
        if self.bot_token and not self.bot_owner_id.isdigit():
            raise ConfigError("Có RADAR_BOT_TOKEN thì phải có RADAR_BOT_OWNER_ID = user id Telegram (số) của bạn")


EMAIL_PLATFORMS = frozenset({"gmail", "work_mail"})


def batch_limit(settings: Settings, platform: str) -> int:
    """Số tin tối đa mỗi lần gọi LLM: email gọn hơn chat (mỗi thư một việc riêng, nội dung dài)."""
    return settings.email_batch if platform in EMAIL_PLATFORMS else settings.max_batch


def context_limit(settings: Settings, platform: str) -> int:
    return settings.email_context if platform in EMAIL_PLATFORMS else settings.context_messages
