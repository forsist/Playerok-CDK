"""Обновление публичной сборки с main. Применяется до импорта нативных модулей."""
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from zipfile import BadZipFile, ZipFile

ROOT = Path(__file__).resolve().parents[1]
URL = "https://codeload.github.com/forsist/Playerok-CDK/zip/refs/heads/main"
LIMIT = 16 * 1024 * 1024
PENDING = ".cdx-update.zip"
TOP = {"start_cdx.py", "install.sh", "start.sh", "start.bat", "requirements.txt",
       "cdx_runtime.so", "cdx_runtime.pyd", "plugin_system/__init__.py"}
REQUIRED = {"start_cdx.py", "core/updater.py", "bot/admin_utils.py", "bot/lots.py",
            "bot/deals.py", "bot/chats.py", "bot/chat_ui.py", "core/lot_details.py",
            "core/chat_media.py", "core/workers.py", "core/database.py", "core/relist.py",
            "core/playerok_api.py", "requirements.txt", "cdx_runtime.so", "cdx_runtime.pyd"}
for module in ("plugin_manager", "plugin_guard"):
    for ext in ("so", "pyd"):
        name = f"plugin_system/{module}.{ext}"
        TOP.add(name)
        REQUIRED.add(name)


class UpdateError(Exception):
    pass


def download():
    try:
        with urlopen(URL, timeout=25) as response:
            data = response.read(LIMIT + 1)
    except HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("Ветка main пока недоступна. Проверьте публикацию на GitHub.") from exc
        raise UpdateError("GitHub временно недоступен. Повторите позже.") from exc
    except (URLError, OSError) as exc:
        raise UpdateError("Не удалось подключиться к GitHub. Повторите позже.") from exc
    if len(data) > LIMIT:
        raise UpdateError("Архив обновления слишком большой.")
    return data


def unpack(data):
    files = {}
    total = 0
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            for entry in archive.infolist():
                folder, _, name = entry.filename.partition("/")
                if folder != "Playerok-CDK-main":
                    raise UpdateError("Неверная структура архива GitHub.")
                if name not in TOP and not re.fullmatch(r"(bot|core)/[a-zA-Z_]\w*\.py", name):
                    continue
                total += entry.file_size
                if total > LIMIT or name in files:
                    raise UpdateError("Некорректный архив обновления.")
                content = archive.read(entry)
                if name.endswith(".py"):
                    compile(content, name, "exec")
                if name.endswith(".so") and not content.startswith(b"\x7fELF"):
                    raise UpdateError("Повреждён модуль Linux.")
                if name.endswith(".pyd") and not content.startswith(b"MZ"):
                    raise UpdateError("Повреждён модуль Windows.")
                files[name] = content
    except (BadZipFile, RuntimeError, SyntaxError, ValueError) as exc:
        raise UpdateError("Не удалось проверить файлы обновления.") from exc
    if not REQUIRED.issubset(files):
        raise UpdateError("В main нет полной сборки с обновлением. Файлы бота сохранены.")
    return files


def changes(files):
    result = {}
    source_tree = (ROOT / "plugin_system/plugin_guard.py").is_file()
    for name, data in files.items():
        # Не заменяем исходный запуск и загрузчик разработчика бинарной сборкой.
        if source_tree and (name == "start_cdx.py" or name.endswith((".so", ".pyd"))):
            continue
        path = ROOT / name
        if path.is_symlink() or path.parent.is_symlink():
            raise UpdateError("Обновление через символическую ссылку недоступно.")
        old = path.read_bytes() if path.exists() else None
        if old is not None and name.endswith((".py", ".sh", ".bat", ".txt")):
            old = old.replace(b"\r\n", b"\n")
            if old == data.replace(b"\r\n", b"\n"):
                continue
        if data != old:
            result[name] = data
    return result


def check_update(expected=None):
    data = download()
    files = unpack(data)
    fingerprint = hashlib.sha256()
    for name, content in sorted(files.items()):
        fingerprint.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    digest = fingerprint.hexdigest()[:32]
    if expected and digest != expected:
        raise UpdateError("Сборка на GitHub изменилась. Выполните /update ещё раз.")
    changed = changes(files)
    if expected and changed:
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            path = Path(temp) / PENDING
            path.write_bytes(data)
            os.replace(path, ROOT / PENDING)
    return digest, len(changed), "requirements.txt" in changed


def apply_pending():
    pending = ROOT / PENDING
    if not pending.is_file():
        return
    try:
        changed = changes(unpack(pending.read_bytes()))
        (ROOT / "backups").mkdir(exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="update-", dir=ROOT / "backups"))
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            replaced = []
            for name, data in changed.items():
                target = ROOT / name
                stage = Path(temp) / name
                stage.parent.mkdir(parents=True, exist_ok=True)
                stage.write_bytes(data)
                if name.endswith(".sh"):
                    stage.chmod(0o755)
                if target.exists():
                    saved = backup / name
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, saved)
            try:
                for name in changed:
                    target = ROOT / name
                    existed = target.exists()
                    os.replace(Path(temp) / name, target)
                    replaced.append((name, existed))
                pending.unlink()
            except OSError:
                for name, existed in reversed(replaced):
                    if existed:
                        shutil.copy2(backup / name, ROOT / name)
                    else:
                        (ROOT / name).unlink()
                raise
        print("Обновление Playerok CDX установлено. Изменено файлов:", len(changed))
    except (UpdateError, OSError) as exc:
        print("Ошибка установки обновления:", exc)
        try:
            os.replace(pending, ROOT / ".cdx-failed.zip")
        except OSError:
            pass
        return
    if changed:
        import sys
        os.execv(sys.executable, [sys.executable] + sys.argv)
