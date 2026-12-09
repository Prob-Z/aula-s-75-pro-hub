<p align="center">
  <img src="assets/logo.png" width="110" alt="AULA S75 Pro Hub Logo">
</p>

<h1 align="center">AULA S75 Pro Hub</h1>

<p align="center">
  <b>Превратите мини-экран клавиатуры AULA S75 Pro в живой 30–60 FPS монитор с играми, плеером, виджетами и русским меню роллера — без износа флеш-памяти.</b><br>
  Создано <b>@ProZ</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078D6?style=for-the-badge&logo=windows&logoColor=white" alt="Windows 10/11">
  <img src="https://img.shields.io/badge/Firmware-Direct--GRAM%20v2.2-7C3AED?style=for-the-badge" alt="Direct-GRAM v2.2">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=for-the-badge" alt="MIT License"></a>
  <a href="#-поддержать-проект--support"><img src="https://img.shields.io/badge/Support-TON%20%2F%20Crypto-64748B?style=for-the-badge" alt="Support / Поддержать"></a>
</p>

---

## 💡 Простыми словами — зачем это нужно?

Штатный софт клавиатуры **AULA S75 Pro** умеет показывать на встроенном экранчике (135×240) только заранее загруженные GIF-анимации: каждый раз при смене картинки он **перезаписывает внутреннюю NOR Flash-память** клавиатуры. У такой памяти ограниченный ресурс циклов перезаписи, а частота обновления при попытке обновлять данные в реальном времени упирается в **~1–2 FPS**.

**AULA S75 Pro Hub + патч Direct-GRAM v2.2** решают эту проблему на уровне микроконтроллера:
вместо записи во Flash программа транслирует кадры по USB **напрямую в видеопамять (GRAM) дисплея**, как на крошечный второй монитор — плавно (**30–60 FPS**) и с **НУЛЕВЫМ износом флеш-памяти**!

| Параметр | Стоковая прошивка AULA | AULA S75 Pro Hub + Direct-GRAM v2.2 |
| --- | --- | --- |
| **Как обновляется экран** | Запись кадров в NOR Flash | Прямой поток по USB в видеопамять ST7789 (GRAM) |
| **Износ Flash-памяти** | Есть при каждой загрузке GIF | **0% — Flash вообще не трогается** |
| **Плавность (FPS)** | Статичные GIF / ~1–2 FPS | **30–60 FPS** (EP3 RLE `04 98` + BatchRects `04 97`) |
| **Интерактивность** | Только просмотр гифок | Игры, казино, меню роллера, зеркало экрана ПК, плеер, виджеты |
| **Если закрыть программу** | — | Через 5 с Watchdog сам вернёт родной экран и громкость |

---

## ✨ Возможности

| Модуль | Что умеет |
| --- | --- |
| ⚡ **Direct-GRAM v2.2 RLE (`04 98`)** | Сверхбыстрая потоковая передача по USB с RLE-сжатием (до **10× быстрее** raw-потока) и умным гибридным выбором транспорта (`04 98` EP3 RLE / `04 97` BatchRects / `04 94` EP3 Raw). |
| 🛡️ **Auto-Release Watchdog (5 с)** | Аппаратный сторож в прошивке: если закрыть Hub, выдернуть кабель, перевести ПК в сон или переключить клавиатуру в 2.4G / Bluetooth — через **5 секунд** автоматически возвращается стоковый экран и режим громкости на крутилке. |
| 🎛️ **Русское меню роллера** | Нажмите **`Fn + Кнопка роллера`** — прямо на экране клавиатуры откроется меню на русском языке: переключение виджетов, запуск игр и казино, включение карусели, синхронизация времени и возврат сток-экрана. |
| 🕹️ **6 аркадных игр + 4 игры казино** | **Аркады:** Роллер-Понг, Арканоид, Тетрис, Змейка, 2048, Space Invaders (многие управляются прямо крутилкой!).<br>**Казино (общий банк фишек):** Слоты 777, Рулетка, Кости 2D6, Блэкджек 21. |
| 🖥️ **Зеркало экрана ПК (Screen Mirror)** | Стриминг монитора Windows на экран клавиатуры с поддержкой **поворота на 90° для полноэкранного 16:9** и режимами захвата: *Весь экран (`fit`)*, *Центр (`center`)*, *Вокруг курсора (`cursor`)*. |
| 🎵 **Плеер + Живой аудио-визуализатор** | Автоматический перехват трека и обложки из **Spotify, Яндекс Музыки, Chrome/Edge, VLC, Telegram** и др. (через Windows Media Session) + 4 темы эквалайзера (`Cyber`, `Fire`, `Matrix`, `Synthwave`). |
| 🌤️ **Виджеты и Монитор ПК** | **Погода** (автоопределение города по IP или вручную), **Часы и курсы** (USD/EUR/BTC/ETH), **Комбо-дашборд**, **Монитор ПК** (CPU / RAM / GPU), **Таймер Помодоро** и проигрыватель **своих GIF** с авто-каруселью. |
| 🪟 **Трей Windows + Автозагрузка** | Сворачивание в системный трей, защита от повторного запуска (single-instance) и автозагрузка Windows без запроса прав администратора (HKCU Run, старт свёрнутым). |
| 🧱 **Flash Wear Guard** | Встроенная защита ресурса NOR Flash для тех, кто использует стоковую прошивку: ограничивает частоту записей и ведёт счётчик износа. |

---

## 🚀 Быстрый старт (3 шага)

### Вариант 1 — Готовый `.exe` (проще всего, Python не нужен)

1. **Скачайте** `AULA_S75_Pro_Hub.exe` со страницы **[GitHub Releases](https://github.com/Prob-Z/aula-s-75-pro-hub/releases/latest)**.
2. **Подключите клавиатуру** AULA S75 Pro к ПК напрямую по **USB-кабелю** (переключатель на клавиатуре — в проводном режиме).
3. **Запустите `AULA_S75_Pro_Hub.exe`** — программа сама определит клавиатуру, проверит наличие патча Direct-GRAM и откроет панель управления.

> 💡 *Если вы ещё не ставили патч Direct-GRAM v2.2 — откройте вкладку **«⚡ Прошивка & Утилиты»** прямо внутри приложения (подробнее ниже).*

---

### Вариант 2 — Запуск из исходного кода (Python 3.10+) и своя сборка `.exe`

```powershell
# 1. Клонируйте репозиторий и установите зависимости
git clone https://github.com/Prob-Z/aula-s-75-pro-hub.git
cd aula-s-75-pro-hub
pip install -r requirements.txt

# 2. Запустите приложение
python main.py

# 3. (Опционально) Соберите свой standalone-файл dist/AULA_S75_Pro_Hub.exe
pip install pyinstaller>=6.0.0
python build_exe.py
```

---

## ⚡ Патч прошивки Direct-GRAM v2.2 и 100% безопасный откат на сток

> ⚠️ **Важно (Open Source / DMCA):** Официальный флешер и бинарные файлы AULA **не входят** в этот репозиторий. Вы скачиваете оригинальную прошивку самостоятельно у производителя, а **AULA S75 Pro Hub** локально собирает пропатченный флешер на вашем ПК из открытого исходного кода [`firmware_patcher/s75_patch.c`](firmware_patcher/s75_patch.c).

### Как безопасно установить Direct-GRAM v2.2

1. Скачайте официальный обновлятор **`S75 Pro Firmware.exe`** (версия **v1.03**) с сайта AULA.
2. Установите компилятор **Arm GNU Toolchain** (один раз — нужен только для сборки прошивки):
   - Через терминал Windows: `winget install Arm.GnuArmEmbeddedToolchain`
   - Или распакуйте портативный `xpack-arm-none-eabi-gcc` в папку `tools/` рядом с `AULA_S75_Pro_Hub.exe` — программа найдёт его автоматически.
3. В AULA S75 Pro Hub откройте вкладку **«⚡ Прошивка & Утилиты»**, укажите скачанный `S75 Pro Firmware.exe` и нажмите сборку патченного флешера — затем запустите созданный `*_patched_directgram.exe` при подключённой по USB клавиатуре.

### Многоуровневая защита от «окирпичивания»

- **Точная проверка SHA-256 (`v1.03`):** патчер сверяет криптографический хеш (`7ef0d72f267621beef543a8068602db253872a5a2a0291e4ccdb1a651e669e22`) и исходные опкоды всех 4 хуков.
- **Жёсткая блокировка чужих моделей:** прошивки от **AULA F108 Pro** и любых неизвестных ревизий автоматически отклоняются.
- **Автоматический бэкап ДО патчинга:** перед любыми изменениями в папку `backups/` сохраняется нетронутая копия стокового `.exe`, сырого `.bin` и их контрольных сумм `.sha256`.
- **Верификация дизассемблером Capstone:** каждый внедрённый ARM Thumb `BL`-переход и boot-маркер `55 55 AA AA` перепроверяются перед сборкой `.exe`.

### 🔄 100% безопасный откат на заводскую прошивку

В любой момент можно полностью вернуть клавиатуру в заводское состояние:
1. Закройте **AULA S75 Pro Hub** (в том числе из трея Windows).
2. Подключите клавиатуру напрямую по **USB-кабелю**.
3. Запустите оригинальный **`S75_Pro_Firmware.exe`** (или сохранённую резервную копию из `backups/`).

Подробная техническая документация по протоколу `04 90..98`, карте памяти Sonix SN32F290 и аппаратному восстановлению: **[`firmware_patcher/README_FIRMWARE.md`](firmware_patcher/README_FIRMWARE.md)**.

---

## 💎 Поддержать проект / Support

Проект разрабатывается и поддерживается **[ProZ](https://github.com/Prob-Z/aula-s-75-pro-hub)** на энтузиазме и полностью открыт под лицензией MIT.  
Все пожертвования идут напрямую на **оплату подписки Gemini AI**, чтобы можно было и дальше оперативно исправлять баги, развивать прошивку Direct-GRAM и добавлять новые виджеты и игры!

- **TON / USDT (сеть TON):**
  ```text
  UQDDDODDDpHlqGr4lxkNoOhpopPMk6BM-JZcK90nAyvadk1i
  ```

Спасибо каждому, кто поддерживает разработку и ставит ⭐ репозиторию!

---

## ❓ Частые вопросы (FAQ)

<details>
<summary><b>После прошивки перестал работать <code>Alt + Shift</code> или перепутались <code>Win</code> и <code>Alt</code>!</b></summary>

После обновления прошивки контроллер клавиатуры иногда сбрасывается в раскладку **Mac**.  
Просто нажмите **`Fn + W`** — клавиатура мгновенно вернётся в стандартный режим **Windows**, и `Alt + Shift` / `Win` снова заработают как обычно.

</details>

<details>
<summary><b>Как правильно сворачивать и закрывать программу (Системный трей)?</b></summary>

При нажатии на крестик **`✕`** окно сворачивается в **системный трей Windows** (возле часов), чтобы экран клавиатуры, виджеты и меню роллера продолжали работать в фоне.  
- Клик по иконке в трее — снова открыть окно.
- Правый клик по иконке → **«Выход»** — полностью завершить программу и вернуть стоковый экран клавиатуры.

</details>

<details>
<summary><b>Работает ли всё это по 2.4G-донглу или Bluetooth?</b></summary>

Высокоскоростной поток **Direct-GRAM (30–60 FPS)**, игры, зеркало экрана и живой эквалайзер работают **только по проводному USB-кабелю** (`0C45:800A`), поскольку радиоканал 2.4G-донгла аппаратно не поддерживает высокоскоростные bulk-пакеты экрана.  
Через **2.4G-донгл** доступны определение подключения, индикатор заряда батареи и синхронизация часов. При переключении клавиатуры в 2.4G/BT встроенный Watchdog автоматически возвращает стоковый экран.

</details>

<details>
<summary><b>Отказ от ответственности (Disclaimer)</b></summary>

**AULA S75 Pro Hub** — независимый некоммерческий open-source проект сообщества, никак не связанный с компаниями AULA, Tarantula или Sonix. Программное обеспечение предоставляется «как есть» (см. [`LICENSE`](LICENSE)). Несмотря на многоуровневую проверку SHA-256, блокировку несовместимых моделей и автоматическое резервное копирование, прошивку микроконтроллера вы выполняете на свой страх и риск.

</details>

---

## 🌐 English Summary

**AULA S75 Pro Hub** (by **@ProZ**) is an open-source Windows 10/11 companion app and **Direct-GRAM v2.2** firmware patcher for the **AULA S75 Pro** mechanical keyboard (Sonix SN32F290 MCU, 135×240 ST7789 TFT).

- **Why Direct-GRAM?** Stock firmware writes GIFs to external NOR Flash (causing flash wear and ~1–2 FPS limits). Direct-GRAM v2.2 streams frames directly over USB into the ST7789 GRAM at **30–60 FPS with zero NOR Flash wear**, using RLE compression (`04 98`, up to 10× faster), BatchRects (`04 97`), and a built-in **5-second Auto-Release Watchdog** that safely restores the stock screen & volume knob whenever the app exits or USB disconnects.
- **Features:** On-screen Russian rotary knob menu (`Fn + Knob Press`), **6 arcade games** (Roller Pong, Arkanoid, Tetris, Snake, 2048, Space Invaders) + **4 casino games** (Slots 777, Roulette, Dice 2D6, Blackjack 21), **PC Screen Mirror** (with 90° full-screen 16:9 rotation), **Media Player + Live Audio Visualizer** (Spotify, Yandex Music, browsers), **Weather / FX & Crypto Rates / PC Telemetry / Pomodoro / Custom GIFs**, Windows System Tray & UAC-free autostart, and **Flash Wear Guard** for stock users.
- **Quick Start:** Download `AULA_S75_Pro_Hub.exe` from **Releases**, connect your S75 Pro via USB cable, and launch. Or run from source (`pip install -r requirements.txt && python main.py`) and build your own `.exe` with `python build_exe.py`.
- **Safe Patching & Rollback:** Vendor firmware binaries are **not** included in this repo. Patch your own official `S75 Pro Firmware.exe` (v1.03, SHA-256 locked, F108 Pro blocked, automatic stock backup). Roll back to 100% stock anytime by running the original `S75_Pro_Firmware.exe` over USB. *(Tip: press `Fn + W` if your keyboard resets to Mac layout.)*
- **Support & License:** Licensed under **MIT**. Voluntary crypto donations (**TON / USDT-TON**: `UQDDDODDDpHlqGr4lxkNoOhpopPMk6BM-JZcK90nAyvadk1i`) fund the Gemini AI subscription powering ongoing bugfixes and new features.
