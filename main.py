from __future__ import annotations

import ctypes
import json
import os
import random
import subprocess
import sys
import threading
import time
from collections import deque

import pygame
import pystray
from PIL import Image, ImageDraw

APP_NAME = "BackgroundMusicPlayer"
SUPPORTED_EXTENSIONS = (".mp3", ".wav", ".ogg", ".flac")
VOLUME_STEP = 0.1
DEFAULT_VOLUME = 0.5
POLL_INTERVAL = 0.5
UI_REFRESH_INTERVAL = 1.0
HISTORY_LIMIT = 50
TOOLTIP_MAX = 120  # Windows tray tooltips are capped at 127 characters


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def hide_console_window() -> None:
    """Hide the Windows console window when running from a console subsystem."""
    if sys.platform == "win32":
        try:
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 0)
        except Exception:
            pass


def resource_path(relative_path: str) -> str:
    """Resolve bundled asset paths for both source runs and PyInstaller --onefile."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, relative_path)


def get_app_base_dir() -> str:
    """Return the directory containing the executable or script."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def is_dir_writable(path: str) -> bool:
    """Check whether the current user can create/write files in `path`."""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write_test")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("")
        os.remove(probe)
        return True
    except OSError:
        return False


def get_user_data_dir() -> str:
    """Return a user-writable application data directory."""
    if sys.platform == "win32":
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        root = os.path.expanduser("~/Library/Application Support")
    else:
        root = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    data_dir = os.path.join(root, APP_NAME)
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def resolve_sounds_folder() -> str:
    """Use portable `sounds/` if writable; otherwise fall back to user data dir."""
    portable_sounds = os.path.join(get_app_base_dir(), "sounds")
    if is_dir_writable(portable_sounds):
        return portable_sounds
    user_sounds = os.path.join(get_user_data_dir(), "sounds")
    os.makedirs(user_sounds, exist_ok=True)
    return user_sounds


def open_folder_in_explorer(folder_path: str) -> None:
    """Open a folder in the native file manager."""
    try:
        os.makedirs(folder_path, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(folder_path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder_path])
        else:
            subprocess.Popen(["xdg-open", folder_path])
    except OSError:
        pass


def load_tray_icon_image() -> Image.Image:
    """Load `icon.png` from bundled resources or fall back to a generated icon."""
    resample = getattr(Image, "Resampling", Image).LANCZOS
    for candidate in (
        resource_path("icon.png"),
        os.path.join(get_app_base_dir(), "icon.png"),
    ):
        if os.path.isfile(candidate):
            try:
                with Image.open(candidate) as img:
                    rgba = img.convert("RGBA")
                    if rgba.size != (64, 64):
                        rgba = rgba.resize((64, 64), resample)
                    return rgba
            except Exception:
                pass

    # Fallback 64x64 icon if icon.png is missing or unreadable
    img = Image.new("RGBA", (64, 64), (30, 41, 59, 255))
    draw = ImageDraw.Draw(img)
    accent = (56, 189, 248, 255)
    draw.ellipse((12, 36, 28, 52), fill=accent)
    draw.ellipse((36, 32, 52, 48), fill=accent)
    draw.rectangle((24, 14, 28, 44), fill=accent)
    draw.rectangle((48, 10, 52, 40), fill=accent)
    draw.polygon([(24, 14), (52, 10), (52, 18), (24, 22)], fill=accent)
    return img


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------

class MusicPlayer:
    """
    Locking rule: methods ending in `_locked` must be called while holding
    `self.lock`. `refresh_ui()` must be called WITHOUT holding the lock, so the
    tray thread and the main loop can never block each other on UI calls.
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._ui_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.tray_ready = threading.Event()

        self.sounds_folder = resolve_sounds_folder()
        self.config_path = os.path.join(get_user_data_dir(), "config.json")

        self.music_files: list[str] = []
        self.current_track_index = 0
        self.is_playing = False   # audio is actively playing
        self.is_paused = False    # a track is loaded and paused (can unpause)
        self.repeat_mode = False
        self.shuffle_mode = False
        self.volume = DEFAULT_VOLUME
        self.history: deque[str] = deque(maxlen=HISTORY_LIMIT)
        self.pending_notice: str | None = None  # shown as a tray notification
        self.icon: pystray.Icon | None = None
        self._last_title: str | None = None
        self.menu = self._build_menu()

        self._load_config()
        pygame.mixer.init()
        pygame.mixer.music.set_volume(self.volume)

        self._load_music_files_locked()
        if not self.music_files:
            self.show_empty_folder_prompt()
            sys.exit(0)

        # Start on a random track when shuffle is on
        if self.shuffle_mode:
            self.current_track_index = random.randrange(len(self.music_files))

    # ----- config ---------------------------------------------------------

    def _load_config(self) -> None:
        if not os.path.isfile(self.config_path):
            return
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            vol = float(data.get("volume", DEFAULT_VOLUME))
            self.volume = round(max(0.0, min(1.0, vol)), 2)
            self.repeat_mode = bool(data.get("repeat_mode", False))
            self.shuffle_mode = bool(data.get("shuffle_mode", False))
        except Exception:
            pass

    def _save_config_locked(self) -> None:
        tmp_path = f"{self.config_path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "volume": self.volume,
                        "repeat_mode": self.repeat_mode,
                        "shuffle_mode": self.shuffle_mode,
                    },
                    f,
                    indent=2,
                )
            os.replace(tmp_path, self.config_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    # ----- playlist -------------------------------------------------------

    def _load_music_files_locked(self) -> None:
        try:
            os.makedirs(self.sounds_folder, exist_ok=True)
            with os.scandir(self.sounds_folder) as entries:
                files = [
                    entry.path
                    for entry in entries
                    if entry.name.lower().endswith(SUPPORTED_EXTENSIONS)
                    and entry.is_file()
                ]
            files.sort(key=lambda p: os.path.basename(p).lower())
            self.music_files = files
        except OSError as exc:
            self.music_files = []
            self.pending_notice = f"Could not read sounds folder: {exc}"
        if self.current_track_index >= len(self.music_files):
            self.current_track_index = 0

    def show_empty_folder_prompt(self) -> None:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        open_now = messagebox.askyesno(
            "No Music Found",
            f"No supported audio files ({', '.join(SUPPORTED_EXTENSIONS)}) were found in:\n\n"
            f"{self.sounds_folder}\n\n"
            "Would you like to open this folder to add music?",
        )
        root.destroy()
        if open_now:
            open_folder_in_explorer(self.sounds_folder)

    # ----- info -----------------------------------------------------------

    def get_current_track_name(self) -> str:
        with self.lock:
            if not self.music_files:
                return "No tracks loaded"
            return os.path.basename(self.music_files[self.current_track_index])

    def get_playtime(self) -> str:
        with self.lock:
            if self.stop_event.is_set():
                return "00:00"
            try:
                pos_ms = pygame.mixer.music.get_pos()
            except pygame.error:
                return "00:00"
        if pos_ms < 0:
            return "00:00"
        total_seconds = pos_ms // 1000
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    # ----- core playback (call with lock held) ----------------------------

    def _play_index_locked(self, index: int) -> bool:
        """
        Play the track at `index`. Unplayable files are removed from the
        playlist and the next one is tried. Returns False if nothing could play.
        """
        skipped: list[str] = []
        while self.music_files and not self.stop_event.is_set():
            index %= len(self.music_files)
            path = self.music_files[index]
            try:
                pygame.mixer.music.load(path)
                pygame.mixer.music.set_volume(self.volume)
                pygame.mixer.music.play()
            except Exception:
                skipped.append(os.path.basename(path))
                self.music_files.pop(index)
                continue  # same index now points at the next file

            self.current_track_index = index
            self.is_playing = True
            self.is_paused = False
            self._queue_skip_notice_locked(skipped)
            return True

        # Nothing playable left
        self.current_track_index = 0
        self.is_playing = False
        self.is_paused = False
        self._queue_skip_notice_locked(skipped)
        return False

    def _queue_skip_notice_locked(self, skipped: list[str]) -> None:
        if not skipped:
            return
        names = ", ".join(skipped[:3])
        if len(skipped) > 3:
            names += f" and {len(skipped) - 3} more"
        self.pending_notice = f"Skipped unplayable file(s): {names}"

    def _pick_next_index_locked(self, step: int = 1) -> int:
        count = len(self.music_files)
        if count <= 1:
            return 0
        if self.shuffle_mode:
            idx = random.randrange(count - 1)
            return idx if idx < self.current_track_index else idx + 1
        return (self.current_track_index + step) % count

    def _push_history_locked(self) -> None:
        if not self.music_files:
            return
        self.history.append(self.music_files[self.current_track_index])

    # ----- tray actions ---------------------------------------------------

    def play_current_track(self) -> None:
        with self.lock:
            self._play_index_locked(self.current_track_index)
        self.wake_event.set()
        self.refresh_ui()

    def toggle_play_pause(self, icon=None, item=None) -> None:
        with self.lock:
            if not self.music_files:
                return
            if self.is_playing:
                try:
                    pygame.mixer.music.pause()
                except pygame.error:
                    pass
                self.is_playing = False
                self.is_paused = True
            elif self.is_paused:
                try:
                    pygame.mixer.music.unpause()
                    self.is_playing = True
                    self.is_paused = False
                except pygame.error:
                    self._play_index_locked(self.current_track_index)
            else:
                self._play_index_locked(self.current_track_index)
        self.wake_event.set()
        self.refresh_ui()

    def next_track(self, icon=None, item=None) -> None:
        with self.lock:
            if not self.music_files:
                return
            self._push_history_locked()
            self._play_index_locked(self._pick_next_index_locked(step=1))
        self.wake_event.set()
        self.refresh_ui()

    def prev_track(self, icon=None, item=None) -> None:
        with self.lock:
            if not self.music_files:
                return
            target: int | None = None
            if self.shuffle_mode:
                # Walk back through what actually played
                while self.history:
                    path = self.history.pop()
                    if path in self.music_files:
                        target = self.music_files.index(path)
                        break
                if target is None:
                    target = self.current_track_index  # no history: restart current
            else:
                target = (self.current_track_index - 1) % len(self.music_files)
            self._play_index_locked(target)
        self.wake_event.set()
        self.refresh_ui()

    def toggle_repeat(self, icon=None, item=None) -> None:
        with self.lock:
            self.repeat_mode = not self.repeat_mode
            self._save_config_locked()
        self.refresh_ui()

    def toggle_shuffle(self, icon=None, item=None) -> None:
        with self.lock:
            self.shuffle_mode = not self.shuffle_mode
            self._save_config_locked()
        self.refresh_ui()

    def _change_volume(self, delta: float) -> None:
        with self.lock:
            self.volume = round(max(0.0, min(1.0, self.volume + delta)), 2)
            try:
                pygame.mixer.music.set_volume(self.volume)
            except pygame.error:
                pass
            self._save_config_locked()
        self.refresh_ui()

    def volume_up(self, icon=None, item=None) -> None:
        self._change_volume(VOLUME_STEP)

    def volume_down(self, icon=None, item=None) -> None:
        self._change_volume(-VOLUME_STEP)

    def open_sounds_folder(self, icon=None, item=None) -> None:
        open_folder_in_explorer(self.sounds_folder)

    def reload_playlist(self, icon=None, item=None) -> None:
        with self.lock:
            was_empty = not self.music_files
            was_playing = self.is_playing
            current_path = None if was_empty else self.music_files[self.current_track_index]

            self._load_music_files_locked()

            if not self.music_files:
                try:
                    pygame.mixer.music.stop()
                except pygame.error:
                    pass
                self.is_playing = False
                self.is_paused = False
            elif current_path in self.music_files:
                # Current track still exists: keep playing/paused as before
                self.current_track_index = self.music_files.index(current_path)
            else:
                # Current track is gone (or the list was empty before)
                self.current_track_index = 0
                if was_playing or was_empty:
                    self._play_index_locked(0)
                else:
                    # Was paused: drop the deleted track, Play will start fresh
                    try:
                        pygame.mixer.music.stop()
                    except pygame.error:
                        pass
                    self.is_paused = False
        self.wake_event.set()
        self.refresh_ui()

    def exit_app(self, icon=None, item=None) -> None:
        self.stop_event.set()
        self.wake_event.set()
        with self.lock:
            self.is_playing = False
            self.is_paused = False
            try:
                pygame.mixer.music.stop()
                pygame.mixer.quit()
            except Exception:
                pass
        if self.icon is not None:
            self.icon.stop()

    # ----- tray UI --------------------------------------------------------

    def _track_label(self) -> str:
        with self.lock:
            track_name = self.get_current_track_name()
            playtime = self.get_playtime()
            paused = self.is_paused
        label = f"{track_name} ({playtime})"
        return f"{label} – Paused" if paused else label

    def _is_playing_state(self) -> bool:
        with self.lock:
            return self.is_playing

    def _is_repeat_state(self) -> bool:
        with self.lock:
            return self.repeat_mode

    def _is_shuffle_state(self) -> bool:
        with self.lock:
            return self.shuffle_mode

    def _volume_percent(self) -> int:
        with self.lock:
            return int(round(self.volume * 100))

    def _build_menu(self) -> pystray.Menu:
        # Labels are callables, so the menu is built once and just re-rendered
        return pystray.Menu(
            pystray.MenuItem(lambda item: self._track_label(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda item: "Pause" if self._is_playing_state() else "Play",
                self.toggle_play_pause,
                default=True,
            ),
            pystray.MenuItem("Next", self.next_track),
            pystray.MenuItem("Previous", self.prev_track),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Repeat", self.toggle_repeat, checked=lambda item: self._is_repeat_state()),
            pystray.MenuItem("Shuffle", self.toggle_shuffle, checked=lambda item: self._is_shuffle_state()),
            pystray.MenuItem(
                lambda item: f"Volume: {self._volume_percent()}%",
                pystray.Menu(
                    pystray.MenuItem("Volume Up (+10%)", self.volume_up),
                    pystray.MenuItem("Volume Down (-10%)", self.volume_down),
                ),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open Sounds Folder", self.open_sounds_folder),
            pystray.MenuItem("Reload Playlist", self.reload_playlist),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Exit", self.exit_app),
        )

    def refresh_ui(self, update_menu: bool = True) -> None:
        """Update tooltip/menu. Never call this while holding `self.lock`."""
        icon = self.icon
        if icon is None:
            return

        with self._ui_lock:
            with self.lock:
                notice, self.pending_notice = self.pending_notice, None

            try:
                title = f"Music: {self._track_label()}"
                if len(title) > TOOLTIP_MAX:
                    title = title[: TOOLTIP_MAX - 1] + "…"
                if title != self._last_title:
                    icon.title = title
                    self._last_title = title
                if update_menu:
                    icon.update_menu()
            except Exception:
                pass

            if notice:
                try:
                    icon.notify(notice, "Background Music Player")
                except Exception:
                    pass

    def _on_tray_ready(self, icon: pystray.Icon) -> None:
        icon.visible = True
        self.tray_ready.set()

    def setup_tray(self) -> None:
        try:
            self.icon = pystray.Icon(
                APP_NAME,
                load_tray_icon_image(),
                f"Music: {self.get_current_track_name()}",
                menu=self.menu,
            )
            self.icon.run(setup=self._on_tray_ready)
        except Exception:
            pass
        finally:
            self.tray_ready.set()
            self.stop_event.set()
            self.wake_event.set()

    # ----- main loop ------------------------------------------------------

    def run(self) -> None:
        tray_thread = threading.Thread(target=self.setup_tray, daemon=True)
        tray_thread.start()
        self.tray_ready.wait(timeout=5.0)

        if not self.stop_event.is_set():
            self.play_current_track()

        last_ui_refresh = time.monotonic()
        while not self.stop_event.is_set():
            self.wake_event.clear()
            track_changed = False
            with self.lock:
                if not self.stop_event.is_set() and self.is_playing:
                    try:
                        busy = pygame.mixer.music.get_busy()
                    except pygame.error:
                        busy = False
                    if not busy:
                        if self.repeat_mode:
                            self._play_index_locked(self.current_track_index)
                        elif self.music_files:
                            self._push_history_locked()
                            self._play_index_locked(self._pick_next_index_locked(step=1))
                        track_changed = True
                is_playing = self.is_playing
                has_notice = self.pending_notice is not None

            now = time.monotonic()
            if track_changed or has_notice:
                self.refresh_ui(update_menu=True)
                last_ui_refresh = now
            elif is_playing and now - last_ui_refresh >= UI_REFRESH_INTERVAL:
                self.refresh_ui(update_menu=False)
                last_ui_refresh = now

            if self.stop_event.is_set():
                break
            # Sleep with zero CPU wakeups when paused/stopped
            self.wake_event.wait(POLL_INTERVAL if is_playing else None)


def main() -> None:
    hide_console_window()
    try:
        player = MusicPlayer()
        player.run()
    except SystemExit:
        raise
    except Exception as exc:
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                "Background Music Player Error",
                f"An unexpected error occurred:\n\n{exc}",
            )
            root.destroy()
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()