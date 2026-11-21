#!/usr/bin/env python3
"""
Firefox Kiosk & Profile Manager.
Launches separate Firefox instances with dedicated profiles onto specific screens.
Enforces non-minimizable, non-closable kiosk mode with an automated watchdog supervisor.
"""

import subprocess
import os
import re
import shutil
import time
import threading
import logging
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core import overlay_state

logger = logging.getLogger("xinput_seating.kiosk")

from core.paths import CONFIG_DIR, PROFILES_DIR


def run_command(args, timeout=5):
    """Run a shell command safely, returning (stdout, stderr, returncode)."""
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.stdout.strip(), proc.stderr.strip(), proc.returncode
    except Exception as exc:
        return "", str(exc), -1


SYSTEM_POLICY_PATHS = [
    Path("/etc/firefox/policies/policies.json"),
    Path("/usr/lib/firefox/distribution/policies.json"),
    Path("/usr/lib64/firefox/distribution/policies.json"),
    Path("/etc/firefox/policies.json"),
]


def check_system_policies_installed() -> bool:
    """Checks if system-wide Firefox enterprise policies are in place."""
    return any(p.exists() for p in SYSTEM_POLICY_PATHS)


def validate_kiosk_url(url: str) -> str:
    """Validates that URL begins with http://, https://, or about:."""
    if not url or not isinstance(url, str):
        raise ValueError("Kiosk URL must be a non-empty string.")
    clean = url.strip()
    if not (clean.startswith("http://") or clean.startswith("https://") or clean.startswith("about:")):
        raise ValueError(f"Invalid kiosk URL '{url}': must start with http://, https://, or about:")
    return clean


def should_reset(last_input_ts: float, now: float, minutes: int) -> bool:
    """
    Pure function determining if an idle privacy reset is due.
    minutes <= 0 disables reset.
    Returns True if elapsed time (now - last_input_ts) >= minutes * 60.
    """
    if minutes <= 0 or last_input_ts <= 0:
        return False
    if now < last_input_ts:
        return False
    return (now - last_input_ts) >= (minutes * 60)


def reset_profile_data(profile_path: Path):
    """
    Cleans browser cache, cookies, session history from the profile directory,
    retaining user.js preferences and distribution policies.
    """
    if not profile_path.exists():
        return
    preserved = {"user.js", "distribution"}
    for item in profile_path.iterdir():
        if item.name in preserved:
            continue
        try:
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
        except Exception as exc:
            logger.debug(f"Could not remove {item} during profile reset: {exc}")


class KioskManager:
    """Manages multi-screen Firefox kiosk sessions and enforces window restrictions."""

    def __init__(self):
        self.running_processes: Dict[str, subprocess.Popen] = {}
        self.window_ids: Dict[str, str] = {}
        self.kiosk_configs: Dict[str, Dict] = {}
        self.sleeping_cfgs: Dict[str, Dict] = {}
        self._watchdog_thread: Optional[threading.Thread] = None
        self._stop_watchdog = threading.Event()
        self._lock = threading.Lock()
        # Optional hook: callback(seat_id, window_id). Used to give the seat's
        # keyboard master focus on its kiosk window.
        self.on_window_ready = None
        self._last_bound: Dict[str, str] = {}
        self.overlay_seat: Optional[str] = None
        self._demoted_fs: Dict[str, bool] = {}  # seat -> True if we removed fullscreen for the overlay
        self.shield = None   # KioskShield (Super-key block + window policing)
        self.engine = None   # XInputSeatingEngine (falls back to on_window_ready's owner)
        self.idle_reset_minutes: int = 0
        self.last_input_ts: Dict[str, float] = {}

        PROFILES_DIR.mkdir(parents=True, exist_ok=True)

    def record_input(self, seat_id: str, ts: Optional[float] = None):
        """Updates the last recorded user activity timestamp for a seat."""
        self.last_input_ts[seat_id] = ts if ts is not None else time.time()

    def reset_seat_kiosk(self, seat_id: str) -> bool:
        """Restarts a seat's Firefox kiosk with a wiped profile (privacy reset)."""
        logger.info(f"Resetting seat '{seat_id}' kiosk profile for privacy...")
        cfg = self.kiosk_configs.get(seat_id, {})
        profile_name = cfg.get("profile_name", seat_id)
        prof_path = self.get_profile_path(seat_id, profile_name=profile_name)

        # 1. Terminate current process
        self._terminate_seat_process(seat_id)

        # 2. Reset profile data (preserve user.js and distribution/)
        reset_profile_data(prof_path)

        # 3. Re-launch kiosk
        ok = self.launch_kiosk(
            seat_id=seat_id,
            kiosk_url=cfg.get("kiosk_url", "https://duckduckgo.com"),
            monitor_index=cfg.get("monitor_index", 0),
            display_geometry=cfg.get("display_geometry"),
            enforce_lock=cfg.get("enforce_lock", True),
            auto_respawn=cfg.get("auto_respawn", True),
            profile_name=profile_name,
        )
        self.record_input(seat_id)
        return ok

    def check_idle_resets(self, now: Optional[float] = None):
        """Checks if any active seat has exceeded idle_reset_minutes."""
        if self.idle_reset_minutes <= 0:
            return
        current_time = now if now is not None else time.time()
        with self._lock:
            active_seats = [s for s in self.kiosk_configs.keys() if s not in self.sleeping_cfgs]

        for seat_id in active_seats:
            last = self.last_input_ts.get(seat_id, current_time)
            if should_reset(last, current_time, self.idle_reset_minutes):
                self.reset_seat_kiosk(seat_id)

    # -----------------------------------------------------------------------
    # Profile Setup & Lockdown
    # -----------------------------------------------------------------------
    def get_profile_path(self, seat_id: str, profile_name: Optional[str] = None) -> Path:
        """Returns the profile directory path for a given seat."""
        name = profile_name or seat_id
        p = PROFILES_DIR / name
        p.mkdir(parents=True, exist_ok=True)
        return p

    def setup_profile(
        self,
        seat_id: str,
        kiosk_url: str = "https://duckduckgo.com",
        profile_name: Optional[str] = None,
    ) -> Path:
        """
        Creates or updates a locked-down Firefox profile for the seat.
        Configures user.js and distribution policies to restrict navigation and close actions.
        """
        valid_url = validate_kiosk_url(kiosk_url)
        profile_path = self.get_profile_path(seat_id, profile_name=profile_name)

        user_js = profile_path / "user.js"
        escaped_url = json.dumps(valid_url)
        prefs = f"""// Auto-generated kiosk preferences for seat: {seat_id}
user_pref("browser.startup.homepage", {escaped_url});
user_pref("browser.startup.page", 1);
user_pref("browser.tabs.closeWindowWithLastTab", false);
user_pref("browser.warnOnQuit", false);
user_pref("browser.fullscreen.autohide", false);
user_pref("browser.fullscreen.animate", false);
user_pref("toolkit.cosmeticAnimations.enabled", false);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.sessionstore.max_resumed_crashes", 0);
user_pref("dom.disable_window_open_feature.close", true);
user_pref("dom.disable_window_open_feature.minimizable", true);
user_pref("browser.link.open_newwindow", 1);
user_pref("browser.link.open_newwindow.restriction", 0);
user_pref("extensions.pocket.enabled", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("privacy.sanitize.sanitizeOnShutdown", false);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("devtools.policy.disabled", true);
user_pref("browser.tabs.warnOnClose", false);
user_pref("security.fileuri.strict_origin_policy", true);
user_pref("app.update.auto", false);
user_pref("app.update.enabled", false);
"""
        try:
            user_js.write_text(prefs)
        except Exception as exc:
            logger.warning(f"Could not write user.js for {seat_id}: {exc}")

        dist_dir = profile_path / "distribution"
        dist_dir.mkdir(parents=True, exist_ok=True)
        policies_json = dist_dir / "policies.json"
        policies_data = {
            "policies": {
                "DisableAppUpdate": True,
                "DisableDeveloperTools": True,
                "BlockAboutConfig": True,
                "PromptForDownloadLocation": False,
                "OverrideFirstRunPage": valid_url,
                "OverridePostUpdatePage": valid_url,
                "SanitizeOnShutdown": False,
                "DontCheckDefaultBrowser": True,
                "DisableFirefoxStudies": True,
                "DisableTelemetry": True,
                "NoDefaultBookmarks": True,
            }
        }
        try:
            policies_json.write_text(json.dumps(policies_data, indent=2))
        except Exception as exc:
            logger.warning(f"Could not write policies.json for {seat_id}: {exc}")

        return profile_path

    # -----------------------------------------------------------------------
    # Firefox Launching
    # -----------------------------------------------------------------------
    def launch_kiosk(
        self,
        seat_id: str,
        kiosk_url: str = "https://duckduckgo.com",
        monitor_index: int = 0,
        display_geometry: Optional[Tuple[int, int, int, int]] = None,
        enforce_lock: bool = True,
        auto_respawn: bool = True,
        profile_name: Optional[str] = None,
        browser: str = "firefox",
    ) -> bool:
        """
        Launches a single Firefox instance in kiosk mode with its dedicated profile.
        display_geometry = (width, height, x, y). The window is moved to that rectangle
        by the window manager; Firefox's own --kiosk-monitor is NOT used because it is
        unreliable on X11/Xwayland and fights with our placement.
        """
        with self._lock:
            if seat_id in self.running_processes:
                self._terminate_seat_process(seat_id)

            profile_path = self.setup_profile(seat_id, kiosk_url, profile_name=profile_name)

            cmd = [
                browser,
                "--new-instance",
                "--profile", str(profile_path),
                "--kiosk",
                kiosk_url,
            ]

            logger.info(f"Launching Firefox Kiosk for '{seat_id}' (geometry {display_geometry}): {' '.join(cmd)}")
            try:
                env = os.environ.copy()
                env.pop("WAYLAND_DISPLAY", None)  # Force X11 / Xwayland for xinput compatibility
                env["MOZ_ENABLE_WAYLAND"] = "0"
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env=env,
                )
                self.running_processes[seat_id] = proc
                self.kiosk_configs[seat_id] = {
                    "kiosk_url": kiosk_url,
                    "monitor_index": monitor_index,
                    "display_geometry": display_geometry,
                    "enforce_lock": enforce_lock,
                    "auto_respawn": auto_respawn,
                    "profile_name": profile_name or seat_id,
                    "browser": browser,
                }
                self.record_input(seat_id)
            except Exception as exc:
                logger.error(f"Failed to spawn Firefox for seat '{seat_id}': {exc}")
                return False

        # Always place the window on its monitor; lock flags only if enforce_lock.
        t = threading.Thread(
            target=self._enforce_window_after_launch,
            args=(seat_id, proc.pid, display_geometry, enforce_lock),
            daemon=True,
        )
        t.start()

        return True

    def _terminate_seat_process(self, seat_id: str):
        """Terminates an individual seat process."""
        proc = self.running_processes.get(seat_id)
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self.running_processes.pop(seat_id, None)
            self.window_ids.pop(seat_id, None)

    # -----------------------------------------------------------------------
    # Window placement & constraints
    # -----------------------------------------------------------------------
    @staticmethod
    def _window_area(win_id: str) -> int:
        out, _, rc = run_command(["xdotool", "getwindowgeometry", "--shell", win_id])
        if rc != 0:
            return 0
        vals = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
        try:
            return int(vals.get("WIDTH", 0)) * int(vals.get("HEIGHT", 0))
        except ValueError:
            return 0

    def _find_window_id_for_pid(self, pid: int, timeout_sec: int = 15) -> Optional[str]:
        """Finds the main visible X11 window of the process or its profile children (largest one wins)."""
        start = time.time()
        prof_str = None
        for sid, proc in list(self.running_processes.items()):
            if getattr(proc, "pid", None) == pid:
                pname = self.kiosk_configs.get(sid, {}).get("profile_name", sid)
                prof_str = str(self.get_profile_path(sid, profile_name=pname))
                break

        while time.time() - start < timeout_sec:
            out, _, rc = run_command(["xdotool", "search", "--onlyvisible", "--pid", str(pid)])
            if rc == 0 and out:
                ids = [l.strip() for l in out.splitlines() if l.strip()]
                ids = [i for i in ids if self._window_area(i) > 200 * 200]
                if ids:
                    return max(ids, key=self._window_area)

            out2, _, rc2 = run_command(["wmctrl", "-l", "-p"])
            if rc2 == 0 and out2:
                for line in out2.splitlines():
                    parts = line.split()
                    if len(parts) >= 3:
                        if parts[2] == str(pid):
                            return parts[0]
                        if prof_str and parts[2].isdigit():
                            try:
                                cmdline = Path(f"/proc/{parts[2]}/cmdline").read_bytes().decode("utf-8", errors="ignore").replace("\x00", " ")
                                if "firefox" in cmdline.lower() and prof_str in cmdline:
                                    return parts[0]
                            except Exception:
                                pass

            time.sleep(0.4)
        return None

    def _enforce_window_after_launch(
        self,
        seat_id: str,
        pid: int,
        display_geometry: Optional[Tuple[int, int, int, int]] = None,
        enforce_lock: bool = True,
    ):
        """Waits for the window, moves it onto its monitor, then applies lock flags."""
        win_id = self._find_window_id_for_pid(pid)
        if not win_id:
            logger.warning(f"Could not find window ID for seat '{seat_id}' (PID {pid}) within timeout.")
            return

        with self._lock:
            self.window_ids[seat_id] = win_id

        self._notify_window(seat_id, win_id)  # bind to seat's pointer/keyboard immediately
        time.sleep(1.0)  # let Firefox finish its own startup fullscreen first
        logger.info(f"Placing window {win_id} for seat '{seat_id}' at {display_geometry}...")
        self.place_window(win_id, display_geometry)
        if enforce_lock:
            self.lock_window(win_id)
        self._notify_window(seat_id, win_id)

    def _overlay_blocks(self, seat_id: str) -> bool:
        """True while the Control Board is whitelisted on this seat (any process)."""
        return self.overlay_seat == seat_id or overlay_state.is_active(seat_id)

    def invalidate_focus_bindings(self, seat_id: Optional[str] = None):
        """Invalidates cached focus bindings so _notify_window will re-bind on the next tick."""
        with self._lock:
            if seat_id:
                self._last_bound.pop(seat_id, None)
            else:
                self._last_bound.clear()

    def _notify_window(self, seat_id: str, win_id: str, force: bool = False):
        if self._overlay_blocks(seat_id):
            return  # never pin focus back to the kiosk while the overlay owns the seat

        with self._lock:
            if not force and self._last_bound.get(seat_id) == win_id:
                return
            self._last_bound[seat_id] = win_id

        cb = self.on_window_ready
        if cb:
            try:
                cb(seat_id, win_id)
            except Exception as exc:
                logger.warning(f"on_window_ready failed for {seat_id}: {exc}")

    def place_window(self, win_id: str, display_geometry: Optional[Tuple[int, int, int, int]] = None):
        """
        Moves the window onto the target monitor and re-fullscreens it there.
        The WM fullscreens onto whichever monitor the window currently sits on,
        so the move must be applied (hence the short pauses) before fullscreen is re-added.
        """
        if display_geometry:
            w, h, x, y = display_geometry
            run_command(["wmctrl", "-i", "-r", win_id, "-b", "remove,fullscreen,maximized_vert,maximized_horz"])
            time.sleep(0.4)
            run_command(["wmctrl", "-i", "-r", win_id, "-e", f"0,{x},{y},{w},{h}"])
            run_command(["xdotool", "windowmove", win_id, str(x), str(y)])
            time.sleep(0.4)
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "add,fullscreen"])

    def lock_window(self, win_id: str, display_geometry: Optional[Tuple[int, int, int, int]] = None):
        """Enforces always-on-top and strips close/minimize actions on an X11 window."""
        if display_geometry:
            self.place_window(win_id, display_geometry)

        run_command(["wmctrl", "-i", "-r", win_id, "-b", "add,fullscreen,above"])
        run_command(["xprop", "-id", win_id, "-set", "_NET_WM_ALLOWED_ACTIONS", "_NET_WM_ACTION_FULLSCREEN"])

    def restore_and_unminimize(self, win_id: str):
        """Restores a minimized or hidden kiosk window back to fullscreen."""
        logger.info(f"Unminimizing and raising kiosk window {win_id}...")
        run_command(["wmctrl", "-i", "-a", win_id])
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "remove,hidden"])
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "add,fullscreen,above"])

    # -----------------------------------------------------------------------
    # Supervisor Watchdog
    # -----------------------------------------------------------------------
    def start_watchdog(self, interval_sec: float = 1.5):
        """Starts the background supervisor watchdog thread."""
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return

        self._stop_watchdog.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            args=(interval_sec,),
            daemon=True,
            name="KioskWatchdog",
        )
        self._watchdog_thread.start()
        logger.info("Kiosk supervisor watchdog started.")

    def stop_watchdog(self):
        """Stops the supervisor watchdog."""
        self._stop_watchdog.set()
        if self._watchdog_thread:
            self._watchdog_thread.join(timeout=2)
            self._watchdog_thread = None
        self.stop_shield()
        logger.info("Kiosk supervisor watchdog stopped.")

    def _watchdog_loop(self, interval_sec: float):
        """Respawns killed instances / unminimizes hidden ones, except on whitelisted (overlay) seats."""
        while not self._stop_watchdog.is_set():
            if self._stop_watchdog.wait(interval_sec):
                break

            self.check_idle_resets()

            with self._lock:
                active_seats = [s for s in self.kiosk_configs.keys() if s not in self.sleeping_cfgs]

            for seat_id in active_seats:
                if self._stop_watchdog.is_set():
                    break

                # Control Board is whitelisted: no respawn, no focus pinning, no restore.
                if self._overlay_blocks(seat_id):
                    continue

                with self._lock:
                    proc = self.running_processes.get(seat_id)
                    cfg = self.kiosk_configs.get(seat_id, {})
                    win_id = self.window_ids.get(seat_id)

                if not cfg:  # seat torn down while we were iterating: never respawn
                    continue

                if proc is None or proc.poll() is not None:
                    if cfg.get("auto_respawn", True):
                        logger.warning(f"[Watchdog] Kiosk process for seat '{seat_id}' terminated! Auto-respawning...")
                        self.launch_kiosk(
                            seat_id=seat_id,
                            kiosk_url=cfg.get("kiosk_url", "https://duckduckgo.com"),
                            monitor_index=cfg.get("monitor_index", 0),
                            display_geometry=cfg.get("display_geometry"),
                            enforce_lock=cfg.get("enforce_lock", True),
                            auto_respawn=True,
                            profile_name=cfg.get("profile_name", seat_id),
                            browser=cfg.get("browser", "firefox"),
                        )
                    continue

                if win_id:
                    self._notify_window(seat_id, win_id)

                if win_id and cfg.get("enforce_lock", True):
                    out, _, rc = run_command(["xprop", "-id", win_id, "_NET_WM_STATE"])
                    if rc == 0 and "_NET_WM_STATE_HIDDEN" in out:
                        logger.warning(f"[Watchdog] Seat '{seat_id}' window was minimized! Restoring immediately...")
                        self.restore_and_unminimize(win_id)

    # -----------------------------------------------------------------------
    # Multi-Seat Launch Orchestrator
    # -----------------------------------------------------------------------
    @staticmethod
    def _geometry_for_seats(displays_info: Optional[List[Dict]]) -> List[Optional[Tuple[int, int, int, int]]]:
        """
        Resolves each seat's monitor geometry from the SAVED SEAT CONFIG (by output name),
        so the browser lands on the same monitor the seat's pointer is confined to.
        Falls back to display order only if the configured output is missing.
        """
        geoms: List[Optional[Tuple[int, int, int, int]]] = [None, None]
        if not displays_info:
            return geoms
        by_name = {d["name"]: d for d in displays_info}

        try:
            from core.config_manager import ConfigManager
            seats = ConfigManager().load_config().get("seats", [])
        except Exception:
            seats = []

        for i in range(2):
            d = None
            if i < len(seats):
                d = by_name.get(seats[i].get("display"))
            if d is None and i < len(displays_info):
                d = displays_info[i]
            if d and d.get("width") and d.get("height"):
                geoms[i] = (d["width"], d["height"], d["x"], d["y"])
        return geoms

    def launch_dual_kiosks(
        self,
        seat1_url: str = "https://duckduckgo.com",
        seat2_url: str = "https://www.google.com",
        displays_info: Optional[List[Dict]] = None,
        enforce_lock: bool = True,
        seat_configs: Optional[List[Dict]] = None,
        watchdog_interval_sec: float = 1.5,
    ) -> bool:
        """Launches Seat 1 and Seat 2 kiosks, each on the monitor configured for that seat."""
        if not check_system_policies_installed():
            logger.warning(
                "Firefox system enterprise policies not detected in /etc/firefox/policies/policies.json. "
                "Run 'sudo ./install-policies.sh' to lock down about:config, developer tools, and updates."
            )

        geom1, geom2 = self._geometry_for_seats(displays_info)
        s1_cfg = (seat_configs[0] if seat_configs and len(seat_configs) > 0 else {}) or {}
        s2_cfg = (seat_configs[1] if seat_configs and len(seat_configs) > 1 else {}) or {}

        s1_url = s1_cfg.get("kiosk_url") or seat1_url
        s2_url = s2_cfg.get("kiosk_url") or seat2_url
        s1_lock = s1_cfg.get("lock_kiosk", enforce_lock)
        s2_lock = s2_cfg.get("lock_kiosk", enforce_lock)
        s1_respawn = s1_cfg.get("auto_respawn", True)
        s2_respawn = s2_cfg.get("auto_respawn", True)
        s1_prof = s1_cfg.get("profile_name", "seat1")
        s2_prof = s2_cfg.get("profile_name", "seat2")
        s1_browser = s1_cfg.get("browser", "firefox")
        s2_browser = s2_cfg.get("browser", "firefox")

        ok1 = self.launch_kiosk(
            "seat1", s1_url, monitor_index=0, display_geometry=geom1,
            enforce_lock=s1_lock, auto_respawn=s1_respawn, profile_name=s1_prof, browser=s1_browser,
        )
        time.sleep(1.5)  # stagger so window discovery doesn't race between the two instances
        ok2 = self.launch_kiosk(
            "seat2", s2_url, monitor_index=1, display_geometry=geom2,
            enforce_lock=s2_lock, auto_respawn=s2_respawn, profile_name=s2_prof, browser=s2_browser,
        )

        if s1_lock or s2_lock or s1_respawn or s2_respawn:
            self.start_watchdog(interval_sec=watchdog_interval_sec)
        if s1_lock or s2_lock:
            self.start_shield()

        return ok1 and ok2

    def is_sleeping(self, seat_id: str) -> bool:
        with self._lock:
            return seat_id in self.sleeping_cfgs

    def sleep_seat(
        self,
        seat_id: str,
        kiosk_url: str = "https://duckduckgo.com",
        monitor_index: int = 0,
        lock_kiosk: bool = True,
    ):
        """Puts a seat to sleep when its monitor disconnects (stops browser, records config)."""
        with self._lock:
            cur = self.kiosk_configs.get(seat_id, {})
            self.sleeping_cfgs[seat_id] = {
                "kiosk_url": cur.get("kiosk_url", kiosk_url),
                "monitor_index": cur.get("monitor_index", monitor_index),
                "enforce_lock": cur.get("enforce_lock", lock_kiosk),
            }
            logger.info(f"Kiosk for seat '{seat_id}' is sleeping (display disconnected). Terminating browser instance.")
            self._terminate_seat_process(seat_id)

    def resume_seat(
        self,
        seat_id: str,
        display_geometry: Optional[Tuple[int, int, int, int]] = None,
    ) -> bool:
        """Resumes a sleeping seat on its reconnected monitor and relaunches the kiosk."""
        with self._lock:
            cfg = self.sleeping_cfgs.pop(seat_id, None) or self.kiosk_configs.get(seat_id, {})
        url = cfg.get("kiosk_url", "https://duckduckgo.com")
        mon = cfg.get("monitor_index", 1 if seat_id == "seat2" else 0)
        lock = cfg.get("enforce_lock", True)
        logger.info(f"Resuming seat '{seat_id}' on geometry {display_geometry} (URL: {url})...")
        return self.launch_kiosk(seat_id, url, monitor_index=mon, display_geometry=display_geometry, enforce_lock=lock)

    def stop_all_kiosks(self):
        """Stops all running kiosk instances (both in-process and system-wide) and shuts down the watchdog."""
        self.stop_watchdog()
        with self._lock:
            seats = list(self.running_processes.keys())
            for seat_id in seats:
                self._terminate_seat_process(seat_id)
            self.kiosk_configs.clear()
            self.sleeping_cfgs.clear()
            self.window_ids.clear()

        # System-wide termination of any external Firefox kiosks using our profiles
        try:
            from core.uninstaller import Uninstaller
            u = Uninstaller()
            external_pids = u.find_kiosks()
            if external_pids:
                logger.info(f"Terminating external kiosk processes: {external_pids}")
                u._terminate(external_pids, "kiosk browsers")
        except Exception as exc:
            logger.debug(f"External kiosk cleanup notice: {exc}")

        self.invalidate_focus_bindings()
        logger.info("All kiosk instances stopped.")

    # -----------------------------------------------------------------------
    # Overlay whitelist & priority handling
    # -----------------------------------------------------------------------
    def set_overlay_seat(self, seat_id: Optional[str]):
        """Whitelists a seat for the Control Board (shared across processes); None clears it."""
        prev = self.overlay_seat
        self.overlay_seat = seat_id
        if prev and prev != seat_id:
            overlay_state.clear(prev)
            self.invalidate_focus_bindings(prev)
        if seat_id is None:
            self.invalidate_focus_bindings()
        elif seat_id:
            overlay_state.mark_active(seat_id)
        logger.info(f"Kiosk watchdog overlay whitelist set to: {seat_id}")

    def _kiosk_window(self, seat_id: str) -> Optional[str]:
        win_id = self.window_ids.get(seat_id)
        if not win_id:
            self.discover_running_kiosks()
            win_id = self.window_ids.get(seat_id)
        return win_id

    def set_kiosk_above(self, seat_id: str, above: bool):
        """Temporarily adds or removes the 'above' state from a seat's kiosk window."""
        win_id = self._kiosk_window(seat_id)
        if win_id:
            action = "add" if above else "remove"
            run_command(["wmctrl", "-i", "-r", win_id, "-b", f"{action},above"])
            logger.info(f"Set kiosk window {win_id} for seat '{seat_id}' above={above}")

    def demote_kiosk(self, seat_id: str):
        """Pushes the seat's kiosk beneath everything so the overlay can sit on top."""
        win_id = self._kiosk_window(seat_id)
        if not win_id:
            return
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "remove,above"])
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "add,below"])
        run_command(["xdotool", "windowlower", win_id])

    def force_unfullscreen_kiosk(self, seat_id: str):
        """
        Last resort: many WMs stack fullscreen windows over everything, including
        'above' windows. Drop fullscreen (window keeps its monitor-sized geometry).
        """
        win_id = self._kiosk_window(seat_id)
        if not win_id:
            return
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "remove,fullscreen,above"])
        run_command(["xdotool", "windowlower", win_id])
        self._demoted_fs[seat_id] = True
        logger.info(f"Kiosk {win_id} ({seat_id}) un-fullscreened so the overlay can take priority.")

    def restore_kiosk(self, seat_id: str):
        """Undoes demote/unfullscreen: kiosk returns to fullscreen + above."""
        self.invalidate_focus_bindings(seat_id)
        win_id = self._kiosk_window(seat_id)
        if not win_id:
            return
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "remove,below"])
        run_command(["wmctrl", "-i", "-r", win_id, "-b", "add,fullscreen,above"])
        self._demoted_fs.pop(seat_id, None)

    @staticmethod
    def _stack_index(win_id) -> int:
        out, _, rc = run_command(["xprop", "-root", "_NET_CLIENT_LIST_STACKING"])
        if rc != 0:
            return -1
        ids = [int(x, 16) for x in re.findall(r"0x[0-9a-fA-F]+", out)]
        try:
            return ids.index(int(str(win_id), 0))
        except ValueError:
            return -1

    def is_stacked_above_kiosk(self, top_win, seat_id: str) -> bool:
        """True if `top_win` is above the seat's kiosk in the WM stacking order."""
        kiosk = self._kiosk_window(seat_id)
        if not kiosk:
            return True
        t, k = self._stack_index(top_win), self._stack_index(kiosk)
        return t == -1 or k == -1 or t > k

    # -----------------------------------------------------------------------
    # Kiosk shield (Super-key block + window policing)
    # -----------------------------------------------------------------------
    def start_shield(self):
        """Only the Control Board may ever cover a kiosk; see core/kiosk_shield.py."""
        if self.shield and self.shield.is_running():
            return
        from core.kiosk_shield import KioskShield
        engine = self.engine or getattr(self.on_window_ready, "__self__", None)
        self.shield = KioskShield(self, engine)
        self.shield.start()

    def stop_shield(self):
        sh, self.shield = self.shield, None
        if sh:
            sh.stop()

    def discover_running_kiosks(self) -> Dict[str, Dict]:
        """
        Discovers active Firefox kiosk processes and windows on the system,
        populating window_ids even if this KioskManager didn't spawn them.
        Matches both custom configured profile_name and default seat1/seat2 profile paths.
        """
        out, _, rc = run_command(["wmctrl", "-l", "-p"])
        if rc != 0 or not out:
            return {}

        profile_to_seat = {"profiles/seat1": "seat1", "profiles/seat2": "seat2"}
        try:
            from core.config_manager import ConfigManager
            for s in ConfigManager().load_config().get("seats", []):
                sid = s.get("id")
                pname = s.get("profile_name") or sid
                if sid and pname:
                    profile_to_seat[f"profiles/{pname}"] = sid
        except Exception:
            pass
        for sid, cfg in self.kiosk_configs.items():
            pname = cfg.get("profile_name") or sid
            profile_to_seat[f"profiles/{pname}"] = sid

        discovered = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                win_id = parts[0]
                try:
                    pid = int(parts[2])
                except ValueError:
                    continue

                cmdline_path = Path(f"/proc/{pid}/cmdline")
                if cmdline_path.exists():
                    try:
                        cmdline = cmdline_path.read_bytes().decode("utf-8", errors="ignore").replace("\x00", " ")
                        if "firefox" in cmdline.lower():
                            for marker, seat_id in profile_to_seat.items():
                                if marker in cmdline:
                                    self.window_ids[seat_id] = win_id
                                    discovered[seat_id] = {"pid": pid, "window_id": win_id, "running": True}
                                    break
                    except Exception:
                        pass
        return discovered

    def is_any_kiosk_running(self) -> bool:
        """Returns True if any kiosk instance is currently alive."""
        with self._lock:
            for p in self.running_processes.values():
                if p.poll() is None:
                    return True
        # Check system discovery
        discovered = self.discover_running_kiosks()
        return len(discovered) > 0

    def get_status(self) -> Dict[str, Dict]:
        """Returns status dictionary of running kiosks."""
        with self._lock:
            status = {}
            for seat_id, proc in self.running_processes.items():
                alive = proc.poll() is None
                status[seat_id] = {
                    "running": alive,
                    "pid": proc.pid if alive else None,
                    "window_id": self.window_ids.get(seat_id),
                    "url": self.kiosk_configs.get(seat_id, {}).get("kiosk_url", ""),
                }
            if not status or not any(s.get("running") for s in status.values()):
                discovered = self.discover_running_kiosks()
                if discovered:
                    return discovered
            return status
