#instant commands tools:

from pycaw.pycaw import AudioUtilities
import screen_brightness_control as sbc
import pyautogui as pyg
from datetime import datetime
import time
from pathlib import Path
from typing import Optional


class Command_Handler:
    def __init__(self):
        self.is_recording = False
        print('✅ Loaded Command_Handler')

    def _get_audio_device(self):
        devices = AudioUtilities.GetSpeakers()
        return devices, devices.EndpointVolume

    def get_volume(self) -> str:
        try:
            devices, volume = self._get_audio_device()
            current_pct = round(volume.GetMasterVolumeLevelScalar() * 100)
            is_muted = bool(volume.GetMute())
            return f"Current volume: {current_pct}% ({'muted' if is_muted else 'unmuted'})."
        except Exception as e:
            return f"Failed to read volume: {e}"

    def set_volume(self, percentage: Optional[int] = None, mute: Optional[bool] = None) -> str:
        try:
            devices, volume = self._get_audio_device()
            parts = []

            if percentage is not None:
                clamped = max(0, min(100, int(percentage)))
                devices.volume_percent = clamped
                parts.append(f"Volume set to {clamped}%")

            if mute is True:
                volume.SetMute(1, None)
                parts.append("device muted")
            elif mute is False:
                volume.SetMute(0, None)
                parts.append("device unmuted")

            current_pct = round(volume.GetMasterVolumeLevelScalar() * 100)
            is_muted = bool(volume.GetMute())
            if not parts:
                return f"No change requested. Current volume: {current_pct}% ({'muted' if is_muted else 'unmuted'})."

            return f"{', '.join(parts)}. Current volume: {current_pct}% ({'muted' if is_muted else 'unmuted'})."
        except Exception as e:
            return f"Failed to update volume: {e}"

    def mute(self) -> str:
        return self.set_volume(mute=True)

    def unmute(self) -> str:
        return self.set_volume(mute=False)

    def get_brightness(self) -> str:
        try:
            current_brightness = sbc.get_brightness()
            return f"Current brightness: {current_brightness}%"
        except Exception as e:
            return f"Failed to read brightness: {e}"

    def screen_brightness(self, brightness: int = 50) -> str:
        try:
            clamped = max(0, min(100, int(brightness)))
            current_brightness = sbc.get_brightness()  # list per monitor, e.g. [10, 20]
            sbc.set_brightness(clamped)
            return f"Brightness set to {clamped}% (was {current_brightness})."
        except Exception as e:
            return f"Failed to set brightness: {e}"

    def screen_shot(self, retrn: bool = False):
        try:
            folder = Path("Screenshots")
            folder.mkdir(parents=True, exist_ok=True)

            now = datetime.now()
            formatted_dt = now.strftime("%d%m%Y_%H%M%S")
            image = pyg.screenshot()

            file_path = (folder / f"screenshot_{formatted_dt}.png").resolve()
            image.save(file_path)

            if retrn:
                return image
            return f"Screenshot successfully saved to: {file_path}"
        except Exception as e:
            return f"Failed to take screenshot: {e}"

    def start_recording(self, auto_select_fullscreen: bool = True) -> str:
        """
        Open Windows Snipping Tool recording overlay (Win+Shift+R).
        When auto_select_fullscreen is True, drags across the full screen
        (avoiding the (0,0) PyAutoGUI failsafe corner) so the recording region
        is pre-selected automatically.
        """
        try:
            pyg.hotkey("win", "shift", "r")
            time.sleep(1.0)

            if auto_select_fullscreen:
                screen_w, screen_h = pyg.size()
                start_x, start_y = 2, 2
                end_x, end_y = screen_w - 2, screen_h - 2

                pyg.moveTo(start_x, start_y, duration=0.1)
                pyg.mouseDown(button="left")
                pyg.moveTo(end_x, end_y, duration=0.45)
                pyg.mouseUp(button="left")
                self.is_recording = True
                return (
                    f"Opened Snipping Tool recording overlay (Win+Shift+R) and dragged "
                    f"the full-screen region ({screen_w}x{screen_h}). "
                    f"Click Start on the Snipping Tool bar to begin recording."
                )

            self.is_recording = True
            return (
                "Opened Snipping Tool recording overlay (Win+Shift+R). "
                "Select the screen region manually and click Start to begin recording."
            )
        except Exception as e:
            return f"Failed to start Snipping Tool recording: {e}"

    def stop_recording(self) -> str:
        self.is_recording = False
        return (
            "Snipping Tool does not have a global stop hotkey (Win+Shift+R opens a new capture). "
            "Please click the Stop button on the Snipping Tool recording bar."
        )

    def toggle_recording(self) -> str:
        if self.is_recording:
            return self.stop_recording()
        return self.start_recording()

    def execute_action(
        self,
        action: str,
        value: Optional[int] = None,
    ) -> str:
        """Unified dispatcher for LLM function calls."""
        act = (action or "").lower().strip()
        if act == "set_volume":
            if value is None:
                return "Missing 'value' (0-100) for set_volume."
            return self.set_volume(percentage=value)
        if act == "get_volume":
            return self.get_volume()
        if act == "mute":
            return self.mute()
        if act == "unmute":
            return self.unmute()
        if act == "set_brightness":
            if value is None:
                return "Missing 'value' (0-100) for set_brightness."
            return self.screen_brightness(brightness=value)
        if act == "get_brightness":
            return self.get_brightness()
        if act == "screenshot":
            return self.screen_shot(retrn=False)
        if act == "start_recording":
            return self.start_recording()
        if act == "stop_recording":
            return self.stop_recording()
        if act == "toggle_recording":
            return self.toggle_recording()
        return f"Unknown instant command action: '{action}'."


if __name__ == "__main__":
    obj = Command_Handler()
    print(obj.get_volume())
    print(obj.get_brightness())
