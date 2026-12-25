import json, os, queue, random, re, shutil, subprocess, sys, threading, time
import tkinter as tk
from pathlib import Path
from tkinter import ttk, filedialog, messagebox

DIR = Path(os.environ.get("STREAMKIT_DIR", Path.home() / "StreamKit"))
OBS = DIR / "obs"
OBS.mkdir(parents=True, exist_ok=True)
YAW = {"CS2": 0.022, "Valorant": 0.07, "Apex": 0.022, "Overwatch 2": 0.0066}
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def write(path, text):
    try:
        Path(path).write_text(text, encoding="utf-8")
    except OSError:
        pass  # файл занят: запишем в следующий раз


def clock(sec):
    s = int(sec)
    return f"{s//3600:02}:{s//60%60:02}:{s%60:02}"


def seconds(text):
    parts = text.strip().replace(",", ".").split(":")
    if len(parts) > 3:
        raise ValueError("Время пиши так: 01:23 или 00:01:23")
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return total


def num(entry):
    value = float(entry.get().replace(",", "."))
    if not 0 < value < 1e7:
        raise ValueError("Число должно быть больше нуля")
    return value


def free_name(src, tag, ext):
    p = Path(src)
    out, i = p.with_name(f"{p.stem}_{tag}{ext}"), 2
    while out.exists():
        out, i = p.with_name(f"{p.stem}_{tag}_{i}{ext}"), i + 1
    return out


def ffmpeg_path():
    base = Path(sys.executable if getattr(sys, "frozen", False) else __file__).parent
    local = base / "ffmpeg.exe"
    return str(local) if local.exists() else shutil.which("ffmpeg")


def run(args):
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-y", *args], capture_output=True,
                       stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", creationflags=NOWIN)
    if r.returncode:
        raise RuntimeError(r.stderr[-600:])


def duration(src):
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", src], capture_output=True,
                       stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", creationflags=NOWIN)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    if not m:
        raise RuntimeError("Не удалось прочитать длину видео")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


H264 = ["-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p"]


def convert(kind, src, start, end, size):
    """Выполняет операцию и возвращает путь к новому файлу. Исходник не меняется."""
    ext = {"audio": ".mp3", "gif": ".gif"}.get(kind, ".mp4")
    out = free_name(src, kind, ext)
    cut = []
    if start.strip():
        cut += ["-ss", str(seconds(start))]
    if end.strip():
        length = seconds(end) - (seconds(start) if start.strip() else 0)
        if length <= 0:
            raise ValueError("Конец должен быть позже начала")
        cut += ["-t", str(length)]
    inp = [*cut, "-i", src]
    if kind == "cut":
        run([*inp, "-c", "copy", "-avoid_negative_ts", "make_zero", str(out)])
    elif kind == "remux":
        run([*inp, "-map", "0:v", "-map", "0:a?", "-c", "copy", str(out)])
    elif kind == "vertical":
        vf = "crop='min(iw,trunc(ih*9/16/2)*2)':ih,scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:-1:-1,setsar=1"
        run([*inp, "-vf", vf, *H264, "-crf", "20", "-c:a", "aac", str(out)])
    elif kind == "audio":
        run([*inp, "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(out)])
    elif kind == "loud":
        run([*inp, "-c:v", "copy", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", "48000", "-c:a", "aac", "-b:a", "192k", str(out)])
    elif kind == "gif":
        vf = "fps=12,scale=480:-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse"
        run([*inp, "-vf", vf, str(out)])
    elif kind == "small":
        total = duration(src)
        first = seconds(start) if start.strip() else 0
        length = min(total, seconds(end) if end.strip() else total) - first
        if length <= 0:
            raise ValueError("Начало дальше конца видео")
        kbps = int(size * 8000 * 0.94 / length) - 96
        if kbps < 100:
            raise ValueError("Видео слишком длинное для такого размера: обрежь или увеличь МБ")
        kbps = min(kbps, 20000)
        for _ in range(3):  # если вышло больше нужного, снижаем битрейт и повторяем
            run([*inp, *H264, "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps*2}k",
                 "-c:a", "aac", "-b:a", "96k", str(out)])
            if out.stat().st_size <= size * 1_000_000:
                break
            kbps = int(kbps * 0.85)
        else:
            out.unlink()
            raise RuntimeError("Не получилось уложиться в размер: увеличь МБ или обрежь видео")
    return out


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("StreamKit")
        self.geometry("760x560")
        self.minsize(700, 520)
        try:
            self.state_data = json.loads((DIR / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state_data = {}
        d = self.state_data
        self.elapsed, self.since = d.get("elapsed", 0.0), None
        self.marks = d.get("marks", [])
        self.counts = d.get("counts", {"deaths": 0, "wins": 0, "losses": 0})
        self.count_end, self.events, self.busy = None, queue.Queue(), False
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True)
        for name, build in [("Стрим", self.tab_stream), ("Монтаж", self.tab_edit), ("Игрок", self.tab_game),
                            ("Розыгрыш", self.tab_raffle), ("Заметки", self.tab_notes)]:
            frame = ttk.Frame(nb, padding=10)
            nb.add(frame, text=name)
            build(frame)
        self.status = tk.StringVar(value=f"Файлы для OBS: {OBS}")
        ttk.Label(self, textvariable=self.status, wraplength=730, padding=5).pack(fill="x")
        self.bind_all("<Control-KeyPress>", self.ru_clipboard)
        self.protocol("WM_DELETE_WINDOW", self.close)
        if os.name == "nt":
            threading.Thread(target=self.hotkeys, daemon=True).start()
        for key in self.counts:
            self.bump(key, 0)
        self.show_marks()
        self.tick()

    def row(self, parent):
        f = ttk.Frame(parent)
        f.pack(fill="x", pady=4)
        return f

    def button(self, parent, text, command):
        ttk.Button(parent, text=text, command=lambda: self.safe(command)).pack(side="left", padx=3)

    def field(self, parent, label, value="", width=8):
        ttk.Label(parent, text=label).pack(side="left", padx=3)
        e = ttk.Entry(parent, width=width)
        e.insert(0, value)
        e.pack(side="left")
        return e

    def safe(self, command):
        try:
            command()
        except Exception as e:
            messagebox.showerror("Ошибка", str(e))

    def ru_clipboard(self, e):
        action = {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>"}.get(e.keycode)
        if os.name == "nt" and action and e.keysym.lower() not in ("v", "c", "x"):
            e.widget.event_generate(action)

    # ---------- стрим ----------
    def tab_stream(self, f):
        self.time_label = ttk.Label(f, text="00:00:00", font=("Consolas", 30))
        self.time_label.pack()
        r = self.row(f)
        self.button(r, "Старт / пауза", self.toggle)
        self.button(r, "Сброс", self.reset)
        self.mark_name = self.field(r, "Метка:", width=22)
        self.button(r, "Поставить", self.mark)
        self.mark_box = tk.Listbox(f, height=6)
        self.mark_box.pack(fill="both", expand=True)
        r = self.row(f)
        self.button(r, "Копировать главы YouTube", self.chapters)
        self.button(r, "Удалить метку", self.unmark)
        self.count_vars = {}
        r = self.row(f)
        for key, label in [("deaths", "Смерти"), ("wins", "Победы"), ("losses", "Поражения")]:
            self.count_vars[key] = tk.StringVar()
            ttk.Label(r, text=label).pack(side="left", padx=(10, 2))
            ttk.Label(r, textvariable=self.count_vars[key], width=4).pack(side="left")
            self.button(r, "+1", lambda k=key: self.bump(k, 1))
            self.button(r, "−1", lambda k=key: self.bump(k, -1))
        r = self.row(f)
        self.minutes = self.field(r, "Отсчёт до старта, мин:", "5")
        self.button(r, "Запустить", self.countdown)
        ttk.Label(f, text="Глобально: Ctrl+Alt+M метка, D смерть, W победа, L поражение").pack()

    def now(self):
        return self.elapsed + (time.time() - self.since if self.since else 0)

    def toggle(self):
        if self.since:
            self.elapsed, self.since = self.now(), None
        else:
            self.since = time.time()
        self.save()

    def reset(self):
        if messagebox.askyesno("Сброс", "Обнулить таймер, метки и счётчики?"):
            self.elapsed, self.since, self.marks = 0.0, None, []
            for k in self.counts:
                self.counts[k] = 0
                self.bump(k, 0)
            self.show_marks()

    def mark(self):
        self.marks.append([int(self.now()), self.mark_name.get().strip() or f"Момент {len(self.marks)+1}"])
        self.marks.sort()
        self.mark_name.delete(0, "end")
        self.show_marks()
        self.bell()

    def unmark(self):
        sel = self.mark_box.curselection()
        if sel:
            del self.marks[sel[0]]
            self.show_marks()

    def show_marks(self):
        self.mark_box.delete(0, "end")
        for t, name in self.marks:
            self.mark_box.insert("end", f"{clock(t)}  {name}")
        self.save()

    def chapters(self):
        lines, last = ["00:00:00 Начало"], 0
        for t, name in self.marks:
            if t - last >= 10:  # YouTube: главы не короче 10 секунд
                lines.append(f"{clock(t)} {name}")
                last = t
        self.clipboard_clear()
        self.clipboard_append("\n".join(lines))
        note = " (для глав нужно минимум 3 строки)" if len(lines) < 3 else ""
        self.status.set(f"Скопировано строк: {len(lines)}{note}")

    def bump(self, key, step):
        self.counts[key] = max(0, self.counts[key] + step)
        self.count_vars[key].set(str(self.counts[key]))
        write(OBS / f"{key}.txt", str(self.counts[key]))
        self.save()

    def countdown(self):
        self.count_end = time.time() + num(self.minutes) * 60

    # ---------- монтаж ----------
    def tab_edit(self, f):
        r = self.row(f)
        self.src = self.field(r, "Видео:", width=60)
        self.button(r, "Выбрать", self.pick)
        r = self.row(f)
        self.start = self.field(r, "Начало:")
        self.end = self.field(r, "Конец:")
        self.size = self.field(r, "Размер, МБ:", "10")
        ttk.Label(f, text="Пустые начало и конец = всё видео. Оригинал не меняется.").pack(anchor="w")
        for text, kind in [("Быстрая обрезка без потери качества (по ключевым кадрам)", "cut"),
                           ("Сжать до нужного размера (Discord и т.п.)", "small"),
                           ("Вертикальное 9:16 по центру (Shorts, TikTok)", "vertical"),
                           ("MKV → MP4 без перекодирования", "remux"), ("Достать звук в MP3", "audio"),
                           ("Выровнять громкость (-14 LUFS)", "loud"), ("Сделать GIF (лучше до 10 секунд)", "gif")]:
            ttk.Button(f, text=text, command=lambda k=kind: self.safe(lambda: self.process(k))).pack(fill="x", pady=1)
        r = self.row(f)
        self.bpm = self.field(r, "BPM трека:", "128")
        self.fps = self.field(r, "FPS:", "60")
        self.button(r, "Склейки под бит", self.beat)

    def pick(self):
        path = filedialog.askopenfilename(filetypes=[("Видео", "*.mp4 *.mkv *.mov *.avi *.webm *.flv"), ("Все", "*.*")])
        if path:
            self.src.delete(0, "end")
            self.src.insert(0, path)

    def process(self, kind):
        if self.busy:
            raise RuntimeError("Подожди, предыдущая операция ещё идёт")
        if not ffmpeg_path():
            raise RuntimeError("Нет FFmpeg. Выполни в терминале: winget install ffmpeg и перезапусти программу")
        src = self.src.get().strip().strip('"')
        if not os.path.isfile(src):
            raise ValueError("Выбери видеофайл")
        args = (kind, src, self.start.get(), self.end.get(), num(self.size) if kind == "small" else 0)

        def work():
            try:
                self.events.put(("done", f"Готово: {convert(*args)}"))
            except Exception as e:
                self.events.put(("done", f"Ошибка: {e}"))

        self.busy = True
        self.status.set("Обрабатываю… не закрывай программу")
        threading.Thread(target=work, daemon=True).start()

    def beat(self):
        sec = 60 / num(self.bpm)
        self.status.set(f"Удар каждые {sec:.3f} с = {sec*num(self.fps):.2f} кадра; такт 4/4 = {sec*4:.3f} с")

    # ---------- игрок ----------
    def tab_game(self, f):
        r = self.row(f)
        self.dpi = self.field(r, "DPI:", "800")
        self.sens = self.field(r, "Сенса:", "1")
        self.game_from, self.game_to = tk.StringVar(value="CS2"), tk.StringVar(value="Valorant")
        r = self.row(f)
        for var, label in [(self.game_from, "Из"), (self.game_to, "В")]:
            ttk.Label(r, text=label).pack(side="left", padx=3)
            ttk.Combobox(r, textvariable=var, values=list(YAW), state="readonly", width=14).pack(side="left")
        self.button(r, "Перевести сенсу", self.sensitivity)
        self.result = tk.StringVar()
        ttk.Label(f, textvariable=self.result).pack(pady=6)
        ttk.Label(f, text="Тест реакции: кликни, жди зелёный, кликай").pack()
        self.pad = tk.Canvas(f, height=200, bg="#444", highlightthickness=0)
        self.pad.pack(fill="x", pady=6)
        self.pad.bind("<Button-1>", self.react)
        self.wait_id, self.green_at, self.times = None, None, []

    def sensitivity(self):
        dpi, sens = num(self.dpi), num(self.sens)
        yaw = YAW[self.game_from.get()]
        new = sens * yaw / YAW[self.game_to.get()]
        cm = 360 / (dpi * sens * yaw) * 2.54
        self.result.set(f"Новая сенса: {new:.3f}   eDPI: {dpi*sens:.0f}   см/360°: {cm:.1f}")

    def react(self, _):
        if self.green_at:
            ms = (time.perf_counter() - self.green_at) * 1000
            self.times.append(ms)
            self.green_at = None
            self.pad.config(bg="#444")
            self.result.set(f"{ms:.0f} мс (лучшее {min(self.times):.0f}, среднее {sum(self.times)/len(self.times):.0f})")
        elif self.wait_id:
            self.after_cancel(self.wait_id)
            self.wait_id = None
            self.pad.config(bg="#444")
            self.result.set("Рано! Кликни ещё раз")
        else:
            self.pad.config(bg="#a33")
            self.wait_id = self.after(random.randint(1500, 4500), self.go_green)

    def go_green(self):
        self.wait_id = None
        self.pad.config(bg="#2a4")
        self.update_idletasks()
        self.green_at = time.perf_counter()

    # ---------- розыгрыш и заметки ----------
    def tab_raffle(self, f):
        ttk.Label(f, text="Участники, по одному в строке:").pack(anchor="w")
        self.names = tk.Text(f, height=15, undo=True)
        self.names.pack(fill="both", expand=True)
        r = self.row(f)
        self.button(r, "Выбрать победителя", self.raffle)
        self.winner = tk.StringVar()
        ttk.Label(f, textvariable=self.winner, font=("Segoe UI", 20)).pack()

    def raffle(self):
        unique = {n.strip().lower(): n.strip() for n in self.names.get("1.0", "end").splitlines() if n.strip()}
        if not unique:
            raise ValueError("Добавь участников")
        name = random.SystemRandom().choice(list(unique.values()))
        self.winner.set(f"🏆 {name} (из {len(unique)})")
        write(OBS / "winner.txt", name)

    def tab_notes(self, f):
        ttk.Label(f, text="Идеи, названия, чек-лист. Сохраняется само.").pack(anchor="w")
        self.notes = tk.Text(f, wrap="word", undo=True)
        self.notes.pack(fill="both", expand=True)
        self.notes.insert("1.0", self.state_data.get("notes",
            "Перед стримом:\n[ ] микрофон\n[ ] звук игры\n[ ] запись включена\n[ ] название и категория\n[ ] уведомления выключены"))

    # ---------- служебное ----------
    def hotkeys(self):
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        keys = {1: "M", 2: "D", 3: "W", 4: "L"}
        failed = [k for i, k in keys.items() if not user32.RegisterHotKey(None, i, 0x4003, ord(k))]
        if failed:
            self.events.put(("info", "Заняты другой программой: Ctrl+Alt+" + ", ".join(failed)))
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312:
                self.events.put(("key", keys.get(msg.wParam)))

    def tick(self):
        while not self.events.empty():
            kind, value = self.events.get()
            if kind == "key":
                if value == "M":
                    self.mark()
                else:
                    self.bump({"D": "deaths", "W": "wins", "L": "losses"}[value], 1)
            else:
                self.status.set(value)
                if kind == "done":
                    self.busy = False
                    self.bell()
        self.time_label.config(text=clock(self.now()))
        write(OBS / "timer.txt", clock(self.now()))
        if self.count_end:
            left = max(0, self.count_end - time.time())
            write(OBS / "countdown.txt", clock(left + 0.99) if left else "Начинаем!")
            if not left:
                self.count_end = None
        if int(time.time()) % 10 == 0:
            self.save()
        self.after(250, self.tick)

    def save(self):
        if not hasattr(self, "notes"):
            return
        data = {"elapsed": self.now(), "marks": self.marks, "counts": self.counts,
                "notes": self.notes.get("1.0", "end-1c")}
        tmp = DIR / "state.tmp"
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, DIR / "state.json")
        except OSError:
            pass

    def close(self):
        if self.busy and not messagebox.askyesno("Выход", "Видео ещё обрабатывается. Всё равно выйти?"):
            return
        self.save()
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
