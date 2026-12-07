# Наш форк Ari-VoiceCommand

Здесь хранятся локальные доработки: русская локализация, провайдер DeepSeek,
исправления путей и проверка обновлений апстрима. Ветка `main` — основная.

## Remote-схема

| Remote     | URL                                          | Назначение                  |
| ---------- | -------------------------------------------- | --------------------------- |
| `origin`   | `https://github.com/IffyChan/Ari-VoiceCommand.git` | наш форк, сюда пушим        |
| `upstream` | `https://github.com/DO0OG/Ari-VoiceCommand.git`    | оригинал, только читаем     |

```powershell
git remote -v
git pull --ff-only origin main
git fetch upstream
```

В `upstream` никогда не пушим. Все изменения уходят только в `origin`.

## Синхронизация с оригиналом

```powershell
git fetch upstream
git log --oneline main..upstream/main     # что нового в оригинале
git merge upstream/main                   # или git rebase upstream/main
```

Конфликты обычно возникают в `README.md`, `i18n/locales/*/LC_MESSAGES/ari.po`,
`ui/settings_dialog.py` и `core/update_checker.py` — там наши правки.

`README.md` — русский и показывается на GitHub по умолчанию; английская
версия лежит в `README.en.md`, корейская и японская — в `README.ko.md`
и `README.ja.md`.

## Проверка обновлений в приложении

- Выпуски (сборки) берутся из нашего форка. Источник определяется по порядку:
  настройка `update_repository` → поле `repository` в `resources/build_info.json`
  (CI пишет `${{ github.repository }}`) → `DO0OG/Ari-VoiceCommand` для старых сборок.
- Оригинал проверяется отдельно, через GitHub API (`GET /repos/{repo}/commits`),
  не чаще раза в сутки, с ETag. Источник — настройка `upstream_repository`
  (по умолчанию `DO0OG/Ari-VoiceCommand`). Результат виден во вкладке
  «О программе и обновления», кнопка «Проверить апстрим» работает и в dev-сборке.
- Приложение ничего не скачивает и не устанавливает само: обновление — это ссылка
  на релиз нашего форка, установку выполняет пользователь.

## Сборка релиза форка

Workflow `.github/workflows/build-release.yml` не привязан к конкретному
репозиторию: манифест `update.json`/`update-beta.json` собирается скриптом
`VoiceCommand/scripts/release_manifest.py --repository ${{ github.repository }}`,
а `build_info.json` получает поле `repository`. Тег `vX.Y.Z` в нашем форке
создаёт релиз, на который переключатся установленные копии.
