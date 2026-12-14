"""Two-sided A4 М-2. Leave the reverse of the detachable stub empty."""
from datetime import date
from io import BytesIO

from num2words import num2words
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from api import ElbaError
from invoice import font

WIDTH, HEIGHT = A4
LEFT, RIGHT, BOTTOM = 34, WIDTH - 34, HEIGHT - 34
SPAN = RIGHT - LEFT
REGULAR, BOLD = "ElbaSans", "ElbaBold"


def _one(n):
    return n % 10 == 1 and n % 100 != 11


def _words(quantity, unit):
    whole, _, fraction = quantity.partition(".")
    if not fraction:
        gender = "f" if unit.casefold().rstrip(".") in {
            "шт", "штука", "уп", "упак", "упаковка", "пачка", "ед", "единица", "т", "тонна", "пара"
        } else "m"
        return num2words(int(whole), lang="ru", gender=gender).capitalize()
    digits = ("десят", "сот", "тысячн", "десятитысячн", "стотысячн", "миллионн")
    denominator = digits[len(fraction) - 1] + ("ая" if _one(int(fraction)) else "ых")
    integer = num2words(int(whole), lang="ru", gender="f")
    numerator = num2words(int(fraction), lang="ru", gender="f")
    return " ".join((integer.capitalize(), "целая" if _one(int(whole)) else "целых", numerator, denominator))


def _day(iso):
    return date.fromisoformat(iso).strftime("%d.%m.%Y")


def _party(row):
    parts = [row["name"]]
    for key, title in (("inn", "ИНН"), ("kpp", "КПП")):
        if row.get(key):
            parts.append(title + " " + row[key])
    if row.get("address"):
        parts.append(row["address"])
    return ", ".join(parts)


def _lines(value, width, size, face=REGULAR):
    # Treat all extracted document data as plain text, including tags and URLs.
    lines, current = [], ""
    for word in str(value).split():
        candidate = (current + " " + word).strip()
        if current and stringWidth(candidate, face, size) > width:
            lines.append(current)
            current = ""
        while stringWidth(word, face, size) > width:
            end = 1
            while stringWidth(word[:end + 1], face, size) <= width:
                end += 1
            lines.append(word[:end])
            word = word[end:]
        current = (current + " " + word).strip()
    return lines + [current]


class _Form:
    def __init__(self, canvas, data):
        self.c = canvas
        self.data = data
        self.title = "ДОВЕРЕННОСТЬ № " + data["number"]
        self.day, self.until = _day(data["date"]), _day(data["valid_until"])

    def _text(self, x, y, value, size=10, face=REGULAR, align="left"):
        self.c.setFont(face, size)
        draw = {"center": self.c.drawCentredString, "right": self.c.drawRightString,
                "left": self.c.drawString}[align]
        draw(x, HEIGHT - y, value)

    def _line(self, x, y, right=RIGHT):
        self.c.line(x, HEIGHT - y, right, HEIGHT - y)

    def _row(self, y, widths, values, size, minimum=0, *, header=False, left=(), measure=False):
        face = BOLD if header else REGULAR
        cells = [_lines(value, width - 6, size, face) for value, width in zip(values, widths, strict=True)]
        leading = size * 1.22
        height = max(minimum, 7 + leading * max(map(len, cells)))
        if not measure:
            x = LEFT
            for i, (width, lines) in enumerate(zip(widths, cells)):
                self.c.setFillGray(0.93 if header else 1)
                self.c.rect(x, HEIGHT - y - height, width, height, fill=int(header))
                self.c.setFillGray(0)
                baseline = y + (height - leading * len(lines)) / 2 + size
                for line in lines:
                    if i in left:
                        self._text(x + 4, baseline, line, size, face)
                    else:
                        self._text(x + width / 2, baseline, line, size, face, "center")
                    baseline += leading
                x += width
        return y + height

    def _stub(self):
        row = self.data
        person = row["representative"]
        widths = [40, 51, 53, 93, 57, 81, 81, SPAN - 456]
        labels = ("Номер доверен- ности", "Дата выдачи", "Срок действия до",
                  "Должность и Ф. И. О. лица, которому выдана доверенность", "Расписка в получении",
                  "Поставщик", "Основание, номер и дата документа", "Документ о выполнении поручения, № и дата")
        values = (row["number"], self.day, self.until, person["position"] + ", " + person["name"],
                  "", row["supplier"]["name"], row["basis"], "")
        self._text(LEFT, 34, "Отрывной корешок", 10, BOLD)
        self._text(RIGHT, 34, "Форма № М-2", 9, align="right")
        y = self._row(43, widths, labels, 7.4, header=True)
        y = self._row(y, widths, range(1, 9), 7)
        y = self._row(y, widths, values, 8, 50)
        self._text(WIDTH / 2, y + 13, "Линия отреза", 7, align="center")
        self.c.setDash(4, 3)
        self._line(LEFT, y + 18)
        self.c.setDash()
        return y + 18

    def _fields(self):
        data = self.data
        person, bank = data["representative"], data["bank"]
        account = "Р/с " + bank["account"] + " в " + bank["name"]
        if bank.get("bik"):
            account += ", БИК " + bank["bik"]
        passport = "Серия " + person["passport_series"] + "   № " + person["passport_number"]
        return [
            ("Организация", _party(data["issuer"])),
            ("Потребитель", _party(data["issuer"])),
            ("Плательщик", _party(data["payer"])),
            ("Банк плательщика", account),
            ("Доверенность выдана", person["position"] + ", " + person["name"]),
            ("Паспорт", passport),
            ("Кем выдан", person["issued_by"]),
            ("Дата выдачи паспорта", _day(person["issued_on"])),
            ("На получение от", _party(data["supplier"])),
            ("По документу", data["basis"]),
        ]

    def front(self):
        cut = self._stub()
        y = cut + 19
        self._text(LEFT, y, "Унифицированная форма № М-2", 9, BOLD)
        self._text(LEFT, y + 13, "Утверждена постановлением Госкомстата России от 30.10.1997 № 71а", 8)
        for label, code in (("Форма по ОКУД", "0315001"), ("по ОКПО", self.data["issuer"].get("okpo", ""))):
            self._text(RIGHT - 83, y, label, 8, align="right")
            self.c.rect(RIGHT - 76, HEIGHT - y - 4, 76, 15)
            self._text(RIGHT - 38, y, code, 9, BOLD, "center")
            y += 15
        title_size = min(15, SPAN * 15 / stringWidth(self.title, BOLD, 15))
        self._text(WIDTH / 2, y + 20, self.title, title_size, BOLD, "center")
        self._text(LEFT, y + 45, "Дата выдачи    " + self.day, 10.5, BOLD)
        self._text(RIGHT, y + 45, "Действительна по    " + self.until, 10.5, BOLD, "right")
        self._line(LEFT, y + 53)
        y += 64
        fields = self._fields()
        for size in (11, 10, 9, 8):
            lines = [_lines(value, SPAN - 124, size) for _, value in fields]
            leading = size * 1.23
            gap = (BOTTOM - y - 32 - sum(map(len, lines)) * leading) / len(fields)
            if gap >= 9:
                break
        else:
            raise ElbaError("Реквизиты не помещаются на лицевой стороне М-2. Используйте короткие названия.")
        for (label, _), content in zip(fields, lines):
            y += gap / 2
            self._text(LEFT, y + size, label, 9, BOLD)
            for line in content:
                self._text(LEFT + 124, y + size, line, size)
                y += leading
            self._line(LEFT + 124, y + 2)
            y += gap / 2
        self._text(LEFT, y + 15, "Материальные ценности перечислены на оборотной стороне.", 9)
        self.c.showPage()
        return cut

    def _signatures(self, y):
        self._text(LEFT, y, "Подпись лица, получившего доверенность", 10)
        self._line(LEFT + 209, y + 1, RIGHT - 79)
        self._text(RIGHT, y, "удостоверяем", 10, align="right")
        for role, key in (("Руководитель", "director"), ("Главный бухгалтер", "accountant")):
            y += 43
            self._text(LEFT, y, role, 10, BOLD)
            self._line(LEFT + 123, y + 1, LEFT + 250)
            self._text(LEFT + 186, y + 12, "подпись", 8, align="center")
            self._line(LEFT + 274, y + 1)
            middle = (LEFT + 274 + RIGHT) / 2
            name = self.data.get(key, "")
            lines = _lines(name, SPAN - 274, 9)
            if len(lines) > 3:
                raise ElbaError("Укажите фамилию и инициалы для расшифровки подписи.")
            for i, line in enumerate(lines):
                self._text(middle, y - 2 - (len(lines) - 1 - i) * 10, line, 9, align="center")
            self._text(middle, y + 12, "расшифровка подписи", 8, align="center")
        self._text(LEFT, y + 42, "М. П. (при наличии)", 9)

    def back(self, cut):
        widths = [34, 225, 57, SPAN - 316]
        columns = ("№ п/п", "Наименование материальных ценностей", "Единица измерения", "Количество прописью")
        rows = [(i, item["name"], item["unit"], _words(item["quantity"], item["unit"]))
                for i, item in enumerate(self.data["items"], 1)]
        start, page = 0, 2
        while start < len(rows):
            y = cut + 21 if page == 2 else 36
            self._text(LEFT, y, "Оборотная сторона формы № М-2" if page == 2 else "Продолжение формы № М-2", 9)
            self._text(RIGHT, y, f"№ {self.data['number']} от {self.day}    •    Лист {page}", 9, align="right")
            self._text(WIDTH / 2, y + 27, "Перечень материальных ценностей", 13, BOLD, "center")
            y = self._row(y + 39, widths, columns, 9, header=True)
            y = self._row(y, widths, range(1, 5), 8)
            first = start
            while start < len(rows):
                last = start == len(rows) - 1
                end = self._row(y, widths, rows[start], 10, 28, measure=True)
                if end > BOTTOM - (176 if last else 22):
                    break
                y = self._row(y, widths, rows[start], 10, 28, left=(1, 3))
                start += 1
            if start == first:
                raise ElbaError("Сократите длинное наименование позиции для печати в форме М-2.")
            if start == len(rows):
                top = y
                for _ in range(5):
                    if y + 28 > BOTTOM - 176:
                        break
                    y = self._row(y, widths, ("",) * 4, 10, 28)
                if y > top:
                    self.c.line(LEFT + 2, HEIGHT - y + 2, RIGHT - 2, HEIGHT - top - 2)
                self._signatures(y + 42)
            else:
                self._text(RIGHT, y + 16, "Продолжение на следующем листе", 9, align="right")
            self.c.showPage()
            page += 1


def render(data):
    font()
    output = BytesIO()
    canvas = Canvas(output, pagesize=A4, invariant=1)
    canvas.setTitle("Доверенность на получение материальных ценностей. Форма М-2")
    canvas.setAuthor("Локальная печать М-2")
    canvas.setLineWidth(0.5)
    form = _Form(canvas, data)
    form.back(form.front())
    canvas.save()
    return output.getvalue()
