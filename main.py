import os
import time
import re
import xml.etree.ElementTree as ET
import requests
import smtplib
from email.mime.text import MIMEText
from imap_tools import MailBox, AND
from datetime import datetime

# Чтение настроек из Secrets
CONFIG = {
    "imap_server": "imap.gmail.com",
    "email_user": os.getenv("EMAIL_USER"),
    "email_pass": os.getenv("EMAIL_PASS"),
    "koofr_user": os.getenv("KOOFR_USER"),
    "koofr_pass": os.getenv("KOOFR_PASS"),
    "target_notification": os.getenv("TARGET_NOTIFICATION"),
    "sender_filter": os.getenv("SENDER_FILTER", os.getenv("TARGET_NOTIFICATION")),
}

WEBDAV_BASE = "https://app.koofr.net/dav/Koofr"
MAX_RUNTIME_SECONDS = 10 * 60  # 10 минут


def clean_name(name):
    if not name:
        return "unnamed"
    match = re.search(r'[\x00-\x1F\x7F/\\:\*\?"<>|\']', name)
    if match:
        name = name[:match.start()]
    return name.strip() or "unnamed"


def create_koofr_folder(folder_path):
    parts = [clean_name(p) for p in folder_path.strip('/').split('/') if p]
    current = ""
    auth = (CONFIG["koofr_user"], CONFIG["koofr_pass"])
    for part in parts:
        current = f"{current}/{part}" if current else part
        url = f"{WEBDAV_BASE}/{current}"
        requests.request("MKCOL", url, auth=auth)
    return current


def get_file_size_mb(path):
    url = f"{WEBDAV_BASE}/{path}"
    auth = (CONFIG["koofr_user"], CONFIG["koofr_pass"])
    res = requests.head(url, auth=auth)
    if res.status_code == 200:
        size_bytes = int(res.headers.get('Content-Length', 0))
        return round(size_bytes / (1024 * 1024), 2)
    return 0


def get_remote_file_size_bytes(url, login=None, password=None):
    """Пытается узнать размер файла по ссылке до скачивания (в байтах)."""
    src_auth = (login, password) if login and password else None
    try:
        res = requests.head(url, auth=src_auth, allow_redirects=True, timeout=20)
        if res.status_code == 200:
            cl = res.headers.get("Content-Length")
            if cl and cl.isdigit():
                return int(cl)
    except Exception:
        pass
    return None


def get_koofr_free_bytes():
    """Возвращает доступное место на Koofr в байтах через WebDAV PROPFIND (или None)."""
    auth = (CONFIG["koofr_user"], CONFIG["koofr_pass"])
    headers = {
        "Content-Type": "application/xml; charset=utf-8",
        "Depth": "0",
    }
    body = """<?xml version="1.0" encoding="utf-8" ?>
    <d:propfind xmlns:d="DAV:">
        <d:prop>
            <d:quota-available-bytes/>
        </d:prop>
    </d:propfind>"""
    try:
        res = requests.request("PROPFIND", f"{WEBDAV_BASE}/", data=body, headers=headers, auth=auth, timeout=20)
        if res.status_code in [200, 207]:
            root = ET.fromstring(res.text)
            for elem in root.iter():
                if elem.tag.endswith("quota-available-bytes") and elem.text:
                    val = elem.text.strip()
                    if val.isdigit():
                        return int(val)
    except Exception as e:
        print(f"Не удалось проверить свободное место на Koofr: {e}")
    return None


def mark_email_as_seen(uid):
    """Отдельное подключение для безопасной пометки письма как прочитанного"""
    try:
        with MailBox(CONFIG["imap_server"]).login(CONFIG["email_user"], CONFIG["email_pass"]) as mailbox:
            mailbox.flag(uid, '\\Seen', True)
        print(f"Письмо UID:{uid} помечено прочитанным.")
    except Exception as e:
        print(f"Не удалось пометить письмо {uid} прочитанным: {e}")


def format_list(items):
    if not items:
        return "—"
    return "\n".join(items)


def send_summary_notification(
    total_found,
    all_paths,
    downloaded,
    postponed,
    no_space,
    errors,
    remaining_unread_count,
):
    body_lines = [
        f"Было обнаружено {total_found} штук ссылок на скачивание:",
        format_list(all_paths),
        f"Из них было скачано {len(downloaded)} штук файлов:",
        format_list(downloaded),
        f"{len(postponed)} штук ссылок были перенесены на следующий запуск скрипта:",
        format_list(postponed),
        f"{len(no_space)} штук ссылок не удалось скачать из-за нехватки места:",
        format_list(no_space),
        f"Не удалось скачать {len(errors)} штук ссылок:",
        format_list(errors),
    ]

    if (
        total_found > 0
        and len(postponed) == 0
        and len(no_space) == 0
        and len(errors) == 0
        and remaining_unread_count == 0
    ):
        body_lines.append("Все ссылки успешно скачаны")

    body = "\n".join(body_lines)
    msg = MIMEText(body, _charset="utf-8")
    msg["Subject"] = "Отчёт о работе скрипта Koofr"
    msg["From"] = CONFIG["email_user"]
    msg["To"] = CONFIG["target_notification"]

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(CONFIG["email_user"], CONFIG["email_pass"])
            server.send_message(msg)
        print("Итоговый отчёт отправлен на почту.")
    except Exception as e:
        print(f"Ошибка отправки отчёта: {e}")


def parse_content(text, forced_url=None, index=0):
    text = re.sub('<[^<]+?>', '', text).replace('\r', '').strip()

    if forced_url:
        url = forced_url.strip()
        url_match = re.search(re.escape(url), text)
    else:
        url_match = re.search(r'https?://[^\s]+', text)
        if not url_match:
            return None, None, None, None
        url = url_match.group(0).strip()

    login_match = re.search(r'Login:\s*(\S+)', text)
    pass_match = re.search(r'Pass:\s*(\S+)', text)

    login = login_match.group(1) if login_match else None
    password = pass_match.group(1) if pass_match else None

    # Оригинальные имя и расширение из URL
    url_clean = url.split('?')[0]
    orig_basename = url_clean.split('/')[-1]
    orig_name, orig_ext = os.path.splitext(orig_basename)

    # Поиск новых переменных с приоритетом
    folder_match = re.search(r'^Папка:\s*(.+)$', text, re.MULTILINE)
    path_match = re.search(r'^Путь:\s*(.+)$', text, re.MULTILINE)
    name_match = re.search(r'^Название:\s*(.+)$', text, re.MULTILINE)
    ext_match = re.search(r'^Расширение:\s*(.+)$', text, re.MULTILINE)

    c_folder = folder_match.group(1).strip() if folder_match else None
    c_path = path_match.group(1).strip() if path_match else None
    c_name = name_match.group(1).strip() if name_match else None
    c_ext = ext_match.group(1).strip() if ext_match else None

    if c_ext and not c_ext.startswith('.'):
        c_ext = f".{c_ext}"
    final_ext = c_ext if c_ext else orig_ext

    # Старая дефолтная логика (сериал, фильм или текст после ссылки)
    default_folder = None
    default_filename = None

    series_match = re.search(r'Смотреть (.+?) Сезон (\d+) - Эпизод (\d+)', text)
    if series_match:
        title, s_num, e_num = series_match.groups()
        default_folder = create_koofr_folder(title.strip())
        default_filename = f"{int(s_num):02d}-{int(e_num):02d}{final_ext}"
    else:
        movie_match = re.search(r'Смотреть (.+?) (?:Дубляж|1080p|720p|\d+p)', text)
        if movie_match:
            title = clean_name(movie_match.group(1).strip())
            default_filename = f"{title}{final_ext}"
        else:
            after_url = text[url_match.end():].strip() if url_match else ""
            after_url_clean = re.sub(r'(Login|Pass|Папка|Путь|Название|Расширение):\s*[^\n]+', '', after_url, flags=re.IGNORECASE).strip()
            if after_url_clean:
                first_line = after_url_clean.split('\n')[0].strip()
                default_filename = f"{clean_name(first_line)}{final_ext}"
            else:
                default_filename = f"{clean_name(orig_name)}{final_ext}" if orig_name else f"unnamed{final_ext}"

    # Итоговое имя файла
    base_filename = clean_name(c_name) if c_name else (os.path.splitext(default_filename)[0] if default_filename else "unnamed")
    if index > 0:
        base_filename = f"{base_filename}_{index + 1}"
    final_filename = f"{base_filename}{final_ext}"

    # Обработка Пути и Папки
    if c_path or c_folder:
        path_parts = []
        if c_path:
            path_parts.extend([p for p in c_path.strip('/').split('/') if p])
        if c_folder:
            path_parts.append(clean_name(c_folder))

        full_folder_path = "/".join(path_parts)
        created_folder = create_koofr_folder(full_folder_path)
        return url, f"{created_folder}/{final_filename}", login, password
    else:
        if series_match and default_folder:
            return url, f"{default_folder}/{final_filename}", login, password
        else:
            return url, final_filename, login, password


def upload_via_koofr(url, koofr_path, login=None, password=None):
    target_url = f"{WEBDAV_BASE}/{koofr_path}"
    auth = (CONFIG["koofr_user"], CONFIG["koofr_pass"])
    src_auth = (login, password) if login and password else None

    try:
        print(f"Загрузка начата на Koofr (Auth: {'Да' if login else 'Нет'})...")

        with requests.get(url, auth=src_auth, stream=True, timeout=120) as src_res:
            if src_res.status_code != 200:
                return False, f"HTTP {src_res.status_code} при скачивании источника"

            put_res = requests.put(target_url, auth=auth, data=src_res.iter_content(chunk_size=65536))

            if put_res.status_code in [200, 201, 204]:
                print(f"Файл {koofr_path} успешно загружен на Koofr.")
                return True, None
            else:
                reason = f"HTTP {put_res.status_code} при загрузке на Koofr: {put_res.text.strip()}"
                print(f"Ошибка загрузки на Koofr: {reason}")
                return False, reason

    except Exception as e:
        reason = f"Ошибка передачи: {e}"
        print(f"Ошибка в процессе передачи файла: {reason}")
        return False, reason


def get_remaining_unread_count():
    """Проверяет, осталось ли непрочитанных писем от отправителя после обработки."""
    try:
        with MailBox(CONFIG["imap_server"]).login(CONFIG["email_user"], CONFIG["email_pass"]) as mailbox:
            return len(list(mailbox.fetch(AND(from_=CONFIG["sender_filter"], seen=False), mark_seen=False)))
    except Exception as e:
        print(f"Не удалось проверить остаток непрочитанных писем: {e}")
        return -1


def main():
    start_time = time.time()
    print(f"--- Старт сессии: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} ---")

    tasks = []
    uid_task_counts = {}

    # Шаг 1: Быстро собираем все непрочитанные письма и сразу закрываем IMAP
    try:
        with MailBox(CONFIG["imap_server"]).login(CONFIG["email_user"], CONFIG["email_pass"]) as mailbox:
            messages = list(mailbox.fetch(AND(from_=CONFIG["sender_filter"], seen=False), mark_seen=False))

            if not messages:
                print("Новых заданий в почте нет.")
                return

            print(f"Найдено писем для обработки: {len(messages)}")

            for msg in messages:
                content = msg.text or msg.html or ""
                clean_text = re.sub('<[^<]+?>', '', content).replace('\r', '').strip()
                urls = re.findall(r'https?://[^\s]+', clean_text)
                if not urls:
                    continue

                uid_task_counts[msg.uid] = len(urls)
                for idx, single_url in enumerate(urls):
                    f_url, f_path, f_login, f_pass = parse_content(content, forced_url=single_url, index=idx)
                    if f_url and f_path:
                        tasks.append({
                            "uid": msg.uid,
                            "url": f_url,
                            "path": f_path,
                            "login": f_login,
                            "pass": f_pass,
                        })
                    else:
                        uid_task_counts[msg.uid] -= 1
    except Exception as e:
        print(f"Ошибка чтения почты: {e}")
        return

    all_paths = [t["path"] for t in tasks]
    downloaded = []
    postponed = []
    no_space = []
    errors = []
    uid_success_counts = {}

    # Шаг 2: Последовательно скачиваем файлы в пределах 10-минутного окна
    for idx, task in enumerate(tasks):
        elapsed = time.time() - start_time
        if elapsed >= MAX_RUNTIME_SECONDS:
            print(f"\nДостигнут лимит 10 минут ({int(elapsed)} сек). Оставшиеся задачи переносятся.")
            for rem_task in tasks[idx:]:
                postponed.append(rem_task["path"])
            break

        print(f"\nОбработка: {task['path']}")
        try:
            remote_size = get_remote_file_size_bytes(task["url"], task["login"], task["pass"])
            free_bytes = get_koofr_free_bytes()

            if remote_size is not None and free_bytes is not None and remote_size > free_bytes:
                print(
                    f"Недостаточно места на Koofr для {task['path']} "
                    f"(нужно ~{round(remote_size / (1024 * 1024), 2)} MB, доступно ~{round(free_bytes / (1024 * 1024), 2)} MB). Пропускаем."
                )
                no_space.append(task["path"])
                continue

            success, err_reason = upload_via_koofr(
                task["url"], task["path"], task["login"], task["pass"]
            )

            if success:
                size = get_file_size_mb(task["path"])
                downloaded.append(f"{task['path']} ({size} MB)")
                uid = task["uid"]
                uid_success_counts[uid] = uid_success_counts.get(uid, 0) + 1
                if uid_success_counts[uid] >= uid_task_counts.get(uid, 1):
                    mark_email_as_seen(uid)
            else:
                print(f"Не удалось загрузить файл из письма UID:{task['uid']}")
                errors.append(f"{task['path']} ({err_reason})")
        except Exception as err:
            print(f"Сбой при обработке задания {task['path']}: {err}")
            errors.append(f"{task['path']} ({err})")

    remaining_unread = get_remaining_unread_count()

    send_summary_notification(
        total_found=len(tasks),
        all_paths=all_paths,
        downloaded=downloaded,
        postponed=postponed,
        no_space=no_space,
        errors=errors,
        remaining_unread_count=remaining_unread,
    )

    print(f"\n--- Сессия завершена ---")


if __name__ == "__main__":
    main()
