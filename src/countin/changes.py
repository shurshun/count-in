"""What changed in each release, newest first. The site's changelog page and the app's "What's New" window read it.

Each item is (English, Russian); **bold** marks the lead words. Standard library only, so the site builder loads
it by path.
"""

import html
import re

RELEASES = [
    ("0.12.19.dev181", "2026-12-22", [
        ("**Dev.** All metronome improvements from 0.12.18 with cloud features enabled.",
         "**Dev.** Все улучшения метронома из версии 0.12.18 с поддержкой облачных функций."),
    ]),
    ("0.12.18", "2026-12-22", [
        ("**Cowbell.** Choose Hi-hat, Sticks or Cowbell on the metronome panel. Songs saved with Ping keep it. Right-click for all sounds.",
         "**Ковбелл.** На панели метронома теперь есть хай-хэт, палочки и ковбелл. В песнях с выбранным пингом звук сохранился. Все звуки доступны по правому щелчку."),
        ("**Live changes.** Switch sounds while playing and hear the new click on the next beat. Playback continues from the same position.",
         "**Смена звука.** Переключайте звук во время игры. Новый клик слышен со следующей доли, песня продолжает играть с того же места."),
        ("**Rhythm practice.** The waveform and the click now follow changes to silent bars and downbeats immediately during playback.",
         "**Внутренний ритм.** При изменении пропусков и включении режима «Только первая доля» клик и метки на волне обновляются сразу во время игры."),
    ]),
    ("0.12.18.dev180", "2026-12-22", [
        ("**Dev.** All desktop improvements from 0.12.17 with cloud features enabled.",
         "**Dev.** Все изменения версии 0.12.17 с поддержкой облачных функций."),
    ]),
    ("0.12.17", "2026-12-22", [
        ("**Rhythm practice.** Alternate bars with and without the click. Try downbeats only or lengthen the silent part each round.",
         "**Внутренний ритм.** Чередуйте такты с кликом и без него. Можно оставить только первую долю или увеличивать число тихих тактов с каждым повтором."),
        ("**Library.** Filter songs by tags, tempo or key. Save versions of song settings and move audio and notes in a .countin project.",
         "**Библиотека.** Ищите песни по тегам, темпу и тональности. Сохраняйте версии настроек и переносите аудио и заметки в проекте .countin."),
        ("**Recording.** Compare takes blind, replace a passage from another take or pan two performances apart. Recover an interrupted recording from a checkpoint.",
         "**Запись.** Сравнивайте дубли вслепую, заменяйте фрагмент из другого дубля или разводите две записи по панораме. После сбоя можно восстановить запись из аварийной копии."),
        ("**Live.** Prepare a set in advance, route the click and cues separately from the main mix and follow timed lyrics in full screen.",
         "**Live.** Подготовьте сет заранее, направьте клик и подсказки отдельно от основного микса и откройте текст песни на весь экран."),
        ("**Control.** Schedule MIDI preset and scene changes by bar and control playback from a phone on your local network.",
         "**Управление.** Назначайте смену MIDI-пресетов и сцен по тактам. Управляйте воспроизведением с телефона в локальной сети."),
        ("**Effects.** Render VST3 effects and, on Mac, Audio Units before playback or export. The optional plug-in host requires separate installation.",
         "**Эффекты.** Обрабатывайте дорожки перед прослушиванием и экспортом через VST3, а на Mac также через Audio Units. Обработчик плагинов устанавливается отдельно."),
        ("**Audio.** Improved playback preparation and added buffer tests and diagnostics for dropouts.",
         "**Звук.** Ускорили подготовку воспроизведения, добавили проверку размера буфера и диагностику пропусков звука."),
    ]),
    ("0.12.17.dev179", "2026-12-19", [
        ("**Dev.** Includes the library and status bar changes from 0.12.16.",
         "**Dev.** Обновлённая библиотека и строка состояния из 0.12.16."),
    ]),
    ("0.12.16", "2026-12-19", [
        ("**Library.** Hover over a card and click the circle in the top right to select several songs. Right-click a selected song to remove the selection from the library and Recents. Files, takes and song settings stay on disk.",
         "**Библиотека.** Чтобы выбрать несколько песен, нажимайте на кружки в правом верхнем углу карточек. Щёлкните правой кнопкой по выбранной песне и выберите «Убрать из библиотеки». Песни исчезнут из библиотеки и недавних. Файлы, дубли и настройки останутся на диске."),
        ("**Selection.** Search and filters no longer select a song automatically when only one result remains.",
         "**Выделение.** Поиск и фильтры больше не выделяют единственную найденную песню автоматически."),
        ("**Status bar.** Long messages now fit on one line. Hover to read the full text. The version, update button and Cancel control stay visible in compact windows.",
         "**Строка состояния.** Длинные сообщения занимают одну строку. Наведите указатель, чтобы прочитать текст целиком. Версия, кнопка обновления и отмена подготовки помещаются и в компактном окне."),
    ]),
    ("0.12.16.dev178", "2026-12-19", [
        ("**Dev.** Includes Record Spread and the mode switching fixes from 0.12.15.",
         "**Dev.** Разнесение гитар на вкладке «Запись» и исправления переключения режимов из 0.12.15."),
    ]),
    ("0.12.15", "2026-12-19", [
        ("**Record.** With stereo output and separated stems, select a saved Wet take and With mix. In B · Mix, enable both guitars, clear all solos and click Spread next to Audio. The original guitar moves 70% left and your take 70% right. Swap sides or turn Spread off to restore your manual pans.",
         "**Запись.** Выбери стереовыход, песню с разделёнными дорожками, записанный Wet и «С миксом». В режиме B · Микс включи обе гитары, отключи соло на всех дорожках и нажми «Разнести» рядом со «Звуком». Оригинал сместится на 70% влево, твоя гитара на 70% вправо. Кнопка ⇄ меняет стороны. Повторное нажатие «Разнести» возвращает ручную панораму."),
        ("**Mode switching.** Fixed a case where selecting Record, Reamp, Play or Mixer could change the highlighted button but leave the previous panel on screen.",
         "**Переключение режимов.** Исправили ошибку, при которой кнопка выбранного режима подсвечивалась, а на экране оставалась предыдущая панель."),
    ]),
    ("0.12.15.dev177", "2026-12-19", [
        ("**Dev.** Includes the Guitar Match, Library, Record and playback speed changes from 0.12.14.",
         "**Dev.** Все изменения Guitar Match, библиотеки, записи и скорости воспроизведения из 0.12.14."),
    ]),
    ("0.12.14", "2026-12-19", [
        ("**Library.** Tick songs to remove them from the library and recents. Files, takes and settings stay on disk. Adjust cover size with the slider.",
         "**Библиотека.** Отмечай песни галочками и убирай их из библиотеки и недавних. Файлы, дубли и настройки останутся на диске. Размер обложек меняется ползунком."),
        ("**Playback.** Added an 80% speed preset between 75% and 85%.",
         "**Воспроизведение.** Между 75% и 85% добавили кнопку 80%."),
        ("**Record.** Reuses prepared playback audio and prepares the backing at the interface sample rate in the background.",
         "**Запись.** На вкладке Record минусовка готовится в фоне с учётом частоты интерфейса. Готовый звук из кэша воспроизведения используется повторно."),
        ("**Fixes.** Guitar Match now analyses Wet · USB with direct monitoring. To hear the EQ, turn off direct monitoring on the interface and listen through Count-In.",
         "**Исправления.** Guitar Match теперь анализирует Wet · USB при прямом мониторинге. Чтобы услышать EQ, отключи прямой мониторинг на интерфейсе и включи прослушивание через Count-In."),
    ]),
    ("0.12.14.dev176", "2026-12-19", [
        ("**Library in Dev.** With cloud separation enabled, check the entire library for available stems and download them in one go. This does not start separation or spend credits.",
         "**Библиотека в Dev.** Включи облачное разделение, проверь всю библиотеку и скачай готовые дорожки одной кнопкой. Повторное разделение не запускается, лимит сохраняется."),
    ]),
    ("0.12.13", "2026-12-19", [
        ("**Installation.** Run Setup on Windows or drag Count-In to Applications from the DMG on Mac. Existing installations still update automatically.",
         "**Установка.** В Windows запусти мастер установки. На Mac открой DMG и перетащи Count-In в Applications. Установленные версии по-прежнему обновляются автоматически."),
        ("**Library.** Check which songs have stems on disk before starting local separation. Stable processes songs locally, even when Dev has a saved cloud key.",
         "**Библиотека.** Перед разделением проверь, для каких песен уже есть дорожки на диске. Stable обрабатывает песни локально, даже если в Dev сохранён ключ облака."),
        ("**Updates.** A button in the status bar shows when an update is ready. Related menu commands are grouped on Windows.",
         "**Обновления.** Когда обновление готово, в строке состояния появляется кнопка. Команды меню в Windows сгруппированы по назначению."),
        ("**Analysis.** A second model checks uncertain downbeats. More audio processing runs in Rust. On Mac you can choose FP32 or FP16 for local separation.",
         "**Анализ.** Вторая модель перепроверяет спорную первую долю. Больше расчётов выполняется на Rust. На Mac для локального разделения можно выбрать FP32 или FP16."),
        ("**Fixes.** Fixed a freeze when opening a menu while album artwork was loading.",
         "**Исправления.** Устранили зависание при открытии меню во время загрузки обложек."),
    ]),
    ("0.12.13.dev175", "2026-12-19", [
        ("**Local separation on Mac.** Choose Precise (FP32, the default) or Fast (FP16) in Settings → Separation and cache. The next job uses your choice. Each mode keeps its own stems within the same cache limit.",
         "**Разделение на Mac.** В настройках открой «Разделение и кэш» и выбери точный режим FP32 или быстрый FP16. По умолчанию включён FP32. Выбор действует со следующего задания. Дорожки хранятся отдельно для каждого режима в пределах общего лимита."),
        ("**First beat.** When the first downbeat is uncertain, a second model checks the intro and can suggest another starting point.",
         "**Первая доля.** Если начало такта определено неуверенно, вторая модель перепроверит вступление и может предложить другую точку старта."),
        ("**Faster analysis.** Rust now handles more of the work when finding the key, chords and lead guitar.",
         "**Быстрее анализ песен.** Перенесли часть расчётов для определения тональности, аккордов и соло-гитары на Rust."),
    ]),
    ("0.12.12", "2026-12-19", [
        ("**Playback.** Start on any count-in beat, switch speed sooner and try 95%. The beat grid follows fills more closely. Trim the intro and the count-in follows the first attack.",
         "**Воспроизведение.** Начинай с любой доли отсчёта, быстрее меняй скорость и попробуй 95%. Метроном точнее следует за сбивками. При обрезке вступления отсчёт подстраивается под первую атаку."),
        ("**Editing.** Set one tempo for the song or edit individual sections. Set selection edges with I and O, add fades and collapse cuts. Pauses now default to even clicks. Saved patterns are preserved.",
         "**Монтаж.** Задай темп для всей песни или отдельных участков. Ставь границы выделения клавишами I и O, добавляй фейды и сворачивай вырезанные участки. По умолчанию в паузах звучат ровные удары. Сохранённые настройки остаются в силе."),
        ("**Record and reamp.** Choose interface channels, record DI and Wet together or separately, compare takes and loop a DI through your processor. Compare both guitars with Guitar Match.",
         "**Запись и реампинг.** Выбирай каналы интерфейса, записывай DI и Wet вместе или по отдельности, сравнивай дубли и отправляй DI в процессор по кругу. Сравнить звучание гитар поможет Guitar Match."),
        ("**Mixer.** Your guitar has its own channel. Move a muted fader to bring a track back. Control playback in the EQ window.",
         "**Микшер.** У твоей гитары свой канал. Сдвинь ползунок приглушённой дорожки, чтобы включить её с новой громкостью. Управлять воспроизведением можно прямо в окне EQ."),
        ("**Library.** Separate songs locally in the background and set a cache limit. Count-In checks for ready stems before processing a song again.",
         "**Библиотека.** Разделяй песни локально в фоне и выбирай размер кэша. Перед повторным разделением программа проверяет, есть ли готовые дорожки."),
        ("**Save.** Edit file names and folders, sample rate, bit depth or MP3 bitrate in the export window. Fixed MP3 export with embedded artwork.",
         "**Сохранение.** Меняй имя, папку, частоту дискретизации, разрядность или битрейт MP3 в окне экспорта. Исправили сохранение MP3 с обложками."),
    ]),
    ("0.12.12.dev171", "2026-12-18", [
        ("**Tempo and meter.** Edit the BPM below the tempo track and preview the beat grid. Set one tempo for the entire song without losing meter changes.",
         "**Темп и размер.** Меняй BPM прямо под темпо-треком и проверяй сетку на волне. Можно задать единый темп на всю песню с сохранением смен размера."),
        ("**Pauses.** Tap the tempo with Space or type it directly. Choose the number of beats per bar with one click.",
         "**Паузы.** Настучи темп пробелом или введи число. Количество долей в такте можно выбрать одним нажатием."),
        ("**Editing.** Set selection edges separately with I and O, add fades and collapse cut regions.",
         "**Монтаж.** Задавай границы выделения по отдельности клавишами I и O, добавляй фейды и сворачивай вырезанные участки."),
        ("**Library.** Separate songs locally in the background. Ready tracks are skipped when you resume. Adjust the stem cache limit in Settings.",
         "**Библиотека.** Разделяй песни локально в фоне. При повторном запуске готовые дорожки пропускаются. Лимит кэша дорожек можно изменить в настройках."),
        ("**Fixes.** Fixed MP3 export with embedded artwork and a tempo field error when closing an editor quickly.",
         "**Исправления.** Исправили экспорт MP3 с обложками и ошибку поля BPM при быстром закрытии редактора."),
    ]),
    ("0.12.12.dev170", "2026-12-18", [
        ("**Playback.** Try the new 95% speed button. Count-In prepares audio ahead of playback so you can start during the count-in and switch speeds sooner.",
         "**Воспроизведение.** Добавили кнопку 95%. Программа готовит звук с опережением, чтобы быстрее запускать песню с любой доли отсчёта и менять скорость."),
        ("**Tempo and count-in.** Improved beat tracking around fills and tempo changes. Trim the intro to the first attack and the count-in follows the new start.",
         "**Темп и отсчёт.** Метроном точнее следует за ударными после сбивок и на сменах темпа. Если обрезать вступление до первой атаки, отсчёт подстроится под новое начало."),
        ("**Save.** Edit the name and choose a folder directly in the export window. Use it once or remember your settings. Choose a sample rate and bit depth or MP3 bitrate.",
         "**Сохранение.** Меняй имя и папку прямо в окне экспорта. Папку можно выбрать разово или запомнить. Доступны частота дискретизации и разрядность или битрейт MP3."),
        ("**Mixer and EQ.** Move a muted fader to bring the track back at the new level. Control playback directly in the EQ window.",
         "**Микшер и EQ.** Сдвинь ползунок приглушённой дорожки, чтобы включить её с новой громкостью. В окне эквалайзера появились кнопки управления воспроизведением."),
        ("**Reamp.** Compare both guitars on separate tracks, spread them across the stereo field and open Guitar Match when you need it.",
         "**Реампинг.** Сравнивай гитары на отдельных дорожках, разведи их по панораме и открывай Guitar Match, когда нужно подобрать звук."),
    ]),
    ("0.12.12.dev169", "2026-12-17", [
        ("**Record.** Capture dry (DI) and processed (Wet) guitar together or use either input alone. Listen back to Wet by default, compare takes and trim silence. The backing and click stay out of the recording.",
         "**Запись.** Записывай чистую (DI) и обработанную (Wet) гитару вместе или по отдельности. Если есть Wet, он звучит первым при прослушивании. Можно сравнить дубли и обрезать тишину. Микс и клик в запись не попадут."),
        ("**Reamp.** Loop a take through your processor and compare it with the original guitar. Switching between DI and Wet keeps your place.",
         "**Реампинг.** Зацикли дубль, пропусти его через процессор и сравни с оригинальной гитарой. Переключение DI и Wet сохраняет позицию."),
        ("**Mixer.** Your guitar has its own channel. Adjust track or mix EQ, listen to an isolated frequency band and save presets.",
         "**Микшер.** У твоей гитары появился отдельный канал. Настрой эквалайзер дорожки или всего микса, прослушай отдельную полосу и сохрани пресет."),
        ("**Audio devices.** Choose input and output channels. When your interface is disconnected, playback can use the system output without changing recording settings.",
         "**Аудиоустройства.** Выбери каналы входа и выхода. При отключении интерфейса песня играет через системный выход, а настройки записи сохраняются."),
    ]),
    ("0.12.11", "2026-12-15", [
        ("**Waveform tips.** The tip on the left now adapts to the available space as you resize the window or when the text changes.",
         "**Подсказки на волне.** Карточка слева подстраивается под длину текста и высоту волны. Если места совсем мало, наведи курсор на индикатор обработки."),
        ("**Recent songs.** Open a song from its card on the start screen. The last song you opened is on the left. If the row fills up, click … to see the rest in Library → Recent.",
         "**Недавние песни.** На стартовом экране появились карточки с обложками. Последняя открытая песня находится слева. Если все карточки не помещаются, нажми «…», чтобы перейти в «Библиотека → Недавние»."),
        ("**Sharper covers.** Count-In loads album art in the background and saves a larger thumbnail for the library and start screen. Covers appear as they load, even with the library open.",
         "**Чёткие обложки.** Count-In загружает обложки в фоне и сохраняет их в более высоком разрешении для библиотеки и стартового экрана. Картинки появляются по мере загрузки, даже если библиотека уже открыта."),
        ("**Close button.** Look for Close at the bottom left of the library, settings and other windows. You can also press Esc.",
         "**Кнопка «Закрыть».** В библиотеке, настройках и других окнах она теперь слева внизу. По-прежнему можно нажать Esc."),
    ]),
    ("0.12.10", "2026-12-15", [
        ("**One library for all your songs.** Click Library next to Open to see recent songs, downloads and favourites. You can open downloaded files offline.",
         "**Единая библиотека.** Рядом с кнопкой «Открыть» появилась «Библиотека». В ней собраны недавние, скачанные и избранные песни. Скачанные файлы можно открывать без интернета."),
        ("**Find a recording.** Search by artist, title or album. Sort by date, artist, title or audio quality. Select a song to see its format, sample rate, bit depth or bitrate and duration.",
         "**Поиск и качество записи.** Ищи по исполнителю, названию или альбому. Сортируй по дате, исполнителю, названию или качеству. Выбери песню, чтобы увидеть формат, частоту дискретизации, разрядность или битрейт и длительность."),
        ("**Identical copies share a card.** All files stay on disk. Count-In reads track details in the background and reuses them until the file changes.",
         "**Одна карточка для одинаковых копий.** Все файлы остаются на диске. Программа читает сведения о песнях в фоне и запоминает их до следующего изменения файла."),
    ]),
    ("0.12.9", "2026-12-15", [
        ("**Interface scale.** On smaller screens, choose 80%, 90% or 100% at startup. Count-In suggests 90% and remembers your choice. If you already set a scale, it stays in place.",
         "**Масштаб интерфейса.** На небольших экранах при запуске можно выбрать 80%, 90% или 100%. Count-In предлагает 90% и запоминает выбор. Если ты уже настроил масштаб, он сохранится."),
        ("**Restart when ready.** Apply the new scale now and reopen the files you launched with, or wait until the next start. You can change the scale later in Settings → Interface.",
         "**Перезапуск на выбор.** Примени масштаб сразу или при следующем запуске. При перезапуске программа откроет переданные ей файлы. Изменить масштаб можно в разделе «Настройки → Интерфейс»."),
    ]),
    ("0.12.8", "2026-12-14", [
        ("**Speed trainer.** Click Trainer above the waveform. Pick a starting speed, target, step, passes and rest time. The button shows your speed and goal. Click it again to adjust or stop training.",
         "**Тренажёр скорости.** Нажми «Тренажёр» над волной. Задай начальную скорость, цель, шаг, число повторов и перерыв. Кнопка показывает текущую скорость и цель. Нажми ещё раз, чтобы изменить настройки или остановиться."),
        ("**Practice routines.** Put several passages in a queue and set the speeds and repeat count for each. Playback speed now goes up to 150%.",
         "**Сценарии репетиций.** Собери очередь из нескольких фрагментов. Для каждого задай скорость и число повторов. Теперь песню можно ускорить до 150%."),
        ("**Library and set lists.** Find recent songs by title or artist, save a set for a gig and see how much time you spent practising each song.",
         "**Библиотека и сет-листы.** Находи песни по названию или исполнителю, сохраняй программу концерта и смотри, сколько времени занимался с каждой песней."),
        ("**Track EQ and mix snapshots.** Adjust bass, mids and treble for each instrument. Save different mixes for the same song and switch between them.",
         "**Эквалайзер и варианты микса.** Настраивай низкие, средние и высокие частоты каждого инструмента. Сохраняй несколько вариантов микса для одной песни и переключайся между ними."),
        ("**Record takes.** Record your part at the original speed and pitch. Listen to the take alone or with the backing track and export a WAV file.",
         "**Запись дублей.** Записывай свою партию в исходном темпе и тональности песни. Слушай дубль отдельно или с минусовкой и сохраняй в WAV."),
        ("**Hands-free practice.** Assign keyboard shortcuts or MIDI pedal commands to playback, looping, speed and song changes. Use the mini player to keep controls close while reading a score.",
         "**Управление с педали.** Назначь клавиши или команды MIDI-педали для запуска, повтора, смены скорости и перехода между песнями. В мини-плеере кнопки остаются под рукой, пока читаешь ноты."),
        ("**Waveform and status.** Edit a selection with the toolbar above it. Toggle chords in Settings or View. The indicator next to the version appears only during background work.",
         "**Волна и статус.** Действия с фрагментом появились прямо над выделением. Аккорды можно скрыть в настройках или в меню «Вид». Рядом с версией видны только активные фоновые задачи."),
    ]),
    ("0.12.7", "2026-12-14", [
        ("**Practice view.** See the cover, song details and key at a glance. The playback clock pulses with "
         "the count-in. Use the View menu to choose the practice overlays.",
         "**Экран репетиции.** Вверху видны обложка, сведения о записи и тональность. Во время отсчёта "
         "индикатор рядом с таймером показывает доли. Дополнительные подсказки включаются в меню «Вид»."),
        ("**Mixer.** Pan instruments and the click independently. Double-click a pan control to centre it. "
         "Quiet tracks are hidden automatically and can be restored in the track selector.",
         "**Микшер.** Настраивай баланс инструментов и клика по отдельности. Двойной щелчок возвращает "
         "баланс в центр. Тихие дорожки скрываются автоматически. Их можно вернуть в списке дорожек."),
        ("**Playback speed.** Choose a preset or enter a percentage. Count-In can start playing from a "
         "prepared opening while it processes the full song. Previously prepared speeds are cached.",
         "**Скорость.** Выбери готовое значение или введи процент вручную. Когда это возможно, воспроизведение "
         "начинается с готового начала песни, пока программа обрабатывает запись целиком. Программа сохраняет "
         "подготовленный звук для повторного использования."),
        ("**Song settings.** Set defaults for new songs and keep individual settings for each recording. "
         "Remove a Guitar Pro import in one step to restore the previous tempo grid.",
         "**Настройки песни.** Задай значения по умолчанию для новых песен и сохраняй отдельные настройки "
         "для каждой записи. Импорт Guitar Pro можно удалить целиком и вернуть прежнюю сетку темпа."),
    ]),
    ("0.12.6", "2026-12-13", [
        ("**Short loops.** When you slow down a loop, Count-In processes the section with a little audio "
         "on either side. Returning to a recent speed can reuse the prepared audio.",
         "**Короткие петли.** При замедлении петли Count-In обрабатывает участок с небольшим запасом по краям. "
         "Если вернуться к недавней скорости, программа может использовать уже подготовленный звук."),
        ("**Editing.** Loops and edits have separate lanes. Click a block to change a loop, "
         "reset a section speed or restore a cut.",
         "**Монтаж.** У петли и правок теперь отдельные полосы. Нажми на блок, чтобы изменить петлю, "
         "сбросить скорость участка или вернуть вырезанный фрагмент."),
        ("**Mixer and layout.** Click a level to type a value or double-click a slider to reset it to 0 dB. "
         "Collapse unused panels and choose an interface scale from 80% to 125% in Preferences.",
         "**Микшер и интерфейс.** Нажми на значение громкости, чтобы ввести его вручную. "
         "Двойной щелчок по ползунку вернёт 0 дБ. Панели можно свернуть, а в настройках выбрать масштаб от 80% до 125%."),
        ("**Lower memory use.** Key detection and loudness measurement work in smaller batches. "
         "On Windows, background audio processes start without loading the editor.",
         "**Меньше расход памяти.** Определение тональности и измерение громкости идут небольшими порциями. "
         "На Windows фоновые процессы обработки звука запускаются без загрузки редактора."),
        ("**Cache controls.** Clear analysis, playback audio or stems separately without losing song edits.",
         "**Управление кэшем.** Анализ, звук для воспроизведения и дорожки можно очищать отдельно. "
         "Правки песен сохраняются."),
    ]),
    ("0.12.5", "2026-12-11", [
        ("**Current loop controls.** Right-click the loop on the waveform to see its speed, turn repeat "
         "on or off, set a separate speed or remove the loop. The same controls appear in Loops.",
         "**Управление текущей петлёй.** Правый щелчок внутри петли показывает её скорость. "
         "Там же можно включить или выключить повтор, задать отдельную скорость или удалить петлю. "
         "Эти команды также доступны в меню «Петли»."),
        ("**Reset section speed.** Right-click a speed block on the waveform to reset it without first "
         "selecting a range.",
         "**Сброс скорости участка.** Скорость можно сбросить правым щелчком по блоку на волне. "
         "Предварительное выделение не требуется."),
    ]),
    ("0.12.4", "2026-12-06", [
        ("**Lighter playback.** CPU-intensive audio preparation waits until playback stops. "
         "When Play needs more time, Count-In shows the current stage and an estimate when available.",
         "**Щадящее воспроизведение.** Тяжёлая подготовка аудио выполняется, пока музыка на паузе. "
         "Если нужно подождать перед Play, Count-In покажет текущий этап и оценку оставшегося времени."),
        ("**More room on small screens.** Drag the divider below the overview to resize the waveform. "
         "Scroll the lower panel to reach all controls. Count-In remembers the pane sizes.",
         "**Больше места на небольших экранах.** Потяните разделитель под мини-волной, чтобы изменить её высоту. "
         "Нижнюю панель можно прокручивать. Count-In запоминает размеры панелей."),
    ]),
    ("0.12.3", "2026-12-06", [
        ("**Selection and loop handles.** Drag either end of an existing range to fine-tune it. "
         "The loop has its own handles below the waveform and can be resized during playback. "
         "Hold Option/Alt to move freely between beats.",
         "**Ручки выделения и петли.** Подправляйте начало и конец уже выделенного участка. "
         "Петля редактируется за ручки на нижней полосе даже во время воспроизведения. "
         "С Option/Alt края двигаются свободно между долями."),
        ("**Waveform context menu.** Right-click inside an existing selection to open its actions. "
         "Add, edit or remove hi-hat pauses from the menu.",
         "**Контекстное меню волны.** Правый щелчок внутри выделения открывает его действия. "
         "Паузы с хай-хэтом можно добавить, настроить или убрать через меню."),
    ]),
    ("0.12.2", "2026-12-06", [
        ("**Faster playback.** Audio is prepared in the background and reused for playback and seeking. "
         "Speed changes keep the current playback position.",
         "**Быстрее воспроизведение.** Аудио готовится в фоне и используется повторно при запуске и перемотке. "
         "При смене скорости сохраняется текущая позиция."),
        ("**Smoother zoom.** Waveform and grid redraws do less work during playback, and the zoom buttons keep "
         "the playhead in view.",
         "**Плавнее зум.** Волна и сетка требуют меньше работы при отрисовке во время игры, а кнопки зума "
         "держат плейхед в кадре."),
        ("**Guitar Pro.** Align bars to detected downbeats and remove an import from a saved song. "
         "Choose which imported section names to remove.",
         "**Guitar Pro.** Подгоняйте такты по сильным долям записи и удаляйте импорт у сохранённой песни. "
         "Можно выбрать, какие импортированные метки убрать."),
        ("**Guitar and clicks.** Experimental lead-guitar reduction uses the separated guitar stem and can be "
         "toggled during playback. Closed hi-hat is the new default count-in sound.",
         "**Гитара и отсчёт.** Экспериментальное приглушение соло использует гитарную дорожку и "
         "переключается на ходу. По умолчанию отсчёт звучит закрытым хай-хэтом."),
    ]),
    ("0.12.0", "2026-11-30", [
        ("**Guitar Pro import.** Bring in tempo, time signatures and section names. Align the score to the audio "
         "by its first bar and, optionally, a second bar near the end.",
         "**Импорт Guitar Pro.** Перенесите темп, размеры и названия частей. Привяжите табулатуру к аудио по "
         "первому такту и при желании уточните привязку вторым тактом ближе к концу."),
        ("**Section markers.** Add a marker with + Marker or M. Click a section name on the overview waveform "
         "to jump to its start. Select several tempo sections to merge them from the context menu.",
         "**Метки частей.** Добавьте метку кнопкой «+ Метка» или клавишей M. Щёлкните по названию на мини-волне "
         "для перехода к началу части. Несколько участков темпотрека можно объединить через контекстное меню."),
        ("**Selection and editing.** Drag on the waveform to select by beat, with scrolling at the edges. "
         "Option/Alt frees the snap, Esc clears the range and Shift+End selects to the end. Enter exact bounds, "
         "trim or cut audio, preview a cut, or export a selection with a count-in.",
         "**Выделение и монтаж.** Потяните по волне для выделения по долям с прокруткой у краёв. "
         "Option/Alt отключает привязку, Esc снимает выделение, Shift+End выделяет до конца. "
         "Границы можно ввести вручную, звук подрезать или вырезать, стык прослушать, а фрагмент сохранить с отсчётом."),
        ("**Practice passages.** Set a different playback speed for a passage or save a named loop with its speed. "
         "In looped Tap Tempo, Space records taps silently, the automatic click starts after two beats, "
         "and ÷2 and ×2 adjust the measured tempo.",
         "**Репетиция фрагментов.** Задайте отдельную скорость участку или сохраните именованную петлю со скоростью. "
         "В Tap Tempo пробел беззвучно отмечает долю, автоматический клик вступает через две доли, "
         "а ÷2 и ×2 меняют измеренный темп."),
        ("**Pauses and count-ins.** Move pause edges by beat and delete a pause from the waveform. "
         "Give pauses their own click settings and use the end of a pause for a count-in in the next section's tempo and meter.",
         "**Паузы и отсчёт.** Двигайте края пауз по долям и удаляйте паузы прямо на волне. "
         "Для пауз есть свои настройки клика, а в конце можно добавить отсчёт в темпе и размере следующего участка."),
        ("**Playback and updates.** Pause, seek and press Play to reuse prepared audio when it covers the new position. "
         "Open existing audio downloads from File. Choose an update channel in Settings.",
         "**Воспроизведение и обновления.** После паузы и перемотки Play использует готовое аудио, если "
         "новая позиция в него входит. Скачанные файлы можно открыть из меню «Файл», канал обновлений выбрать в настройках."),
    ]),
    ("0.11.0", "2026-11-22", [
        ("**Editable tempo track.** Review automatically detected sections, then click the BPM and meter badge "
         "to edit a section. Changes, grid offsets and hi-hat fills are saved with the song.",
         "**Темпотрек.** Проверьте автоматически найденные участки и нажмите на плашку BPM и размера, "
         "чтобы отредактировать участок. Правки, сдвиги сетки и заполнение хай-хэтом сохраняются с песней."),
        ("**Tap Tempo in a loop.** Each press of Space plays a click. After two missed beats, the metronome "
         "continues in the tapped tempo. Apply updates the selected passage.",
         "**Tap Tempo в петле.** Каждый пробел звучит как клик. Через две пропущенные доли метроном "
         "продолжает в настуканном темпе. «Применить» обновляет выбранный фрагмент."),
        ("**Pickups and playback.** Count-In checks the first full bar against later bars. Home moves to the "
         "first count-in click, and Play reuses the prepared audio when possible.",
         "**Затакт и воспроизведение.** Count-In проверяет первый полный такт по следующим тактам. "
         "Home возвращает к первому клику, а Play по возможности использует готовое аудио."),
        ("**Separate click sounds.** Count-in and whole-song metronome have independent sounds and levels. "
         "The defaults are sticks for count-in and closed hi-hat for the metronome, both at 0 dB.",
         "**Раздельный звук клика.** У отсчёта и метронома на всю песню свои звук и громкость. "
         "По умолчанию отсчёт звучит палочками, метроном — закрытым хай-хэтом, оба на 0 дБ."),
        ("**Manual control when detection is uncertain.** If a reliable rhythm cannot be found, the audio "
         "still opens and the BPM and first downbeat can be set manually.",
         "**Ручная настройка при слабом сигнале.** Если программа не нашла устойчивый ритм, аудио всё равно "
         "открывается. BPM и первую долю можно задать вручную."),
    ]),
    ("0.10.0", "2026-11-19", [
        ("**Loop and speed trainer.** Select bars and loop them; the trainer raises the speed by 5% every two passes "
         "up to 100%. Speed now goes down to 50%.",
         "**Петля и тренажёр скорости.** Выделите такты и зациклите их, а тренажёр поднимает скорость на 5% каждые "
         "два прохода до 100%. Скорость теперь опускается до 50%."),
        ("**Key.** The app detects the song's key and shows it in the header. The new Key control shifts the song "
         "by up to ±6 semitones and keeps the tempo.",
         "**Тональность.** Программа определяет тональность песни и показывает её в шапке. Новая настройка «Тон» "
         "сдвигает песню на ±6 полутонов и не меняет темп."),
        ("**Solo and +6 dB.** Every part has a solo button, and its slider now goes up to +6 dB. The click is its "
         "own part with mute and solo.",
         "**Соло и +6 дБ.** У каждой дорожки есть кнопка соло, а ползунок поднимается до +6 дБ. Клик стал отдельной "
         "дорожкой с выключением и соло."),
        ("**Markers and bars.** Bar numbers on the ruler, Go to Bar, named section markers (M, keys 1–9). "
         "Markers also go into tempo.mid.",
         "**Маркеры и такты.** Номера тактов на линейке, переход к такту, именованные маркеры частей "
         "(M, клавиши 1–9). Маркеры попадают и в tempo.mid."),
        ("**Song memory and undo.** Tempo, the 1, pauses, levels, speed, click and loop come back when a song "
         "reopens. Edits to tempo, the 1, pauses and markers can be undone.",
         "**Память песни и отмена.** Темп, «1», паузы, уровни, скорость, клик и петля возвращаются при повторном "
         "открытии песни. Правки темпа, «1», пауз и маркеров можно отменить."),
        ("**Set list.** Open several songs and switch with N and P or a page-turner pedal.",
         "**Сет-лист.** Откройте несколько песен и переключайтесь клавишами N и P или педалью-перелистывателем."),
        ("**Stage mix and even loudness.** A backing track with the click alone on the left channel, click.wav in "
         "the multitrack export, and an option to save at −14 LUFS.",
         "**Сценический микс и ровная громкость.** Бэктрек с кликом отдельно в левом канале, click.wav в "
         "многодорожечном экспорте и сохранение на −14 LUFS."),
        ("**Faster and smoother.** Seeking is instant, slowed playback no longer freezes the window, and the "
         "song click turns on and off during playback without a pause.",
         "**Быстрее и плавнее.** Перемотка мгновенная, замедление больше не подвешивает окно, а клик на всю песню "
         "включается и выключается на ходу без паузы."),
        ("**New header.** The song, its key and file, and the output volume with the file buttons sit in three "
         "cards. Recent files appear on the start screen.",
         "**Новая шапка.** Песня, её тональность и файл, громкость вывода и кнопки файла стоят в трёх карточках. "
         "На стартовом экране появились недавние файлы."),
        ("**Windows.** Separation runs on the graphics card with the most memory, and falls back to the processor "
         "if the card fails mid-song.",
         "**Windows.** Разделение идёт на видеокарте с наибольшей памятью, а если она сбоит посреди песни, работа "
         "переходит на процессор."),
        ("Help → What's New shows this list, and it opens once after an update.",
         "«Справка» → «Что нового» показывает этот список, а после обновления он открывается сам один раз."),
    ]),
    ("0.9.1", "2026-11-18", [
        ("**Click through the whole song.** A checkbox in the Count-in card keeps the click going on every beat to "
         "the end. Pick its sound (metronome, sticks, cowbell, ping or hi-hat) and level.",
         "**Клик на всю песню.** Флажок в карточке «Отсчёт» продолжает клик на каждую долю до конца песни. Можно "
         "выбрать звук (метроном, палочки, ковбелл, пинг или хай-хэт) и громкость."),
        ("**New build-up.** Eighths only over the second half of the last bar, each hit louder than the one before.",
         "**Новое нарастание.** Восьмые только во второй половине последнего такта, каждый удар громче предыдущего."),
        ("**Playback to the end.** The preview plays the whole song, and slowed playback is prepared about four "
         "times faster.",
         "**Прослушивание до конца.** Предпросмотр играет всю песню, а замедленное прослушивание готовится примерно "
         "в четыре раза быстрее."),
        ("**Clicks never clip**, and the audio output follows the system device without a restart.",
         "**Клики не перегружают звук**, а вывод звука следует за системным устройством без перезапуска."),
    ]),
    ("0.8.2", "2026-11-18", [
        ("**Separation works on macOS 14.** The app now asks for macOS 14 or later.",
         "**Разделение работает на macOS 14.** Программе нужна macOS 14 или новее."),
    ]),
    ("0.8.1", "2026-11-18", [
        ("**Signed and notarized for macOS.** No more trip to Privacy & Security on first launch.",
         "**Подпись и нотаризация для macOS.** При первом запуске больше не нужно идти в «Конфиденциальность и "
         "безопасность»."),
    ]),
    ("0.8.0", "2026-11-17", [
        ("**Multitrack export for your DAW.** Every part as a 32-bit WAV plus the click and a tempo map as MIDI, all "
         "starting at bar 1.",
         "**Многодорожечный экспорт для DAW.** Каждая дорожка в 32-битном WAV, клик и темп-карта в MIDI, всё "
         "начинается с первого такта."),
        ("**New save dialog** with the output format, readable buttons with any accent colour, and Help → Report a "
         "Problem.",
         "**Новый диалог сохранения** с форматом файла, читаемые кнопки при любом акцентном цвете и «Справка» → "
         "«Сообщить о проблеме»."),
    ]),
    ("0.7.2", "2026-11-15", [
        ("Download speed and time left while the models download.",
         "Скорость и оставшееся время при загрузке моделей."),
    ]),
    ("0.7.1", "2026-11-15", [
        ("**Model download fixed** on a Mac, and Help opens the user guide on the site.",
         "**Исправлена загрузка моделей** на Mac, а «Справка» открывает руководство на сайте."),
    ]),
    ("0.7.0", "2026-11-15", [
        ("**Pauses get a hi-hat** with a build-up into the band's entry.",
         "**В паузах звучит хай-хэт** с нарастанием к вступлению группы."),
        ("**Five parts.** Guitar, vocals, bass, drums and piano each get a slider and a mute button.",
         "**Пять дорожек.** Гитара, вокал, бас, барабаны и клавишные, у каждой ползунок и кнопка выключения."),
        ("**Slow it down** to 80% with the pitch kept.",
         "**Замедление** до 80% без изменения высоты."),
        ("**Separation on the GPU, in the background**, and a song separated once opens instantly next time.",
         "**Разделение на видеокарте и в фоне**, а уже разделённая песня в следующий раз открывается сразу."),
        ("**New editor** with a transport bar, mini-map and Help window, and a smaller app with models downloaded "
         "once.",
         "**Новый редактор** с панелью транспорта, мини-картой и справкой, а программа стала меньше, модели "
         "загружаются один раз."),
    ]),
    ("0.6.2", "2026-11-15", [
        ("**Mute buttons** beside the Guitar and Vocals sliders.",
         "**Кнопки выключения** рядом с ползунками гитары и вокала."),
    ]),
    ("0.6.1", "2026-11-15", [
        ("The system accent colour in light mode.",
         "Системный акцентный цвет в светлой теме."),
    ]),
    ("0.6.0", "2026-11-14", [
        ("**Automatic updates.** The app downloads a new version in the background and installs it on restart.",
         "**Автообновление.** Программа скачивает новую версию в фоне и ставит её при перезапуске."),
    ]),
    ("0.5.1", "2026-11-13", [
        ("The update badge sits neatly beside the version.",
         "Значок обновления аккуратно стоит рядом с версией."),
    ]),
    ("0.5.0", "2026-11-13", [
        ("The folder opens with the new file selected after a save.",
         "После сохранения открывается папка с выделенным файлом."),
    ]),
    ("0.4.1", "2026-11-13", [
        ("The update check works in the released app.",
         "Проверка обновлений работает в собранной программе."),
    ]),
    ("0.4.0", "2026-11-13", [
        ("**English and Russian interface**, light and dark app icon.",
         "**Английский и русский интерфейс**, светлая и тёмная иконка."),
    ]),
    ("0.3.0", "2026-11-13", [
        ("One track at a time with Open, Preview and Save, Space to play, and Preferences.",
         "Один трек за раз с кнопками «Открыть», «Прослушать» и «Сохранить», пробел для воспроизведения и "
         "настройки."),
    ]),
    ("0.2.0", "2026-11-13", [
        ("Light and dark app icons.",
         "Светлая и тёмная иконки программы."),
    ]),
    ("0.1.0", "2026-11-13", [
        ("**First release.** Drum count-in before the first downbeat, backing tracks without guitar or vocals, "
         "mp3, FLAC, ALAC and WAV with tags kept.",
         "**Первый релиз.** Барабанный отсчёт перед первой долей, минусовки без гитары и вокала, mp3, FLAC, ALAC и "
         "WAV с сохранением тегов."),
    ]),
]


def version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def rich(text: str) -> str:
    """Escapes text for HTML and turns **bold** into <b>."""
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(text, quote=False))


def since(seen: str, current: str) -> list:
    """Releases newer than `seen`, up to `current`."""
    def key(version):
        dev = re.search(r"\.dev(\d+)", version)
        return (*version_key(version), int(dev[1]) if dev else float("inf"))
    return [r for r in RELEASES if key(seen) < key(r[0]) <= key(current)
            and (".dev" in current or ".dev" not in r[0])]
