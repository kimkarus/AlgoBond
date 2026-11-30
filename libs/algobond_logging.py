"""Project log files shared by the command-line tools and the local UI."""
import configparser
import errno
import io
import json
import logging
import os
import stat
import sys
import threading
import time
import traceback
from codecs import BOM_UTF8
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from .algobond_ini import IniPatchError, accounts_directory, decode_account_ini, generate_account_login, patch_ini


if os.name == "nt":
    import msvcrt
else:
    import fcntl


LOG_FILES = {"errors": "errors.log", "debug": "debug.log", "transactions": "transactions.log"}
DEFAULT_LOG_RETENTION_DAYS = 2
_LOG_FLAGS = ("enable_logs_errors", "enable_logs_debugs", "enable_logs_transactions")
TRANSACTIONS = "algobond.transactions"
logger = logging.getLogger(__name__)
active_options = ContextVar("algobond_log_options", default=None)


@dataclass(frozen=True)
class LogOptions:
    enable_logs_errors: bool = True
    enable_logs_debugs: bool = False
    enable_logs_transactions: bool = False
    logs_retention_days: int = DEFAULT_LOG_RETENTION_DAYS

    @classmethod
    def from_ini(cls, config):
        defaults = cls()
        values = {}
        for key in _LOG_FLAGS:
            default = getattr(defaults, key)
            try:
                value = config.get("settings", key, fallback=None)
            except configparser.Error:
                logger.warning("Не удалось прочитать параметр %s. Используется значение по умолчанию.", key)
                continue
            if value is None:
                continue
            value = value.strip().lower()
            if value in {"true", "yes", "1", "t", "y"}:
                values[key] = True
            elif value in {"false", "no", "0", "f", "n"}:
                values[key] = False
            else:
                logger.warning("Недопустимое значение параметра %s. Используется %s.", key, default)
        try:
            days = _read_retention_days(config)
            if days is not None:
                values["logs_retention_days"] = days
        except (configparser.Error, ValueError):
            logger.warning("Недопустимое значение logs_retention_days. Используется срок по умолчанию.")
        return cls(**values)

    @classmethod
    def for_profiles(cls, profiles):
        defaults = cls()
        if not profiles:
            return defaults
        flags = {
            key: any(getattr(profile, key, getattr(defaults, key)) for profile in profiles)
            for key in _LOG_FLAGS
        }
        days = min(getattr(profile, "logs_retention_days", DEFAULT_LOG_RETENTION_DAYS) for profile in profiles)
        return cls(**flags, logs_retention_days=days)


def _read_retention_days(config):
    days = config.getint("settings", "logs_retention_days", fallback=None)
    if days is not None and days < 1:
        raise ValueError("logs_retention_days must be positive")
    return days


def _project_retention_days(project, default):
    # Dashboard and jobs that load different profiles still write to the same files.
    accounts = project / "data" / "configs" / "accounts"
    days = []
    for family in ("monitoring", "trading"):
        for path in (accounts / family).glob("*"):
            if path.suffix.lower() != ".ini" or not path.is_file():
                continue
            config = configparser.ConfigParser(interpolation=None)
            try:
                text, _ = decode_account_ini(path.read_bytes())
                config.read_file(io.StringIO(text, newline=None), source=str(path))
                if config.has_section("client"):
                    value = _read_retention_days(config)
                    if value is not None:
                        days.append(value)
            except (OSError, UnicodeError, configparser.Error, ValueError):
                continue
    return min(days, default=default)


@contextmanager
def profile_logging(profile):
    token = active_options.set(profile)
    try:
        yield
    finally:
        active_options.reset(token)


@contextmanager
def log_lock(path):
    with path.open("a+b") as lock:
        lock.seek(0)
        deadline = time.monotonic() + 2
        while True:
            try:
                if os.name == "nt":
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield lock
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class ProjectLogHandler(logging.Handler):
    def __init__(self, project, options):
        super().__init__()
        project = Path(project).resolve()
        self.folder = project / "logs"
        self.options = options
        days = getattr(options, "logs_retention_days", DEFAULT_LOG_RETENTION_DAYS)
        self.retention_seconds = _project_retention_days(project, days) * 86400
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(process)d] %(name)s: %(message)s"))
        self.console = logging.StreamHandler()
        self.console.setFormatter(self.formatter)

    def emit(self, record):
        options = active_options.get()
        if options is None:
            options = self.options
        debug = getattr(options, "enable_logs_debugs", False)
        if record.name == TRANSACTIONS:
            if getattr(options, "enable_logs_transactions", False):
                self.append("transactions", record, debug)
            return
        if debug:
            self.console.handle(record)
        if getattr(options, "enable_logs_errors", True) and record.levelno >= logging.WARNING:
            self.append("errors", record, debug)
        if debug:
            self.append("debug", record, debug)

    def append(self, kind, record, debug):
        try:
            self.folder.mkdir(exist_ok=True, parents=True)
            line = self.format(record).encode("utf-8", errors="backslashreplace") + b"\n"
            path = self.folder / LOG_FILES[kind]
            with log_lock(self.folder / ".rotation.lock") as period:
                self._reset_expired_logs(period)
                with path.open("ab", buffering=0) as stream:
                    stream.write(line)
        except (OSError, ValueError):
            if debug:
                notice = logging.LogRecord(__name__, logging.WARNING, "", 0,
                                           "Не удалось записать logs/%s.", (LOG_FILES[kind],), None)
                self.console.handle(notice)

    def _reset_expired_logs(self, period):
        now = int(time.time())
        period.seek(0)
        try:
            started = int(period.read(32))
        except ValueError:
            started = self._first_existing_entry(now)
        else:
            if 0 <= now - started < self.retention_seconds:
                return

        if now - started >= self.retention_seconds:
            if self.folder.resolve() != self.folder:
                raise PermissionError("Log directory points outside its configured location")
            for filename in LOG_FILES.values():
                path = self.folder / filename
                if path.is_symlink():
                    path.unlink(missing_ok=True)
                    continue
                try:
                    with path.open("r+b") as stream:
                        stream.truncate(0)
                except FileNotFoundError:
                    continue
            started = now

        period.seek(0)
        period.truncate(0)
        period.write(str(min(started, now)).encode("ascii"))
        period.flush()

    def _first_existing_entry(self, default):
        dates = []
        for filename in LOG_FILES.values():
            try:
                with (self.folder / filename).open("rb") as stream:
                    timestamp = stream.read(19).decode("ascii")
                dates.append(int(time.mktime(time.strptime(timestamp, "%Y-%m-%d %H:%M:%S"))))
            except (OSError, ValueError, OverflowError):
                continue
        return min(dates, default=default)


def configure_logging(project, options=None, *, startup=False):
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if isinstance(handler, ProjectLogHandler):
            root.removeHandler(handler)
            handler.close()
    root.addHandler(ProjectLogHandler(project, options if options is not None else LogOptions()))
    root.setLevel(logging.DEBUG)
    if startup:
        sys.excepthook = log_uncaught
        threading.excepthook = log_thread_exception


def log_failure(target, operation, error, *, detail=None, level=logging.WARNING):
    frames = traceback.extract_tb(error.__traceback__)
    location = " → ".join(f"{Path(frame.filename).name}:{frame.lineno} ({frame.name})" for frame in frames)
    message = detail if detail is not None else type(error).__name__
    target.log(level, "%s: %s%s", operation, message, f" [{location}]" if location else "")


def log_uncaught(error_type, error, tb):
    if not issubclass(error_type, Exception):
        sys.__excepthook__(error_type, error, tb)
        return
    log_failure(logger, "Необработанная ошибка программы", error, level=logging.ERROR)


def log_thread_exception(args):
    if issubclass(args.exc_type, Exception):
        log_uncaught(args.exc_type, args.exc_value, args.exc_traceback)
    else:
        threading.__excepthook__(args)


def account_config_lock(path):
    folder = accounts_directory(path)
    folder.mkdir(parents=True, exist_ok=True)
    return log_lock(folder / ".account-login.lock")


def _save_account_ini(path, original, data):
    target = path.resolve(strict=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".algobond-ini-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            temporary.chmod(stat.S_IMODE(target.stat().st_mode))
        if target != path.resolve(strict=True) or target.read_bytes() != original:
            raise OSError("Профиль изменился во время сохранения.")
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _parse_account_ini(path, raw):
    text, source_encoding = decode_account_ini(raw)
    config = configparser.ConfigParser()
    config.read_file(io.StringIO(text, newline=None), source=str(path))
    return config, text, source_encoding


def _needs_account_login(config):
    return not config.get("client", "login", raw=True, fallback="").strip()


def _update_account_ini(path, raw, config, text, source_encoding):
    with account_config_lock(path):
        latest = path.read_bytes()
        if latest != raw:
            config, text, source_encoding = _parse_account_ini(path, latest)
        if not config.has_section("client"):
            return None
        needs_login = _needs_account_login(config)
        if not needs_login and source_encoding is None:
            return config
        try:
            if needs_login:
                login = generate_account_login(path)
                text = patch_ini(text, {"client.login": login})
            encoding = "utf-8-sig" if latest.startswith(BOM_UTF8) else "utf-8"
            data = text.encode(encoding)
            if needs_login:
                updated_config, _, _ = _parse_account_ini(path, data)
                if updated_config.get("client", "login", raw=True, fallback="") != login:
                    raise IniPatchError("Не удалось записать client.login.")
            _save_account_ini(path, latest, data)
        except (IniPatchError, OSError) as error:
            log_failure(logger, "Не удалось обновить файл конфигурации " + path.name, error)
            return None if needs_login else config

        if needs_login:
            config = updated_config
            logger.info("Заполнен client.login в файле конфигурации %s", path.name)
        if source_encoding is not None:
            logger.info("Файл конфигурации %s преобразован из %s в UTF-8", path.name, source_encoding)
        return config


def read_account_config(path):
    path = Path(path)
    if path.suffix.lower() != ".ini" or not path.is_file():
        return None
    try:
        raw = path.read_bytes()
        config, text, source_encoding = _parse_account_ini(path, raw)
        if not config.has_section("client"):
            return None
        if source_encoding is not None or _needs_account_login(config):
            try:
                return _update_account_ini(path, raw, config, text, source_encoding)
            except OSError as error:
                log_failure(logger, "Не удалось обновить файл конфигурации " + path.name, error)
                return None if _needs_account_login(config) else config
        return config
    except (OSError, UnicodeError, configparser.Error) as error:
        log_failure(logger, "Пропущен файл конфигурации " + path.name, error)
        return None


def log_transaction(profile, order_type, event, **fields):
    order_logger = logging.getLogger(TRANSACTIONS)
    if not getattr(profile, "enable_logs_transactions", False) or not order_logger.isEnabledFor(logging.INFO):
        return
    record = dict(
        broker=getattr(profile, "broker_name", ""),
        login=getattr(profile, "login", ""),
        type=order_type,
        event=event,
        **fields,
    )
    with profile_logging(profile):
        order_logger.info("%s", json.dumps(record, ensure_ascii=False, default=str))


def read_log_tail(project, kind, max_bytes=256 * 1024):
    folder = Path(project).resolve() / "logs"
    path = folder / LOG_FILES[kind]
    if folder.is_symlink() or path.is_symlink() or path.resolve() != path:
        raise PermissionError("Log path points outside its configured location")
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise PermissionError("Log path is not a regular file")
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            start = max(0, size - max_bytes)
            stream.seek(start)
            data = stream.read(size - start)
    except FileNotFoundError:
        return {"exists": False, "text": "", "truncated": False}
    if start and b"\n" in data:
        data = data.split(b"\n", 1)[1]
    return {"exists": True, "text": data.decode("utf-8", errors="replace"), "truncated": bool(start)}
