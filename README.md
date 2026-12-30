# Fourscore

An iPhone emulator for Linux, built on QEMU. It builds two phones, and you can keep both:

- **iPhone 4** (GSM, `iPhone3,1`) on iOS 5.1.1
- **iPhone 5** (Global, `iPhone5,2`) on iOS 7.0.6

Each boots straight into its kernel (no iBoot, no restore), and can be jailbroken while it is built if you want.

What works on both: the full Setup flow, the home screen and the stock apps, GPU rendering (software or Vulkan),
video in Safari, touch through the mouse, the hardware buttons on a clickable device frame, rotation,
sound out, the microphone, Wi-Fi with real Internet, a location you choose, the clock,
persistence between runs, a clean power off, a web remote for driving it from another phone, and the jailbreak with Cydia,
tweaks, and SSH. 3D games and YouTube have only been done on the iPhone 4.

What does not: cellular (no baseband, the status bar says "No Service"), Bluetooth, the camera, and
keyboard passthrough. On the iPhone 5 also:

- Maps shows an empty grid, because Apple no longer serves its tiles to iOS 7.
- Video is H.264 only, not MPEG-4.
- There is no gyroscope, no shake gesture, and no headphones option.

No Apple software ships with this project. You supply the firmware and keys yourself.

## Requirements

- Linux on x86_64 with free disk space to build: about 20 GiB for the iPhone 4 (its flash image takes about 15 GiB), or
  10 GiB for the iPhone 5 (about 2 GiB), plus room for the saved phone, which grows as it is used
- Python 3.12 or newer, with tkinter for the setup and options windows (`python3-tk` on Debian and Ubuntu)
- To build QEMU: gcc or clang, meson, ninja, pkg-config, and the development packages for glib, pixman, SDL2,
  libslirp, epoxy, Vulkan, PipeWire, and libjpeg-turbo (the last only for the web remote)
- Optional: a Vulkan capable GPU, used by default (without one the phone draws on the CPU)

## Build

```sh
git clone --recurse-submodules <this repository> fourscore
cd fourscore

# the emulator
mkdir -p build/qemu && cd build/qemu
../../qemu/configure --target-list=arm-softmmu --disable-werror --disable-docs \
    --enable-sdl --enable-slirp --enable-opengl
ninja
cd ../..

# the firmware tools
python3 -m venv .venv
.venv/bin/pip install -e tools
```

## Get the firmware

Put these anywhere you like. Each phone needs its own two files:

| | iPhone 4 | iPhone 5 |
|---|---|---|
| Restore image | `iPhone3,1_5.1.1_9B208_Restore.ipsw` | `iPhone5,2_7.0.6_11B651_Restore.ipsw` |
| On ipsw.me under | iPhone 4 (GSM), iOS 5.1.1 | iPhone 5 (Global), iOS 7.0.6 |
| SHA1 | `1209f57051f675d0328c08a894b073589f9eeb20` | `5d053695d6423943f17a91efbdc17ca39df12c3b` |
| Keys | `https://api.ipsw.me/v4/keys/ipsw/iPhone3,1/9B208` | `https://api.ipsw.me/v4/keys/ipsw/iPhone5,2/11B651` |

1. **The restore image.** Setup checks its SHA1 and refuses any other file.
2. **The firmware keys** as JSON. Save the response of the address above to a file, such as `keys.json`.
3. **Optional, for the jailbreak:** a copy of the repository that holds the phone's jailbreak bootstrap. Leave it out for a
   stock phone.
   - iPhone 4: [g1lbertJB](https://github.com/g1lbertJB/g1lbertJB), which has it in `payload/`
   - iPhone 5: [Aquila](https://github.com/staturnzz/aquila), which has it in `resources/`

## Set up the phone (once)

```sh
./fourscore setup
```

A window styled after the phone's own Setup Assistant walks through it one step at a time: slide to set up, which
iPhone, the firmware, its keys, the jailbreak, the location, and a last look before **Build**. It looks for the files in the current
folder, this folder, Downloads, Desktop, and your home folder first, and checks each one as soon as it is chosen.
Building takes a minute or two: it decrypts the firmware, patches the kernel, and builds the boot bundle and the
phone's flash image into `~/.local/share/fourscore` (set `FOURSCORE_HOME` to use another folder). The iPhone 5 has its
own folder in there, `iphone5`. The decrypted intermediate files are deleted when it finishes.

The first screen asks which phone to build. To add the other one later, run `./fourscore setup` again, or start
`./fourscore` and click it. The phone you already have is not touched.

Running `./fourscore` before setup, or clicking the app menu icon, opens the same steps and goes on to the options
screen once the phone is built. To rebuild, for example to add the jailbreak later, use **Rebuild iPhone** on the options
screen or run `./fourscore setup` again. Your saved phone is kept.

Without a display (over SSH, or in a script), pass the files as flags instead:

```sh
./fourscore setup --ipsw path/to/iPhone3,1_5.1.1_9B208_Restore.ipsw --keys path/to/keys.json \
    [--jailbreak path/to/g1lbertJB] [--force] [--location "LAT, LON" | --location-here | --no-location]
./fourscore setup --phone iphone5 --ipsw path/to/iPhone5,2_7.0.6_11B651_Restore.ipsw --keys path/to/keys.json \
    [--jailbreak path/to/aquila] [--force] [--location "LAT, LON" | --location-here | --no-location]
```

## Run

```sh
./fourscore                      # choose a phone and its options, then it opens in a window
./fourscore --no-launcher        # boot at once with the saved options
./fourscore --phone iphone5      # go straight to this phone's options
./fourscore --renderer cpu       # draw with the software renderer instead of the GPU
./fourscore --skin white         # white frame; none shows the bare screen
./fourscore install-launcher     # add Fourscore to the app menu
./fourscore --help               # every option
```

Every launch first asks which phone to start: click it, or use the arrow keys and Return. Its options screen follows, in
the style of the phone's own Settings app, iOS 5 for the iPhone 4 and iOS 7 for the iPhone 5: the renderer, the device
frame, the audio output, the Internet and SSH switches, the location, and the web remote. Press **Start** to boot, or
**Back** to choose the other phone.
What is on screen then is remembered for the next launch (in `launcher.json`, beside the phone). Both phones share
these options, but each has its own apps, settings, and data, and both can run at once. A flag such as
`--renderer cpu` fills in that option for the launch. **Don't Save Changes** and **Erase iPhone** apply to one start
only. Closing the window starts nothing. Runs with `--qmp` or `--display none`, and runs without a display, skip the
screen and use the saved options.

- With the white frame, the iPhone 5 starts with a black Apple logo on white, as a white one does on iOS 7.
- Click the frame's buttons for Home, Sleep/Wake, volume, and the mute switch. Drag on the screen to swipe.
- The phone keeps its state between runs in `~/.local/share/fourscore/state`, the iPhone 5 in `iphone5/state` there.
  `./fourscore --reset` erases the phone it starts and
  starts again from the freshly built image. `--ephemeral` runs without saving anything.
- Power off from inside iOS (hold Sleep/Wake, then slide), or simply close the window.
- To reach a jailbroken phone over SSH, turn on **SSH Access** (or add `--hostfwd tcp::2222-:22`), then
  `ssh -p 2222 root@localhost` (password `alpine`; change it). Only this computer can connect. The phone has to be on its
  Wi-Fi network, and its old SSH server needs `-o HostKeyAlgorithms=+ssh-rsa`.
  The iPhone 4 installs OpenSSH on its first start and runs it from the second one on. On the iPhone 5, install it from
  Cydia: press **Refresh** under Sources first, since a new phone has no package lists yet.

## Location

The phone has no GPS, cell radio, or real Wi-Fi networks to find itself with, so it reports a place you choose. Each
time the phone starts, it hands that place to iOS's built-in location simulation, the feature Xcode uses, and every
app sees it as the phone's position. Location Services has to be on in Settings.

The **Location** step of setup, and the Location page of the options screen, take a latitude and longitude in decimal degrees (copy them from any map site),
or fill them in with **Use This Computer's Location**, which asks GeoClue, the desktop's location service. If
GeoClue finds nothing, **Look Up by IP Address** appears. It sends your public IP address to ipinfo.io and is only
accurate to about a city. **No Location** empties the box.

```sh
./fourscore location                     # show the current location
./fourscore location 48.8584, 2.2945     # set one
./fourscore location --here              # this computer's location (GeoClue)
./fourscore location --ip                # look it up from your IP address (sends it to ipinfo.io)
./fourscore location --clear             # report no location
```

A change applies the next time the phone starts. The phone-side helper lives in `tools/guestlocation`; it is built
from source with `tools/guestlocation/build.sh` and committed, so setup needs no iOS toolchain. A phone built before
this helper existed needs `./fourscore setup --force` and then `./fourscore --reset`, which erases it.

## Remote

Another phone on the same network can drive the emulated one from its browser. The screen fills that phone,
touches become fingers, and Home, power, volume, the ringer, and rotation are buttons under the screen.

Turn it on and pick its port with the **Web Remote** switch on the options screen, where **Show QR Code** also shows
the link. The same settings are on the command line:

```
./fourscore remote on                    # turn it on from the next launch (port 8064)
./fourscore remote on --port 9000        # on a different port
./fourscore remote                       # show the link and its QR code
./fourscore remote --new-code            # replace the access code; old links stop working
./fourscore remote off
```

While it is on, each launch opens a small window with the QR code; scan it with the other phone's camera. The link
holds an access code that stays the same between launches, so a bookmark keeps working. Only addresses on your home
network may connect. If the phone cannot connect, a firewall may be blocking the port, for example with ufw:
`sudo ufw allow from 192.168.0.0/16 to any port 8064 proto tcp`. The QR code needs `.venv/bin/pip install segno`.
The remote shows one finger and has no sound yet. When both phones run, the one started first has it.

## Docs

`docs/kernel-boot.md` is the engineering log of the boot. `docs/sgx535.md` covers the GPU, `docs/vxd375.md` the video
decoder, `docs/nand-a4.md` the flash, and `docs/asid-jump-cache.md` how address translations survive process switches.
The iPhone 5 has its own set in `docs/iphone5/`, starting with `kernel-boot.md`.

## AI Usage Disclosure
I built Fourscore with the assistance of Claude Code. If you do not want to use it because of this, I entirely understand. I thoroughly tested every feature by hand before adding it.

## License

Copyright (C) 2026 ThisIsHP64

Fourscore is free software: you can redistribute it and/or modify it under the terms of the GNU General Public
License as published by the Free Software Foundation, either version 2 of the License, or (at your option) any later
version. It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied
warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.

Two parts carry their own terms:

- The emulator lives in the [qemu-fourscore](https://github.com/ThisIsHP64/qemu-fourscore) fork, and QEMU as a whole
  is licensed under the GPL, version 2 (see `qemu/LICENSE`). The Fourscore additions there are GPL version 2 or later.
- The device frame artwork and the app icon in `assets/` are CC BY-SA 3.0; see
  [assets/skins/LICENSE.md](assets/skins/LICENSE.md).
