# Anki Voice Generator

A small desktop tool that generates Japanese sentence audio with VOICEVOX and adds it to existing Anki notes. It only fills empty audio fields. It never creates new notes or cards.

## Requirements

- Python 3.8 or newer (Tkinter included, as on standard Windows installs)
- [Anki](https://apps.ankiweb.net/) with the [AnkiConnect](https://ankiweb.net/shared/info/2055492159) add-on (code `2055492159`)
- [VOICEVOX](https://voicevox.hiroshiba.jp/) engine running locally
- The `requests` Python package (the script installs it automatically on first run if it is missing)

## Setup

1. Install Python and tick "Add Python to PATH" during installation.
2. Install the AnkiConnect add-on in Anki, then restart Anki.
3. Start Anki and keep it open.
4. Start VOICEVOX and keep it running.
5. Run the script:

   python anki_voice_generator.py

The first run may take a few extra seconds while `requests` installs.

## How to use

1. Click **Test Connections** to confirm Anki and VOICEVOX are reachable.
   Defaults: AnkiConnect `http://127.0.0.1:8765`, VOICEVOX `http://127.0.0.1:50021`.
2. Click **Load Anki Settings**, then choose a **Deck**. The note types and fields used by that deck load into the dropdowns.
3. Choose the **Sentence Field** (text to speak) and the **Sentence Audio Field** (where audio goes).
   Leave **Note Type** empty to scan all note types in the deck.
4. Click **Load Voices** and choose a character/style. Adjust speed, pitch, intonation and volume if you want, then click **Test Voice** to hear a sample.
5. Click **Check Eligible Notes** to see how many notes need audio.
6. Keep **Dry run** ticked and click **Start Generation** to preview. The log shows what each note would get and nothing is changed.
7. When the preview looks right, untick **Dry run** and click **Start Generation** again.
8. Click **Save Settings** to keep your choices in `config.json`.

## Options

- **Skip notes with existing audio**: leaves notes whose audio field already has content untouched.
- **Dry run**: preview only. It does not generate audio or modify Anki.
- **Stop**: finishes the current note, then stops.

## Safety

- Only the chosen audio field is changed, and only if it is empty at the moment of update.
- Audio files are stored in Anki's media folder as `anki_sentence_<noteId>_<hash>.wav`.
- Back up your Anki collection (File > Switch Profile > or Tools > Create Backup) before the first real run.

## Files created

- `config.json`: saved settings, next to the script.
- `voice_test.wav`: sample audio from Test Voice.

## Troubleshooting

- **Connection failed**: make sure Anki and VOICEVOX are open, and check the URLs.
- **No fields in dropdowns**: select a deck first, or click Load Anki Settings.
- **Eligible notes is 0**: check that the field names are correct and that the audio field is empty.
- **Test Voice does not play**: automatic playback works on Windows only. On other systems, open `voice_test.wav` manually.
- **Tkinter missing on Linux**: run `sudo apt install python3-tk`.
