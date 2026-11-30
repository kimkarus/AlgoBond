"""Shared parsing and field updates for AlgoBond account profiles."""
import configparser
import io
import re
import secrets
from codecs import BOM_UTF8, BOM_UTF16_BE, BOM_UTF16_LE


class IniPatchError(ValueError):
    pass


def decode_account_ini(raw):
    if raw.startswith((BOM_UTF16_LE, BOM_UTF16_BE)):
        return raw.decode("utf-16"), "UTF-16"
    try:
        return raw.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        if raw.startswith(BOM_UTF8):
            raise
        return raw.decode("cp1251"), "Windows-1251"


def accounts_directory(path):
    folder = path.absolute().parent
    accounts = folder.parent
    if (accounts.name.lower(), accounts.parent.name.lower(), accounts.parent.parent.name.lower()) == (
        "accounts", "configs", "data"
    ):
        return accounts
    return folder


def generate_account_login(path):
    folder = path.absolute().parent
    accounts = accounts_directory(path)
    if folder == accounts:
        profile_folders = (folder,)
        parameters = folder / "data" / "parametres"
    else:
        profile_folders = dict.fromkeys((folder, accounts / "trading", accounts / "monitoring"))
        parameters = accounts.parent.parent / "parametres"

    reserved = set()
    if parameters.is_dir():
        reserved.update(entry.name for entry in parameters.iterdir() if entry.is_dir())

    for profile_folder in profile_folders:
        if not profile_folder.is_dir():
            continue
        for neighbor in profile_folder.iterdir():
            if neighbor.suffix.lower() != ".ini" or not neighbor.is_file():
                continue
            config = configparser.ConfigParser()
            try:
                text, _ = decode_account_ini(neighbor.read_bytes())
                config.read_file(io.StringIO(text, newline=None), source=str(neighbor))
                reserved.add(config.get("client", "login", fallback="").strip())
            except (FileNotFoundError, UnicodeError, configparser.Error):
                continue

    count = 90_000_000
    start = secrets.randbelow(count)
    for offset in range(count):
        login = str(10_000_000 + (start + offset) % count)
        if login not in reserved:
            return login
    raise IniPatchError("Свободные восьмизначные логины закончились.")


def patch_ini(text, patches):
    """Patch only touched keys; retain unrelated lines, comments, BOM and CRLF."""
    if not isinstance(patches, dict) or len(patches) > 500:
        raise IniPatchError("Слишком много изменений или неверный формат полей.")
    newline = "\r\n" if "\r\n" in text else "\n" if "\n" in text or "\r" not in text else "\r"
    lines = text.splitlines(keepends=True)
    for identifier, value in patches.items():
        if not isinstance(identifier, str) or "." not in identifier:
            raise IniPatchError("Неверное имя параметра.")
        section, key = identifier.split(".", 1)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", section) or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise IniPatchError("Недопустимое имя секции или ключа.")
        if value is not None and (not isinstance(value, str) or any(c in value for c in "\r\n\x00")):
            raise IniPatchError(f"{identifier}: значение должно занимать одну строку.")
        start = end = None
        current = ""
        matches = []
        for i, line in enumerate(lines):
            header = re.match(r"\s*\[([^\]]+)\]", line)
            if header:
                if current == section and end is None:
                    end = i
                current = header.group(1)
                if current == section:
                    start = i
            if current == section:
                item = re.match(r"^([^\S\r\n]*)([^;#\s][^:=]*?)([^\S\r\n]*[:=][^\S\r\n]*)([^\r\n]*)(\r\n|\n|\r)?$", line)
                if item and item.group(2).strip().casefold() == key.casefold():
                    matches.append((i, item))
        if len(matches) > 1:
            raise IniPatchError(f"Повтор параметра {identifier}. Исправьте его в INI.")
        if matches:
            i, match = matches[0]
            if value is None:
                lines.pop(i)
                # A multiline value belongs to the removed option.
                while i < len(lines) and lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) > len(match.group(1)) and not re.match(r"\s*[;#\[]", lines[i]):
                    lines.pop(i)
            else:
                # Inline comments are values for ConfigParser's default settings.
                lines[i] = match.group(1) + match.group(2) + match.group(3) + value + (match.group(5) or "")
                if i + 1 < len(lines) and lines[i + 1].strip() and len(lines[i + 1]) - len(lines[i + 1].lstrip()) > len(match.group(1)) and not re.match(r"\s*[;#\[]", lines[i + 1]):
                    raise IniPatchError(f"{identifier}: многострочное значение редактируется во вкладке INI.")
        elif value is not None:
            insert_at_end = start is None or end is None
            if insert_at_end and lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += newline
            if start is None:
                if lines and lines[-1].strip():
                    lines.append(newline)
                lines.extend([f"[{section}]{newline}", f"{key} = {value}{newline}"])
            else:
                lines.insert(end if end is not None else len(lines), f"{key} = {value}{newline}")
    return "".join(lines)
