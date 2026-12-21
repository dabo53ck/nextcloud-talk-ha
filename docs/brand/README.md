# Brand assets

The mark: a house in the shape of the Home Assistant logo (no eaves, rounded
corners) holding a speech ring whose bottom-right corner is squared off, so it
reads as a chat bubble. It is an original drawing, not the Nextcloud Talk logo.

Construction on a 512 grid: the house outline is a pentagon with a corner
radius of 46, stroked at 38. The ring has an outer radius of 102 and a wall of
34; its bottom-right quarter is a corner with a radius of 10.

| Light | Dark | |
| --- | --- | --- |
| `icon.png` (256) / `icon@2x.png` (512) | `dark_icon.png` / `dark_icon@2x.png` | Square icon |

There is no separate logo: Home Assistant uses the icon where a logo would go.

Colours, one violet family: house `#4B2888`, ring `#9D6FE3`; on dark
backgrounds house `#AD95E1`, ring `#CCABFE`.

This folder holds the SVG sources `icon.svg` and `dark_icon.svg`. The PNGs
are in [`custom_components/nextcloud_talk/brand/`](../../custom_components/nextcloud_talk/brand/),
where Home Assistant loads them directly (no `home-assistant/brands` PR
needed) and picks the `dark_*` variant in dark mode. hassfest warns about
any other file in that folder, so the sources live here. Regenerate the PNGs after
editing an SVG, for example with [CairoSVG](https://cairosvg.org/), run from
this folder:

```sh
python -c "
import cairosvg
for v in ('icon', 'dark_icon'):
    out = f'../../custom_components/nextcloud_talk/brand/{v}'
    cairosvg.svg2png(url=f'{v}.svg', write_to=f'{out}.png', output_width=256, output_height=256)
    cairosvg.svg2png(url=f'{v}.svg', write_to=f'{out}@2x.png', output_width=512, output_height=512)
"
```
