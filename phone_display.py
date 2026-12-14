"""Control only the OnePlus 5 physical panel, using verified scrcpy v2.4."""
import hashlib
from pathlib import Path
import secrets
import socket
import subprocess
import threading
import time


class DisplayError(RuntimeError):
    pass


class PhoneDisplay:
    VERSION = "2.4"
    ASSET = Path(__file__).with_name("scrcpy-server-v2.4.jar")
    SHA256 = "93c272b7438605c055e127f7444064ed78fa9ca49f81156777fd201e79ce7ba3"
    # Separate from the cloud casting service's scrcpy-server.jar.
    JAR = "/data/local/tmp/oneplus-panel-power-v24.jar"
    EVENT = "/sys/class/graphics/fb0/show_blank_event"
    LED = "/sys/class/leds/lcd-backlight/brightness"

    def __init__(self, adb, serial):
        self.adb = [adb] + (["-s", serial] if serial else [])
        self.lock = threading.Lock()

    def _run(self, *args, timeout=5):
        return subprocess.check_output([*self.adb, *args], stderr=subprocess.DEVNULL, timeout=timeout)

    def _shell(self, *args):
        return self._run("shell", *args).decode("utf-8", "replace").strip()

    def panel_on(self):
        try:
            value = self._shell(f"dd if={self.EVENT} bs=64 count=1 2>/dev/null")
            return {"panel_power_on = 0": False, "panel_power_on = 1": True}.get(value)
        except (OSError, subprocess.SubprocessError):
            return None

    def _awake(self):
        power = self._shell("dumpsys", "power")
        return "mWakefulness=Awake" in power and "Display Power: state=ON" in power

    def _stage(self):
        # Upstream release and SHA256SUMS: https://github.com/Genymobile/scrcpy/releases/tag/v2.4
        existing = self._shell(f"if [ -e {self.JAR} ]; then sha256sum {self.JAR}; fi")
        if not existing:
            if not self.ASSET.is_file() or hashlib.sha256(self.ASSET.read_bytes()).hexdigest() != self.SHA256:
                raise DisplayError("熄屏组件缺失或校验失败")
            self._run("push", str(self.ASSET), self.JAR)
            existing = self._shell("sha256sum", self.JAR)
        if existing.partition(" ")[0] != self.SHA256:
            raise DisplayError("手机熄屏组件校验失败")

    def _command(self, on):
        scid = secrets.randbelow(0x7ffffffe) + 1
        target = f"localabstract:scrcpy_{scid:08x}"
        port = int(self._run("forward", "tcp:0", target).strip())
        proc = None
        try:
            cmd = (f"CLASSPATH={self.JAR} /system/bin/timeout 12 app_process / "
                   f"com.genymobile.scrcpy.Server {self.VERSION} scid={scid:08x} "
                   "video=false audio=false control=true tunnel_forward=true "
                   "send_device_meta=false send_dummy_byte=true clipboard_autosync=false "
                   "power_on=false cleanup=false")
            proc = subprocess.Popen([*self.adb, "shell", cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            sent = False
            until = time.monotonic() + 3.5
            while time.monotonic() < until and proc.poll() is None:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.4) as channel:
                        if channel.recv(1) == b"\x00":
                            # SET_SCREEN_POWER_MODE: NORMAL=2, OFF=0, never KEYCODE_POWER.
                            channel.sendall(bytes((10, 2 if on else 0)))
                            sent = True
                            time.sleep(0.35)
                            break
                except OSError:
                    pass
                time.sleep(0.1)
            try:
                log = proc.communicate(timeout=5)[0]
            except subprocess.TimeoutExpired as exc:
                log = exc.output or b""
            ack = b"Device screen turned on" if on else b"Device screen turned off"
            if not sent or ack not in log:
                raise DisplayError("手机没有确认显示控制指令")
        finally:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1)
            self._run("forward", "--remove", f"tcp:{port}")

    def _restore_brightness(self):
        # The earlier brightness-only method may have left this hardware value at zero.
        if self._shell(f"dd if={self.LED} bs=16 count=1 2>/dev/null") == "0":
            value = self._shell("settings", "get", "system", "screen_brightness")
            if value.isdecimal():
                self._shell(f'printf "%d\\n" {max(1, min(int(value), 255))} > {self.LED}')

    def _change(self, on):
        if self._shell("getprop", "ro.product.model") != "ONEPLUS A5000":
            raise DisplayError("当前手机不支持此实体屏控制")
        if not self._awake():
            if not on:
                raise DisplayError("手机已锁屏或休眠，请先亮屏")
            self._shell("input", "keyevent", "KEYCODE_WAKEUP")
            for _ in range(6):
                time.sleep(0.25)
                if self._awake():
                    break
            else:
                raise DisplayError("未能唤醒手机")

        previous = self.panel_on()
        if previous is None:
            raise DisplayError("读不到手机实体屏状态")
        if previous != on:
            self._stage()
            try:
                self._command(on)
                if self.panel_on() != on or not self._awake():
                    raise DisplayError("未能确认实体屏已切换且手机仍唤醒")
            except Exception:
                if not on and self.panel_on() is not True:
                    try:
                        if self._awake():
                            self._command(True)
                            self._restore_brightness()
                    except (DisplayError, OSError, subprocess.SubprocessError, ValueError):
                        pass
                raise
        if on:
            self._restore_brightness()

    def change(self, on):
        with self.lock:
            try:
                self._change(on)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise DisplayError("手机显示控制暂不可用，请检查连接后重试") from exc
