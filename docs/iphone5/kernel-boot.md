# iPhone 5 (N42): direct kernel boot

The iOS 7.0.6 kernel is started the way the iPhone 4's is (`docs/kernel-boot.md`): the tools build a boot bundle and
QEMU enters the kernel directly. Register findings are in `hardware.md`; this file covers how to run it and the log of
what each session found.

## Running it

`./fourscore setup --phone iphone5` builds the phone and `./fourscore --phone iphone5` starts it, see the README. The steps below
are what they do, for work on the emulator:

```
fourscore-tools kernel-prep --device iphone5 ...
qemu-system-arm -M fourscore-n42,boot-bundle=<file> -display none -serial file:uart.log -d guest_errors,unimp
```

For video, the kernel first needs the patch that `vxd390.md` describes. Without it everything else works:

```
fourscore-tools kernel-patch --kernel <kernelcache> --out kernel-vxd.macho --vxd390-decoder-context
```

From flash, where the kernel needs no other patch. The image is sparse and starts at about 2 GB:

```
fourscore-tools nand-build --device iphone5 --rootfs rootfs.hfs --out nand.img
qemu-system-arm -M fourscore-n42,boot-bundle=<file> -drive if=mtd,file=nand.img,format=raw,discard=unmap ...
```

To get to the home screen, build the image like this. Take a picture with `screendump` in the QEMU monitor:

```
python - <<'EOF' > nand-args
from fourscore_tools.devices import IPHONE5
for patch in IPHONE5.file_patches:
    print("--patch-file", patch)
for job in IPHONE5.job_programs:
    print("--job-program", job)
for daemon in IPHONE5.disabled_daemons:
    print("--disable-daemon", daemon)
for row in IPHONE5.removed_settings:
    print("--remove-setting", row)
EOF
xargs -a nand-args fourscore-tools nand-build --device iphone5 --rootfs rootfs.hfs --out nand.img
```

For the jailbreak, add `--jailbreak <Aquila checkout>` to that `nand-build`, and the patches in `IPHONE5.jailbreak_kernel_patches`
to `kernel-patch`.

For a location, add the iPhone 4's helper to the image, and put `fs_location=LAT,LON` on the bundle's command line (`location.py`
does that for the launcher):

```
--data-file tools/guestlocation/fslocate:/var/root/fslocate:755 --boot-job /var/root/fslocate
```

With `--backboardd-env CA_ENABLE_OGL=0` as well, iOS draws with the cpu and leaves the GPU alone. That gives a second picture
to compare the GPU's with.

The patch of lockdownd gets Setup past "Connect to iTunes". The others, and the job, are for CommCenter: see session 8.

The machine takes the iPhone 4's options `skin`, `remote-port`, and `remote-token-file`. A skin is what gives the mouse its
five buttons; this phone's are in `assets/skins/iphone5/`. The web remote is off unless
it is given a port, and it does not start without its access code file. It only sends new pictures while QEMU has a window.

With a root filesystem in memory:

```
fourscore-tools ramdisk-build --rootfs rootfs.hfs --out ramdisk.hfs
fourscore-tools kernel-patch --kernel <kernelcache> --out kernel-md0.macho --root-remount-rw
fourscore-tools kernel-prep --device iphone5 --kernel kernel-md0.macho --ramdisk ramdisk.hfs ...
fourscore-tools ps --kernproc 0x8038e1d8
```

The last one lists the processes of a running phone, when qemu was started with `-s`.

The console is UART6, which the board connects to the first `-serial`. `-d unimp` lists every access to a block that has
no model, with the pc that made it.

## Code

| Part | File, under `qemu/` |
|---|---|
| Board, PMU wiring | `hw/arm/s5l8950/fourscore-n42.c` |
| SoC | `hw/arm/s5l8950/s5l8950.c` |
| Interrupt controller, power manager and watchdog, I2C, PMU | `aic.c`, `pmgr.c`, `i2c.c`, `pmu-d1972.c` there |
| Display pipe and CLCD, both phones | `hw/arm/s5l8930/displaypipe.c`; `s5l8950`, `panel-width`, and `panel-height` are what differs |
| GPU, see `sgx543.md` | `sgx543.c` there; drawing in `hw/arm/s5l8930/sgx/`, both phones |
| Audio engine and its core, speaker port | `ae2.c`, `helper-core.c`, `mca.c` in `hw/arm/s5l8950/` |
| Codec, speaker amplifier, Lightning port chip | `codec-cs42l65.c`, `amp-cs35l19.c`, `tristar-ths7383.c` there |
| I2S port, both phones | `hw/arm/s5l8930/i2s.c` |
| Fifos, word clock, and the host's sound, both phones | `hw/arm/s5l8930/audio-stream.c` |
| USB host, and the Wi-Fi chip on its port 4 | `ehci.c`, `bcm4334.c` in `hw/arm/s5l8950/` |
| The Wi-Fi chip's firmware, both phones | `hw/arm/s5l8930/bcm-wlan-fw.c` |
| Backlight, and storage for the MIPI and DWI blocks | `lm3534.c`, `regs.c` in `hw/arm/s5l8950/` |
| Accelerometer | `lis3dsh.c` in `hw/arm/s5l8950/` |
| Video decoder, both phones, see `vxd390.md` | `vxd375.c`, `vxd375-render.c`, and `vxd/` in `hw/arm/s5l8930/`; `vxd390` is what differs |
| Scalers and their DART, both phones | `m2scaler.c` and `dart.c` there; `version` is what differs |
| Boot bundle loader, both phones | `hw/arm/fourscore-bundle.c` |
| Touch controller, both phones | `hw/arm/s5l8930/multitouch-n1.c`; `family-id` picks the sensor |
| Wiring of touch, device frame, and web remote, both phones | `hw/arm/s5l8930/input.c` |
| UART, SPI, GPIO, CDMA, both phones | `hw/arm/s5l8930/`; `ic-groups`, `pull-ups`, and `channels` are what differs |
| Cpu `apple-swift` | `target/arm/tcg/cpu32.c`, with its timer interrupt in `cpu-irq.c` and `helper.c` |
| Tests | `tests/qtest/fourscore-n42-test.c` |

## Session 16, 2026-12-29: five leftovers

- **Control Center, and the swipe back from the left edge.** iOS 7 only takes a swipe as one from an edge when the touch
  controller says so. A finger record of 0x1e bytes or more has a half word at +0x1c for it: bit 0 a flat finger from an edge,
  bit 1 a fingertip from an edge, bit 2 a corner. The model now sends records of that size on this phone, with bit 1 for a
  touch that starts within about 2.5 mm of an edge. The iPhone 4's records are as before.
- **A restart inside one QEMU process**, on both phones. The kernel's zero filled memory is not in the boot bundle, so after a
  restart it still held the values of the run before. The machine now clears the gaps between the segments at every reset. The
  iPhone 4 then stopped with "IOP: startup ping failed": nothing reset the I/O processor's core, so it was still powered on
  and ignored the kernel's release. The launcher keeps `-no-reboot`, so there a restart still ends the run.
- **"Connect to iTunes to Use Push Notifications".** SpringBoard shows it when an app registers for push and the phone has no
  identity from an activation. A patch takes out that branch. The hash of the page in SpringBoard's code signature has to be
  patched as well: the boot arguments let a changed page run, but the process loses its entitlements, and the lock screen then
  ignores every touch.
- **`wirelessproxd` crashed at each boot** without Bluetooth, and is now disabled. `touchsetupd` is its client and crashes
  without it, so it is disabled too. It sets up an Apple TV over Bluetooth.
- **`remote/drives-buttons-and-rotation`** of the iPhone 4's tests now skips pictures that were sent before the connection
  closed.

### Checked

- Control Center from the lock screen and the home screen, and the swipe back in Settings.
- `system_reset` on both phones: back to the lock screen, and unlocked, without a panic.
- The iTunes Store cannot reach its server here and never gets to register for push, so a debugger made it call the
  registration function. Without the patch the alert appears, with it iOS asks whether to allow notifications.
- No new crash log on an image with all the changes.
- `fourscore-n42-test` 92 cases, `fourscore-n90-test` 158, pytest 702. The remote test passed 200 times out of 200, 24 at a
  time.

### Known issues

- Push messages themselves were not tested. They need an identity that only Apple's activation gives.
- The missing wallpaper of session 6 did not come back in six openings at 10 pictures a second.

## Session 15, 2026-12-29: the jailbreak

Stage 9. The jailbreak is laid into the flash image while it is built, as on the iPhone 4, and its files come from Aquila.
Aquila's exploit and untether are not used, since the tools patch the kernel themselves. `jailbreak.py` holds the install.

- **What goes in.** `bootstrap.tar` and `truststore.tar`, a writable root in `fstab`, afc2, Aquila's package source, and the
  setting that shows Cydia's icon. The system volume is rebuilt with 1 GiB free, and the data volume shrinks to match.
- **The boot job.** `com.fourscore.jailbreak-boot` does what the untether would: it loads `/Library/LaunchDaemons`, runs
  `/etc/rc.d`, and starts Substrate if it is installed.
- **SpringBoard starts twice.** It is up before the boot job gets to Substrate, and ran without it after every restart, so home
  screen tweaks were lost (seen in the library list of a forced crash report). The job now stops SpringBoard once Substrate has
  run, and launchd starts it again. That shows the Apple logo a second time, for about 12 s, only with Substrate installed.
- **Two kernel patches.** `--root-remount-rw`, without which the phone restarts at boot, because the kernel refuses to make the
  root writable. `--ios7-sandbox-allow-all` makes the check at file offset 0xb28ef4 allow everything. Without it Safari, Mail, Web,
  and WebSheet refuse to load Substrate (errno 1). Code signing is already off through the boot arguments. Patches for memory
  protection, `task_for_pid`, and the debugger check were tried and made no difference, so they are gone.
- **Left out: Aquila's `libmis.dylib`.** With it in `/usr/lib`, services crash and Setup hangs after Diagnostics.

### Checked

- A build through the setup window, which found the Aquila folder by itself, and Setup to the home screen, with Cydia on its
  second page.
- In Cydia: a refresh of the sources, OpenSSH, Substrate, and two Safari tweaks. SafariTabCount puts the number of tabs on
  Safari's button. FlatSafariURL loads, by Safari's list of libraries, but changes nothing that can be seen.
- `ssh` through the launcher's switch. The forward listens on 127.0.0.1 only.
- After a restart, SSH answers, both tweaks load into Safari again, and SafariTabCount still works. The number was missing from
  the button in one picture taken right after Safari opened.
- With the restart of SpringBoard, Substrate is in it after two starts out of two. No home screen tweak was installed to see one
  work. A fresh build without Substrate starts SpringBoard once and reaches Setup.
- A stock iPhone 5: the home screen and Safari work, and there is no Cydia. Its kernel has neither patch.
- A freshly built, jailbroken iPhone 4: Cydia, OpenSSH, and Substrate installed themselves, and SSH works. It was not taken past
  Setup.

### Notes

- Installing OpenSSH makes Cydia remove Patcyh from the bootstrap. That is harmless: the package is for iOS 8.3 and later.
- `repo666.ultrasn0w.com`, one of the bootstrap's sources, is gone, so every refresh ends with an error about it. The other
  sources work.

### The white boot screen

With the white frame, the phone boots with a black logo on white, as a white iPhone 5 does. Two parts draw the logo:

- **The first one is ours.** `with_white_boot` inverts the framebuffer in a copy of the boot bundle (`boot-white.fsb`, beside the
  run logs) and sets `/product device-color-policy` to 1 in its device tree. iBoot derives that value from the cover glass color.
- **The second one, with the progress bar, is iOS's.** `PUIProgressWindow` asks MobileGestalt for `DeviceColorMapPolicy` and uses
  `apple-logo-black` when it is 1. The property's name does not appear in the library: it is looked up as the first 22
  characters of base64(md5("MGCopyAnswer" + name)), like the questions.

MobileGestalt saves its answers in `/var/mobile/Library/Caches/com.apple.MobileGestalt.plist` and drops them only when the iOS build
changes, so a phone kept the colors of its first start. Setup clears the question's cache flags in the shared cache (file offset
0xda83cd8). The hash of that page in the cache's ad-hoc signature has to change with it (0x1272733b). With only the first patch,
processes that read the page lost their entitlements: MobileGestalt refused them the device ID, and `com.apple.datamigrator`
crashed again and again behind the logo. A phone built before this needs `setup --force` and `--reset` to follow the frame.

Checked on two stock phones, one started white and then black, the other the other way around: the logo and the progress bar have
the frame's color at each start, and Setup's "Hello" appears. Not checked on a jailbroken phone.

### An iPhone 4 hang at the Apple logo (solved)

An iPhone 4 stayed at the Apple logo on its first start, once in five first starts of the same image. DataMigrator, which draws the progress bar there, waited in
the kernel for an event of the display driver (AppleCLCD, object + 0x208). The pipe's interrupt status was 0, its mask 1, and its
last finished packet 9, the one the driver was waiting for. Starting the phone again helped.

The display model raised its interrupt without looking at the mask (0x1028). iOS commits its first swap after a boot at 0x80893c52 and
unmasks the blank only at 0x80893c80. A blank in between ran the interrupt handler, which clears every status bit when it expected
none (0x80893b6c), and with them the one that says the swap is done. Nothing after that swap could finish. The mask stays on from then
on, so only the first swap was at risk. The iPhone 5's model already followed its mask, and now both do.

- Holding the driver between the two for 100 ms: stuck in 2 boots of 2 before, then a panic with `Exceeded aborted swap limit`.
  With the fix, 2 of 2 reach the lock screen. The same hold in swap 3 did no harm before the fix either.
- `displaypipe/masked-blank-waits` in `fourscore-n90-test` fails without the fix.

## Session 14, 2026-12-28: setup and launcher

Stage 8. The setup window, the options screen, and the command line know both phones. What differs between them is in `devices.py`,
and the iPhone 5 keeps its files in the subfolder `iphone5` of the data folder.

- **Key files.** This phone's file on ipsw.me writes `applelogo` where the iPhone 4's has `AppleLogo`, so setup refused it.
- **Free space.** A build peaks at 6.7 GiB and leaves an image of 1.9 GiB, so setup asks for 10 GiB.
- **Render cache.** Each phone has its own, so both can run at once.

### Checked

- Builds from the window and from the command line, 26 to 60 s each. Setup to the home screen, all five buttons on both frames,
  both landscape directions, Wi-Fi, 48.858400, 2.294500 in Safari, H.264 with a tone of 1000.0 Hz, and the web remote.
- The first memo from a real microphone, played back.
- The slider powers off in 22 s, and the finished Setup is still there afterwards. `--reset` goes back to "Hello".
- Both phones at once. The iPhone 4's files stay the same while the iPhone 5 is rebuilt and erased.

### Two faults found and fixed

- **A kernel panic, once in five boots: `CDMA 35 should be stopped: 00000000`**, as a sound ended. The interrupt handler
  (0x80a12b60) turns the channel's clock on. When the clock was off, because the other core had just stopped the channel, bits 17
  and 16 of the control register must read 2, for halted (0x80a12bf6). `cdma.c` never set bit 17; now it does with
  `halted-status`, which only the A6 has on. The iPhone 4's driver has no such check. The checks before a new transfer
  (0x80a12d22, 0x80a13234) accept the value too.

  Waiting for the panic takes too long, but the late interrupt can be made: with the channel stopped, set bit 21 of the interrupt
  controller's software request at 0x3f204008 through the gdb stub, and clear it at 0x3f204088. Once was enough for the same
  panic at the same address on the old QEMU. The new one took it 11 times and went on.
- **It always started silent.** iOS 7 reads the ringer switch the other way around than iOS 5 on the iPhone 4. `gpio.c` has
  `ringer-active-low` for it. Now the first click shows "Silent" and the second one the bell. The iPhone 4 is as before.

`fourscore-n42-test` (90) has a new case for the halted status, and its button test expected the wrong level for the switch.
`fourscore-n90-test` (157) is unchanged.

### Known issues

- Two tries to play a sound in Safari after one start gave silence, and reloading the page brought it back. It did not happen again
  in the same phone or after one more start, also with an iPhone 4 beside it. The cause is not known.

## Session 13, 2026-12-28: video

Stage 7, part E. H.264 plays in Safari, upright and landscape, with sound. The decoder has its own file, `vxd390.md`; the scaler and
the video plane are under "Video" in `hardware.md`.

What stood in the way, in order:

1. **Black, upright.** The display pipe's page tables start at the surface's own page, not at address 0. Windows work the same way,
   but theirs start at 0, so it never showed. The test of the window's tables had the wrong idea too, and is corrected.
2. **Black, landscape.** The turned picture lies at device address 0, which the iPhone 4 uses for "off". Here a layer bit says so.
3. **The scaler's version** read 0. iOS then does not trust it with turned video and has the GPU do it.
4. **Red instead of dark red** in still pictures: the flag for a video range source is bit 10 here, not bit 9.
5. **Late pictures**, with two causes:
   - Decoding ran on the emulated CPU's thread, 5 ms for each picture at 1080p. It has its own thread now, on both phones.
   - **The phone's clock was 1.65% fast.** QEMU rounds a tick of the 24 MHz timer from 41.67 to 41 ns. The sound is right, so
     iOS showed pictures early or late to stay with it. The conversion is now exact. The iPhone 4 has no such timer.

Pictures shown on a later refresh than the clip's own schedule asks for:

| Clip | Upright | Landscape |
|---|---|---|
| 640x360, 30 a second | 6 of 1049 | 0 of 420 |
| 1920x1080, 30 a second, 8 Mbit/s | 6 of 330 | 0 of 330 |

The phone's clock against the host's, over 40 s: 1.0165 before, 1.0001 after.

## Session 12, 2026-12-28: speed and rotation

Stage 7, parts A to D. Video is part E.

### Speed

- **The load after a start with Wi-Fi** was `softwareupdateservicesd`, which asks `mobileassetd` about every asset in Apple's
  catalogue. Both phones now leave the service out, and its row in Settings.
- **`SEV` woke all four cores.** It now wakes only those that wait in `WFE`. The helper cores went from 8 to 10% down to 2%.
  The old code also lost a wake-up now and then, which `tests/tools/test_wfe_sev.py` provokes.
- **The display refreshed about 55 times a second**, not 60, because each refresh was counted from the end of the work of the
  one before. This was so on both phones.
- **A render** loads only the rows it draws, after its geometry is known, and converts pixels in bulk. Draws that share no tile
  run on the graphics card at the same time. The average went from 3.2 ms to 2.2 ms.

Pictures on time, and pictures per second, on the graphics card. "Before" was measured at the 55 Hz refresh:

| Gesture | Before | After |
|---|---|---|
| Home screen swipes | 99%, 55 | 100%, 59.8 |
| Settings scrolling | 79%, 46 | 97 to 99%, 58 to 59.5 |
| Safari scrolling | 94%, 52 | 98 to 100%, 59 to 59.7 |
| Notification Center scrolling | 26%, 32 | 94 to 96%, 56 to 57.5 |
| Notification Center, dragged open and closed | 34%, 33 | 94%, 56.5 |

In Notification Center the render thread is still about 95% busy. A render that covers its whole target still loads it, and
the next render's geometry still waits for the graphics card. Both could be improved if it is ever too slow.

### Rotation

The accelerometer (`lis3dsh.c`, driver class `AppleAP3DSH`) is a LIS3DSH, register for register.

- The driver does not start without a factory calibration, as on the iPhone 4. The tools write the identity.
- Its axes are the phone's, except for z, which is negated. Upright is y = -1 g.
- **Two ways of reading.** Down to 10 ms between samples it lets the chip collect them, and int1 (GPIO 30) says when there are
  more than the watermark. Slower than that it polls. Safari uses both.
- For transfers of several registers it sets bit 7 of the address, which this chip does not need, but older ones did.
- A page gets no `devicemotion` events, because Safari makes them with the gyroscope, which has no model.
- Shake is not modelled: its registers are only stored.

### Checked

- Safari turns to both landscape directions and back, from the window's keys and from the web remote. Held upside down, it
  keeps its last direction, as on a real iPhone. Marks drawn by a page show that touches land in every pose. They sit 8 points
  above the click, towards the top of the page in each direction, so iOS adds that shift itself.
- All captured renders of both phones are the same on the CPU, on the graphics card, and before the changes.
- `fourscore-n42-test` (80), `fourscore-n90-test` (157), the SGX, VXD, and remote unit tests, and `mypy --strict`.
- The iPhone 4: a copy of a used phone reaches its home screen, swipes with 115 of 118 pictures on time, and runs a 3D game.

A crash came up while testing rotation, and is fixed: a render whose shapes all have no size drew nothing, and then stored a
picture that was never loaded. `execute-empty` in `test-sgx-render.c` covers it.

## Session 11, 2026-12-28: a chosen location

Stage 6, part D. iOS 7 still has the location simulation of iOS 5: the same class and methods, the same mach service, and the
same entitlement. The iPhone 4's helper, `tools/guestlocation/fslocate`, works on the iPhone 5 unchanged, from the same file.

- **Maps cannot be the check.** Apple Maps no longer loads its map on old iOS, so it shows the blue dot on an empty grid. The
  iPhone 4 has Google Maps, which still works. A page on the host that asks Safari for the position shows the coordinates
  instead (`http://10.0.2.2:PORT/`). Compass does not help either: it first wants to be calibrated by tilting the phone.
- **iOS 7 keeps the simulation** when Location Services is switched on in Setup, or off and on in Settings. The helper only
  applied the location a second time once, during the first boot.
- iOS sets the time zone from the location.

### Checked

- A new image: Location Services switched on in Setup, and the clock changed to Paris time at once. Maps shows the dot. After a
  restart, Safari gets 48.858400, 2.294500 within 5 m, and the same again after Location Services was switched off and on.
- Two boots side by side with another command line: Sydney's coordinates and time zone, and no position without a location.
- All tool tests, `mypy --strict`. QEMU and the helper's binary did not change, so the QEMU tests and the iPhone 4 were not run.

### Not done yet

- `fourscore setup` and the launcher still build and start only the iPhone 4 (Stage 8), so the iPhone 5's location is set by
  hand as shown under "Running it".

## Session 10, 2026-12-28: Wi-Fi

Stage 6, part C. The phone finds the network "Fourscore", joins it, gets an address, and loads pages in Safari. After a
restart it joins again by itself. The network is QEMU's user mode network, as on the iPhone 4, and nothing listens on the
host. Start it with `-nic user,model=bcm4334-usb`; the launcher's tools pick the chip from the device.

- **The chip** is a BCM4334 on the USB host's port 4. As on the iPhone 4, the firmware download is taken but never run, and a
  model answers in its place. Both phones share that model; only the way messages travel differs.
- **Events need two zero bytes at the end.** The driver drops an event that is not longer than its contents.
- **Scans** use the newer `escan`: one event per network, then one for the end.
- **No address after joining.** The driver waited for send credits that the model does not give. It does without them once
  setting `tlv` is refused.
- **Scan timeouts on an idle phone.** iOS suspends the port and stops the USB host when nothing moves. The chip has to raise
  its wake line (gpio 200) when it has something to say. The driver reads the line's level, so the gpio model has an input
  that keeps the level besides latching the edge.

### Checked

- Three phones side by side: each joined and got an address. Then 40 s with the screen locked and the USB host stopped, and a
  connection from the host was answered. No scan timeouts, and the link stayed up. Safari loaded a page after that.
- Three idle phones for 60 s: 13 to 14 scans each, all finished.
- Shut down from the power off slider and started again: the address was back 17 s after the start.
- `fourscore-n42-test` (78 cases, 8 of them for Wi-Fi), `fourscore-n90-test` (157), the SGX, VXD, and remote unit tests, the
  tool tests, `mypy --strict`. The Wi-Fi cases of both phones also ran under the address and undefined behaviour sanitizers,
  with damaged messages among them.
- The iPhone 4: its boot bundle is byte identical. On a copy of a used phone: home screen, joined by itself, a page in
  Safari, a ringtone, and a memo recording from a silent input.

### Known issues

- A restart inside one QEMU process hangs early, with and without Wi-Fi. The launcher is not affected, because it runs QEMU
  with `-no-reboot`. Fixed in session 16.
- Only the screen lock was tested, not system sleep. A phone left locked could still enter system sleep and hang: see
  "System sleep" in `hardware.md`.
- `remote/drives-buttons-and-rotation` of the iPhone 4's tests failed once, while a phone and both test suites ran: it read
  a byte where it expected the connection to close. It passed in more than 100 runs after that. Session 16 fixes the test.

## Session 9, 2026-12-27: sound and the microphone

Stage 6, part B. Ringtones, the volume buttons, and Voice Memos work, from the speaker, the earpiece, and the microphone.
The host's sound is chosen with `-audiodev` and the machine's `audiodev`, as on the iPhone 4. The host's microphone is
only open while the phone records.

- **The audio engine (AE2)** is a helper core with firmware from the kernel's cache, and it runs that firmware here. It shares
  its code with the flash's core.
- **What the drivers wait for.** Without the Lightning port chip (Tristar) the codec's driver waits without end. Without
  `/product` `product-id`, which iBoot fills in, the audio server takes a list of routes that has no microphone.
- **Two ports.** The speaker is on `mca0`, where its amplifier makes the clocks. The codec, with the earpiece and the
  microphone, is on `i2s0`. The volume is set in the codec and the amplifier, not in the samples.
- **Recordings had gaps**, for two reasons. The host's microphone delivers in bursts and clocked the port with them; the port
  now runs at the sample rate by itself. And blending the screen's two layers held up QEMU for 6 to 17 ms per frame. It is
  now done two colours at a time, with the same results.
- **Ringtones stopped for 0.1 s** while iOS drew, for example when the volume overlay faded. The cpu renderer took every
  processor of the host, and the phone's cores had to wait for one. It now leaves four to them, and a render takes about 4%
  longer. `render-threads` still sets the number.
- **Half of the memo's waveform was missing.** The position of a layer is at pipe register +0x54, not +0x60.
- **Powering off ended in a kernel panic** since session 8. `AppleBaseband` waits for its usb port, which was not in the
  tree. It is back, and the usb host has a model.

### Checked

- Memos of noise against what went in, the last one 20 s long: no gaps, and the same delay from start to end. Two earlier ones
  had shifts of 256 samples, one block of the host's sound server. Playback is exact.
- The volume buttons on the earpiece, and ringtones at five volumes, up to the loudest without clipping.
- A ringtone right after the volume overlay came up: 10 of 14 plays stopped for a moment with a thread for every processor, and
  none of 21 with four left free.
- Three boots side by side to the home screen. Slide to power off: reset after 22 s, 20 of which are launchd's limit for
  `touchsetupd`. The phone counts as plugged in, so iOS restarts it instead of turning it off.
- `fourscore-n42-test`, `fourscore-n90-test`, the tool tests, `mypy --strict`. The display tests had the model's mistake about
  the layer's position in them and were corrected.
- The iPhone 4: its boot bundle is byte identical. On a copy of a used phone: home screen, a ringtone, an alert, and memos
  that match what went in.

### Known issues

- When QEMU is held up while the phone records, the recording loses about half a second. A `screendump` of the iPhone 4 with
  its frame takes 150 ms and does that, before this change too.
- The test used a virtual microphone. A real one has not been tried with this phone.

## Session 8, 2026-12-27: CommCenter and "No Service"

Stage 6, part A. The phone has no baseband, and now says so: "No Service", as on the iPhone 4. The Phone app and the
Cellular page of Settings work.

- **The crash.** iOS 7 has two versions of the program. The iPhone 5 runs `CommCenter`, which gets no controller from
  `libTelephonyBaseband` and uses it anyway (`_TelephonyBasebandControllerRegisterForReset+0xe`), about every 10 s. The
  iPhone 4 and the iPads without a radio run `CommCenterClassic`, which checks. `--job-program` points the job at it.
- **"Searching..." came from two places.** SpringBoard shows it for an unknown status as well.
  1. CoreTelephony asks MobileGestalt for `HasBaseband`, which is true when the tree has a `/baseband` node. Without one it
     answers every request itself, with nothing, and CommCenter never sees it. The node is back in the tree.
  2. `CommCenterClassic` has no radio object, so its handler of `kRegistrationGetProperty` (vm 0x76d20) answers with nothing
     too. Four patches make it answer 1, not registered, and skip everything that needs the object.
- After "not registered", SpringBoard shows "Searching..." for 15 s more before it settles on "No Service".
- MobileGestalt keeps its answers in `/var/mobile/Library/Caches/com.apple.MobileGestalt.plist`. A data volume from before
  this change keeps `HasBaseband` false, and "Searching...", until that file is gone.
- `nand-build` could not patch the same compressed 64 KB block twice when the first patch made it shorter. It now uses all the
  room up to the next block.

### Checked

- Three boots side by side, of a new system volume with the data of a phone past Setup: home screen, "No Service".
- A new image: "Hello", then "No Service" in Setup, up to the license.
- No crash log of CommCenter. `wirelessproxd` still crashes once per boot, since there is no Bluetooth. Session 16 disables it.
- The RAM disk image, which runs the unchanged `CommCenter`: 55 s without a panic.
- The iPhone 4: its boot bundle and its patched system volume are byte identical. QEMU did not change.

## Session 7, 2026-12-27: drawing with the host's graphics card

Stage 5b. The Vulkan pixel stage of the iPhone 4 now draws this phone too:

```
qemu-system-arm -M fourscore-n42,... -global s5l8950-sgx543.renderer=vulkan \
    -global s5l8950-sgx543.render-device=auto -global s5l8950-sgx543.render-cache=FILE
```

The default stays `cpu`. The pictures are the same either way. What the shaders share with the iPhone 4's and where they
differ is in `sgx543.md`.

Measured alone on an i5-12600KF with an RX 9060 XT and warm caches:

| | Vulkan, ms per render | Cpu, ms per render | Vulkan, pictures/s | Cpu, pictures/s |
|---|---|---|---|---|
| Home screen pages | 9.7 | 41.1 | 52.8 | 35.1 |
| Notification Center | 2.9 | 14.6 | 40.3 | 25.1 |
| Opening Settings | 4.2 | 26.1 | 43.0 | 24.1 |
| Scrolling Settings | 2.8 | 14.0 | 47.9 | 24.7 |

Pictures per second include the pauses between the swipes. One scrolled picture takes about seven renders, 20 ms together,
so it just misses 60 Hz. Two thirds of that is work of the host's cpu around the pixels: geometry, textures, and copying the
frame in and out. The first time a shader is needed its draw goes to the cpu; with an empty cache the slowest render took
790 ms.

### Divisions that were not exact

A capture with random damage came out one step darker on the graphics card. The shaders' division corrected itself with
`fma()` and counted on it rounding once. A driver may round twice, and then about one division in ten is off in its last
bit. The fuzz tests did not see it, since they allow reciprocals a tolerance. The remainder is now computed in integers,
and `usse2-division` compares the result with the host's bit for bit.

The iPhone 4's shaders had the same division and use the new one too, which `division` checks. They compile once more after
the update. All 21 of its captures match the cpu, as before. So do 225 damaged ones on the graphics card, among them one
that differed in two pixels with the old division.

### Checked

- 67 captured renders on the graphics card and on lavapipe: every pixel and every byte written the same as the cpu's, and
  no draw left to the cpu.
- Random programs, run by the shaders and by the C interpreter: no mismatch. The three tests that run the shader
  interpreter of this phone pass on lavapipe only. The graphics card's driver does not finish compiling that shader within
  the time limit. Phones never use it.
- The sign of a NaN differs between graphics cards and x86, so the tests keep NaNs away from `vtst` on half floats.
- Boots with an empty and with a warm shader cache, a restart that keeps the finished Setup, the lock and home screens,
  Settings, Notification Center, and sleep and wake. No failed render, no hang message, and no panic.
- 1125 renders with random damage, almost a third of them ending in an error, built with the address and undefined
  behaviour sanitizers. Nothing was reported and nothing got stuck.
- `fourscore-n42-test`: 62 cases.
- The iPhone 4: only the division in its shaders changed, and its boot bundles are byte identical. `fourscore-n90-test` and
  the unit tests pass, and a copy of a used phone boots to its home screen with both renderers.

### Known issue

`system_reset` in the QEMU monitor leaves the phone at the Apple logo, without a line from the kernel. The version before
this session does the same. Quitting and starting again works. Fixed in session 16.

## Session 6, 2026-12-26: iOS draws with the GPU

Stage 5a. iOS runs without `CA_ENABLE_OGL=0`, on an unpatched kernel. The formats are in `sgx543.md`.

What was wrong on the way, in order:

1. **Texture words.** The four words of `DOUTT` were read as four selectors. They are two pairs and an order bit.
2. **Nothing drawn.** Every draw was clipped away, since region clips count tiles of 32 pixels here and not 16.
3. **Sample formats.** Some shaders want their samples as half floats, which a field of `DOUTT` says.
4. **Weather.** Its sky is a row of half float colours, a texture format the iPhone 4 does not have.

### Checked

- Setup from "Hello" to the home screen, then the lock screen, sleep and wake, Notification Center with its blur, alerts,
  and a restart that keeps the finished Setup.
- Every app on the first page and in the dock but Mail was opened. No render failed. Music, Weather, Reminders, Calendar, and
  Messages look the same as when the cpu draws them.
- Renders took 13 to 34 ms on average, with three phones running at once. The slowest seen was a blur of about 470 ms. iOS
  tolerates it: no hang message and no panic.
- The renderer was run on six captured renders with random damage to what it reads, 2789 times, built with the address and
  undefined behaviour sanitizers. Nothing was reported, and no run got stuck.
- 43 captured renders, the home screen among them, are kept for `sgx-regress` in the ignored firmware folder.
- The iPhone 4: 62 captured renders come out the same as before the change, and a copy of a used phone boots to its home
  screen with both renderers.

### An iPhone 4 panic seen once

One boot of that copy with the Vulkan renderer ended in `AppleCLCD::Exceeded aborted swap limit`, before the GPU had finished
a frame. The driver gives each swap a deadline and panics when five have missed it (0x80885f98 to 0x80886046), so a host that
is too slow is enough to cause it. It did not come back in 40 boots, 20 with this version and 20 with the one before any
iPhone 5 work: idle, beside a phone that writes captures, with a busy disk, and with the graphics driver's shader cache off.
Session 15 found the likely cause: a first swap that never finishes ends in the same panic. It is fixed there.

### Not working yet

- Control Center does not open. A swipe from the bottom edge scrolls the page instead. The touch arrives where it should, so
  this is about how iOS recognizes the edge, not about the GPU. Fixed in session 16.
- Drawing is by the host's cpu, so animations are not smooth. Session 7 changes that.
- Now and then the home screen has no wallpaper and no status bar for a second or two while an app opens. It happens with the
  GPU and with the cpu drawing (1 of 3 and 2 of 3 phones, four openings each), and the display pipe shows one plain full
  screen window at that moment, so it is what iOS composes. Why is not known.

## Session 5, 2026-12-26: touch, buttons, and the home screen

Stage 4. A finger and the five buttons work, Setup can be finished, and the phone comes back to its lock screen and home
screen after a restart. The registers are under "Touch and buttons" in `hardware.md`.

What stopped it on the way, in order:

1. **The SPI driver.** It quits when a clock its port names is zero, and slots 58 to 62 of the clock table were. The touch
   driver sits on top of it, so it never ran either, and nothing in the log said so.
2. **Waking up.** After the power button the screen stayed black. The display driver sets a flag in the CLCD and waits for
   the hardware to clear it.
3. **Activation.** `lockdownd` asks Apple's server, which the emulated phone can never reach. The branch at 0xf926 (file
   offset 0xe926) skips the path that sets the state to Activated, and the patch removes it. This is the same check, and the
   same kind of patch, as on the iPhone 4. It changes only the image that nand-build writes.

CommCenter being disabled does not hold Setup up.

### Checked

- Setup from "Hello" to the home screen, with no Apple ID, passcode, location, Siri, or diagnostics. Apps opened from all
  four corners and the center. Home, power, both volume buttons, and the ringer switch.
- A restart: the lock screen after 24 s, then the home screen, with Setup still finished.
- Three first boots side by side: "Hello" after 79 s each (about 60 s alone), a swipe leaves it, no panic.
- The clock agrees with the host. iOS starts in the Pacific time zone.
- The web remote in a browser: a wrong code is refused, the picture has the right shape, a button and a swipe work.
- `fourscore-n42-test`: 52 cases.
- The iPhone 4 after the shared changes: bundle byte identical, `fourscore-n90-test`, the SGX, VXD, and remote unit tests,
  and a boot with a button press, an unlock, and a volume change.

### Not working yet

- The volume overlay shows no level bar. There is no sound device in the tree.
- The Phone app is empty and the status bar says "Searching...", as CommCenter is disabled.
- The home screen has a black background. Whether the cpu drawing or something else causes it is not known.
- Drawing is by the cpu, so animations are slow.

## Session 4, 2026-12-26: the first picture

Stage 3. The phone shows the Apple logo, then the iOS progress bar, and within 60 s Setup's "Hello" at 640x1136, drawn by the
cpu. The registers are under "Display" in `hardware.md`.

What stopped it on the way, in order:

1. **The display driver.** It needs the handoff of iBoot in the CLCD, a window in the pipe, and a panel id that is not zero.
2. **mediaserverd.** It waits forever in an ioctl of the audio driver, because the audio coprocessor (AE2) has no model.
   backboardd waits for mediaserverd, and SpringBoard for backboardd. The tree now leaves out `/arm-io/ae2`, so there is no
   sound device. With it back in, the boot stops at the logo.
3. **CommCenter.** It crashes over and over without a baseband, and SpringBoard waits for it in `CTCallCenter`. The test image
   disabled its job with `--disable-daemon`. Session 8 replaced this workaround.
4. **I2C reads.** The driver queues a read first and sets the number of bytes to wait for after it. The model compared the two
   only when data arrived, so a read shorter than the one before it lost its interrupt and sat out a limit of 2 s. The boot
   had dozens of these, and backboardd was too slow to answer SpringBoard. The model now also compares when the count is set.

With the GPU left on (no `CA_ENABLE_OGL`), iOS swaps frames but the screen stays black.

### Checked

- Three boots of 80 s with writes discarded, run at the same time: all reach Setup, with no panic, no restart, and no complaint
  from the display model.
- `fourscore-n42-test` 44 cases, `fourscore-n90-test` 157 cases, the SGX, VXD, and remote unit tests, 621 tool tests, and
  `mypy --strict`.
- The iPhone 4: bundle and seeded flash image byte identical to the ones built before the flash work, and an ephemeral boot
  of a phone past Setup unlocks to the home screen.

### Not modelled yet

- Touch and buttons, so Setup cannot be left (Stage 4).
- Dimming: the backlight level is stored but does not change the picture.
- Pipe scaling, flipping, and the video plane. They are logged when used.

## Session 3, 2026-12-26: from a 16 GB flash

Stage 2. The unpatched kernel finds the flash, mounts the full system volume read only and the data volume at `/private/var`,
and runs 65 processes with `keybagd` among them.

What it took, in order: the IOP and its firmware, the flash controller with its PPN package, a flash formatted by Apple's own
driver as the reference, and the offline writer (`flash.md`). The last obstacle was the keybag. AppleKeyStore refused it with
`kb_deserialize=e00002ce`, because iOS 7 signs a version 4 keybag with the hmac arguments the other way round than version 3.

### Checked

A test program on the data volume wrote and synced an 8 MiB file near the end of the volume in each boot, then read back every
file of the boots before it.

| Boot | How it ended | Files of earlier boots |
|---|---|---|
| 1 | emulator killed | none yet |
| 2 | launchd asked to restart; the emulator stopped before the kernel was done | 1 intact |
| 3 | emulator killed | 2 intact |
| 4, on a copy | full restart, up to `pmu restart` | 3 intact |
| 5, on the copy | emulator stopped | 4 intact |

- Sizes read from the running phone: disk 3,906,250 blocks of 4096 bytes (16,000,000,000), system 409,600, data 3,457,024. The
  test files sit from block 3,420,024 on.
- The data volume was clean at every start, and no boot had a panic or a `FATAL KEYBAG ERROR`. The kernel created the Dkey locker
  in boot 1 and found it again after the kill.
- `fourscore-n42-test` 35 cases, all tool tests, `mypy --strict`.
- The iPhone 4: bundle and seeded flash image byte identical to the ones built before the flash work, `fourscore-n90-test`, and
  the SGX, VXD, and remote unit tests. An ephemeral boot reaches Setup, where touch and drawing work. Setup was not
  finished, so the home screen was not seen this time.

### Known issue

A restart takes about 90 s. mediaserverd and UserEventAgent do not exit when told to, so the kernel sits out its own limits of 30 s
and 60 s before it unmounts and resets. Why they hang is not known; both may be waiting for hardware without a model.
(Solved in session 9, where it takes 22 s.)

## Session 2, 2026-12-26: launchd and its daemons, from a RAM disk

Stage 1 step 6. The kernel mounts `/dev/md0` as its root, launchd starts, and more than 50 processes run, SpringBoard,
backboardd, and lockdownd among them. SpringBoard has no display to draw on yet.

### The RAM disk

- `ramdisk-build` copies the system volume and leaves out what the profile names (`ramdisk_empty_folders`,
  `ramdisk_missing_files` in `devices.py`) and every language but English. That is 586 MiB with 32 MiB free, of 1 GiB of
  dram. The copy is larger than its share of the original because it is not compressed.
- The bundle places it between the kernel and the device tree and names its physical address in `/chosen/memory-map`
  `RAMDisk`. The kernel converts the address itself (0x8009f084) and needs whole pages.
- It holds `/private/var` too, since the kernel takes one RAM disk only. Everything written is lost at the end of a run.

### What stopped the boot, in order

1. **Read-only root.** `mount_common` refuses any mount over the root volume that is not read-only (0x80132e98 to
   0x80132ebc), and launchctl shuts the phone down when `mount_hfs` fails. `--root-remount-rw` removes the branch. The
   flash image will have a separate data volume and does not need it.
2. **Keybag.** `keybagd` cannot load the system keybag, prints `FATAL KEYBAG ERROR: kb_load`, and reboots into recovery
   mode. The keybag needs the flash's effaceable storage, so its job is left out until Stage 2.
3. **Baseband.** CommCenter opens the baseband driver, which reads through a null pointer at 0x80afd130 and panics. The
   nodes of the baseband, Bluetooth, and the camera are now removed from the tree, as on the iPhone 4.

### Checked

- Three boots of 120 s: each had the root mounted, launchd started, and 59 processes at 108 s, with no panic or restart.
- In a fourth boot, both cores were idling at 0x8001f1b0 at 45 s.
- The iPhone 4: its bundle is byte identical, all device and unit tests pass, and the base image boots to its lock screen.

### Known noise

- `GetMasterBlock: Error 16 opening /dev/md0`: fsck finds the root already mounted, and the boot goes on.
- `AppleKeyStore: operation failed (... sel: 7 ret: e00002bc)`: daemons asking for keys without a keybag.

## Session 1, 2026-12-26: from entry to "Still waiting for root device"

Stage 1 steps 1 to 5 of the plan. Three boots of 100 s each ended the same way: both cores online and idling at
0x8001f1b0, every driver of the modelled blocks started, no panic, and `Still waiting for root device`. That is the
expected end without a root filesystem, which is step 6.

What stopped the boot on the way, in order:

1. **The timer.** Nothing advanced after the first idle. The kernel uses the arm virtual timer, and Swift delivers it
   through the fiq vector but in irq mode, masked by CPSR.I. See "Timer" in `hardware.md`.
2. **NVRAM.** A zeroed `nvram-proxy-data` makes the parser at 0x802c43a0 loop forever, since a partition of length zero
   never ends. The tools now write an empty, formatted image.
3. **I2C bus check.** The driver reads the SDA and SCL pins before its first transfer and panics in `_unjamBus` when they
   are low, so the board pulls pins 58 to 61, 88, and 89 up.
4. **`rd=md0`.** With this argument and no RAM disk, `IOFindBSDRoot` panics. It must stay out of the boot arguments until
   the bundle carries a RAM disk.

### Checked

- `fourscore-n42-test`: 24 cases, at least one for each model.
- The iPhone 4 after the shared changes: bundles byte identical, `fourscore-n90-test`, the SGX, VXD, and remote unit
  tests, and a boot to the home screen, whose picture is identical to one from the QEMU before the changes.

### Not modelled yet

The kernel gets past all of these; they are listed because they show up in the logs.

| Block | What the log shows |
|---|---|
| Die temperature, 0x3f10c000 | `ApplePMGRTempSensor: Sensor off`, repeated |
| Performance trace, 0x3f80020c and 0x3f800438 | Writes on every performance change |
| GPIO second page, 0x3fa01000 | 21 writes at start, never read back |
| Chip id, 0x3f500000 | The scaler prints `SOC 0x0` |
| Video decoder, 0x38200000 | One wait of 10001 polls at 0x8061ff80, then it gives up |
| Tristar, motion sensors, light sensor, backlight | Their I2C addresses do not answer, and the drivers fail their probe |
| Flash, display | Not started: Stages 2 and 3 |

### Guesses to revisit

- The PMU's keepact watchdog resets after 8 s. The kernel feeds it every 500 ms; no source gives the real time.
- PMU sleep and power off share register 0x1b. Only power off is modelled.
- Id registers of the cpu that no source documents follow the Cortex-A15's.
