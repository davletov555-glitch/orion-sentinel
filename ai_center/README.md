# AI Server Command Center

Автономный административный комплекс для Ubuntu Server: FastAPI, SQLite/FTS5, streaming Mistral/Gemini, Tool Calling, веб-чат, PTY-терминал, файловый менеджер, Google Drive через rclone и мониторинг systemd.

## Важно перед установкой

- Ключи, опубликованные в переписке или документах, считайте скомпрометированными. Отзовите их и создайте новые. В репозитории находятся только пустые плейсхолдеры.
- Комплекс намеренно позволяет администратору выполнять команды и менять файлы. Запуск от `root` требуется для полного доступа к `/root` и `systemctl`; это повышает последствия ошибки или компрометации.
- По умолчанию Uvicorn слушает только `127.0.0.1:8080`. Не меняйте привязку на `0.0.0.0` без HTTPS, обратного proxy и явной настройки `ALLOWED_HOSTS`/`COOKIE_SECURE`.
- Safe Mode включён по умолчанию. Autonomous Mode требует отдельного подтверждения в интерфейсе; permanent blacklist и запрет доступа к секретам остаются активными.
- Фоновые задания не имеют интерактивного канала подтверждения. В Safe Mode действия, требующие подтверждения, будут отклонены; для автономного фонового задания нужно явно выбрать Autonomous Mode.

## Дерево проекта

```text
ai_center/
├── .env.example
├── .gitignore
├── README.md
├── __init__.py
├── agent.py
├── ai-center.service
├── auth.py
├── check_keys.py
├── config.py
├── db.py
├── gdrive-mount.service
├── gdrive_mount.py
├── install.sh
├── llm_router.py
├── main.py
├── requirements.txt
├── security.py
├── tools.py
├── nginx/
│   └── ai-center.conf
├── static/
│   ├── app.js
│   └── style.css
├── templates/
│   └── index.html
└── tests/
    └── test_core.py
```

Во время установки создаются также `/opt/ai_center/.env`, `data/ai_center.db`, `data/uploads/`, `data/jobs/` и `audit.log`. Эти runtime-файлы не коммитятся.

## 1. Установка

Склонируйте репозиторий на Ubuntu Server и выполните:

```bash
cd /path/to/orion-sentinel/ai_center
sudo bash install.sh
```

Установщик:

1. Устанавливает Python, venv, rclone, fuse3, Nginx и Certbot.
2. Копирует приложение в `/opt/ai_center/`.
3. Создаёт virtualenv и устанавливает `requirements.txt`.
4. При первом запуске создаёт `/opt/ai_center/.env` с режимом `600`, случайным `SESSION_SECRET` и случайным паролем.
5. Сохраняет начальный пароль только в `/root/ai-center-initial-password` с режимом `600`.
6. Устанавливает и запускает `ai-center.service` на `127.0.0.1:8080`.

Посмотреть начальный пароль на сервере:

```bash
sudo cat /root/ai-center-initial-password
```

После первого входа измените пароль в `/opt/ai_center/.env` и перезапустите сервис. Не пересылайте пароль и ключи в чат.

## 2. API-ключи и проверка

Отредактируйте файл на сервере:

```bash
sudo nano /opt/ai_center/.env
```

Заполните только новые значения:

```dotenv
MISTRAL_API_KEY=новый_ключ_mistral
GEMINI_API_KEY=новый_ключ_google_ai_studio
```

Для Gemini обычно нужен ключ из Google AI Studio формата `AIza...`. Затем выполните обязательную проверку обоих провайдеров:

```bash
sudo systemctl restart ai-center
cd /opt/ai_center
sudo /opt/ai_center/venv/bin/python /opt/ai_center/check_keys.py
```

Команда выводит JSON со статусами `OK`, `NOT_CONFIGURED` или `ERROR`, HTTP-кодом и диагностикой, но не выводит сами ключи. Нулевой exit code означает, что оба ключа приняты. Те же статусы видны в шапке дашборда; кнопка «Проверить ключи» повторяет проверку без перезапуска.

## 3. Безопасное открытие дашборда

На локальном компьютере:

```bash
ssh -L 8080:127.0.0.1:8080 root@SERVER_IP
```

Оставьте SSH-сессию открытой и откройте:

```text
http://127.0.0.1:8080
```

Это предпочтительный сценарий. Порт 8080 не должен быть открыт в интернет/firewall.

Проверка службы и логов:

```bash
sudo systemctl status ai-center --no-pager
sudo journalctl -u ai-center -n 100 --no-pager
sudo ss -ltnp | grep 8080
```

В последней команде адрес должен быть `127.0.0.1:8080`, а не `0.0.0.0:8080`.

## 4. Google Drive через rclone

### Вариант A: авторизация на домашнем ПК

1. Установите ту же major-версию rclone на домашнем ПК и сервере.
2. На ПК выполните:

   ```bash
   rclone authorize "drive"
   ```

3. Завершите OAuth в браузере. Команда выведет JSON-токен.
4. На сервере выполните `sudo rclone config`, создайте remote с именем `gdrive`, типом `drive` и вставьте полученный token. Либо перенесите конфигурацию в `/root/.config/rclone/rclone.conf` с режимом `600`.
5. Проверьте:

   ```bash
   sudo rclone lsd gdrive: --config /root/.config/rclone/rclone.conf
   ```

### Вариант B: Service Account без браузера

Создайте Service Account в Google Cloud, включите Google Drive API и скачайте JSON-ключ. Храните его вне репозитория, например `/root/.config/rclone/gdrive-service-account.json`, режим `600`. В `rclone config` создайте remote `gdrive`, тип `drive`, укажите `service_account_file` и при необходимости `scope=drive`. Для Shared Drive дополнительно настройте соответствующий Team Drive/Shared Drive и права service account. Service Account имеет отдельное хранилище; файлы обычного пользовательского My Drive не появятся автоматически — нуженShared Drive или делегирование через OAuth.

### Монтирование

В `/opt/ai_center/.env` проверьте:

```dotenv
GDRIVE_MOUNT=/mnt/gdrive
GDRIVE_REMOTE=gdrive:
ALLOWED_WORKDIRS=/opt,/mnt/gdrive,/root
```

Затем:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now gdrive-mount.service
sudo systemctl status gdrive-mount.service --no-pager
findmnt /mnt/gdrive
```

Юнит запускает `gdrive_mount.py`, который передаёт rclone аргументы без shell-интерпретации и использует `--vfs-cache-mode writes --allow-other`. Поддерживается `GDRIVE_MOUNT=/mnt/gdrive`. Установщик добавляет `user_allow_other` в `/etc/fuse.conf`. Кнопка «Синхронизировать Google Drive» запускает `rclone copy`, а не `rclone sync`: файлы назначения не удаляются. Монтирование и копирование — разные операции; для работы файлового менеджера с live-FS сначала включите `gdrive-mount.service`.

## 5. Optional Nginx + Certbot

Этот сценарий открывает административный интерфейс в интернет. Выполняйте его только после настройки DNS, firewall, сильного пароля и понимания рисков root-доступа.

1. Замените `ai-center.example.com` в `nginx/ai-center.conf` на ваш домен.
2. Скопируйте конфигурацию и проверьте её:

   ```bash
   sudo cp /opt/ai_center/nginx/ai-center.conf /etc/nginx/conf.d/ai-center.conf
   sudo nginx -t
   sudo systemctl reload nginx
   sudo certbot --nginx -d ai-center.example.com
   ```

3. В `/opt/ai_center/.env` задайте:

   ```dotenv
   ALLOWED_HOSTS=ai-center.example.com
   COOKIE_SECURE=true
   HOST=127.0.0.1
   ```

4. Перезапустите приложение:

   ```bash
   sudo systemctl restart ai-center
   ```

Nginx проксирует HTTP/WebSocket к loopback, ограничивает частоту login и передаёт `X-Forwarded-Proto`. Certbot добавляет HTTPS. Рекомендуется дополнительно ограничить доступ по IP через firewall или VPN.

## 6. Режимы и инструменты

Агент выполняет не более 15 шагов на запрос. Доступны `run_shell`, `read_file`, `write_file`, `patch_file`, `list_directory`, `systemd_control`, `gdrive_ops`, `memory_save`, `memory_search`, `fetch_url`.

- **Safe Mode:** простые read-only команды и чтение выполняются сразу; запись, patch, restart, sync, память и прочие изменяющие команды требуют кнопки «Разрешить».
- **Autonomous Mode:** подтверждение на каждый инструмент не требуется, но permanent blacklist блокирует `rm -rf /`, `mkfs`, `dd if=`, `shutdown/reboot/poweroff/halt`, fork bomb и другие опасные шаблоны.
- Пути файловых инструментов ограничены `ALLOWED_WORKDIRS`; `.env`, SSH-ключи, cloud credentials, private keys и history-файлы запрещены.
- Shell получает окружение без переменных, похожих на ключи/токены/пароли. Команды доступа к секретам и restricted devices отклоняются.
- `fetch_url` разрешает только публичные HTTP(S)-адреса и блокирует private/loopback/link-local IP.
- Все действия агента и терминала записываются в `/opt/ai_center/audit.log` с режимом `600`; содержимое записываемых файлов в аудит не попадает.

## 7. Проверки разработки

```bash
cd ai_center
python3 -m venv /tmp/ai-center-test-venv
/tmp/ai-center-test-venv/bin/pip install -r requirements.txt
/tmp/ai-center-test-venv/bin/python -m unittest discover -s tests -v
/tmp/ai-center-test-venv/bin/python -m compileall -q .
bash -n install.sh
```

Тесты используют временные каталоги и ненастоящие секреты. Они не обращаются к Mistral, Gemini, Google Drive или реальным серверам.
