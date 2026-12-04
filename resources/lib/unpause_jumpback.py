"""
Unpause Jumpback Add-on for Kodi

This add-on provides functionality to automatically jump back a configurable amount 
when resuming playback after a pause.

The add-on supports multiple jumpback modes, with configurable timing:

- Jump back on resume (default behaviour)
- Jump back on pause (for low-power systems)
- Jump back on playback start from resume points
- Jump back after fast-forward/rewind operations

"""

import threading
import time

import xbmc
import xbmcaddon
from bossanova808.logger import Logger

player: 'MyPlayer | None' = None
kodi_monitor: 'MyMonitor | None' = None

# Fallback values (the settings.xml defaults) used if a setting cannot be read with its declared type
_BOOL_DEFAULTS = {
    'jumpbackonresume': True,
    'jumpbackonplaybackstarted': True,
    'ExcludeLiveTV': False,
    'ExcludeHTTP': False,
    'ExcludePathOption': False,
    'ExcludePathOption2': False,
    'ExcludePathOption3': False,
}
_INT_DEFAULTS = {
    'jumpbacksecs': 4,
    'waitforjumpback': 10,
    'jumpbacksecsfwdx2': 2,
    'jumpbacksecsfwdx4': 4,
    'jumpbacksecsfwdx8': 8,
    'jumpbacksecsfwdx16': 16,
    'jumpbacksecsfwdx32': 32,
    'jumpbacksecsrwdx2': 2,
    'jumpbacksecsrwdx4': 4,
    'jumpbacksecsrwdx8': 8,
    'jumpbacksecsrwdx16': 16,
    'jumpbacksecsrwdx32': 32,
}
_SPEEDS = (2, 4, 8, 16, 32)


def run():
    """
    Main entry point for the add-on.

    Initialises the logger, creates player and monitor instances, and waits
    for Kodi's abort request. Kodi delivers the player and monitor callbacks
    while the main thread waits. Cleans up on exit or abort signals.
    """
    global player
    global kodi_monitor

    Logger.start()
    try:
        kodi_monitor = MyMonitor()
        player = MyPlayer()
        kodi_monitor.waitForAbort()
    except Exception as e:
        Logger.error(f'Unhandled exception in run(): {e}')
        raise
    finally:
        if player is not None:
            player.reset_playback_state()
        Logger.stop()
        player = None
        kodi_monitor = None


def _read_bool(addon: xbmcaddon.Addon, key: str) -> bool:
    try:
        return addon.getSettingBool(key)
    except Exception:
        Logger.debug(f"Invalid/missing setting '{key}', defaulting to {_BOOL_DEFAULTS[key]}")
        return _BOOL_DEFAULTS[key]


def _read_int(addon: xbmcaddon.Addon, key: str) -> int:
    try:
        return addon.getSettingInt(key)
    except Exception:
        Logger.debug(f"Invalid/missing setting '{key}', defaulting to {_INT_DEFAULTS[key]}")
        return _INT_DEFAULTS[key]


def _read_path(addon: xbmcaddon.Addon, key: str) -> str:
    try:
        return addon.getSettingString(key).strip()
    except Exception:
        Logger.debug(f"Invalid/missing setting '{key}', defaulting to empty")
        return ''


class MyPlayer(xbmc.Player):
    """
    Custom Kodi Player class that handles unpause jumpback functionality.

    This class extends xbmc.Player to provide automatic jumpback functionality
    when video playback is resumed after being paused, fast-forwarded, or rewound.
    Audio playback is ignored before any other Kodi player call is made.

    The class supports multiple jumpback modes:
    - Jump back on resume: Seeks backward when playback resumes after pause
    - Jump back on pause: Seeks backward during the pause (for low-power systems)
    - Jump back on playback start: Seeks backward when starting from resume points
    - Jump back after fast-forward/rewind at different speeds

    Exclusion settings allow skipping jumpback for specific content types or paths.
    """

    def __init__(self):
        """
        Initialize the MyPlayer instance.

        Sets up all state variables and loads settings from Kodi's
        add-on configuration.
        """
        super().__init__()
        Logger.debug('MyPlayer - init')

        # Playback state
        self.paused_time = 0.0
        self.last_playback_speed = 1

        # On-Pause mode timer state: the generation counter invalidates a timer that fires after a cancel
        self._timer_lock = threading.Lock()
        self._pause_timer = None
        self._pause_generation = 0

        # Settings (filled by load_settings)
        self.jump_back_on_resume = True
        self.jump_back_on_playback_started = True
        self.jump_back_secs_after_pause = 0
        self.wait_for_jumpback = 0
        self._fwd_deltas = {}
        self._rwd_deltas = {}
        self.exclude_live_tv = False
        self.exclude_http = False
        self._excluded_paths = ()
        self._has_exclusions = False

        self.load_settings()

    def load_settings(self):
        """
        Load and cache settings from Kodi's add-on settings.

        Reads every setting through one short-lived add-on handle, so the values
        are current after a settings change. Precomputes the FF/RW jump tables
        and the exclusion data that the playback callbacks use.

        Logs the current jumpback mode after loading settings.
        """
        addon = xbmcaddon.Addon()

        self.jump_back_on_resume = _read_bool(addon, 'jumpbackonresume')
        self.jump_back_on_playback_started = _read_bool(addon, 'jumpbackonplaybackstarted')
        self.jump_back_secs_after_pause = _read_int(addon, 'jumpbacksecs')
        self.wait_for_jumpback = _read_int(addon, 'waitforjumpback')
        self._fwd_deltas = {speed: _read_int(addon, f'jumpbacksecsfwdx{speed}') for speed in _SPEEDS}
        self._rwd_deltas = {speed: _read_int(addon, f'jumpbacksecsrwdx{speed}') for speed in _SPEEDS}

        self.exclude_live_tv = _read_bool(addon, 'ExcludeLiveTV')
        self.exclude_http = _read_bool(addon, 'ExcludeHTTP')
        excluded_paths = []
        for option, path_key in (('ExcludePathOption', 'ExcludePath'),
                                 ('ExcludePathOption2', 'ExcludePath2'),
                                 ('ExcludePathOption3', 'ExcludePath3')):
            if _read_bool(addon, option):
                path = _read_path(addon, path_key)
                if path:
                    excluded_paths.append(path)
        self._excluded_paths = tuple(excluded_paths)
        self._has_exclusions = self.exclude_live_tv or self.exclude_http or bool(self._excluded_paths)

        if self.jump_back_on_resume:
            Logger.info(f'Settings loaded, jump back set to: On Resume with a jump back of {self.jump_back_secs_after_pause} seconds')
        else:
            Logger.info(f'Settings loaded, jump back set to: On Pause with a jump back of {self.jump_back_secs_after_pause} seconds')

    def is_excluded(self, full_path: str) -> bool:
        """
        Check if the given file path should be excluded from jumpback functionality.

        Tests the provided path against configured exclusion rules including:
        - Live TV streams (pvr:// protocol)
        - HTTP/HTTPS streams
        - Up to 3 custom excluded paths

        Args:
            full_path (str): The full file path or URL to check for exclusion

        Returns:
            bool: True if the path should be excluded from jumpback, False otherwise
        """
        if not full_path:
            return True

        if self.exclude_live_tv and full_path.startswith("pvr://"):
            Logger.info("Video is playing via Live TV, which is set as an excluded location.")
            return True

        if self.exclude_http and full_path.startswith(("http://", "https://")):
            Logger.info("Video is playing via HTTP source, which is set as an excluded location.")
            return True

        for excluded_path in self._excluded_paths:
            if excluded_path in full_path:
                Logger.info(f"Video is playing from '{excluded_path}', which is set as an excluded path.")
                return True

        Logger.debug(f"Not excluded: '{full_path}'")
        return False

    def _playing_file_is_excluded(self) -> bool:
        """
        Return True if the playing file matches an exclusion rule, or if no file is playing.
        Makes no Kodi call when no exclusion is configured.
        """
        if not self._has_exclusions:
            return False
        try:
            return self.is_excluded(self.getPlayingFile())
        except RuntimeError:
            Logger.debug('No file is playing, could not getPlayingFile()')
            return True

    def _get_time(self) -> float:
        """Return the playback position in seconds, or -1.0 if nothing is playing."""
        try:
            return self.getTime()
        except RuntimeError:
            Logger.debug('No file is playing, could not getTime()')
            return -1.0

    def _seek(self, seconds: float) -> bool:
        """Seek to the given position. Return False if playback ended first."""
        try:
            self.seekTime(seconds)
            return True
        except RuntimeError:
            Logger.debug('No file is playing, could not seekTime()')
            return False

    def _cancel_pause_timer(self):
        """Cancel any armed On-Pause jumpback timer and invalidate one that is already firing."""
        with self._timer_lock:
            self._pause_generation += 1
            timer = self._pause_timer
            self._pause_timer = None
        if timer is not None:
            timer.cancel()

    def reset_playback_state(self):
        """Cancel any pending On-Pause jumpback and clear the pause and speed tracking."""
        self._cancel_pause_timer()
        self.paused_time = 0.0
        self.last_playback_speed = 1

    def _jump_back_while_paused(self, generation: int):
        """
        Perform the On-Pause mode jumpback. Runs from the timer thread, or directly when there is no wait.
        Does nothing if the pause was resumed, stopped or replaced after the timer was armed.
        """
        with self._timer_lock:
            if generation != self._pause_generation:
                return
            self._pause_timer = None
        if not self.isPlayingVideo():
            return
        current_time = self._get_time()
        if current_time <= 0:
            return
        jump_back_secs = self.jump_back_secs_after_pause
        if current_time > jump_back_secs:
            if self._seek(current_time - jump_back_secs):
                Logger.info(f'Playback paused - jumped back {jump_back_secs}s to: {int(current_time - jump_back_secs)} seconds')
        elif self._seek(0):
            # Paused within the jump back window - round off to the very start instead of not seeking at all
            Logger.info('Playback paused near the start of the video - jumped back to 0:00 instead')

    def onPlayBackResumed(self):
        """
        Handle playback resume events (default jumpback mode).

        Called when playback is resumed after being paused. This is the default
        behaviour where the pause position remains where the user actually paused,
        which is usually the desired behaviour.

        When jump_back_on_resume is enabled, seeks back if the video was paused
        for longer than the wait setting and the file is not excluded.

        When jump_back_on_resume is disabled, cancels any pending On-Pause jumpback.
        """
        if not self.jump_back_on_resume:
            self._cancel_pause_timer()
            return

        paused_at = self.paused_time
        self.paused_time = 0.0
        if (self.jump_back_secs_after_pause <= 0
                or paused_at <= 0.0
                or (time.monotonic() - paused_at) <= self.wait_for_jumpback):
            return
        if not self.isPlayingVideo():
            return
        if self._playing_file_is_excluded():
            return

        current_time = self._get_time()
        if current_time <= 0:
            return
        jump_back_secs = self.jump_back_secs_after_pause
        if current_time > jump_back_secs:
            if self._seek(current_time - jump_back_secs):
                Logger.info(f'Resumed after {int(time.monotonic() - paused_at)}s pause, with {jump_back_secs}s jump back')
        elif self._seek(0):
            # Paused within the jump back window - round off to the very start instead of not seeking at all
            Logger.info('Resumed near the start of the video - jumped back to 0:00 instead')

    def onPlayBackPaused(self):
        """
        Handle playback pause events.

        In the default On-Resume mode, records the pause time only. The resume
        callback does every other check.

        In the On-Pause mode (for low-power systems), arms a cancellable timer
        that jumps back during the pause once the wait setting has elapsed.
        This prevents jankiness on resume, but the paused image also jumps back.
        """
        if self.jump_back_on_resume:
            if self.jump_back_secs_after_pause > 0 and self.isPlayingVideo():
                self.paused_time = time.monotonic()
            else:
                self.paused_time = 0.0
            return

        self._cancel_pause_timer()
        if self.jump_back_secs_after_pause <= 0 or not self.isPlayingVideo():
            return
        if self._playing_file_is_excluded():
            return

        with self._timer_lock:
            generation = self._pause_generation
            if self.wait_for_jumpback > 0:
                timer = threading.Timer(self.wait_for_jumpback, self._jump_back_while_paused, args=(generation,))
                timer.daemon = True
                self._pause_timer = timer
                timer.start()
                return
        self._jump_back_while_paused(generation)

    def onAVStarted(self):
        """
        Handle audio/video start events.

        Resets the pause and speed tracking for the new item. If
        jump_back_on_playback_started is enabled, jumps back when video playback
        begins from a resume point (not from the beginning).

        Checks exclusion settings and only performs jumpback if the current
        playback position is beyond the jump back amount.
        """
        self.reset_playback_state()

        if not (self.jump_back_on_playback_started and self.jump_back_secs_after_pause > 0):
            return
        if not self.isPlayingVideo():
            return

        # Note: unlike onPlayBackPaused/onPlayBackResumed, we deliberately do NOT round off to 0:00
        # when current_time is within the jump back window here. Shortly after playback starts,
        # Kodi can report a small non-zero getTime() that reflects real elapsed decode time rather
        # than an actual saved resume bookmark (an old XBMC/Kodi timer quirk - see v2.3.1 changelog).
        # Treating that as "resume near the start" causes a spurious seek-to-0 stutter on sources
        # with a bit of startup latency (reported with the Play Random Videos add-on), even though
        # the video was never actually resuming from a saved point.
        current_time = self._get_time()
        jump_back_secs = self.jump_back_secs_after_pause
        if current_time <= jump_back_secs:
            return
        if self._playing_file_is_excluded():
            return

        resume_time = current_time - jump_back_secs
        if self._seek(resume_time):
            Logger.info(f"Resumed playback from saved time: {int(current_time)} "
                        f"with jump back seconds: {jump_back_secs}, "
                        f"thus resume time: {int(resume_time)}")

    def onPlayBackStopped(self):
        """Cancel any pending On-Pause jumpback and clear the playback tracking."""
        self.reset_playback_state()

    def onPlayBackEnded(self):
        """Cancel any pending On-Pause jumpback and clear the playback tracking."""
        self.reset_playback_state()

    def onPlayBackError(self):
        """Cancel any pending On-Pause jumpback and clear the playback tracking."""
        self.reset_playback_state()

    def onPlayBackSpeedChanged(self, speed):
        """
        Handle playback speed change events.

        Called when the playback speed changes (e.g., fast-forward, rewind, or
        return to normal speed). When returning to normal speed (speed == 1)
        from fast-forward or rewind, performs configurable jumpback operations.

        Supports different jumpback amounts for different fast-forward/rewind speeds:
        - Fast-forward: Jump back after returning to normal speed
        - Rewind: Jump forward after returning to normal speed
        - Speeds supported: 2x, 4x, 8x, 16x, 32x

        Args:
            speed (int): The new playback speed (1 = normal, >1 = fast-forward,
                        <0 = rewind, 0 = paused)
        """
        prev_speed = self.last_playback_speed
        self.last_playback_speed = speed
        if speed != 1:
            return

        # fwd => jump back; rwd => jump forward
        if prev_speed > 1:
            direction = -1
            delta = self._fwd_deltas.get(prev_speed, 0)
        else:
            direction = 1
            delta = self._rwd_deltas.get(-prev_speed, 0)
        if not delta:
            return
        if not self.isPlayingVideo():
            return
        if self._playing_file_is_excluded():
            return

        current_time = self._get_time()
        if current_time < 0:
            return
        resume_time = max(0, int(current_time + (delta * direction)))
        if direction == 1:
            # Clamp within stream bounds
            try:
                total = int(self.getTotalTime())
                if total > 0:
                    resume_time = min(resume_time, total - 1)
            except (RuntimeError, TypeError, ValueError):
                pass

        if self._seek(resume_time):
            Logger.info(f'onPlayBackSpeedChanged: last_speed={prev_speed}, jumped {"back" if direction == -1 else "forward"} {delta}s to {resume_time}')


class MyMonitor(xbmc.Monitor):
    """
    Custom Kodi Monitor class for handling system events.

    This class extends xbmc.Monitor to handle settings changes and other
    system events that affect the unpause jumpback functionality.

    Primary responsibility is to reload player settings when the user
    changes add-on configuration through Kodi's settings interface.
    """

    def __init__(self):
        """Initialise the MyMonitor instance."""
        super().__init__()
        Logger.debug('MyMonitor - init')

    def onSettingsChanged(self):
        """
        Handle add-on settings change events.

        Called when the user changes settings in the add-on configuration.
        Reloads settings in the player if it's initialised, or defers loading
        until the player is available.

        This ensures that configuration changes take effect immediately without
        requiring a restart of the add-on.
        """
        if player is not None:
            player.load_settings()
        else:
            Logger.debug('Settings changed before player initialised; deferring.')
