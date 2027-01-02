# Testing on real desktops in virtual machines

`make check` tests the app against stand-ins for the desktop. This procedure tests the real thing:
GNOME, Xfce and LXQt on Fedora 45, each in its own virtual machine (VM). A program does the work:
it plugs keyboards in, types on them, and prints `PASS` or `FAIL` for each case.

Run it before a release, and after a change to `decision.py`, `screensaver.py`, `gate.py`,
`device_dialog.py` or the polkit rules.

The computer needs Fedora, 16 GB of memory and 20 GB of free disk space.

You need no graphical session, and nothing happens on your own screen. Your own USB devices and other VMs
are not touched.

## Follow these steps

Steps 3, 4 and 5 can take longer than your tool allows for one command. Run them in the background, or with a
limit of at least one hour, and wait until the command has ended. Run one command at a time.

Run every command from the top directory of the repository. Go to the next step only when the last
line of the output is the expected one. If it is not, go to [When a step fails](#when-a-step-fails).

### Step 1: Check the computer

```bash
python3 tests/vm/vmtest.py check
```

Expected last line: `check: OK`

Each `PROBLEM` line names what is missing and the command that installs it. `sudo` needs a person:
ask the user to run it.

### Step 2: Commit the change

```bash
git status --short
```

Expected: no output. The next steps test **the last commit**, not the files as they are now. If there is
output, ask the user whether to commit first.

### Step 3: Create the virtual machines

```bash
python3 tests/vm/vmtest.py prepare
```

Expected last line: `prepare: OK`

The first run downloads about 3 GB and takes 10 to 40 minutes, mostly for the download. Later runs take a few
seconds, because the VMs are kept. If it breaks off, run it again: it continues with what is missing.

### Step 4: Install the app in the virtual machines

```bash
python3 tests/vm/vmtest.py install
```

Expected last line: `install: OK, commit` and the commit you want to test. Takes about 2 minutes. Repeat this step
after every new commit.

### Step 5: Run the tests

```bash
python3 tests/vm/vmtest.py run
```

Expected last lines, after 5 to 10 minutes:

```text
run: 18 passed, 0 failed, 0 errors
logs and pictures: /home/you/.cache/usbguard-gui-vm-tests/results
```

The `run:` line comes last but one, and the exit code is 0 only if every case passed.

### Step 6: Shut the virtual machines down

```bash
python3 tests/vm/vmtest.py stop
```

Expected last line: `stop: OK`

### Step 7: Report

Copy these into the report:

1. the last line of step 4, which names the commit;
2. every `PASS`, `FAIL` and `ERROR` line of step 5, with the lines below each `FAIL` and `ERROR`;
3. the `run:` line.

Report a `FAIL` as a `FAIL`. Leave the checks in `vmtest.py` as they are: a check that
was changed to pass proves nothing.

## When a step fails

| What you see | What it means | What to do |
|---|---|---|
| `FAIL` | The app, or the desktop, did not do what is expected. | Run that case once more (below). Report both results. |
| `ERROR` | The test itself broke. It says nothing about the app. | Run that case once more. If it is `ERROR` again, report the line. |
| `prepare: FAILED` with `curl` or `dnf` | The download failed. | Run step 3 again. |
| `prepare: FAILED` with `gpgv` or `sha256sum` | The download is damaged or not Fedora's. | Stop and tell the user. |
| `install: FAILED` with `rpmbuild` | The packages cannot be built. | Read `~/.cache/usbguard-gui-vm-tests/build/rpmbuild.log` and report its last 20 lines. |
| `does not answer over SSH` | The VM did not start. | Run step 6, then the failed step again. |

Run one case, or all cases of one desktop:

```bash
python3 tests/vm/vmtest.py run gnome/unlocked
python3 tests/vm/vmtest.py run xfce
```

Each case leaves its files in `~/.cache/usbguard-gui-vm-tests/results`:

- `gnome-unlocked.log`: everything that happened, in order, with the time in seconds;
- `gnome-unlocked-1-behind-the-lock.png`: pictures of the screen, numbered in order.

The first word of each text in the log says who saw it:

| Word | Seen by |
|---|---|
| `host` | the test program: what it did |
| `root` | the kernel in the VM: `usb 2-1 authorized 0 -> 1` means that the device was allowed, `1 -> 0` that it was blocked |
| `session` | the desktop: `org.gnome.ScreenSaver False -> True` means that the screen went blank or was locked |
| `window` | a window on the desktop: each `key` line is a key press that got past the lock |
| `app` | the app's own log |

## What each case proves

`python3 tests/vm/vmtest.py list` prints the cases with one line about each. Every case starts with a reboot, a
fresh login and known settings. The VM has no keyboard until the case plugs one in.

| Case | Desktops | What must happen |
|---|---|---|
| `unlocked` | GNOME, Xfce | The only keyboard is plugged in and "types" all the time. The screen locks first, then the keyboard is allowed. No key reaches the desktop before the password. |
| `blank` | GNOME, Xfce | The same with a screen that is blank but not locked yet. |
| `second_keyboard` | GNOME, Xfce | Another keyboard is there, so the new one stays blocked behind the lock and the app asks after the unlock. |
| `warning` | GNOME, Xfce | The new keyboard was allowed behind the lock, but the password came from another one. The new one is blocked, and Enter or Space does not keep it. |
| `password_prompt` | all | With the strict policy, *Allow Once* asks for an administrator's password. |
| `refused` | Xfce | With the strict policy, the allow behind the lock is refused, and the app asks after the unlock. |
| `lock_forbidden` | GNOME | The screen may not lock, so the keyboard stays blocked and the app asks. |
| `locking_off` | Xfce | Locking is turned off, so a blank screen is no lock and the keyboard stays blocked. |
| `gnome_rule` | GNOME | The app warns about the rule that GNOME adds, and the commands in `docs/INSTALL.md` remove it. |
| `logins` | GNOME, Xfce | The app starts at each of four logins. |
| `prompt_only` | LXQt | There is no usable locker, so the keyboard stays blocked and the app asks. |

## What this does not test

- **Real hardware.** QEMU's keyboards always behave, and the VM never sleeps.
- **KDE Plasma, Cinnamon, MATE and light-locker.**
- **How the windows look.** The pictures show it, but the program does not judge them.
- **Other Fedora releases.** The release is set at the top of `tests/vm/vmtest.py`.

## For maintainers

- **Everything lives in `~/.cache/usbguard-gui-vm-tests`** (about 8 GB). To start from scratch, run step 6 and
  move that directory to the trash. `USBGUARD_GUI_VM_DIR` names another place.
- **To update the packages in the VMs,** start from scratch. The VMs are not updated by themselves, so a result
  can be repeated.
- **To add a case,** write a function in `tests/vm/vmtest.py` whose docstring says what it proves, and add
  it to `CASES`. Make sure that it fails without the fix it is for: check out the older commit in another worktree,
  and copy the new `tests/vm` there. `install` takes the app from that worktree's last commit.
- **The VMs take no password from outside.** SSH listens on 127.0.0.1 only and accepts one key, made by `prepare`.
  The passwords in `vmtest.py` are for the VM's lock screen and password prompt.
- **Why no mouse and no virt-manager:** the app decides by which keyboards exist. A VM from virt-manager has a PS/2
  keyboard from the start, and QEMU sends a key to the newest keyboard, so `vmtest.py` starts QEMU itself.
