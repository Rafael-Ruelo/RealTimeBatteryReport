"""
=====================================================================
DIAGNOSIS LOG — Real-Time Battery Health Widget
=====================================================================

ISSUE REPORTED:
  Widget shows "N/A" / "WMI data unavailable", but battery_widget_errors.log
  never appears in the exe's folder, and the JSON seed data isn't reflected.

ROOT CAUSE FOUND (confirmed by code review):
  In CapacityWorker.run(), log_error() was ONLY called inside the `except`
  block. If the PowerShell/WMI command ran successfully but returned empty
  output, or output without a comma, or non-digit parts, the code fell
  through with design_cap/full_cap left as None -- with NO exception raised
  and therefore NO log entry written. This exactly matches the symptom:
  "unavailable" status with zero trace of why. FIXED below -- see the
  `if design_cap is None or full_cap is None:` block in CapacityWorker.run().

STILL PENDING (needs user to run manually and report back):
  Run this exact command in a plain terminal (not through the widget) to
  see RAW output, bypassing all of the app's exception handling:

    powershell -ExecutionPolicy Bypass -NoProfile -Command "$s = Get-CimInstance -Namespace root/WMI -ClassName BatteryStaticData; $f = Get-CimInstance -Namespace root/WMI -ClassName BatteryFullChargedCapacity; if ($s -and $f) { Write-Output ($s.DesignedCapacity.ToString() + ',' + $f.FullChargedCapacity.ToString()) }"

  - If it prints real numbers (e.g. "48004,47700") -> WMI itself is fine.
    The problem is specific to the frozen exe's subprocess environment
    (e.g. antivirus sandboxing an unsigned --onefile exe, PATH differences,
    or the working directory the exe launches from). Next step would be
    to add explicit cwd= and full path to powershell.exe in subprocess.check_output().
  - If it prints nothing / errors -> WMI is not returning data on this
    machine right now, independent of the widget entirely. Would need to
    check Windows battery driver / whether Get-CimInstance for these
    classes works at all on this system.

  Also worth checking once the fix below is rebuilt: does
  battery_widget_errors.log appear at all now? If WMI fails but the log
  STILL doesn't appear, that points to a second issue -- the exe's folder
  not being writable (e.g. AV quarantine, permissions), since log_error()
  itself swallows write failures silently by design.

NOT YET RULED OUT:
  - Whether the currently-running .exe was rebuilt AFTER the sys.frozen
    path fix was added. An old exe would still have the earlier bugs.
  - Whether battery_history.json is physically sitting next to the exe
    that is actually being launched (vs. the project folder).
=====================================================================
"""

import sys
import ctypes
import subprocess
import json
import os
import traceback
from datetime import datetime
from ctypes import wintypes
from PySide6.QtCore import Qt, QTimer, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QSizeGrip, QFrame
)

# --- Anchor all file paths to the exe's own directory when frozen,
#     or the script's directory when run as plain .py ---
if getattr(sys, 'frozen', False):
    SCRIPT_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

HISTORY_FILE = os.path.join(SCRIPT_DIR, "battery_history.json")
LOG_FILE = os.path.join(SCRIPT_DIR, "battery_widget_errors.log")

# Only log a new history entry if capacity moved by more than this many mWh.
# Filters out driver noise so the degradation curve stays clean.
CAPACITY_LOG_THRESHOLD = 50

CREATE_NO_WINDOW = 0x08000000

# --- Design capacity fallback ---
# On this machine, the "BatteryStaticData" WMI class (which holds
# DesignedCapacity) throws a generic provider failure (0x80041001) even
# when run elevated, while "BatteryFullChargedCapacity" works fine. This
# points to a driver-level gap specific to this laptop, not a permissions
# or code issue -- confirmed via direct PowerShell testing.
#
# Design capacity is a fixed manufacturer spec for a given physical
# battery and does not change over time (unlike full charge capacity,
# which we still always query live). So unlike the earlier fallback
# numbers we removed, hardcoding this single value is legitimate --
# it's not standing in for live data, it's a static constant.
#
# Sourced from: powercfg /batteryreport, DESIGN CAPACITY field.
# Update this if you ever replace the physical battery.
DESIGN_CAPACITY_FALLBACK_MWH = 48004



def log_error(context, exc):
    """Append errors to a log file instead of silently swallowing them."""
    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"[{datetime.now().isoformat()}] {context}: {exc}\n")
            f.write(traceback.format_exc() + "\n")
    except Exception:
        pass  # if even logging fails, there's nothing more we can do


# Native Windows API structure for battery status (zero process overhead)
class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ('ACLineStatus', wintypes.BYTE),
        ('BatteryFlag', wintypes.BYTE),
        ('BatteryLifePercent', wintypes.BYTE),
        ('SystemStatusFlag', wintypes.BYTE),
        ('BatteryLifeTime', wintypes.DWORD),
        ('BatteryFullLifeTime', wintypes.DWORD),
    ]


class CapacityWorker(QThread):
    """
    Runs the PowerShell/WMI query off the UI thread so the widget
    never freezes while it waits for powershell.exe to spin up.
    """
    # design_cap, full_cap (ints or None), design_cap_is_fallback (bool)
    result_ready = Signal(object, object, bool)

    def _query_wmi_value(self, class_name, property_name):
        """
        Queries a single WMI class/property independently. Returns the int
        value, or None if the query fails or returns nothing usable.
        Querying each class separately (instead of one combined command)
        means a failure in one class doesn't block a working one --
        this is what surfaced the BatteryStaticData-specific failure on
        this machine while BatteryFullChargedCapacity kept working fine.
        """
        try:
            cmd = (
                f'powershell -ExecutionPolicy Bypass -NoProfile -Command "'
                f'$r = Get-CimInstance -Namespace root/WMI -ClassName {class_name}; '
                f'if ($r) {{ Write-Output $r.{property_name}.ToString() }}"'
            )
            output = subprocess.check_output(
                cmd, shell=True, text=True, creationflags=CREATE_NO_WINDOW, timeout=15
            ).strip()
            if output.isdigit():
                return int(output)
            log_error(
                f"{class_name}.{property_name} query ran without error but returned no usable data",
                f"raw output: {output!r}"
            )
        except Exception as e:
            log_error(f"{class_name}.{property_name} query failed", e)
        return None

    def run(self):
        full_cap = self._query_wmi_value("BatteryFullChargedCapacity", "FullChargedCapacity")
        design_cap = self._query_wmi_value("BatteryStaticData", "DesignedCapacity")
        design_cap_is_fallback = False

        # If live design capacity is unavailable but we do have a live
        # full-charge reading, fall back to the known static spec instead
        # of losing health-percentage tracking entirely. This is safe
        # because design capacity doesn't change for a given battery --
        # unlike full_cap, which is never allowed to fall back to a
        # hardcoded number.
        if design_cap is None and full_cap is not None:
            design_cap = DESIGN_CAPACITY_FALLBACK_MWH
            design_cap_is_fallback = True
            log_error(
                "Using DESIGN_CAPACITY_FALLBACK_MWH",
                f"live BatteryStaticData query failed; using constant {DESIGN_CAPACITY_FALLBACK_MWH}"
            )

        self.result_ready.emit(design_cap, full_cap, design_cap_is_fallback)


class BatteryWidget(QWidget):
    def __init__(self):
        super().__init__()
        self.design_cap = None
        self.full_cap = None
        self.last_ac_state = None
        self.data_valid = False      # True only once we have REAL full_cap data
        self.design_cap_is_fallback = False  # True if design_cap came from the static constant
        self.drag_position = None    # avoid AttributeError if move happens before first click
        self.worker = None

        self.init_ui()

        # Kick off the first (async) capacity fetch
        self.update_capacities()

        # Fast timer: charge % & AC status every 10s (cheap native call)
        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.update_battery_status)
        self.status_timer.start(10000)

        # Slow timer: re-check full charge capacity every 10 minutes
        self.capacity_timer = QTimer(self)
        self.capacity_timer.timeout.connect(self.update_capacities)
        self.capacity_timer.start(600000)

        self.update_battery_status()

    # ---------- Capacity tracking ----------

    def update_capacities(self):
        """Kicks off an async WMI query instead of blocking the UI thread."""
        if self.worker is not None and self.worker.isRunning():
            return  # a query is already in flight, don't stack them
        self.worker = CapacityWorker()
        self.worker.result_ready.connect(self.on_capacities_ready)
        self.worker.start()

    def on_capacities_ready(self, design_cap, full_cap, design_cap_is_fallback):
        # full_cap must ALWAYS be a real live reading -- this is the number
        # that actually changes as the battery degrades, so it's never
        # allowed to come from a fallback constant.
        if design_cap and full_cap:
            self.design_cap = design_cap
            self.full_cap = full_cap
            self.design_cap_is_fallback = design_cap_is_fallback
            self.data_valid = True
            self.log_capacity_change(full_cap, design_cap)
        else:
            # Don't invent numbers. If we've never gotten real data, stay invalid
            # so the UI can honestly show "N/A" instead of a fake health %.
            if not self.data_valid:
                self.design_cap = None
                self.full_cap = None

        self.update_battery_status()

    def log_capacity_change(self, full_cap, design_cap):
        """Logs capacity snapshots, but only on meaningful change (not driver jitter)."""
        history = []
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r") as f:
                    history = json.load(f)
            except Exception as e:
                log_error("Reading history file failed", e)
                history = []

        last_logged_cap = history[-1]["full_cap"] if history else None
        is_first_run = last_logged_cap is None
        changed_enough = (
            last_logged_cap is not None
            and abs(last_logged_cap - full_cap) >= CAPACITY_LOG_THRESHOLD
        )

        if is_first_run or changed_enough:
            entry = {
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "full_cap": full_cap,
                "design_cap": design_cap,
                "health_pct": round((full_cap / design_cap) * 100, 2),
            }
            history.append(entry)
            try:
                with open(HISTORY_FILE, "w") as f:
                    json.dump(history, f, indent=4)
            except Exception as e:
                log_error("Writing history file failed", e)

    def get_capacity_delta(self):
        """Net capacity change (mWh) since tracking began."""
        if os.path.exists(HISTORY_FILE):
            try:
                with open(HISTORY_FILE, "r") as f:
                    history = json.load(f)
                if history and self.full_cap is not None:
                    return self.full_cap - history[0]["full_cap"]
            except Exception as e:
                log_error("Computing capacity delta failed", e)
        return 0

    # ---------- UI ----------

    def init_ui(self):
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self.setMinimumSize(230, 145)
        self.resize(250, 155)

        outer_layout = QVBoxLayout()
        outer_layout.setContentsMargins(0, 0, 0, 0)
        self.setLayout(outer_layout)

        self.card = QFrame()
        self.card.setObjectName("BatteryCard")
        outer_layout.addWidget(self.card)

        main_layout = QVBoxLayout(self.card)
        main_layout.setContentsMargins(12, 8, 12, 8)
        main_layout.setSpacing(4)

        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)

        self.title_label = QLabel("REAL-TIME BATTERY HEALTH")
        self.btn_min = QPushButton("—")
        self.btn_close = QPushButton("✕")

        self.btn_min.setFixedSize(18, 18)
        self.btn_close.setFixedSize(18, 18)

        self.btn_min.clicked.connect(self.showMinimized)
        self.btn_close.clicked.connect(self.close)

        top_bar.addWidget(self.title_label)
        top_bar.addStretch()
        top_bar.addWidget(self.btn_min)
        top_bar.addWidget(self.btn_close)

        main_layout.addLayout(top_bar)

        self.health_label = QLabel("Calculating...")
        self.stats_label = QLabel("Initializing...")

        main_layout.addWidget(self.health_label)
        main_layout.addWidget(self.stats_label)

        grip_layout = QHBoxLayout()
        grip_layout.addStretch()
        self.sizegrip = QSizeGrip(self)
        grip_layout.addWidget(self.sizegrip)
        main_layout.addLayout(grip_layout)

        self.title_label.setObjectName("title_label")
        self.btn_min.setObjectName("min_btn")
        self.btn_close.setObjectName("close_btn")

        self.setStyleSheet(
            "QFrame#BatteryCard { "
            "    background-color: rgba(15, 15, 15, 215); "
            "    border: 1px solid rgba(255, 255, 255, 45); "
            "    border-radius: 12px; "
            "} "
            "QLabel#title_label { "
            "    font-family: 'Segoe UI', sans-serif; "
            "    font-size: 9px; "
            "    font-weight: bold; "
            "    color: #AAAAAA; "
            "    letter-spacing: 1px; "
            "    background: transparent; "
            "    border: none; "
            "} "
            "QLabel { "
            "    font-family: 'Segoe UI', sans-serif; "
            "    color: #FFFFFF; "
            "    background: transparent; "
            "    border: none; "
            "} "
            "QPushButton { "
            "    background-color: rgba(255, 255, 255, 20); "
            "    color: #DDDDDD; "
            "    border: none; "
            "    border-radius: 4px; "
            "    font-size: 10px; "
            "    font-weight: bold; "
            "} "
            "QPushButton:hover { "
            "    background-color: rgba(255, 255, 255, 50); "
            "    color: #FFFFFF; "
            "} "
            "QPushButton#close_btn:hover { "
            "    background-color: #e74c3c; "
            "    color: #FFFFFF; "
            "} "
            "QSizeGrip { "
            "    width: 12px; "
            "    height: 12px; "
            "    background: transparent; "
            "} "
        )

        self.health_label.setStyleSheet("font-size: 26px; font-weight: bold; color: #2ecc71; background: transparent;")
        self.stats_label.setStyleSheet("font-size: 11px; color: #cccccc; background: transparent;")

        screen_geometry = QApplication.primaryScreen().geometry()
        self.move(screen_geometry.width() - self.width() - 30, 40)

    def update_battery_status(self):
        """Uses native Win32 API to check plug status and real-time percentage."""
        status = SYSTEM_POWER_STATUS()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            self.stats_label.setText("Status: unavailable")
            return

        current_pct = status.BatteryLifePercent
        current_ac_state = status.ACLineStatus

        # 255 (0xFF) is the Win32 sentinel for "unknown" on some systems
        # (no battery, driver not reporting, etc.)
        pct_unknown = current_pct == 255
        ac_unknown = current_ac_state == 255

        if not ac_unknown and self.last_ac_state is not None and self.last_ac_state != current_ac_state:
            self.update_capacities()
        if not ac_unknown:
            self.last_ac_state = current_ac_state

        is_charging = "Unknown" if ac_unknown else ("Plugged in" if current_ac_state == 1 else "Not Plugged in")

        if self.data_valid and self.design_cap and self.design_cap > 0:
            health_pct = round((self.full_cap / self.design_cap) * 100, 2)

            if health_pct >= 80:
                color = "#2ecc71"  # Green
            elif health_pct >= 60:
                color = "#f1c40f"  # Yellow
            else:
                color = "#e74c3c"  # Red

            self.health_label.setStyleSheet(f"font-size: 26px; font-weight: bold; color: {color}; background: transparent;")
            self.health_label.setText(f"{health_pct}%")

            delta = self.get_capacity_delta()
            delta_str = f"{delta:+d} mWh" if delta != 0 else "0 mWh"

            pct_str = "?" if pct_unknown else f"{current_pct}%"
            design_tag = " (spec)" if self.design_cap_is_fallback else ""
            self.stats_label.setText(
                f"Charge: {pct_str} ({is_charging})\n"
                f"Full Cap: {self.full_cap:,} mWh (Delta: {delta_str})\n"
                f"Design Cap: {self.design_cap:,} mWh{design_tag}"
            )
        else:
            # Honest "no data" state instead of a fabricated number
            self.health_label.setStyleSheet("font-size: 26px; font-weight: bold; color: #888888; background: transparent;")
            self.health_label.setText("N/A")
            pct_str = "?" if pct_unknown else f"{current_pct}%"
            self.stats_label.setText(f"Charge: {pct_str} ({is_charging})\nWMI data unavailable\n(see battery_widget_errors.log)")

    # ---------- Window drag handlers ----------

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_position = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.MouseButton.LeftButton and self.drag_position is not None:
            self.move(event.globalPosition().toPoint() - self.drag_position)
            event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    widget = BatteryWidget()
    widget.show()
    sys.exit(app.exec())