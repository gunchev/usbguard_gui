#!/usr/bin/env python3
"""Test the lock-first flow on real desktops, in virtual machines.  docs/VM-TESTS.md is the manual."""

from __future__ import annotations

import argparse
import calendar
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
STATE = Path(os.environ.get("USBGUARD_GUI_VM_DIR", Path.home() / ".cache/usbguard-gui-vm-tests"))

# The release is pinned: another one can come with other desktops, so it is a deliberate change.
FEDORA = "45"
IMAGE = f"Fedora-Cloud-Base-Generic-{FEDORA}-1.4.x86_64.qcow2"
CHECKSUM = f"Fedora-Cloud-{FEDORA}-1.4-x86_64-CHECKSUM"
IMAGE_URL = f"https://dl.fedoraproject.org/pub/fedora/linux/releases/{FEDORA}/Cloud/x86_64/images"
FEDORA_KEY = Path(f"/usr/share/distribution-gpg-keys/fedora/RPM-GPG-KEY-fedora-{FEDORA}-primary")

TOOLS = {"qemu-system-x86_64": "qemu-kvm", "qemu-img": "qemu-img", "ssh": "openssh-clients",
         "ssh-keygen": "openssh", "xorriso": "xorriso", "curl": "curl", "gpg": "gnupg2", "gpgv": "gnupg2",
         "sha256sum": "coreutils", "git": "git", "uv": "uv", "rpmbuild": "rpm-build"}

PORTS = {"base": 2401, "gnome": 2402, "xfce": 2403, "lxqt": 2404}
DESKTOPS = {
    "gnome": "gnome-shell gdm gnome-session-wayland-session gnome-control-center gnome-settings-daemon nautilus "
             "polkit gnome-shell-extension-appindicator",
    "xfce": "@xfce-desktop @base-x xfce4-terminal",
    "lxqt": "@lxqt-desktop @base-x lxqt-wayland-session",
}
GNOME_USB_SERVICE = "org.gnome.SettingsDaemon.UsbProtection.service"
USER_PASSWORD, ADMIN_PASSWORD = "secret1", "admin1"  # of accounts that exist only in the test VMs
USER_BUS = "export XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus; "
LOGS = "/var/log/vmtest-root.log /tmp/vmtest-session.log /tmp/vmtest-window.log /tmp/vmtest-app.log"

_print_lock = threading.Lock()


def say(*words: object) -> None:
    with _print_lock:
        print(*words, flush=True)


# ---------------------------------------------------------------------------
# One virtual machine
# ---------------------------------------------------------------------------


class Vm:
    """A VM without any keyboard or mouse, driven over QEMU's control socket and SSH."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.disk = STATE / f"{name}.qcow2"
        self._pid_file = STATE / f"run/{name}.pid"
        self._socket: socket.socket | None = None

    def running(self) -> bool:
        try:
            pid = int(self._pid_file.read_text())
            return f"vmtest-{self.name}".encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
        except (OSError, ValueError):
            return False

    def use_new_disk(self, backing: Path) -> Path:
        """Work on a disk with a temporary name, and return the name it gets when it is complete."""
        self.stop()  # left over from a run that broke off
        done, self.disk = self.disk, Path(f"{self.disk}.part")
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", str(backing), "-F", "qcow2", str(self.disk),
                        "40G"], check=True)
        return done

    def start(self, *extra: str) -> None:
        if not self.running():
            subprocess.run([
                "qemu-system-x86_64", "-name", f"vmtest-{self.name}", "-machine", "q35,i8042=off,accel=kvm",
                "-cpu", "host", "-smp", "4", "-m", "4096", "-display", "none", "-device", "virtio-vga,id=video0",
                "-device", "qemu-xhci,id=xhci,addr=0x8",
                "-device", "pcie-root-port,id=hot1,chassis=1,addr=0x9",
                "-drive", f"file={self.disk},if=virtio,discard=unmap",
                "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{PORTS[self.name]}-:22",
                "-device", "virtio-net-pci,netdev=net0,addr=0xb", "-device", "virtio-rng-pci,addr=0xc",
                "-qmp", f"unix:{STATE}/run/{self.name}.qmp,server=on,wait=off",
                "-serial", f"file:{STATE}/run/{self.name}.serial",
                "-pidfile", str(self._pid_file), "-daemonize", *extra], check=True)
        self.wait_for_ssh()

    def stop(self) -> None:
        if self.running():
            self.ssh("systemctl poweroff", check=False)
            if not wait_until(lambda: not self.running(), 90):
                self.qmp("quit")
                wait_until(lambda: not self.running(), 10)
        self._socket = None

    def reboot(self) -> None:
        read_boot_id = "cat /proc/sys/kernel/random/boot_id"
        before = self.ssh(read_boot_id)
        self.ssh("systemctl reboot", check=False)
        if not wait_until(lambda: self.ssh(read_boot_id, check=False) not in ("", before), 120):
            raise RuntimeError(f"{self.name} did not come back after a reboot")

    def ssh(self, command: str, *, user: str = "root", check: bool = True, stdin: bytes | None = None) -> str:
        if user != "root":
            command = USER_BUS + command
        result = subprocess.run([
            "ssh", "-q", "-i", str(STATE / "key"), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=5", "-p", str(PORTS[self.name]),
            f"{user}@127.0.0.1", command], capture_output=True, input=stdin or b"", timeout=3600)
        out = result.stdout.decode(errors="replace")
        if check and result.returncode:
            raise RuntimeError(f"{self.name}: {command!r} failed: {out[-1500:]}{result.stderr.decode()[-500:]}")
        return out

    def wait_for_ssh(self) -> None:
        if not wait_until(lambda: self.ssh("echo up", check=False) != "", 180):
            raise RuntimeError(f"{self.name} does not answer over SSH; see {STATE}/run/{self.name}.serial")

    def qmp(self, command: str, **arguments: object) -> None:
        """Send one command to QEMU's control socket."""
        if self._socket is None:
            self._socket = socket.socket(socket.AF_UNIX)
            self._socket.connect(f"{STATE}/run/{self.name}.qmp")
            self._replies = self._socket.makefile("r")
            self._replies.readline()  # the greeting
            self.qmp("qmp_capabilities")
        self._socket.sendall(json.dumps({"execute": command, "arguments": arguments}).encode() + b"\n")
        for line in self._replies:
            reply = json.loads(line)
            if "error" in reply:
                raise RuntimeError(reply["error"]["desc"])
            if "return" in reply:
                return
        raise RuntimeError(f"{self.name}: QEMU closed the connection")

    def screenshot(self, file: Path) -> None:
        self.qmp("screendump", filename=str(file), format="png")


def wait_until(condition: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.5)
    return False


# ---------------------------------------------------------------------------
# One case: what happens in the VM, and what is expected
# ---------------------------------------------------------------------------


@dataclass
class Case:
    """One run of one scenario: it acts on the VM, then checks the merged logs."""

    vm: Vm
    title: str
    failures: list[str] = field(default_factory=list)
    checks: int = 0
    pictures: int = 0
    events: list[tuple[float, str]] = field(default_factory=list)
    clock_offset: float = 0.0

    @property
    def desktop(self) -> str:
        return self.vm.name

    def file(self, suffix: str) -> Path:
        return STATE / f"results/{self.title.replace('/', '-')}{suffix}"

    def check(self, what: str, holds: bool) -> bool:
        self.checks += 1
        if not holds:
            self.failures.append(what)
        return holds

    def note(self, what: str) -> float:
        now = time.time() + self.clock_offset
        self.events.append((now, f"host {what}"))
        return now

    def picture(self, what: str) -> None:
        self.pictures += 1
        self.vm.screenshot(self.file(f"-{self.pictures}-{what}.png"))

    def user(self, command: str) -> str:
        return self.vm.ssh(command, user="tester", check=False)

    # --- logs -------------------------------------------------------------

    def log(self) -> list[tuple[float, str]]:
        """Everything that happened so far, in order."""
        lines = list(self.events)
        for line in self.vm.ssh(f"cat {LOGS} 2>/dev/null", check=False).splitlines():
            if match := re.match(r"(\d+-\d+-\d+ \d+:\d+:\d+),(\d+) (.*)", line):  # the app's own format
                moment = calendar.timegm(time.strptime(match[1], "%Y-%m-%d %H:%M:%S")) + int(match[2]) / 1000
                lines.append((moment, f"app {match[3]}"))
            elif match := re.match(r"(\d+\.\d+) (.*)", line):
                lines.append((float(match[1]), match[2]))
        return sorted(lines)

    def when(self, pattern: str, after: float = 0.0) -> float | None:
        """When a log line that matches the pattern was first seen."""
        return next((moment for moment, text in self.log() if moment >= after and re.search(pattern, text)), None)

    def wait_for(self, pattern: str, seconds: float, after: float = 0.0) -> float | None:
        wait_until(lambda: self.when(pattern, after) is not None, seconds)
        return self.when(pattern, after)

    # --- the desktop ------------------------------------------------------

    def log_in(self, *, policy: str = "open", mask_gnome: bool = True) -> None:
        """Start from a fresh login with known settings."""
        for device in ("usb_keyboard", "internal_keyboard"):
            with contextlib.suppress(RuntimeError):  # not plugged in
                self.vm.qmp("device_del", id=device)
        self.vm.ssh("for p in open strict; do rpm -q --quiet usbguard_gui-policy-$p && rpm -e usbguard_gui-policy-$p; "
                    f"done; rpm -i --nosignature /opt/rpms/usbguard_gui-policy-{policy}-*.rpm")
        if self.desktop == "gnome":
            self.vm.ssh(f"systemctl --global {'mask' if mask_gnome else 'unmask'} {GNOME_USB_SERVICE} 2>/dev/null")
            self.user("gsettings reset-recursively org.gnome.desktop.screensaver; "
                      "gsettings reset-recursively org.gnome.desktop.lockdown; "
                      "gsettings set org.gnome.desktop.session idle-delay 0")
        if self.desktop == "xfce":
            self.user("xfconf-query -c xfce4-screensaver -p /lock -r -R")
        self.vm.reboot()
        before = time.time()
        self.clock_offset = float(self.vm.ssh("date +%s.%N")) - (before + time.time()) / 2
        if self.wait_for("Connected to USBGuard", 90) is None:
            self.picture("no-app")
            raise CaseFailed("the app starts at login")
        if self.desktop != "lxqt" and self.wait_for("Screen locking available", 30) is None:
            raise CaseFailed("the app finds the screen locker")
        time.sleep(3)
        if self.desktop == "gnome":
            self.user("busctl --user set-property org.gnome.Shell /org/gnome/Shell org.gnome.Shell "
                      "OverviewActive b false")
        self.open_key_window()

    def open_key_window(self) -> None:
        environment = self.vm.ssh("tr '\\0' '\\n' < /proc/$(pgrep -u tester -f bin/usbguard_gui | tail -1)/environ | "
                                  "grep -E '^(DISPLAY|WAYLAND_DISPLAY|XAUTHORITY|XDG_CURRENT_DESKTOP)='").split()
        self.user("systemd-run -q --user --unit=key-window " + " ".join(f"-E {item}" for item in environment)
                  + " python3 /opt/guest/key_window.py")
        time.sleep(2)

    @property
    def locked(self) -> str:
        """The log line that says that the screen needs a password."""
        return {"gnome": r"LockedHint \S+ -> True", "xfce": r"xfce.ScreenSaver \S+ -> True"}[self.desktop]

    @property
    def unlocked(self) -> str:
        return {"gnome": r"gnome.ScreenSaver True -> False", "xfce": r"xfce.ScreenSaver True -> False"}[self.desktop]

    def lock(self) -> None:
        name = {"gnome": "org.gnome.ScreenSaver", "xfce": "org.xfce.ScreenSaver"}[self.desktop]
        start = self.note("lock the screen")
        self.user(f"timeout 3 busctl --user call {name} /{name.replace('.', '/')} {name} Lock")
        if self.wait_for(self.locked, 10, start) is None:
            raise CaseFailed("the desktop locks its screen")
        time.sleep(2)

    def blank(self) -> None:
        """Have the screen go blank without a lock.  The lock would come a minute later."""
        start = self.note("blank the screen")
        if self.desktop == "gnome":
            self.user("gsettings set org.gnome.desktop.screensaver lock-delay 60; "
                      "gsettings set org.gnome.desktop.session idle-delay 3")
        else:
            self.user("xfconf-query -c xfce4-screensaver -p /lock/saver-activation/delay -n -t int -s 1; "
                      "DISPLAY=:0 xfce4-screensaver-command --activate")
        if self.wait_for(rf"{self.desktop}.ScreenSaver \S+ -> True", 15, start) is None:
            raise CaseFailed("the screen goes blank")
        if self.desktop == "gnome":
            self.user("gsettings set org.gnome.desktop.session idle-delay 0")

    # --- keyboards --------------------------------------------------------

    def plug_usb_keyboard(self) -> float:
        self.vm.qmp("device_add", driver="usb-kbd", id="usb_keyboard", bus="xhci.0")
        return self.note("plug in the USB keyboard")

    def plug_internal_keyboard(self) -> None:
        """A keyboard that is not on USB, as in a laptop.  QEMU sends it the keys meant for the display."""
        self.vm.qmp("device_add", driver="virtio-keyboard-pci", id="internal_keyboard", bus="hot1", display="video0")
        self.note("add the internal keyboard")
        time.sleep(2)

    def press(self, *keys: str, internal: bool = False) -> None:
        codes = [{"type": "qcode", "data": key} for key in keys]
        if internal:
            for down in (True, False):
                self.vm.qmp("input-send-event", device="video0", events=[
                    {"type": "key", "data": {"down": down, "key": code}} for code in codes])
                time.sleep(0.03)
        else:
            self.vm.qmp("send-key", keys=codes, **{"hold-time": 20})
            time.sleep(0.05)

    def type(self, text: str, *, internal: bool = False) -> None:
        for letter in text:
            self.press({"\n": "ret"}.get(letter, letter), internal=internal)

    def press_x(self, seconds: float) -> None:
        """Press a key all the time, as a malicious keyboard would."""
        self.note(f"press x for {seconds} s")
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.press("x")
            time.sleep(0.15)

    def enter_password(self, *, internal: bool = False) -> float:
        """Type the user's password on the lock screen and return when it opened."""
        for _ in range(80):  # clears what press_x() typed
            self.press("backspace", internal=internal)
        start = self.note("type the password")
        self.type(f"{USER_PASSWORD}\n", internal=internal)
        opened = self.wait_for(self.unlocked, 10, start)
        self.picture("after-password")
        if opened is None:
            raise CaseFailed("the password opens the screen")
        time.sleep(2)
        return opened

    # --- checks that several cases share ----------------------------------

    ALLOWED, BLOCKED_AGAIN = r"^root usb \S+ authorized \S+ -> 1", r"^root usb \S+ authorized 1 -> 0"
    KEY_ON_DESKTOP = "^window key"

    def check_never_allowed(self) -> None:
        self.check("the USB keyboard stays blocked", self.when(self.ALLOWED) is None)
        self.check("no key reaches the desktop", self.when(self.KEY_ON_DESKTOP) is None)

    def check_prompt(self) -> None:
        self.check("the app asks about the keyboard", self.wait_for("Prompting for device", 25) is not None)

    def check_works_on_desktop(self) -> None:
        def typed() -> str:
            return "".join(text[-2] for _, text in self.log() if re.search(self.KEY_ON_DESKTOP, text))

        before = typed()
        self.note("type hello")
        self.type("hello")
        time.sleep(1)
        self.check("the USB keyboard works on the desktop", typed() == f"{before}hello")


class CaseFailed(Exception):
    """A step that the rest of the case needs did not happen."""


def _allowed_only_behind_the_lock(case: Case, plugged: float) -> None:
    """The heart of the contract.  The key presses go on all the time."""
    allowed = case.wait_for(case.ALLOWED, 10, plugged)
    locked = case.when(case.locked, 0)
    if not case.check("the USB keyboard is allowed behind the lock", allowed is not None):
        return
    # LockedHint is read ten times a second, the app reads it itself: allow for that.
    case.check("the lock comes before the keyboard", locked is not None and locked < (allowed or 0) + 0.3)
    opened = case.enter_password()
    first_key = case.when(case.KEY_ON_DESKTOP)
    case.check("no key reaches the desktop before the password", first_key is None or first_key > opened - 0.2)
    case.check_works_on_desktop()


def unlocked(case: Case) -> None:
    """The only keyboard is plugged in while the screen is unlocked: lock first, then allow."""
    case.log_in()
    plugged = case.plug_usb_keyboard()
    case.press_x(9)
    case.picture("behind-the-lock")
    _allowed_only_behind_the_lock(case, plugged)


def blank(case: Case) -> None:
    """The screen is blank, and any key would still open it: make it a real lock first."""
    case.log_in()
    case.blank()
    plugged = case.plug_usb_keyboard()
    case.press_x(7)
    case.picture("behind-the-lock")
    _allowed_only_behind_the_lock(case, plugged)


def second_keyboard(case: Case) -> None:
    """Another keyboard is present, so one that appears behind the lock has to wait for the owner."""
    case.log_in()
    case.plug_internal_keyboard()
    case.lock()
    case.plug_usb_keyboard()
    case.press_x(4)
    case.enter_password(internal=True)
    case.check_prompt()
    case.picture("prompt")
    case.check_never_allowed()


def warning(case: Case) -> None:
    """A keyboard allowed behind the lock did not type the password: block it and warn."""
    case.log_in()
    case.lock()
    plugged = case.plug_usb_keyboard()
    case.check("the USB keyboard is allowed behind the lock", case.wait_for(case.ALLOWED, 10, plugged) is not None)
    case.plug_internal_keyboard()
    case.enter_password(internal=True)
    blocked = case.wait_for(case.BLOCKED_AGAIN, 5)
    if not case.check("the USB keyboard is blocked after the unlock", blocked is not None):
        return
    case.note("press Enter and Space with the internal keyboard")
    case.press("ret", internal=True)
    case.press("spc", internal=True)
    time.sleep(3)
    case.picture("warning")
    case.check("a stray key does not keep the keyboard", case.when(case.ALLOWED, blocked or 0) is None)


def password_prompt(case: Case) -> None:
    """The strict policy and a user outside wheel: a click asks for an administrator's password."""
    case.log_in(policy="strict")
    case.plug_internal_keyboard()
    case.plug_usb_keyboard()
    case.check_prompt()
    time.sleep(2)
    case.picture("prompt")
    case.check_never_allowed()
    case.note("choose Allow Once")
    case.press("shift", "tab", internal=True)  # from Close, which has the focus, to the button on its left
    time.sleep(0.3)
    case.press("spc", internal=True)
    time.sleep(3)
    case.picture("password")
    case.check("nothing is allowed before the password", case.when(case.ALLOWED) is None)
    typed = case.note("type the administrator's password")
    case.type(f"{ADMIN_PASSWORD}\n", internal=True)
    case.check("the password allows the USB keyboard", case.wait_for(case.ALLOWED, 10, typed) is not None)
    time.sleep(2)
    case.check_works_on_desktop()


def refused(case: Case) -> None:
    """The strict policy: polkit refuses the allow behind the lock, so the app asks after the unlock."""
    case.log_in(policy="strict")
    case.lock()
    case.plug_usb_keyboard()
    case.press_x(4)
    case.check("polkit refuses the allow", case.wait_for("Not authorized to apply policy", 10) is not None)
    case.plug_internal_keyboard()
    case.enter_password(internal=True)
    case.check_prompt()
    case.picture("prompt")
    case.check_never_allowed()


def lock_forbidden(case: Case) -> None:
    """GNOME may not lock its screen: no allow, and the app asks."""
    case.log_in()
    case.user("gsettings set org.gnome.desktop.lockdown disable-lock-screen true")
    case.plug_usb_keyboard()
    case.press_x(9)
    case.check_prompt()
    case.picture("prompt")
    case.check_never_allowed()


def locking_off(case: Case) -> None:
    """Xfce's locking is turned off, so a blank screen is no lock."""
    case.log_in()
    case.user("xfconf-query -c xfce4-screensaver -p /lock/enabled -n -t bool -s false")
    time.sleep(1)
    case.blank()
    case.plug_usb_keyboard()
    case.press_x(8)
    case.check("the app sees that locking is off", case.wait_for("locking is turned off", 5) is not None)
    case.check_never_allowed()


def gnome_rule(case: Case) -> None:
    """GNOME's own USB protection allows everything: the app says so, and docs/INSTALL.md ends it."""
    def rule_exists() -> bool:
        return "GNOME_SETTINGS_DAEMON_RULE" in case.vm.ssh("usbguard list-rules")

    case.log_in(mask_gnome=False)
    case.check("GNOME adds its rule (if not, GNOME has changed: tell a maintainer)", wait_until(rule_exists, 20))
    case.plug_usb_keyboard()
    case.check("the app warns about GNOME's rule", case.wait_for("a rule that GNOME adds", 10) is not None)
    time.sleep(1)
    case.picture("warning")
    case.vm.ssh(f"systemctl --global mask {GNOME_USB_SERVICE}")
    stopped = case.user(f"systemctl --user daemon-reload && systemctl --user stop {GNOME_USB_SERVICE} && echo stopped")
    case.check("the service can be stopped", stopped.strip() == "stopped")
    case.vm.ssh("systemctl restart usbguard")
    time.sleep(3)
    case.check("the commands in docs/INSTALL.md remove the rule", not rule_exists())
    case.log_in()
    time.sleep(5)
    case.check("the rule stays away after the next login", not rule_exists())


def logins(case: Case) -> None:
    """The app starts at each login, also when the panel is slower than the app."""
    case.log_in()
    manager = {"gnome": "gdm", "xfce": "lightdm"}[case.desktop]
    for number in range(1, 5):
        case.vm.ssh(f"systemctl stop {manager}; loginctl terminate-user tester; sleep 2; "
                    f"rm -f /tmp/vmtest-app.log /run/gdm/ran_once; systemctl start {manager}", check=False)
        started = wait_until(lambda: "Connected to USBGuard" in case.vm.ssh("cat /tmp/vmtest-app.log", check=False), 45)
        if not case.check(f"the app starts at login {number}", started):
            case.picture("no-app")


def prompt_only(case: Case) -> None:
    """LXQt has no screen locker that the app can use, so the app only asks."""
    case.log_in()
    case.plug_usb_keyboard()
    case.press_x(6)
    case.check_prompt()
    case.picture("prompt")
    case.check("the app knows that it cannot lock", case.when("screen locking is unavailable") is not None)
    case.check_never_allowed()


CASES: dict[str, list[Callable[[Case], None]]] = {
    "gnome": [unlocked, blank, second_keyboard, warning, password_prompt, lock_forbidden, gnome_rule, logins],
    "xfce": [unlocked, blank, second_keyboard, warning, password_prompt, refused, locking_off, logins],
    "lxqt": [prompt_only, password_prompt],
}


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def command_check(_options: argparse.Namespace) -> int:
    """Say whether this computer can run the tests."""
    problems = [f"{tool} is missing: sudo dnf install {package}" for tool, package in TOOLS.items()
                if shutil.which(tool) is None]
    if not FEDORA_KEY.exists():
        problems.append("Fedora's key is missing: sudo dnf install distribution-gpg-keys")
    if not Path("/dev/kvm").exists():
        problems.append("/dev/kvm is missing: turn on virtualization in the firmware setup")
    elif not os.access("/dev/kvm", os.R_OK | os.W_OK):
        problems.append("/dev/kvm is not accessible for this user: sudo usermod -aG kvm $USER, then log in again")
    spec = (REPO / "rpm/usbguard_gui.spec.in").read_text()
    for needed in re.findall(r"(?m)^BuildRequires:\s*(\S+)", spec):
        if subprocess.run(["rpm", "-q", "--quiet", "--whatprovides", needed]).returncode:
            problems.append(f"{needed} is missing: sudo dnf install '{needed}'")
    if os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") < 15e9:
        problems.append("the three VMs use 12 GB of memory, and this computer has less than 16 GB")
    STATE.mkdir(parents=True, exist_ok=True)
    if not (STATE / "lxqt.qcow2").exists() and shutil.disk_usage(STATE).free < 20e9:
        problems.append(f"{STATE} has less than 20 GB of free space")
    for problem in problems:
        say("PROBLEM ", problem)
    say("check:", f"{len(problems)} problems" if problems else "OK")
    return 1 if problems else 0


def _download() -> Path:
    """Fetch the cloud image and verify Fedora's signature and the checksum."""
    directory = STATE / "download"
    image, checksum, keyring = directory / IMAGE, directory / CHECKSUM, STATE / "run/fedora.gpg"
    directory.mkdir(exist_ok=True)
    for file in (checksum, image):
        if not file.exists():
            say("downloading", file.name)
            partial = file.with_suffix(".part")
            subprocess.run(["curl", "-fsSL", "--connect-timeout", "15", "--speed-time", "30", "--speed-limit", "1000",
                            "--retry", "3", "-o", str(partial), f"{IMAGE_URL}/{file.name}"], check=True)
            partial.rename(file)
    keyring.write_bytes(subprocess.run(["gpg", "--dearmor"], input=FEDORA_KEY.read_bytes(), capture_output=True,
                                       check=True).stdout)
    subprocess.run(["gpgv", "-q", "--keyring", str(keyring), str(checksum)], check=True, capture_output=True)
    subprocess.run(["sha256sum", "--quiet", "--ignore-missing", "-c", CHECKSUM], cwd=directory, check=True,
                   stderr=subprocess.DEVNULL)
    return image


def _prepare_base(image: Path) -> None:
    seed = STATE / "seed"
    seed.mkdir(exist_ok=True)
    if not (STATE / "key").exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vmtest", "-f", str(STATE / "key")],
                       check=True)
    key = (STATE / "key.pub").read_text().strip()
    (seed / "meta-data").write_text("instance-id: vmtest\nlocal-hostname: vmtest\n")
    (seed / "user-data").write_text(f"""#cloud-config
disable_root: false
ssh_pwauth: false
users:
  - {{name: root, ssh_authorized_keys: ["{key}"]}}
  - {{name: tester, gecos: Test User, plain_text_passwd: {USER_PASSWORD}, lock_passwd: false,
     ssh_authorized_keys: ["{key}"]}}
  - {{name: admin, gecos: Admin User, groups: wheel, plain_text_passwd: {ADMIN_PASSWORD}, lock_passwd: false}}
""")
    subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-V", "cidata", "-J", "-r", "-o", str(STATE / "seed.iso"),
                    str(seed)], check=True, capture_output=True)
    vm = Vm("base")
    done = vm.use_new_disk(image)
    vm.start("-drive", f"file={STATE}/seed.iso,if=virtio,format=raw,readonly=on")
    vm.ssh("cloud-init status --wait; touch /etc/cloud/cloud-init.disabled; "
           "echo max_parallel_downloads=10 >> /etc/dnf/dnf.conf", check=False)
    vm.ssh("dnf -y upgrade && dnf -y install kernel-modules usbguard usbguard-dbus polkit python3-pyqt6 "
           "python3-dbus-fast hicolor-icon-theme")
    vm.stop()
    vm.disk.rename(done)


def _prepare_desktop(name: str) -> None:
    vm = Vm(name)
    done = vm.use_new_disk(STATE / "base.qcow2")
    vm.start()
    vm.ssh(f"dnf -y install {DESKTOPS[name]}")
    vm.stop()
    vm.disk.rename(done)
    say("prepared", name)


def command_prepare(_options: argparse.Namespace) -> int:
    """Download Fedora and create the VMs.  What exists already is kept."""
    for directory in ("run", "results"):
        (STATE / directory).mkdir(parents=True, exist_ok=True)
    image = _download()
    if not (STATE / "base.qcow2").exists():
        say("preparing the base system, this takes about 5 minutes")
        _prepare_base(image)
    missing = [name for name in DESKTOPS if not (STATE / f"{name}.qcow2").exists()]
    if missing:
        say("installing", ", ".join(missing), "- this takes about 5 minutes")
        with ThreadPoolExecutor() as pool:
            list(pool.map(_prepare_desktop, missing))
    say("prepare: OK")
    return 0


def _build_packages() -> Path:
    """Build the packages of the last commit."""
    build = STATE / "build"
    if build.exists():
        shutil.rmtree(build)
    source, rpms = build / "source", build / "rpms"
    source.mkdir(parents=True)
    archive = build / "source.tar"
    subprocess.run(["git", "-C", str(REPO), "archive", "-o", str(archive), "HEAD"], check=True)
    with tarfile.open(archive) as tar:
        tar.extractall(source, filter="data")
    version = re.search(r'__version__ = "([^"]+)"', (source / "src/usbguard_gui/__init__.py").read_text())
    if version is None:
        raise RuntimeError("no version in __init__.py")
    subprocess.run(["uv", "build", "-q", "--sdist"], cwd=source, check=True)
    for file in (source / "rpm").iterdir():
        shutil.copy(file, source / "dist")
    spec = (source / "rpm/usbguard_gui.spec.in").read_text()
    spec = re.sub(r"(?m)^Version:.*", f"Version: {version[1]}", spec)
    (source / "dist/usbguard_gui.spec").write_text(re.sub(r"(?m)^Release:.*", "Release: 0.vmtest", spec))
    with open(build / "rpmbuild.log", "w") as log:
        subprocess.run(["rpmbuild", "--define", f"_topdir {build}/top", "--define", f"_sourcedir {source}/dist",
                        "--define", f"_rpmdir {rpms}", "-bb", str(source / "dist/usbguard_gui.spec")],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    return rpms / "noarch"


def command_install(_options: argparse.Namespace) -> int:
    """Build the packages from the last commit and install them in every VM."""
    if subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"], capture_output=True).stdout:
        say("WARNING: uncommitted changes are not tested; commit them first")
    rpms = _build_packages()
    bundle = STATE / "build/bundle.tar"
    with tarfile.open(bundle, "w") as tar:
        tar.add(rpms, "rpms")
        tar.add(Path(__file__).parent / "guest", "guest")

    def install(name: str) -> None:
        vm = Vm(name)
        vm.start()
        vm.ssh("rm -rf /opt/rpms /opt/guest; tar x --no-same-owner -C /opt", stdin=bundle.read_bytes())
        # The packages are built here, so they carry no signature.
        vm.ssh("for p in open strict; do rpm -q --quiet usbguard_gui-policy-$p && rpm -e usbguard_gui-policy-$p; done; "
               "rpm -U --force --nosignature /opt/rpms/usbguard_gui-[0-9]*.rpm "
               "/opt/rpms/usbguard_gui-policy-open-*.rpm && "
               f"systemctl enable --now usbguard usbguard-dbus && bash /opt/guest/setup.sh {name}")
        say("installed", vm.ssh("rpm -q usbguard_gui").strip(), "in", name)

    with ThreadPoolExecutor() as pool:
        list(pool.map(install, DESKTOPS))
    commit = subprocess.run(["git", "-C", str(REPO), "log", "-1", "--format=%h %s"], capture_output=True, text=True)
    say("install: OK, commit", commit.stdout.strip())
    return 0


def _run_case(vm: Vm, scenario: Callable[[Case], None]) -> str:
    """Run one case, print its result and return PASS, FAIL or ERROR."""
    case = Case(vm, f"{vm.name}/{scenario.__name__}")
    start, result, details = time.monotonic(), "PASS", []
    for old in (STATE / "results").glob(f"{case.file('').name}[-.]*"):
        old.unlink()
    try:
        vm.start()
        try:
            scenario(case)
        except CaseFailed as failure:
            case.check(str(failure), False)
        if case.failures:
            result, details = "FAIL", [f"expected: {failure}" for failure in case.failures]
        case.file(".log").write_text("".join(f"{moment:.3f} {text}\n" for moment, text in case.log()))
    except Exception as error:  # the test itself broke, which says nothing about the app
        result, details = "ERROR", [f"{type(error).__name__}: {error}"]
    say("\n".join([f"{result:5} {case.title} ({case.checks} checks, {time.monotonic() - start:.0f} s)",
                   *(f"      {detail}" for detail in details)]))
    return result


def command_run(options: argparse.Namespace) -> int:
    """Run the cases; the desktops run side by side."""
    known = {f"{desktop}/{scenario.__name__}": (desktop, scenario)
             for desktop, scenarios in CASES.items() for scenario in scenarios}
    wanted = [name for name in known if not options.cases
              or any(name == case or name.startswith(f"{case}/") for case in options.cases)]
    unknown = [case for case in options.cases if not any(n == case or n.startswith(f"{case}/") for n in known)]
    if unknown:
        say("unknown case:", *unknown, "- see: vmtest.py list")
        return 2
    (STATE / "results").mkdir(parents=True, exist_ok=True)

    def run_desktop(desktop: str) -> list[str]:
        vm = Vm(desktop)
        return [_run_case(vm, known[name][1]) for name in wanted if known[name][0] == desktop]

    with ThreadPoolExecutor() as pool:
        results = [result for desktop in pool.map(run_desktop, dict.fromkeys(known[name][0] for name in wanted))
                   for result in desktop]
    passed, failed, broken = (results.count(result) for result in ("PASS", "FAIL", "ERROR"))
    say(f"run: {passed} passed, {failed} failed, {broken} errors")
    say("logs and pictures:", STATE / "results")
    return 0 if passed == len(results) else 1


def command_list(_options: argparse.Namespace) -> int:
    """List the cases."""
    for desktop, scenarios in CASES.items():
        for scenario in scenarios:
            say(f"{desktop}/{scenario.__name__}: {(scenario.__doc__ or '').strip()}")
    return 0


def command_stop(_options: argparse.Namespace) -> int:
    """Shut the VMs down.  They are kept for the next time."""
    with ThreadPoolExecutor() as pool:
        list(pool.map(lambda name: Vm(name).stop(), PORTS))
    say("stop: OK")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, function in (("check", command_check), ("prepare", command_prepare), ("install", command_install),
                           ("list", command_list), ("run", command_run), ("stop", command_stop)):
        command = commands.add_parser(name, help=function.__doc__)
        command.set_defaults(function=function)
        if name == "run":
            command.add_argument("cases", nargs="*", help="desktop or desktop/case; all without one")
    options = parser.parse_args()
    try:
        return options.function(options)
    except subprocess.CalledProcessError as error:
        say(f"{options.command}: FAILED, {error.cmd[0]} ended with exit code {error.returncode}")
    except RuntimeError as error:
        say(f"{options.command}: FAILED, {error}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
