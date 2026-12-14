#!/usr/bin/env python3
"""AlgoBond home, portfolio monitor, config editor and autostart manager."""
from __future__ import annotations

import argparse
from base64 import b64encode
from ipaddress import ip_address
import json
import logging
import os
import re
import secrets
import socket
import sys
import webbrowser
from html import escape
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit, parse_qs

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import start_config_editor as editor
from libs.algobond_logging import LOG_FILES, configure_logging, log_failure, read_log_tail
from algobond_monitor import MonitorService
from algobond_monitor_tls import LetsEncryptCertificate, load_tls
from algobond_autostart import JobManager, JobError, host_os, INTERVALS


REMOTE_MONITOR_PAGES = ("/monitor", "/notifications", "/logs")
WORKSPACE_LINKS = (
    ("/", "navHome", "Главная", '<path d="m3 11 9-8 9 8v10h-6v-7H9v7H3Z"/>'),
    ("/monitor", "navMonitor", "Мониторинг", '<path d="M3 4v16h18M7 15l4-5 4 3 6-8"/>'),
    ("/autostart", "navAutostart", "Автозапуски", '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
    ("/editor", "navEditor", "Конфигурации", '<path d="M5 3h9l5 5v13H5ZM14 3v6h5M8 13h8M8 17h6"/>'),
    ("/notifications", "navNotifications", "Уведомления", '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9M10 21h4"/>'),
    ("/logs", "navLogs", "Логи", '<path d="M5 3h14v18H5ZM8 8h8M8 12h8M8 16h5"/>'),
    ("/about", "navAbout", "О программе", '<circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10v2"/>'),
)


def render_workspace_page(page, route, nonce, *, monitor_only=False):
    menu_class = "workspace-nav" if route == "/editor" else "nav"
    links = []
    for href, link_id, label, icon in WORKSPACE_LINKS:
        if monitor_only and href not in REMOTE_MONITOR_PAGES:
            continue
        selected = ' class="active" aria-current="page"' if href == route else ""
        links.append(
            f'<a href="{href}" id="{link_id}"{selected}>'
            f'<svg viewBox="0 0 24 24" aria-hidden="true">{icon}</svg>{label}</a>'
        )
    menu = f'<nav class="{menu_class}" aria-label="Основная навигация">{"".join(links)}</nav>'
    if monitor_only:
        page = page.replace("<body>", '<body data-remote-monitor>', 1)
    return page.replace("__NONCE__", nonce).replace("<!-- WORKSPACE_NAV -->", menu, 1)


def render_about_guide(source):
    from markdown_it import MarkdownIt

    # The web interface already provides a title and logo.
    _, heading, sections = source.partition("\n## ")
    markdown = MarkdownIt("commonmark", {"html": False}).enable("table")
    html = markdown.render(heading + sections if heading else source)
    # Restore the README's named anchors without allowing other raw HTML.
    return re.sub(r'<p>&lt;a id=&quot;([a-z][a-z0-9-]*)&quot;&gt;&lt;/a&gt;</p>',
                  r'<a id="\1"></a>', html)


def load_about_guide(directory):
    ready_guide = directory / "about_guide.html"
    if ready_guide.is_file():
        return ready_guide.read_text(encoding="utf-8")

    source = (directory / "README_GITHUB.md").read_text(encoding="utf-8")
    try:
        return render_about_guide(source)
    except ModuleNotFoundError as error:
        if error.name not in {"markdown_it", "mdurl"}:
            raise
        return f'<pre class="about-guide-source">{escape(source)}</pre>'


class DashboardHandler(editor.EditorHandler):
    server_version = "AlgoBondWorkspace/1.0"
    monitor_only = False

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == '/autostart' or route.startswith('/api/autostart/'):
            return self.autostart_get()
        if route not in ("/", "/monitor", "/notifications", "/logs", "/about", "/editor", "/api/profiles", "/api/logs", "/api/trading/control"):
            return super().do_GET()
        try:
            self.trusted(api=route.startswith("/api/"))
            if route in ("/", "/monitor", "/notifications", "/logs", "/about"):
                page = (HERE / "dashboard.html").read_text(encoding="utf-8")
                page = render_workspace_page(page, route, self.server.nonce, monitor_only=self.monitor_only)
                if route == "/about":
                    page = page.replace("<!-- ABOUT_GUIDE -->", load_about_guide(HERE), 1)
                self.respond(page, kind="text/html; charset=utf-8")
            elif route == "/api/trading/control":
                profiles = self.server.store.files("trading", trading_controls=True)
                self.respond(dict(paused=self.server.autostart.trading_paused(),
                                  profiles=[profile for profile in profiles
                                            if not profile["error"] and (profile["active"] or profile["close_all"])]))
            elif route == "/api/logs":
                kind = parse_qs(urlsplit(self.path).query).get("kind", [""])[0]
                if kind not in LOG_FILES:
                    raise editor.EditorError("Неизвестный вид лога.")
                self.respond({"path": "logs/" + LOG_FILES[kind], **read_log_tail(self.server.store.project, kind)})
            elif route == "/editor":
                page = render_workspace_page(editor.HTML, route, self.server.nonce)
                self.respond(page, kind="text/html; charset=utf-8")
            else:
                profiles = []
                for mode in editor.MODES:
                    for row in self.server.store.files(mode):
                        item = dict(row, mode=mode, database_type="", has_database=False)
                        try:
                            _, text = self.server.store.read(mode, row["name"])
                            config = editor.parse_ini(text)
                            item["has_database"] = config.has_section("database")
                            if item["has_database"]:
                                item["database_type"] = config.get("database", "type", fallback="clickhouse")
                        except editor.EditorError:
                            item["error"] = True
                        profiles.append(item)
                self.respond(dict(profiles=profiles))
        except (editor.EditorError, JobError) as exc:
            self.respond(dict(error=str(exc)), exc.status)
        except OSError as error:
            log_failure(logging.getLogger(__name__), "Не удалось прочитать файлы приложения", error)
            self.respond(dict(error="Не удалось прочитать файлы приложения."), 500)

    def do_POST(self):
        if self.path.startswith('/api/autostart/'):
            return self.autostart_post()
        if self.path not in ("/api/monitor", "/api/trading/control"):
            return super().do_POST()
        try:
            self.trusted(api=True)
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                raise editor.EditorError("Ожидается JSON.", 415)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192:
                    raise ValueError
            except ValueError:
                raise editor.EditorError("Некорректный размер запроса.", 413) from None
            self.connection.settimeout(10)
            try:
                payload = json.loads(self.rfile.read(size))
            except (ValueError, UnicodeDecodeError):
                raise editor.EditorError("Некорректный JSON.") from None
            if self.path == "/api/trading/control":
                self.respond(self.trading_control(payload))
            else:
                self.respond(self.server.monitor.run(payload))
        except (editor.EditorError, JobError) as exc:
            self.respond(dict(error=str(exc)), exc.status)
        except OSError as error:
            if self.path == "/api/trading/control":
                log_failure(logging.getLogger(__name__), "Не удалось сохранить управление торговлей", error)
                self.respond(dict(error="Не удалось сохранить изменение. Проверьте доступ к папке проекта."), 500)
            else:
                self.respond(dict(error="Не удалось запустить процесс чтения базы."), 500)

    def trading_control(self, payload):
        if not isinstance(payload, dict) or payload.get("confirmed") is not True:
            raise editor.EditorError("Подтвердите действие в диалоге управления торговлей.")
        action = payload.get("action")
        manager, store = self.server.autostart, self.server.store
        if action == "pause":
            manager.set_trading_paused(True)
            return dict(paused=True)
        if action == "resume":
            cleared = manager.restore_trading(store.clear_close_all)
            return dict(paused=False, cleared_close_all=cleared)
        if action == "close_all":
            with manager.trading_pause_lock():
                return store.set_close_all(payload.get("name"), payload.get("version"), True)
        raise editor.EditorError("Неизвестное действие управления торговлей.")

    def autostart_get(self):
        try:
            route=urlsplit(self.path).path;self.trusted(api=route.startswith('/api/'))
            manager=self.server.autostart
            if route=='/autostart':
                page = (HERE / "autostart.html").read_text(encoding="utf-8")
                self.respond(render_workspace_page(page, route, self.server.nonce), kind="text/html; charset=utf-8")
            elif route=='/api/autostart/boot':
                profiles=[]
                for mode in editor.MODES:
                    profiles.extend(dict(row,mode=mode) for row in self.server.store.files(mode))
                system = host_os()
                local_python = manager.default_python(manager.project, system)
                self.respond(dict(actions=manager.actions(),executables=manager.executables(),profiles=profiles,host_os=system,project=str(manager.project),intervals=INTERVALS,
                                  defaults=dict(local_python=local_python,
                                                windows_python=local_python if system == 'windows' else str(manager.project/'.venv/Scripts/python.exe'),
                                                linux_project='/opt/algobond'),
                                  notes=['Windows: текущий пользователь, Interactive/Limited; требуется вход пользователя в систему.', 'Linux: crontab текущего пользователя; cron должен быть установлен.', 'Пакет ZIP содержит install, run, enable, disable, remove и status для выбранной ОС.']))
            elif route=='/api/autostart/jobs':
                self.respond(dict(jobs=manager.list(), trading_paused=manager.trading_paused()))
            elif route=='/api/autostart/package':
                identity=parse_qs(urlsplit(self.path).query).get('id',[''])[0]
                self.respond(manager.package(identity),kind='application/zip')
            elif route=='/api/autostart/log':
                query = parse_qs(urlsplit(self.path).query)
                self.respond(manager.log_tail(query.get('id', [''])[0], query.get('log', [None])[0]))
            else:raise JobError('Не найдено.',404)
        except (JobError,editor.EditorError) as error:self.respond(dict(error=str(error)),error.status)
        except OSError:self.respond(dict(error='Нет доступа к файлам автозапусков.'),500)

    def autostart_post(self):
        try:
            self.trusted(api=True)
            if self.headers.get('Content-Type','').split(';')[0]!='application/json':raise JobError('Ожидается JSON.',415)
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=16384:raise ValueError
                self.connection.settimeout(10);payload=json.loads(self.rfile.read(size))
            except (ValueError,UnicodeError):raise JobError('Некорректный JSON или размер запроса.') from None
            if not isinstance(payload,dict):raise JobError('Ожидается объект запроса.')
            manager=self.server.autostart;route=urlsplit(self.path).path
            if route=='/api/autostart/preview':result=manager.preview(payload.get('job'))
            elif route=='/api/autostart/save':result=manager.save(payload.get('job'),payload.get('revision'))
            elif route=='/api/autostart/run':result=manager.start_manual(payload.get('id'),payload.get('revision'))
            elif route=='/api/autostart/control':result=manager.control(payload.get('id'),payload.get('operation'),payload.get('revision'))
            elif route=='/api/autostart/archive':result=manager.archive_removed(payload.get('id'),payload.get('confirmed_remote') is True)
            else:raise JobError('Не найдено.',404)
            self.respond(result)
        except (JobError,editor.EditorError) as error:self.respond(dict(error=str(error),export_available=True),error.status)
        except OSError:self.respond(dict(error='Нет доступа к файлам или процессу. Скачайте пакет управления.',export_available=True),500)


class RemoteMonitorHandler(DashboardHandler):
    monitor_only = True
    timeout = 10

    def trusted(self, api=False):
        if self.headers.get("Host", "").lower() != self.server.monitor_host:
            raise editor.EditorError("Неподходящий адрес запроса.", 403)
        origin = self.headers.get("Origin")
        if (origin and origin != self.server.origin) or self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise editor.EditorError("Запрос с другого сайта запрещен.", 403)
        scheme, _, credentials = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic" or not secrets.compare_digest(
                credentials.encode("latin-1"), self.server.monitor_credentials):
            raise editor.EditorError("Войдите для просмотра портфеля.", 401)

    def respond(self, data, status=200, kind="application/json; charset=utf-8", *, headers=()):
        if status == 401:
            headers = (*headers, ("WWW-Authenticate", 'Basic realm="AlgoBond Monitor", charset="UTF-8"'))
        super().respond(data, status, kind, support_chat=False, headers=headers)

    def do_GET(self):
        route = self.path.partition("?")[0]
        if route == "/":
            return self.respond(b"", 302, headers=(("Location", "/monitor"),))
        if route in (*REMOTE_MONITOR_PAGES, "/api/profiles", "/api/logs", "/logo.png", "/favicon.ico"):
            return super().do_GET()
        self.respond(dict(error="Не найдено."), 404)

    def do_POST(self):
        if self.path == "/api/monitor":
            return super().do_POST()
        self.respond(dict(error="Не найдено."), 404)


class DashboardServer(editor.EditorServer):
    def __init__(self, address, store, *, monitor_origin=None, monitor_password=None, tls=None):
        if monitor_origin is not None and not monitor_password:
            raise ValueError("Для удалённого мониторинга требуется пароль.")
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, store)
        self.monitor = MonitorService(store)
        self.tls = tls
        if monitor_origin is None:
            self.RequestHandlerClass = DashboardHandler
            self.autostart = JobManager(store.project)
        else:
            self.origin = monitor_origin
            self.monitor_host = urlsplit(monitor_origin).netloc
            self.monitor_credentials = b64encode(f"monitor:{monitor_password}".encode("utf-8"))
            self.RequestHandlerClass = RemoteMonitorHandler

    def process_request_thread(self, request, client_address):
        tls = self.tls
        if tls is not None:
            request.settimeout(RemoteMonitorHandler.timeout)
            try:
                request = tls.wrap_socket(request, server_side=True)
            except OSError:
                self.shutdown_request(request)
                return
        super().process_request_thread(request, client_address)

    def renew_tls(self, certificate, stop):
        while not stop.wait(12 * 60 * 60):
            try:
                self.tls = certificate.load()
            except (OSError, RuntimeError) as error:
                log_failure(logging.getLogger(__name__), "Не удалось обновить сертификат Let’s Encrypt",
                            error, detail=str(error), level=logging.ERROR)


def monitor_origin(value, *, allow_http=False):
    parsed = urlsplit(value)
    host = parsed.hostname
    schemes = ("http", "https") if allow_http else ("https",)
    if (parsed.scheme not in schemes or not host or parsed.username is not None
            or not re.fullmatch(r"[a-z0-9.:-]+", host)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.port == 0):
        raise ValueError("Укажите адрес монитора без пути и параметров.")
    if parsed.scheme == "http" or ":" in host:
        host = str(ip_address(host))
    authority = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    if parsed.port not in (None, default_port):
        authority += f":{parsed.port}"
    return f"{parsed.scheme}://{authority}"


def monitor_password(project):
    name = "ALGOBOND_MONITOR_PASSWORD"
    password = os.environ.get(name, "")
    try:
        lines = (project / ".env").read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return password
    for line in lines:
        key, separator, value = line.strip().removeprefix("export ").partition("=")
        if not separator or key.strip() != name:
            continue
        value = value.strip()
        if value.startswith(("'", '"')):
            quoted = re.fullmatch(r"""(['"])(.*?)\1(?:\s+#.*)?""", value)
            if quoted is None:
                raise ValueError("Некорректные кавычки в ALGOBOND_MONITOR_PASSWORD в файле .env.")
            password = quoted[2]
        else:
            password = re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].rstrip()
    return password


def main(argv=None, initial_view="home"):
    parser = argparse.ArgumentParser(description="AlgoBond: портфель, конфигурации, автозапуски, логи и руководство")
    parser.add_argument("--project", type=Path, default=HERE)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--view", choices=("home", "monitor", "autostart", "notifications", "logs", "about"), default=initial_view,
                        help="Начальный раздел веб-интерфейса")
    parser.add_argument("--remote-url", default=os.environ.get("ALGOBOND_MONITOR_URL"),
                        help="Внешний адрес для удалённого мониторинга")
    parser.add_argument("--tls-cert", type=Path, help="Сертификат PEM для прямого HTTPS-подключения")
    parser.add_argument("--tls-key", type=Path, help="Закрытый ключ PEM для прямого HTTPS-подключения")
    remote_mode = parser.add_mutually_exclusive_group()
    remote_mode.add_argument("--allow-http", action="store_true",
                             help="Разрешить прямой HTTP-доступ по IP с паролем")
    remote_mode.add_argument("--lets-encrypt", metavar="EMAIL",
                             help="Выпускать и обновлять IP-сертификат Let’s Encrypt через Certbot")
    args = parser.parse_args(argv)
    project = args.project.resolve()
    if not (project / "config_demo.ini").is_file():
        parser.error("Не найден config_demo.ini. Укажите корень проекта через --project.")
    if not 0 <= args.port <= 65535:
        parser.error("Порт должен быть от 0 до 65535.")
    origin = password = tls = certificate = None
    if (args.allow_http or args.lets_encrypt is not None) and not args.remote_url:
        parser.error("Для удалённого режима укажите --remote-url.")
    if args.remote_url:
        if args.view != "monitor":
            parser.error("--remote-url используется с --view monitor.")
        try:
            origin = monitor_origin(args.remote_url, allow_http=args.allow_http)
        except ValueError:
            if args.allow_http:
                parser.error("--allow-http требует HTTP-адрес с IP в --remote-url.")
            parser.error("--remote-url должен быть HTTPS-адресом без пути и параметров.")
        if args.allow_http and urlsplit(origin).scheme != "http":
            parser.error("--allow-http требует HTTP-адрес с IP в --remote-url.")
        try:
            password = monitor_password(project)
        except UnicodeError:
            parser.error("Сохраните .env в корне проекта в кодировке UTF-8.")
        except OSError:
            parser.error("Не удалось прочитать .env в корне проекта.")
        except ValueError as error:
            parser.error(str(error))
        if not password:
            parser.error("Укажите ALGOBOND_MONITOR_PASSWORD в файле .env в корне проекта.")
    if args.tls_cert or args.tls_key:
        if args.allow_http or args.lets_encrypt is not None:
            parser.error("--tls-cert и --tls-key задают ручной режим HTTPS.")
        if not (origin and args.tls_cert and args.tls_key):
            parser.error("Для прямого HTTPS укажите --remote-url, --tls-cert и --tls-key.")
        try:
            tls = load_tls(args.tls_cert, args.tls_key)
        except OSError as error:
            parser.error(f"Не удалось загрузить сертификат и ключ TLS: {error}")
    port = args.port
    bind = "127.0.0.1"
    if args.allow_http or args.lets_encrypt is not None or tls is not None:
        external = urlsplit(origin)
        port = port or external.port or (80 if args.allow_http else 443)
        bind = "::" if ":" in external.hostname else "0.0.0.0"
    if args.lets_encrypt is not None:
        try:
            address = ip_address(external.hostname)
        except ValueError:
            parser.error("Для --lets-encrypt укажите публичный IP в --remote-url.")
        if not address.is_global or address.is_multicast:
            parser.error("Let’s Encrypt требует публичный IP-адрес.")
        if port == 80:
            parser.error("Оставьте TCP-порт 80 для проверки Let’s Encrypt и укажите другой порт мониторинга.")
        try:
            certificate = LetsEncryptCertificate(project, address, args.lets_encrypt)
        except RuntimeError as error:
            parser.error(str(error))
    if not (HERE / "dashboard.html").is_file():
        parser.error("dashboard.html должен находиться рядом со start_dashboard.py.")
    if origin is None and not (HERE / "autostart.html").is_file():
        parser.error("autostart.html должен находиться рядом со start_dashboard.py.")
    configure_logging(project, startup=True)
    store = editor.ConfigStore(project)
    with DashboardServer((bind, port), store, monitor_origin=origin, monitor_password=password, tls=tls) as server:
        stop = Event()
        if certificate is not None:
            print("Проверяю сертификат Let’s Encrypt через Certbot.", flush=True)
            try:
                server.tls = certificate.load()
            except (OSError, RuntimeError) as error:
                parser.error(f"Не удалось подготовить HTTPS. {error}")
            print(f"Файлы сертификата: {certificate.live}", flush=True)
            Thread(target=server.renew_tls, args=(certificate, stop), daemon=True).start()
        route = "/" if args.view == "home" else "/" + args.view
        url = server.origin + route
        if origin is None:
            url += "#token=" + server.token
        print("AlgoBond — портфель, конфигурации и автозапуски", flush=True)
        print(url, flush=True)
        if origin is not None:
            endpoint = f"[{bind}]" if ":" in bind else bind
            print(f"Удалённый мониторинг. Логин: monitor. Сервер: {endpoint}:{server.server_port}.", flush=True)
            print("Остановка веб-формы: Ctrl+C.", flush=True)
        else:
            print("Остановка веб-формы: Ctrl+C. Задания ОС управляются в разделе «Автозапуски».", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever(poll_interval=0.4)
        except KeyboardInterrupt:
            print("\nAlgoBond остановлен.", flush=True)
        finally:
            stop.set()


if __name__ == "__main__":
    main()
