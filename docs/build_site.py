"""Builds index.html (English) and ru/index.html (Russian) from _page.html,
download/{mac,windows}/index.html from _download.html, and the user guide guide/index.html and
ru/guide/index.html from _guide.html with the app's own help text (src/countin/help.py), and the changelog
from _changelog.html and src/countin/changes.py.

    python3 docs/build_site.py

The template marks text with lang="en" / lang="ru"; each page keeps only its own language,
so search engines index two clean pages linked by hreflang.
"""

import html as htmllib
import importlib.util
import re
from pathlib import Path

DOCS = Path(__file__).resolve().parent

PAGES = {
    "en": {
        "out": "index.html",
        "url": "https://count-in.app/",
        "title": "Count-In — drum count-in and backing tracks for any song",
        "description": "Count-In finds a song's tempo and first downbeat, adds a drum count-in in front of it and can turn guitar and vocals down for a backing track. Free for macOS and Windows, works offline.",
        "og_title": "Count-In — a count-in for every song",
        "og_description": "A drum count-in that lands exactly on the first downbeat, and backing tracks without guitar or vocals. Free for macOS and Windows.",
        "og_image_alt": "Count-In app window with the waveform and the count-in clicks",
        "ld_description": "Finds a song's tempo and first downbeat, adds a sample-accurate drum count-in and turns guitar and vocals down for backing tracks.",
        "locale": "en_US", "locale_alt": "ru_RU",
        "other_lang": "ru", "other_url": "ru/", "other_label": "RU", "theme_label": "Switch theme",
        "og_image": "https://count-in.app/screenshots/social-preview.png",
        "ld_screenshot": "https://count-in.app/screenshots/main-light-en.png",
    },
    "ru": {
        "out": "ru/index.html",
        "url": "https://count-in.app/ru/",
        "title": "Count-In — отсчёт перед песней и минусовки без гитары и вокала",
        "description": "Count-In находит темп и первую долю песни, добавляет перед ней отсчёт палочками и убирает гитару и вокал для минусовки. Бесплатно для macOS и Windows, работает без интернета.",
        "og_title": "Count-In — отсчёт перед любой песней",
        "og_description": "Отсчёт палочками, который точно попадает в первую долю, и минусовки без гитары и вокала. Бесплатно для macOS и Windows.",
        "og_image_alt": "Окно Count-In с волной песни и кликами отсчёта",
        "ld_description": "Находит темп и первую долю песни, добавляет отсчёт с точностью до сэмпла и убирает гитару и вокал для минусовки.",
        "locale": "ru_RU", "locale_alt": "en_US",
        "other_lang": "en", "other_url": "../", "other_label": "EN", "theme_label": "Сменить тему",
        "og_image": "https://count-in.app/screenshots/social-preview-ru.png",
        "ld_screenshot": "https://count-in.app/screenshots/main-light.png",
    },
}

# Relative asset paths that need ../ on the /ru/ page
ASSET = re.compile(r'(?<=["\s,])(?=(?:screenshots/|demo/|promo/|download/|site\.css|site\.js|favicon\.png|apple-touch-icon\.png|icon\.png))')


def drop(html: str, lang: str) -> str:
    """Removes elements marked with the given lang, with their content."""
    html = re.sub(rf'<img\b[^>]*\blang="{lang}"[^>]*>\s*', "", html)
    return re.sub(rf'<(\w+)\b[^>]*\blang="{lang}"[^>]*>.*?</\1>\s*', "", html, flags=re.S)


def build() -> None:
    tpl = (DOCS / "_page.html").read_text()
    tpl = tpl.split("\n", 2)[0] + "\n" + tpl.split("\n", 2)[2]  # drop the template note
    for lang, p in PAGES.items():
        html = drop(tpl, "ru" if lang == "en" else "en")
        for k, v in p.items():
            html = html.replace("{{" + k + "}}", v)
        html = html.replace("{{lang}}", lang)
        assert "{{" not in html, "unfilled placeholder"
        if lang == "ru":
            html = ASSET.sub("../", html)
        html = html.replace("<!doctype html>\n", "<!doctype html>\n<!-- Generated from _page.html by build_site.py -->\n", 1)
        out = DOCS / p["out"]
        out.parent.mkdir(exist_ok=True)
        out.write_text(html)
        print("wrote", out.relative_to(DOCS))


def t(en: str, ru: str) -> str:
    return f'<span lang="en">{en}</span><span lang="ru">{ru}</span>'


APP = '<div class="item"><img class="app" src="/icon.png" alt="">{}</div>'
ARROW = '<span class="arrow">→</span>'

# Install steps per platform: a CSS illustration, then the English and Russian text
DOWNLOADS = {
    "mac": {
        "os_short": "Mac", "asset": "Count-In-macos-arm64.zip", "req": "macOS 14+ · Apple Silicon",
        "other_os": "Windows", "other_slug": "windows",
        "steps": [
            ('<div class="item"><div class="zip"></div>Count-In-macos-arm64.zip</div>' + ARROW + APP.format("Count-In.app"),
             "The zip is in your Downloads folder. Double-click it to unpack <b>Count-In.app</b>.",
             "Архив лежит в «Загрузках». Дважды щёлкните по нему, рядом появится <b>Count-In.app</b>."),
            (APP.format("Count-In.app") + '<span class="arrow">- - →</span><div class="item"><div class="folder"><span>A</span></div>'
             + t("Applications", "Программы") + "</div>",
             "Drag Count-In into Applications and open it. From Downloads it can't update itself.",
             "Перетащите Count-In в «Программы» и откройте. Из «Загрузок» программа не сможет обновляться."),
        ],
    },
    "windows": {
        "os_short": "Windows", "asset": "Count-In-windows-x64.zip", "req": "Windows 10/11 · x64",
        "other_os": "Mac", "other_slug": "mac",
        "steps": [
            ('<div class="item"><div class="zip"></div>Count-In-windows-x64.zip</div><div class="mock menu"><div>' + t("Open", "Открыть")
             + '</div><div class="on">' + t("Extract All…", "Извлечь все…") + "</div><div>" + t("Copy", "Копировать") + "</div></div>",
             "The zip is in your Downloads folder. Right-click it and choose <b>Extract All</b>.",
             "Архив лежит в «Загрузках». Щёлкните по нему правой кнопкой и выберите <b>Извлечь все</b>."),
            ('<div class="item"><div class="folder win"></div>Count-In</div><span class="arrow">- - →</span>'
             '<div class="item"><div class="folder win"></div>' + t("Documents", "Документы") + "</div>",
             "Move the Count-In folder somewhere permanent, such as Documents, and run <b>Count-In.exe</b>. Updates need a folder you can write to.",
             "Перенесите папку Count-In в постоянное место, например в «Документы», и запустите <b>Count-In.exe</b>. Для обновлений нужна папка с правом записи."),
            ('<div class="mock smartscreen"><b>' + t("Windows protected your PC", "Windows защитила ваш компьютер") + "</b><u>"
             + t("More info", "Подробнее") + '</u><span class="btn">' + t("Run anyway", "Выполнить в любом случае") + "</span></div>",
             "Windows warns about unsigned apps once. Click <b>More info</b>, then <b>Run anyway</b>.",
             "Windows один раз предупреждает о неподписанных программах. Нажмите <b>Подробнее</b>, затем <b>Выполнить в любом случае</b>."),
        ],
    },
}


def build_downloads() -> None:
    tpl = (DOCS / "_download.html").read_text()
    for slug, d in DOWNLOADS.items():
        steps = "\n".join(
            f'  <div><div class="ill">{ill}</div><div class="n">{i}.</div><p lang="en">{en}</p><p lang="ru">{ru}</p></div>'
            for i, (ill, en, ru) in enumerate(d["steps"], 1))
        fields = {**d, "steps": steps, "url": f"https://github.com/shurshun/count-in/releases/latest/download/{d['asset']}"}
        html = tpl
        for k, v in fields.items():
            html = html.replace("{{" + k + "}}", v)
        assert "{{" not in html, "unfilled placeholder"
        html = html.replace("<!doctype html>\n", "<!doctype html>\n<!-- Generated from _download.html by build_site.py -->\n", 1)
        out = DOCS / "download" / slug / "index.html"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html)
        print("wrote", out.relative_to(DOCS))


def _module(name: str):
    """A module of the app loaded by path: help.py and i18n.py need nothing outside the standard library."""
    spec = importlib.util.spec_from_file_location(name, DOCS.parent / "src" / "countin" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Screenshots shown under a help section, by its Russian title: (file, small)
GUIDE_IMAGES = {
    "Библиотека": [("library", False)],
    "Первая доля и темп": [("tempo", True)],
    "Отсчёт и метроном": [("count", True)],
    "Прослушивание и навигация": [("wave", False)],
    "Микшер и бэктрек": [("backing", False), ("busy", False)],
}

GUIDE = {
    "en": {"out": "guide/index.html", "url": "https://count-in.app/guide/", "home": "/", "sfx": "-en",
           "title": "Count-In guide — count-in, pauses and backing tracks",
           "description": "How to use Count-In: set the first downbeat and tempo, choose a count-in, loop a passage, change speed and key, fill pauses with a hi-hat and turn parts down for a backing track.",
           "heading": "How to use Count-In", "lead": "Open a song in Count-In 0.12.10 and press Space. Check that the orange “1” lands on the first downbeat. Drag across the waveform and choose Actions… → Play in a Loop to practise a passage on repeat.",
           "window_alt": "Count-In window with a selected pause",
           "other_lang": "ru", "other_url": "/ru/guide/", "other_label": "RU", "theme_label": "Switch theme"},
    "ru": {"out": "ru/guide/index.html", "url": "https://count-in.app/ru/guide/", "home": "/ru/", "sfx": "",
           "title": "Справка Count-In — отсчёт, паузы и минусовки",
           "description": "Как работать с Count-In: первая доля и темп, отсчёт, петля, скорость и тон, хай-хэт в паузах и минусовки без гитары и вокала.",
           "heading": "Как работать с Count-In", "lead": "Откройте песню в Count-In 0.12.10 и нажмите пробел. Проверьте, совпадает ли оранжевая «1» с первой сильной долей. Чтобы повторять фрагмент, выделите его на волне и выберите «Действия… → Играть по кругу».",
           "window_alt": "Окно Count-In с выбранной паузой",
           "other_lang": "en", "other_url": "/guide/", "other_label": "EN", "theme_label": "Сменить тему"},
}


def build_guide() -> None:
    sections, en = _module("help").HELP, _module("i18n").EN
    tpl = (DOCS / "_guide.html").read_text()
    tpl = tpl.split("\n", 2)[0] + "\n" + tpl.split("\n", 2)[2]  # drop the template note
    for lang, g in GUIDE.items():
        tr = (lambda x: en.get(x, x)) if lang == "en" else (lambda x: x)
        esc = lambda x: htmllib.escape(tr(x), quote=False)
        toc, body = [], []
        for i, (title, lines) in enumerate(sections, 1):
            toc.append(f'    <li><a href="#s{i}">{esc(title)}</a></li>')
            items = "\n".join(f"      <li>{esc(line)}</li>" for line in lines)
            fig = "".join(
                f'\n    <figure{" class=\"small\"" if small else ""}><img src="/guide/img/{name}{g["sfx"]}.png" '
                f'alt="{esc(title)}" loading="lazy"></figure>' for name, small in GUIDE_IMAGES.get(title, []))
            body.append(f'  <section id="s{i}">\n    <h2>{esc(title)}</h2>\n    <ul>\n{items}\n    </ul>{fig}\n  </section>')
        html = tpl
        for k, v in {**g, "lang": lang, "toc": "\n".join(toc), "sections": "\n".join(body)}.items():
            html = html.replace("{{" + k + "}}", v)
        assert "{{" not in html, "unfilled placeholder"
        html = html.replace("<!doctype html>\n", "<!doctype html>\n<!-- Generated from _guide.html by build_site.py -->\n", 1)
        out = DOCS / g["out"]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html)
        print("wrote", out.relative_to(DOCS))


MONTHS = {"en": "January February March April May June July August September October November December".split(),
          "ru": "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()}

CHANGELOG = {
    "en": {"out": "changelog/index.html", "url": "https://count-in.app/changelog/", "home": "/",
           "title": "Count-In changelog — what is new in each version",
           "description": "What changed in each Count-In release.",
           "heading": "What's new in Count-In", "lead": "Every release, newest first. The app updates itself.",
           "guide_label": "Guide", "latest": "Latest",
           "footer": 'Release downloads are on <a href="https://github.com/shurshun/count-in/releases">GitHub</a>.',
           "other_lang": "ru", "other_url": "/ru/changelog/", "other_label": "RU", "theme_label": "Switch theme"},
    "ru": {"out": "ru/changelog/index.html", "url": "https://count-in.app/ru/changelog/", "home": "/ru/",
           "title": "Что нового в Count-In — история версий",
           "description": "Что менялось в каждой версии Count-In.",
           "heading": "Что нового в Count-In", "lead": "Все версии, новые сверху. Программа обновляется сама.",
           "guide_label": "Справка", "latest": "Последняя",
           "footer": 'Файлы всех версий — на <a href="https://github.com/shurshun/count-in/releases">GitHub</a>.',
           "other_lang": "en", "other_url": "/changelog/", "other_label": "EN", "theme_label": "Сменить тему"},
}


def build_changelog() -> None:
    """changelog/index.html and ru/changelog/index.html from _changelog.html and src/countin/changes.py."""
    ch = _module("changes")
    tpl = (DOCS / "_changelog.html").read_text()
    tpl = tpl.split("\n", 2)[0] + "\n" + tpl.split("\n", 2)[2]
    for lang, g in CHANGELOG.items():
        i = 0 if lang == "en" else 1
        toc, body = [], []
        for n, (v, date, items) in enumerate(ch.RELEASES):
            sid = "v" + v.replace(".", "-")
            y, m, d = (int(x) for x in date.split("-"))
            day = f"{MONTHS[lang][m - 1]} {d}, {y}" if lang == "en" else f"{d} {MONTHS[lang][m - 1]} {y}"
            tag = f'\n        <span class="tag">{g["latest"]}</span>' if n == 0 else ""
            toc.append(f'    <li><a href="#{sid}">{v}</a></li>')
            lis = "\n".join(f"        <li>{ch.rich(it[i])}</li>" for it in items)
            body.append(f'    <section class="card release{" latest" if n == 0 else ""}" id="{sid}">\n'
                        f'      <header>\n        <h2>{v}</h2>\n        <time datetime="{date}">{day}</time>{tag}\n'
                        f'      </header>\n      <ul>\n{lis}\n      </ul>\n    </section>')
        html = tpl
        for k, v in {**g, "lang": lang, "toc": "\n".join(toc), "releases": "\n".join(body)}.items():
            html = html.replace("{{" + k + "}}", v)
        assert "{{" not in html, "unfilled placeholder"
        html = html.replace("<!doctype html>\n", "<!doctype html>\n<!-- Generated from _changelog.html by build_site.py -->\n", 1)
        out = DOCS / g["out"]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html)
        print("wrote", out.relative_to(DOCS))


if __name__ == "__main__":
    build()
    build_downloads()
    build_guide()
    build_changelog()
