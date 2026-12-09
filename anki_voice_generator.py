import importlib.util
import subprocess
import sys

if importlib.util.find_spec("requests") is None:
    subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"])

import base64
import hashlib
import json
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import requests

CONFIG_FILE = Path(__file__).with_name("config.json")

DEFAULT_CONFIG = {
    "anki_url": "http://127.0.0.1:8765",
    "voicevox_url": "http://127.0.0.1:50021",
    "deck": "",
    "note_type": "",
    "sentence_field": "Sentence",
    "audio_field": "Sentence Audio",
    "speaker_id": 2,
    "speed": 1.0,
    "pitch": 0.0,
    "intonation": 1.0,
    "volume": 1.0,
    "skip_existing": True,
    "dry_run": True,
}


def load_config():
    if CONFIG_FILE.exists():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return {**DEFAULT_CONFIG, **saved}
        except Exception:
            pass
    return DEFAULT_CONFIG.copy()


def save_config(config):
    CONFIG_FILE.write_text(
        json.dumps(config, indent=4, ensure_ascii=False),
        encoding="utf-8",
    )


# ============================================================
# AnkiConnect
# ============================================================


class AnkiClient:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def request(self, action, **params):
        response = requests.post(
            self.url,
            json={"action": action, "version": 6, "params": params},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()

        if payload.get("error"):
            raise RuntimeError(f"AnkiConnect: {payload['error']}")

        return payload.get("result")

    def decks(self):
        return self.request("deckNames")

    def note_types(self):
        return self.request("modelNames")

    def fields(self, note_type):
        return self.request("modelFieldNames", modelName=note_type)

    @staticmethod
    def _escape_query_value(value):
        return str(value).replace("\\", "\\\\").replace('"', '\\"')

    def deck_schema(self, deck):
        """Return (note types used in deck, union of their field names)."""
        models_in_deck, fields = [], []
        for model in self.note_types():
            query = (
                f'deck:"{self._escape_query_value(deck)}" '
                f'note:"{self._escape_query_value(model)}"'
            )
            if self.request("findNotes", query=query):
                models_in_deck.append(model)
                for name in self.fields(model):
                    if name not in fields:
                        fields.append(name)
        return models_in_deck, fields

    def find_notes(self, deck, note_type=""):
        if not deck.strip():
            raise ValueError("Select a deck first.")

        query = f'deck:"{self._escape_query_value(deck)}"'
        if note_type.strip():
            query += f' note:"{self._escape_query_value(note_type)}"'

        note_ids = self.request("findNotes", query=query) or []
        notes = []

        for start in range(0, len(note_ids), 100):
            batch = note_ids[start : start + 100]
            notes.extend(self.request("notesInfo", notes=batch) or [])

        return notes

    def store_audio(self, filename, audio_bytes):
        encoded = base64.b64encode(audio_bytes).decode("ascii")
        stored_name = self.request(
            "storeMediaFile",
            filename=filename,
            data=encoded,
        )
        if not stored_name:
            raise RuntimeError("AnkiConnect did not return a media filename.")
        return stored_name

    def update_audio_field_if_empty(self, note_id, field, filename):
        """Re-check the existing note immediately before updating its audio field."""
        info = self.request("notesInfo", notes=[note_id])
        if not info:
            raise RuntimeError(f"Could not retrieve note {note_id} before updating.")

        fields = info[0].get("fields", {})
        if field not in fields:
            raise RuntimeError(f'Note {note_id} does not have a field named "{field}".')

        current_value = fields[field].get("value", "").strip()
        if current_value:
            return False

        self.request(
            "updateNoteFields",
            note={
                "id": note_id,
                "fields": {field: f"[sound:{filename}]"},
            },
        )
        return True


# ============================================================
# VOICEVOX
# ============================================================


class VoiceVoxClient:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def speakers(self):
        response = requests.get(f"{self.url}/speakers", timeout=20)
        response.raise_for_status()
        return response.json()

    def generate(self, text, speaker_id, settings):
        response = requests.post(
            f"{self.url}/audio_query",
            params={"text": text, "speaker": speaker_id},
            timeout=60,
        )
        response.raise_for_status()
        query = response.json()

        query["speedScale"] = settings["speed"]
        query["pitchScale"] = settings["pitch"]
        query["intonationScale"] = settings["intonation"]
        query["volumeScale"] = settings["volume"]

        response = requests.post(
            f"{self.url}/synthesis",
            params={"speaker": speaker_id},
            json=query,
            timeout=180,
        )
        response.raise_for_status()
        return response.content


# ============================================================
# Processing
# ============================================================


def safe_filename(note_id, sentence):
    digest = hashlib.sha256(sentence.encode("utf-8")).hexdigest()[:12]
    return f"anki_sentence_{note_id}_{digest}.wav"


def process_notes(config, emit, stop_event):
    """
    Updates existing notes only. It never calls addNote/addNotes and
    never creates cards. Only the configured audio field is changed.
    """
    anki = AnkiClient(config["anki_url"])
    voicevox = VoiceVoxClient(config["voicevox_url"])

    notes = anki.find_notes(config["deck"], config["note_type"])
    sentence_field = config["sentence_field"].strip()
    audio_field = config["audio_field"].strip()

    eligible = []
    incompatible = empty_sentence = has_audio = 0

    for note in notes:
        fields = note.get("fields", {})
        if sentence_field not in fields or audio_field not in fields:
            incompatible += 1
            continue

        sentence = fields[sentence_field].get("value", "").strip()
        audio = fields[audio_field].get("value", "").strip()

        if not sentence:
            empty_sentence += 1
            continue
        if config["skip_existing"] and audio:
            has_audio += 1
            continue

        eligible.append(note)

    total = len(eligible)
    dry = config["dry_run"]

    emit(
        "log",
        "========== "
        + ("DRY RUN (preview only)" if dry else "GENERATION")
        + " ==========",
    )
    if dry:
        emit("log", "Nothing will be generated, saved or changed in Anki.")
        emit("log", "This only shows what a real run WOULD do.")
    emit("log", f"Deck: {config['deck']}")
    emit("log", f"Note type: {config['note_type'] or 'all note types'}")
    emit("log", f"Reads sentence from field: '{sentence_field}'")
    emit("log", f"Writes audio to field: '{audio_field}'")
    emit(
        "log",
        f"Voice ID: {config['speaker_id']} | speed {config['speed']}, "
        f"pitch {config['pitch']}, intonation {config['intonation']}, "
        f"volume {config['volume']}",
    )
    emit("log", "---------- Scan result ----------")
    emit("log", f"Notes found in deck: {len(notes)}")
    emit("log", f"  Missing the sentence/audio field (ignored): {incompatible}")
    emit("log", f"  Sentence field empty (ignored): {empty_sentence}")
    emit("log", f"  Audio already present (skipped): {has_audio}")
    emit("log", f"  Will get new audio: {total}")
    emit("log", "---------------------------------")
    emit("total", total)

    generated = skipped = failed = would_generate = 0

    for index, note in enumerate(eligible, start=1):
        if stop_event.is_set():
            emit("log", "Stop requested. No further notes will be started.")
            break

        note_id = note["noteId"]
        fields = note["fields"]
        sentence = fields[sentence_field]["value"].strip()
        filename = safe_filename(note_id, sentence)

        emit("log", f"[{index}/{total}] Note {note_id}")
        emit("log", f"  Sentence: {sentence}")

        if dry:
            old = fields[audio_field]["value"].strip()
            emit("log", f"  Audio field now: {old if old else '(empty)'}")
            emit(
                "log",
                f"  WOULD: synthesize with VOICEVOX, save media file "
                f"'{filename}', set '{audio_field}' to [sound:{filename}]",
            )
            would_generate += 1
            emit("progress", (index, total))
            continue

        try:
            current = anki.request("notesInfo", notes=[note_id])[0]
            current_audio = current["fields"][audio_field]["value"].strip()
            if config["skip_existing"] and current_audio:
                skipped += 1
                emit("log", "  SKIPPED: Audio field has already been filled.")
            else:
                audio_bytes = voicevox.generate(sentence, config["speaker_id"], config)
                stored_name = anki.store_audio(filename, audio_bytes)
                if anki.update_audio_field_if_empty(note_id, audio_field, stored_name):
                    generated += 1
                    emit("log", f"  SUCCESS: {stored_name}")
                else:
                    skipped += 1
                    emit("log", "  SKIPPED: Audio field was filled before update.")
        except Exception as error:
            failed += 1
            emit("log", f"  ERROR: {error}")

        emit("progress", (index, total))
        time.sleep(0.1)

    emit("log", "----------------------------------------")
    if dry:
        emit("log", f"Dry run summary: {would_generate} note(s) would get audio.")
        emit("log", "Anki was NOT modified. Untick 'Dry run' and press Start to apply.")
    else:
        emit("log", f"Generated: {generated}")
        emit("log", f"Skipped: {skipped}")
        emit("log", f"Failed: {failed}")
    emit("log", "Processing finished.")


# ============================================================
# GUI
# ============================================================


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("Anki Voice Generator")
        self.root.geometry("760x780")
        self.root.minsize(600, 500)

        self.config = load_config()
        self.events = queue.Queue()
        self.stop_event = threading.Event()
        self.is_processing = False
        self.speaker_map = {}

        self.variables = {}
        self.build_ui()
        self.load_saved_values()
        self.root.after(100, self.handle_events)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def variable(self, name, default=""):
        var = tk.StringVar(value=str(default))
        self.variables[name] = var
        return var

    def build_ui(self):
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)

        self.canvas = tk.Canvas(outer, highlightthickness=0)
        scrollbar = ttk.Scrollbar(
            outer,
            orient="vertical",
            command=self.canvas.yview,
        )
        self.canvas.configure(yscrollcommand=scrollbar.set)

        scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)

        main = ttk.Frame(self.canvas, padding=14)
        self.canvas_window = self.canvas.create_window(
            (0, 0),
            window=main,
            anchor="nw",
        )

        main.bind(
            "<Configure>",
            lambda _event: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self.canvas.bind(
            "<Configure>",
            lambda event: self.canvas.itemconfigure(
                self.canvas_window,
                width=event.width,
            ),
        )

        self.canvas.bind_all("<MouseWheel>", self.on_mousewheel)

        ttk.Label(
            main,
            text="Anki Voice Generator",
            font=("Segoe UI", 19, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            main,
            text="Generate missing sentence audio for existing Anki notes",
        ).pack(anchor="w", pady=(0, 10))

        connection = ttk.LabelFrame(main, text="Connections", padding=10)
        connection.pack(fill="x", pady=5)

        self.add_entry(connection, "AnkiConnect URL", "anki_url")
        self.add_entry(connection, "VOICEVOX URL", "voicevox_url")

        connection_buttons = ttk.Frame(connection)
        connection_buttons.pack(fill="x", pady=(6, 0))
        ttk.Button(
            connection_buttons,
            text="Test Connections",
            command=self.test_connections,
        ).pack(side="left")
        self.connection_status = ttk.Label(
            connection_buttons,
            text="Not tested",
        )
        self.connection_status.pack(side="left", padx=10)

        anki_frame = ttk.LabelFrame(main, text="Anki Settings", padding=10)
        anki_frame.pack(fill="x", pady=5)

        self.deck_box = self.add_combo(anki_frame, "Deck", "deck")
        self.note_box = self.add_combo(anki_frame, "Note Type (optional)", "note_type")
        self.sentence_box = self.add_combo(
            anki_frame, "Sentence Field", "sentence_field"
        )
        self.audio_box = self.add_combo(
            anki_frame, "Sentence Audio Field", "audio_field"
        )

        ttk.Label(
            anki_frame,
            text="Leave Note Type empty to scan all note types in the selected deck.",
        ).pack(anchor="w", pady=(3, 0))

        ttk.Button(
            anki_frame,
            text="Load Anki Settings",
            command=self.load_anki_settings,
        ).pack(anchor="e", pady=5)

        self.deck_box.bind(
            "<<ComboboxSelected>>",
            lambda _event: (
                self.variables["note_type"].set(""),
                self.load_deck_fields(),
                self.update_count(),
            ),
        )
        self.note_box.bind(
            "<<ComboboxSelected>>",
            lambda _event: self.load_fields(),
        )

        voice_frame = ttk.LabelFrame(main, text="VOICEVOX Settings", padding=10)
        voice_frame.pack(fill="x", pady=5)

        self.speaker_box = self.add_combo(voice_frame, "Character / Style", "speaker")
        ttk.Button(
            voice_frame,
            text="Load Voices",
            command=self.load_voices,
        ).pack(anchor="e", pady=4)

        self.add_entry(voice_frame, "Speed", "speed")
        self.add_entry(voice_frame, "Pitch", "pitch")
        self.add_entry(voice_frame, "Intonation", "intonation")
        self.add_entry(voice_frame, "Volume", "volume")

        ttk.Button(
            voice_frame,
            text="Test Voice",
            command=self.test_voice,
        ).pack(anchor="e", pady=5)

        options = ttk.LabelFrame(main, text="Processing Options", padding=10)
        options.pack(fill="x", pady=5)

        self.skip_var = tk.BooleanVar(value=self.config.get("skip_existing", True))
        self.dry_var = tk.BooleanVar(value=self.config.get("dry_run", True))

        ttk.Checkbutton(
            options,
            text="Skip notes with existing audio",
            variable=self.skip_var,
        ).pack(anchor="w")
        ttk.Checkbutton(
            options,
            text="Dry run (preview only - do not modify Anki)",
            variable=self.dry_var,
        ).pack(anchor="w")

        self.count_label = ttk.Label(options, text="Eligible notes: Not checked")
        self.count_label.pack(anchor="w", pady=5)

        progress_frame = ttk.LabelFrame(main, text="Progress", padding=10)
        progress_frame.pack(fill="x", pady=5)

        self.progress = ttk.Progressbar(
            progress_frame,
            maximum=100,
            mode="determinate",
        )
        self.progress.pack(fill="x")
        self.progress_label = ttk.Label(progress_frame, text="0 / 0")
        self.progress_label.pack(anchor="e")

        actions = ttk.Frame(main)
        actions.pack(fill="x", pady=10)

        ttk.Button(
            actions,
            text="Check Eligible Notes",
            command=self.update_count,
        ).pack(side="left", padx=3)

        self.start_button = ttk.Button(
            actions,
            text="Start Generation",
            command=self.start_processing,
        )
        self.start_button.pack(side="left", padx=3)

        self.stop_button = ttk.Button(
            actions,
            text="Stop",
            command=self.stop_processing,
            state="disabled",
        )
        self.stop_button.pack(side="left", padx=3)

        ttk.Button(
            actions,
            text="Save Settings",
            command=self.save_settings,
        ).pack(side="right", padx=3)

        log_frame = ttk.LabelFrame(main, text="Activity Log", padding=5)
        log_frame.pack(fill="both", expand=True, pady=5)

        self.log_box = tk.Text(
            log_frame,
            height=10,
            wrap="word",
            state="disabled",
        )
        self.log_scroll = ttk.Scrollbar(
            log_frame,
            orient="vertical",
            command=self.log_box.yview,
        )
        self.log_box.configure(yscrollcommand=self.log_scroll.set)
        self.log_box.pack(side="left", fill="both", expand=True)
        self.log_scroll.pack(side="right", fill="y")

    def add_entry(self, parent, label, key):
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=2)
        ttk.Label(frame, text=label, width=22).pack(side="left")

        entry = ttk.Entry(
            frame,
            textvariable=self.variable(key, self.config.get(key, "")),
        )
        entry.pack(side="left", fill="x", expand=True)
        return entry

    def add_combo(self, parent, label, key):
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=3)
        ttk.Label(frame, text=label, width=22).pack(side="left")

        combo = ttk.Combobox(
            frame,
            textvariable=self.variable(key, self.config.get(key, "")),
            state="normal",
        )
        combo.pack(side="left", fill="x", expand=True)
        return combo

    def on_mousewheel(self, event):
        widget = event.widget
        path = str(widget)

        # Open combobox list: let the dropdown listbox scroll itself.
        if "popdown" in path:
            return None

        if widget == self.log_box:
            return "break"

        if widget == self.log_scroll:
            self.log_box.yview_scroll(int(-event.delta / 120), "units")
            return "break"

        self.canvas.yview_scroll(int(-event.delta / 120), "units")
        return "break"

    # ---------- Configuration ----------

    def get_config(self):
        result = self.config.copy()

        for key, var in self.variables.items():
            result[key] = var.get().strip()

        result["skip_existing"] = self.skip_var.get()
        result["dry_run"] = self.dry_var.get()

        selected_voice = result.get("speaker", "")
        if selected_voice and selected_voice in self.speaker_map:
            result["speaker_id"] = int(self.speaker_map[selected_voice])

        try:
            for key in ("speed", "pitch", "intonation", "volume"):
                result[key] = float(result[key])
        except (TypeError, ValueError):
            raise ValueError("Speed, Pitch, Intonation, and Volume must be numbers.")

        if not result["anki_url"]:
            raise ValueError("AnkiConnect URL cannot be empty.")
        if not result["voicevox_url"]:
            raise ValueError("VOICEVOX URL cannot be empty.")

        return result

    def save_settings(self):
        try:
            self.config = self.get_config()
            save_config(self.config)
            self.log("Settings saved to config.json.")
            messagebox.showinfo("Saved", "Settings saved to config.json.")
        except Exception as error:
            messagebox.showerror("Configuration Error", str(error))

    def load_saved_values(self):
        self.load_anki_settings()
        self.load_voices()

    # ---------- Worker/event helpers ----------

    def launch_worker(self, task):
        threading.Thread(target=task, daemon=True).start()

    def log(self, message):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", str(message) + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def worker_error(self, error):
        self.events.put(("error", str(error)))

    # ---------- Connections ----------

    def test_connections(self):
        try:
            config = self.get_config()
        except Exception as error:
            messagebox.showerror("Configuration Error", str(error))
            return

        self.connection_status.configure(text="Testing...")
        self.log("Testing AnkiConnect and VOICEVOX...")

        def task():
            try:
                AnkiClient(config["anki_url"]).decks()
                self.events.put(("log", "AnkiConnect: Connected successfully."))
                VoiceVoxClient(config["voicevox_url"]).speakers()
                self.events.put(("log", "VOICEVOX: Connected successfully."))
                self.events.put(("connection_status", "Both connections successful"))
            except Exception as error:
                self.events.put(("connection_status", "Connection failed"))
                self.worker_error(error)

        self.launch_worker(task)

    # ---------- Anki settings ----------

    def load_anki_settings(self):
        anki_url = self.variables["anki_url"].get().strip()

        def task():
            try:
                client = AnkiClient(anki_url)
                decks = client.decks()
                models = client.note_types()
                self.events.put(("anki_data", (decks, models)))
                self.events.put(("log", "Anki decks and note types loaded."))
            except Exception as error:
                self.worker_error(error)

        self.launch_worker(task)

    def load_deck_fields(self):
        deck = self.variables["deck"].get().strip()
        anki_url = self.variables["anki_url"].get().strip()
        if not deck:
            return

        def task():
            try:
                models, fields = AnkiClient(anki_url).deck_schema(deck)
                self.events.put(("deck_info", (models, fields)))
            except Exception as error:
                self.worker_error(error)

        self.launch_worker(task)

    def load_fields(self):
        note_type = self.variables["note_type"].get().strip()
        anki_url = self.variables["anki_url"].get().strip()

        if not note_type:
            self.load_deck_fields()
            return

        def task():
            try:
                fields = AnkiClient(anki_url).fields(note_type)
                self.events.put(("fields", fields))
            except Exception as error:
                self.worker_error(error)

        self.launch_worker(task)

    def update_count(self):
        try:
            config = self.get_config()
            if not config["deck"]:
                raise ValueError("Select a deck first.")
        except Exception as error:
            messagebox.showerror("Configuration Error", str(error))
            return

        self.count_label.configure(text="Eligible notes: checking...")

        def task():
            try:
                client = AnkiClient(config["anki_url"])
                notes = client.find_notes(config["deck"], config["note_type"])
                count = 0

                for note in notes:
                    fields = note.get("fields", {})
                    sf = config["sentence_field"]
                    af = config["audio_field"]

                    if sf not in fields or af not in fields:
                        continue

                    sentence = fields[sf].get("value", "").strip()
                    audio = fields[af].get("value", "").strip()

                    if not sentence:
                        continue
                    if config["skip_existing"] and audio:
                        continue
                    count += 1

                self.events.put(("count", count))
            except Exception as error:
                self.worker_error(error)

        self.launch_worker(task)

    # ---------- VOICEVOX ----------

    def load_voices(self):
        voicevox_url = self.variables["voicevox_url"].get().strip()

        def task():
            try:
                voices = VoiceVoxClient(voicevox_url).speakers()
                options = []
                mapping = {}

                for character in voices:
                    character_name = character.get("name", "Unknown")
                    for style in character.get("styles", []):
                        label = (
                            f"{character_name} - {style.get('name', 'Default')} "
                            f"(ID: {style['id']})"
                        )
                        options.append(label)
                        mapping[label] = int(style["id"])

                self.events.put(("voices", (options, mapping)))
                self.events.put(
                    ("log", f"Loaded {len(options)} VOICEVOX voice styles.")
                )
            except Exception as error:
                self.worker_error(error)

        self.launch_worker(task)

    def test_voice(self):
        try:
            config = self.get_config()
            selected_voice = config.get("speaker", "")
            if selected_voice not in self.speaker_map:
                raise ValueError("Load voices and select a VOICEVOX voice first.")
            config["speaker_id"] = self.speaker_map[selected_voice]
        except Exception as error:
            messagebox.showwarning("Voice Test", str(error))
            return

        self.log("Generating voice test...")

        def task():
            try:
                audio = VoiceVoxClient(config["voicevox_url"]).generate(
                    "今日はいい天気ですね。",
                    config["speaker_id"],
                    config,
                )
                filename = Path(__file__).with_name("voice_test.wav")
                filename.write_bytes(audio)

                try:
                    import winsound

                    winsound.PlaySound(
                        str(filename),
                        winsound.SND_FILENAME | winsound.SND_ASYNC,
                    )
                    self.events.put(("log", "Test audio generated and played."))
                except Exception:
                    self.events.put(
                        (
                            "log",
                            f"Test audio saved to {filename}; automatic playback unavailable.",
                        )
                    )
            except Exception as error:
                self.worker_error(error)

        self.launch_worker(task)

    # ---------- Generation ----------

    def start_processing(self):
        if self.is_processing:
            return

        try:
            config = self.get_config()

            selected_voice = config.get("speaker", "")
            if selected_voice not in self.speaker_map:
                raise ValueError("Load voices and select a valid VOICEVOX voice.")

            config["speaker_id"] = self.speaker_map[selected_voice]

            if not config["deck"]:
                raise ValueError("Select a deck.")
            if not config["sentence_field"]:
                raise ValueError("Select the sentence field.")
            if not config["audio_field"]:
                raise ValueError("Select the sentence audio field.")

            if not config["dry_run"]:
                confirmed = messagebox.askyesno(
                    "Confirm Generation",
                    "This will generate audio and update empty audio fields "
                    "in existing Anki notes.\n\n"
                    "No new notes or cards will be created.\n\n"
                    "Continue?",
                )
                if not confirmed:
                    return

            self.config = config
            save_config(config)

        except Exception as error:
            messagebox.showerror("Configuration Error", str(error))
            return

        self.stop_event.clear()
        self.is_processing = True
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.progress["value"] = 0
        self.progress_label.configure(text="0 / 0")
        self.log("Starting processing...")

        def task():
            try:
                process_notes(
                    config,
                    lambda event, data: self.events.put((event, data)),
                    self.stop_event,
                )
            except Exception as error:
                self.worker_error(error)
            finally:
                self.events.put(("finished", None))

        self.launch_worker(task)

    def stop_processing(self):
        if self.is_processing:
            self.stop_event.set()
            self.stop_button.configure(state="disabled")
            self.log("Stop requested. The current operation will finish first.")

    # ---------- Main-thread event handling ----------

    def handle_events(self):
        try:
            while True:
                event, data = self.events.get_nowait()

                if event == "log":
                    self.log(data)

                elif event == "error":
                    self.log(f"ERROR: {data}")
                    messagebox.showerror("Error", data)

                elif event == "connection_status":
                    self.connection_status.configure(text=data)

                elif event == "anki_data":
                    decks, models = data
                    self.deck_box["values"] = decks
                    self.note_box["values"] = [""] + models

                    if self.variables["note_type"].get():
                        self.load_fields()
                    else:
                        self.load_deck_fields()

                elif event == "deck_info":
                    models, fields = data
                    self.note_box["values"] = [""] + models
                    self.sentence_box["values"] = fields
                    self.audio_box["values"] = fields
                    self.log(
                        f"Deck uses {len(models)} note type(s); "
                        f"loaded {len(fields)} field(s)."
                    )

                elif event == "fields":
                    self.sentence_box["values"] = data
                    self.audio_box["values"] = data

                elif event == "voices":
                    options, mapping = data
                    self.speaker_map = mapping
                    self.speaker_box["values"] = options

                    saved_id = int(self.config.get("speaker_id", 2))
                    selected = None
                    for label, speaker_id in mapping.items():
                        if speaker_id == saved_id:
                            selected = label
                            break

                    if selected:
                        self.speaker_box.set(selected)
                    elif options and not self.speaker_box.get():
                        self.speaker_box.set(options[0])

                elif event == "count":
                    self.count_label.configure(text=f"Eligible notes: {data}")

                elif event == "total":
                    self.progress["value"] = 0
                    self.progress_label.configure(text=f"0 / {data}")

                elif event == "progress":
                    current, total = data
                    percent = (current / total * 100) if total else 0
                    self.progress["value"] = percent
                    self.progress_label.configure(text=f"{current} / {total}")

                elif event == "finished":
                    self.is_processing = False
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    self.log("Ready.")

        except queue.Empty:
            pass

        self.root.after(100, self.handle_events)

    def on_close(self):
        if self.is_processing:
            if not messagebox.askyesno(
                "Exit",
                "Generation is still running. Request stop and exit?",
            ):
                return
            self.stop_event.set()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = App(root)
    root.mainloop()
