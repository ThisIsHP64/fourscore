# Device frame artwork

The frame images in this directory, and the pictures made from them in `../chooser/`, are licensed under the
[Creative Commons Attribution-ShareAlike 3.0 Unported](https://creativecommons.org/licenses/by-sa/3.0/) license
(CC BY-SA 3.0). This licence covers only these images, not the rest of the project.

## iPhone 4

"IPhone 4 Mock No Shadow PSD.png" by [Justin14](https://commons.wikimedia.org/wiki/User:Justin14), from
Wikimedia Commons: <https://commons.wikimedia.org/wiki/File:IPhone_4_Mock_No_Shadow_PSD.png>,
licensed CC BY-SA 3.0.

Changes:

- `black/frame.png`: the original image, unmodified (renamed).
- `white/frame.png`: derived from the original by `tools/skins/make_white.py`. The front glass, the gasket around
  it and the home button were recoloured to make a white variant, and the dark window of the light and proximity
  sensors was added above the earpiece. The steel band, the camera and the earpiece are unchanged. This derived
  image is distributed under the same CC BY-SA 3.0 licence.
- `../icon.png` (the app menu icon): the original image scaled down and centred on a transparent square by
  `tools/skins/make_icon.py`. This derived image is distributed under the same CC BY-SA 3.0 licence.
- `../chooser/iphone4/` (the launcher's first screen): the original image scaled down by `tools/skins/make_chooser.py`.
  These derived images are distributed under the same CC BY-SA 3.0 licence.

## iPhone 5

"IPhone 5.png" by [Zach Vega](https://commons.wikimedia.org/wiki/User:Zach_Vega), from Wikimedia Commons:
<https://commons.wikimedia.org/wiki/File:IPhone_5.png>, licensed CC BY-SA 3.0.

Changes, the first two made by `tools/skins/make_iphone5.py`:

- `iphone5/black/frame.png`: the original image, trimmed and scaled down.
- `iphone5/white/frame.png`: the same, recoloured to make a white variant. The metal, the front glass, and the home
  button were changed, and the dark window of the light and proximity sensors was added beside the earpiece. The
  camera and the earpiece were not changed.
- `../chooser/iphone5/` (the launcher's first screen): `iphone5/black/frame.png` scaled down by
  `tools/skins/make_chooser.py`.

All these derived images are distributed under the same CC BY-SA 3.0 licence.

## Notes

The `skin.json` files only describe positions on these images (the screen and the button areas).

The licensors do not endorse this project.
